"""
QuickBooks Online API client — Canadian edition (BC: GST + PST separately).

Auth:    OAuth2 Authorization Code flow with refresh token rotation.
Tax:     GST 5%  → Canada Revenue Agency
         PST 7%  → BC Ministry of Finance
Scope:   com.intuit.quickbooks.accounting

Intuit API reference:
  https://developer.intuit.com/app/developer/qbo/docs/api/accounting/all-entities/bill

Flow:
  1. On first run, call /auth/qbo/connect in a browser to authorise.
     QBO redirects to /auth/qbo/callback with a code.
  2. Exchange code → access_token + refresh_token (stored in .env / secrets).
  3. Access token expires every 60 min — refresh automatically.
  4. Refresh token expires every 100 days — rotate on each use.
"""

import asyncio
import hashlib
import hmac
import logging
import time
from datetime import date, datetime
from typing import Optional
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse

from app.api.auth import _require_admin
from app.core.signing import valid_signature, signed_query

from app.core.config import settings
from app.models.invoice import Invoice
from app.services.d1_settings import get_setting, set_setting

logger = logging.getLogger(__name__)

# ── Intuit endpoints ──────────────────────────────────────────────────────────
INTUIT_AUTH_URL   = "https://appcenter.intuit.com/connect/oauth2"
INTUIT_TOKEN_URL  = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
INTUIT_REVOKE_URL = "https://developer.api.intuit.com/v2/oauth2/tokens/revoke"

QBO_BASE_PROD    = "https://quickbooks.api.intuit.com"
QBO_BASE_SANDBOX = "https://sandbox-quickbooks.api.intuit.com"

SCOPE = "com.intuit.quickbooks.accounting"


def _to_qbo_date(d: str | None) -> str:
    """Normalize any date string to YYYY-MM-DD for QBO. Falls back to today.

    Also guards against OCR-garbled dates that are implausibly old (> 2 years)
    — QBO will reject anything before the book closing date.
    """
    today = date.today()
    min_date = date(today.year - 2, today.month, today.day)

    def _clamp(parsed: date) -> str:
        if parsed < min_date:
            logger.warning(
                f"Extracted date {parsed.isoformat()} is implausibly old "
                f"(before {min_date.isoformat()}) — likely an OCR error, using today"
            )
            return today.isoformat()
        return parsed.isoformat()

    if not d:
        return today.isoformat()
    # Already correct format — still clamp
    if len(d) == 10 and d[4] == "-":
        try:
            return _clamp(date.fromisoformat(d))
        except ValueError:
            pass
    # Try common formats
    for fmt in ("%m/%d/%Y", "%d/%m/%Y", "%B %d, %Y", "%b %d, %Y", "%Y/%m/%d"):
        try:
            return _clamp(datetime.strptime(d, fmt).date())
        except ValueError:
            continue
    logger.warning(f"Could not parse date '{d}' — using today")
    return today.isoformat()

# ── Canadian BC tax codes ─────────────────────────────────────────────────────
# These must match the tax agency names in your QBO company exactly.
# Taxes → Sales Tax → Manage Sales Tax
GST_AGENCY_NAME = "Canada Revenue Agency"
PST_AGENCY_NAME = "BC Ministry of Finance"

# The combined GST+PST tax code name as it appears in QBO Canada.
# Usually "GST/PST BC" or "GST_PST" — we look it up dynamically on first use.
GST_PST_CODE_NAME = "GST/PST BC"


class QBOClient:
    def __init__(self):
        self.base_url = QBO_BASE_SANDBOX if settings.QBO_SANDBOX else QBO_BASE_PROD
        self.realm_id = settings.QBO_REALM_ID
        self._access_token: Optional[str] = None
        self._token_expiry: float = 0
        self._refresh_token: str = settings.QBO_REFRESH_TOKEN  # overridden by D1 on first use
        self._http = httpx.AsyncClient(timeout=30.0)
        self._token_loaded_from_d1: bool = False
        # Lock prevents concurrent token refreshes. Without this, when N vendor
        # diffs run in parallel via asyncio.gather they all see the token as
        # expired at the same time, all call _refresh_access_token simultaneously,
        # and Intuit rejects calls 2-N because the refresh token was already
        # consumed by call 1.
        self._token_lock = asyncio.Lock()

        # Cached tax code IDs looked up from QBO on first use
        self._tax_codes: Optional[dict] = None

    async def _load_refresh_token_from_d1(self) -> None:
        """Pull the latest refresh token from D1 into memory.

        Read EVERY time we're about to refresh (not just once at startup), so
        the several QBOClient instances in this process — invoice posting, email
        intake, reconciliation, vendor sync — always refresh with the newest
        token. Intuit rotates (and invalidates the previous) refresh token on
        every refresh; if one instance kept a stale in-memory token it would
        rotate a token another instance had already replaced, and within
        Intuit's ~24h grace window they'd clobber each other until every token
        was dead. Re-reading D1 first keeps all instances converged.
        """
        stored = await get_setting("QBO_REFRESH_TOKEN")
        if stored and stored != self._refresh_token:
            logger.info("QBO refresh token synced from D1")
            self._refresh_token = stored

    # ── OAuth2 token management ───────────────────────────────────────────────

    async def _ensure_token(self) -> str:
        """Return a valid access token, refreshing if expired.

        Uses a lock so that when many tasks run in parallel (e.g. bulk vendor
        reconciliation) only one refresh attempt runs at a time. The rest wait
        and then reuse the freshly-issued token without hitting Intuit again.
        """
        # Fast path — token still valid, no lock needed
        if self._access_token and time.time() < self._token_expiry - 60:
            return self._access_token
        # Slow path — acquire lock so only one task refreshes at a time
        async with self._token_lock:
            # Re-check inside the lock: a previous waiter may have already refreshed
            if self._access_token and time.time() < self._token_expiry - 60:
                return self._access_token
            # Re-read the newest refresh token from D1 right before refreshing so
            # concurrent QBOClient instances don't rotate a stale token.
            await self._load_refresh_token_from_d1()
            return await self._refresh_access_token()

    async def _refresh_access_token(self) -> str:
        """Exchange refresh token for a new access + refresh token pair.
        Must only be called while holding self._token_lock.
        """
        logger.info("Refreshing QBO access token")
        resp = await self._http.post(
            INTUIT_TOKEN_URL,
            data={
                "grant_type":    "refresh_token",
                "refresh_token": self._refresh_token,
            },
            auth=(settings.QBO_CLIENT_ID, settings.QBO_CLIENT_SECRET),
            headers={"Accept": "application/json"},
        )
        # A 400 means our refresh token was rejected. Another QBOClient instance
        # (or replica) may have just rotated it between our D1 read and this call,
        # so reload the newest token from D1 and retry once before giving up.
        if resp.status_code == 400:
            stored = await get_setting("QBO_REFRESH_TOKEN")
            if stored and stored != self._refresh_token:
                logger.warning("QBO refresh got 400 — retrying once with newer token from D1")
                self._refresh_token = stored
                resp = await self._http.post(
                    INTUIT_TOKEN_URL,
                    data={
                        "grant_type":    "refresh_token",
                        "refresh_token": self._refresh_token,
                    },
                    auth=(settings.QBO_CLIENT_ID, settings.QBO_CLIENT_SECRET),
                    headers={"Accept": "application/json"},
                )
        resp.raise_for_status()
        data = resp.json()

        self._access_token = data["access_token"]
        self._token_expiry = time.time() + data["expires_in"]

        # Rotate refresh token — Intuit issues a new one each time
        new_refresh = data.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            logger.info("QBO refresh token rotated — saving to D1")
            await set_setting("QBO_REFRESH_TOKEN", new_refresh)

        return self._access_token

    def _log_intuit_tid(self, resp: httpx.Response) -> None:
        """Log the intuit_tid transaction ID from QBO response headers for support tracing."""
        tid = resp.headers.get("intuit_tid")
        if tid:
            logger.debug(f"QBO intuit_tid: {tid}")

    async def _get(self, path: str, params: dict = None, _retry: int = 0) -> dict:
        token = await self._ensure_token()
        url = f"{self.base_url}/v3/company/{self.realm_id}/{path.lstrip('/')}"
        resp = await self._http.get(
            url,
            params={**(params or {}), "minorversion": "70"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )
        self._log_intuit_tid(resp)
        if resp.status_code == 429 and _retry < 4:
            wait = int(resp.headers.get("Retry-After", 10 * (2 ** _retry)))
            logger.warning(f"QBO rate limit (429) — waiting {wait}s before retry {_retry + 1}/4")
            await asyncio.sleep(wait)
            return await self._get(path, params, _retry + 1)
        resp.raise_for_status()
        return resp.json()

    async def _post(self, path: str, body: dict, _retry: int = 0) -> dict:
        token = await self._ensure_token()
        url = f"{self.base_url}/v3/company/{self.realm_id}/{path.lstrip('/')}"
        resp = await self._http.post(
            url,
            json=body,
            params={"minorversion": "70"},
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )
        self._log_intuit_tid(resp)
        if resp.status_code == 429 and _retry < 4:
            wait = int(resp.headers.get("Retry-After", 10 * (2 ** _retry)))
            logger.warning(f"QBO rate limit (429) on POST — waiting {wait}s before retry {_retry + 1}/4")
            await asyncio.sleep(wait)
            return await self._post(path, body, _retry + 1)
        resp.raise_for_status()
        return resp.json()

    # ── Tax code lookup ───────────────────────────────────────────────────────

    async def _get_tax_codes(self) -> dict:
        """
        Fetch and cache the tax codes from this QBO company.
        Returns a dict keyed by tax code Name → { Id, ... }

        In QBO Canada, the relevant codes for BC are:
          - "GST/PST BC"  — both taxes applied (most vendor purchases)
          - "GST"         — GST only (e.g. out-of-province vendors)
          - "Exempt"      — no tax
        """
        if self._tax_codes is not None:
            return self._tax_codes

        logger.info("Fetching QBO tax codes")
        result = await self._get("query", {"query": "SELECT * FROM TaxCode MAXRESULTS 100"})
        codes = {}
        for tc in result.get("QueryResponse", {}).get("TaxCode", []):
            codes[tc["Name"]] = tc
        self._tax_codes = codes
        logger.info(f"Loaded {len(codes)} QBO tax codes: {list(codes.keys())}")
        return codes

    async def _resolve_tax_code(self, has_gst: bool, has_pst: bool) -> Optional[str]:
        """
        Return the QBO TaxCode Id appropriate for this bill line.
        BC vendor purchases are almost always GST + PST.
        """
        codes = await self._get_tax_codes()

        if has_gst and has_pst:
            code = codes.get(GST_PST_CODE_NAME)
            if not code:
                for name in ["GST/PST", "GST PST BC", "GST+PST BC"]:
                    code = codes.get(name)
                    if code:
                        break
            if code:
                return code["Id"]
            logger.warning(f"GST+PST tax code not found — check QBO tax setup. "
                           f"Available: {list(codes.keys())}")

        elif has_gst:
            code = codes.get("GST") or codes.get("GST CA")
            if code:
                return code["Id"]

        return None  # No tax / exempt

    async def _get_purchase_tax_rate_refs(self, tax_code_id: str) -> list[str]:
        """
        Return the list of TaxRateRef values from a TaxCode's PurchaseTaxRateList.
        Used to build explicit TxnTaxDetail amounts.
        """
        codes = await self._get_tax_codes()
        for tc in codes.values():
            if tc["Id"] == tax_code_id:
                rate_list = tc.get("PurchaseTaxRateList", {}).get("TaxRateDetail", [])
                return [r["TaxRateRef"]["value"] for r in rate_list if "TaxRateRef" in r]
        return []

    async def _build_line_and_taxes(
        self,
        invoice: "Invoice",
        account_ref: dict,
    ) -> tuple[list, Optional[dict], str]:
        """
        Build a single expense line + resolve tax code for QBO Canada.

        Returns (lines, txn_tax_detail, global_tax_calculation).

        Strategy: set TaxCodeRef on the line and let QBO calculate tax from its
        own rate tables (TaxExcluded).  Never send explicit TxnTaxDetail —
        QBO Canada error 6000 fires whenever manual amounts don't match the
        stored rate to the cent.  Standard CA rates (5% GST, 7% PST) produce
        the same amounts as the invoice anyway.
        """
        # ── Description: summarise extracted line items ───────────────────────
        if invoice.line_items:
            parts = [li.description for li in invoice.line_items if li.description]
            summary = "; ".join(parts[:5])
            if len(invoice.line_items) > 5:
                summary += f" (+{len(invoice.line_items) - 5} more)"
        else:
            summary = None

        inv_ref = f"Invoice {invoice.invoice_number}" if invoice.invoice_number else invoice.vendor_name
        description = f"{inv_ref} — {summary}" if summary else inv_ref

        # ── Line amount: subtotal (pre-tax) ───────────────────────────────────
        line_amount = invoice.subtotal if invoice.subtotal else invoice.total_amount
        if not line_amount:
            raise ValueError(
                "Invoice amount could not be extracted from the PDF — "
                "please review and enter the amount manually before retrying."
            )

        line: dict = {
            "Amount": float(line_amount),
            "DetailType": "AccountBasedExpenseLineDetail",
            "Description": description,
            "AccountBasedExpenseLineDetail": {
                "AccountRef": account_ref,
                "BillableStatus": "NotBillable",
            },
        }

        # ── Resolve tax code (QBO Canada requires TaxCodeRef on every line) ──
        has_gst = any(
            "gst" in (tl.tax_name or "").lower() or "cra" in (tl.tax_name or "").lower()
            for tl in (invoice.tax_lines or [])
        )
        has_pst = any(
            "pst" in (tl.tax_name or "").lower() or "bc" in (tl.tax_name or "").lower()
            for tl in (invoice.tax_lines or [])
        )
        if not has_gst and not has_pst and invoice.tax_amount and invoice.tax_amount > 0:
            has_gst = True
            has_pst = True

        tax_code_id = await self._resolve_tax_code(has_gst, has_pst)
        if tax_code_id:
            line["AccountBasedExpenseLineDetail"]["TaxCodeRef"] = {"value": tax_code_id}
            global_tax_calc = "TaxExcluded"
        else:
            global_tax_calc = "NotApplicable"

        # TxnTaxDetail is intentionally omitted — QBO Canada calculates tax
        # from TaxCodeRef automatically; sending explicit amounts triggers
        # error 6000 when they don't match the stored rate exactly.
        return [line], None, global_tax_calc

    # ── Vendor lookup ─────────────────────────────────────────────────────────

    async def find_vendor(self, vendor_name: str) -> Optional[dict]:
        """
        Look up a vendor by name in QBO.
        Tries exact match first, then partial LIKE match (active vendors), then
        inactive vendors — so we never create a duplicate just because someone
        deactivated the old record.
        Returns the vendor object or None.
        """
        # QBO's IDS query API is XML-based internally — '&' in a string literal
        # is treated as a malformed XML entity and causes a 400. Escape it.
        escaped = vendor_name.replace("&", "&amp;").replace("'", "\\'")
        # For LIKE queries: use the text before any '&' or '(' so we avoid the
        # problematic character entirely, then strip legal suffixes and collapse spaces.
        import re as _re
        like_base = vendor_name.split("&")[0].split("(")[0]
        like_base = " ".join(like_base.split())
        like_base = _re.sub(
            r'\s+(Ltd\.?|LTD\.?|Inc\.?|INC\.?|Corp\.?|CORP\.?|LLC|L\.L\.C\.?|Co\.?|CO\.?)$',
            '', like_base, flags=_re.IGNORECASE
        ).strip()
        like_term = like_base.replace("&", "&amp;").replace("'", "\\'")

        # 1. Exact match (active)
        result = await self._get(
            "query",
            {"query": f"SELECT * FROM Vendor WHERE DisplayName = '{escaped}' MAXRESULTS 1"},
        )
        vendors = result.get("QueryResponse", {}).get("Vendor", [])
        if vendors:
            return vendors[0]

        # 2. Partial match (active) — handles minor name differences
        result = await self._get(
            "query",
            {"query": f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{like_term}%' MAXRESULTS 5"},
        )
        for v in result.get("QueryResponse", {}).get("Vendor", []):
            if "deleted" not in v.get("DisplayName", "").lower():
                return v

        # 3. First-significant-word fallback on ACTIVE vendors — handles cases where statement
        #    name and QBO name share a key word but differ in the rest
        #    (e.g. "LORDCO PARTS LTD" vs "Lordco Auto Parts").
        #    Done BEFORE the inactive search so active accounts are always preferred.
        #
        #    SAFETY: only accept a candidate whose name contains EVERY meaningful token
        #    of the query, not just the one searched word. Without this, a two-word
        #    personal name like "Paul Winckers" matched any vendor sharing the surname
        #    and grabbed the first one QBO returned (e.g. "Matteo Winckers") — posting
        #    the expense to the wrong person. Requiring all tokens keeps the documented
        #    "LORDCO PARTS LTD" → "Lordco Auto Parts" case working (query tokens are a
        #    subset of the candidate) while blocking different-person/company matches.
        words = [w for w in like_base.split() if len(w) >= 5]
        required = [w.lower() for w in like_base.split() if len(w) >= 4]
        if words:
            first_word = words[0].replace("&", "&amp;").replace("'", "\\'")
            result = await self._get(
                "query",
                {"query": f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{first_word}%' MAXRESULTS 10"},
            )
            for v in result.get("QueryResponse", {}).get("Vendor", []):
                name = v.get("DisplayName", "")
                if "deleted" in name.lower():
                    continue
                name_l = name.lower()
                if all(tok in name_l for tok in required):
                    logger.info(f"First-word vendor match: '{vendor_name}' → '{name}' (word: '{first_word}')")
                    return v
                logger.info(
                    f"First-word fallback skipped '{name}' for query '{vendor_name}' — "
                    f"missing tokens {[t for t in required if t not in name_l]}"
                )

        # 4. Partial match (inactive, non-deleted) — last resort to prevent creating duplicates
        #    when a vendor was deactivated. Not used for reconciliation (active preferred above).
        result = await self._get(
            "query",
            {"query": f"SELECT * FROM Vendor WHERE DisplayName LIKE '%{like_term}%' AND Active = false MAXRESULTS 5"},
        )
        for v in result.get("QueryResponse", {}).get("Vendor", []):
            if "deleted" not in v.get("DisplayName", "").lower():
                return v

        return None

    async def find_or_create_vendor(self, vendor_name: str) -> dict:
        """Find vendor in QBO, creating a stub record only if truly not found."""
        vendor = await self.find_vendor(vendor_name)
        if vendor:
            return vendor

        logger.info(f"Creating new QBO vendor: {vendor_name}")
        result = await self._post("vendor", {
            "DisplayName": vendor_name,
            "PrintOnCheckName": vendor_name,
            "TaxIdentifier": "",
            "sparse": True,
        })
        return result["Vendor"]

    # ── Account lookup ────────────────────────────────────────────────────────

    async def find_account(self, account_code: str) -> Optional[dict]:
        """
        Look up a QBO account by name or AcctNum.
        QBO's query API doesn't support filtering by AcctNum, so we fetch the
        full COA and search in memory.
        e.g. find_account("6710") or find_account("Shop purchases and supplies")
        """
        # Try exact name match first (fast path for when we already have the name)
        escaped = account_code.replace("'", "\\'")
        result = await self._get(
            "query",
            {"query": f"SELECT * FROM Account WHERE Name = '{escaped}' MAXRESULTS 1"},
        )
        accounts = result.get("QueryResponse", {}).get("Account", [])
        if accounts:
            return accounts[0]

        # Fall back: fetch full COA and search by AcctNum in memory
        # (QBO doesn't support WHERE AcctNum = '...' in queries)
        all_accounts = await self.list_expense_accounts()
        for acct in all_accounts:
            if acct.get("AcctNum") == account_code:
                return acct

        # Also search credit card / liability accounts (not in list_expense_accounts)
        # MasterCard, Visa, AMEX accounts live under AccountType = 'Credit Card'
        cc_result = await self._get(
            "query",
            {"query": "SELECT Id, Name, AcctNum, AccountType FROM Account WHERE Active = true AND AccountType = 'Credit Card' MAXRESULTS 50"},
        )
        cc_accounts = cc_result.get("QueryResponse", {}).get("Account", [])
        for acct in cc_accounts:
            if acct.get("AcctNum") == account_code:
                return acct

        # Broad fallback: search ALL active account types (Asset, Liability, etc.)
        # Needed for GL codes outside the 6000s — e.g. 1xxx asset accounts, 2xxx liability accounts.
        # QBO returns up to 1000 records per query; split into two calls to stay within limits.
        for acct_type_filter in [
            "AccountType IN ('Other Current Asset', 'Fixed Asset', 'Bank')",
            "AccountType IN ('Other Current Liability', 'Long Term Liability', 'Other Asset')",
        ]:
            broad_result = await self._get(
                "query",
                {"query": f"SELECT Id, Name, AcctNum, AccountType, AccountSubType FROM Account WHERE Active = true AND {acct_type_filter} MAXRESULTS 200"},
            )
            for acct in broad_result.get("QueryResponse", {}).get("Account", []):
                if acct.get("AcctNum") == account_code:
                    return acct

        # Last resort: name contains the code (all already-fetched account types)
        code_lower = account_code.lower()
        for acct in all_accounts + cc_accounts:
            if code_lower in (acct.get("Name") or "").lower():
                return acct

        return None

    # ── Bill creation ─────────────────────────────────────────────────────────

    async def post_bill(self, invoice: Invoice, gl_account: str, file_bytes: bytes = None, filename: str = None) -> str:
        """
        Create a Bill in QBO for an overhead invoice.
        Optionally attaches the original invoice file to the bill.

        gl_account: the GL account code or name from vendor_rules
        file_bytes: raw bytes of the invoice PDF or image (optional)
        filename:   original filename for the attachment (optional)

        Returns the QBO Bill Id.
        """
        # ── Resolve vendor ────────────────────────────────────────────────────
        vendor = await self.find_or_create_vendor(invoice.vendor_name)
        vendor_ref = {"value": vendor["Id"], "name": vendor["DisplayName"]}

        # ── Resolve GL account ────────────────────────────────────────────────
        account = await self.find_account(gl_account)
        if not account:
            raise ValueError(
                f"GL account '{gl_account}' not found in QBO chart of accounts. "
                f"Check that the account code exists in QBO."
            )
        account_ref = {"value": account["Id"], "name": account["Name"]}

        # ── Build single expense line + explicit tax detail ───────────────────
        lines, txn_tax_detail, global_tax_calc = await self._build_line_and_taxes(invoice, account_ref)

        # ── Build bill payload ────────────────────────────────────────────────
        # QBO rejects explicit null for optional fields — omit them entirely
        # Always post in CAD — multi-currency not enabled in QBO.
        # If original invoice was in another currency, note it in the private note.
        orig_currency = invoice.currency or "CAD"
        currency_note = f" | Original currency: {orig_currency} — update amount in QBO" if orig_currency != "CAD" else ""
        bill_body = {
            "VendorRef": vendor_ref,
            "CurrencyRef": {"value": "CAD"},
            "TxnDate": _to_qbo_date(invoice.invoice_date),
            "PrivateNote": (
                f"Auto-posted by AP Automation | "
                f"Source: {invoice.intake_source or 'upload'} | "
                f"PDF: {invoice.pdf_filename or 'n/a'}"
                f"{currency_note}"
            ),
            "Line": lines,
            "GlobalTaxCalculation": global_tax_calc,
        }
        if txn_tax_detail:
            bill_body["TxnTaxDetail"] = txn_tax_detail
        if invoice.due_date:
            bill_body["DueDate"] = _to_qbo_date(invoice.due_date)
        if invoice.invoice_number:
            bill_body["DocNumber"] = invoice.invoice_number

        logger.info(
            f"Posting QBO bill — vendor: {invoice.vendor_name}, "
            f"amount: {invoice.total_amount} CAD, GL: {gl_account}"
        )

        try:
            result = await self._post("bill", bill_body)
        except httpx.HTTPStatusError as e:
            error_body = e.response.text
            logger.error(f"QBO bill POST failed — status {e.response.status_code}")
            logger.error(f"QBO error response: {error_body}")
            logger.error(f"QBO bill payload: {bill_body}")
            raise

        bill = result.get("Bill", {})
        bill_id = bill.get("Id")

        if not bill_id:
            raise ValueError(f"QBO bill creation returned no Id. Response: {result}")

        qbo_amount = bill.get("TotalAmt")
        logger.info(f"QBO bill created — Id: {bill_id}, DocNumber: {invoice.invoice_number}, TotalAmt: {qbo_amount}")

        # ── Attach original invoice file ──────────────────────────────────────
        if file_bytes and filename:
            try:
                await self._attach_file_to_bill(bill_id, file_bytes, filename)
                logger.info(f"Attached '{filename}' to QBO bill {bill_id}")
            except Exception as e:
                logger.warning(f"Could not attach file to QBO bill {bill_id}: {e} — bill was still created")

        return bill_id, qbo_amount

    async def _attach_file(self, entity_id: str, entity_type: str, file_bytes: bytes, filename: str) -> None:
        """
        Upload a file and attach it to any QBO entity (Bill, VendorCredit, Purchase, etc.).
        Uses the QBO multipart /upload endpoint.
        Supported formats: PDF, JPG, PNG.  HEIC (iPhone) is converted to JPEG first.
        """
        import json as _json
        import mimetypes as _mimetypes

        fn_lower = filename.lower()

        # HEIC/HEIF (common iPhone format) — QBO does not accept it.
        # Convert to JPEG in-memory so the attachment actually opens in QBO.
        if fn_lower.endswith((".heic", ".heif")):
            try:
                import io
                from PIL import Image
                img = Image.open(io.BytesIO(file_bytes))
                buf = io.BytesIO()
                img.convert("RGB").save(buf, format="JPEG", quality=90)
                file_bytes = buf.getvalue()
                filename = filename.rsplit(".", 1)[0] + ".jpg"
                fn_lower  = filename.lower()
                logger.info(f"Converted HEIC attachment to JPEG for QBO upload: {filename}")
            except Exception as e:
                logger.warning(f"HEIC→JPEG conversion failed ({e}); uploading as-is (QBO may reject it)")

        mime_type, _ = _mimetypes.guess_type(filename)
        if not mime_type:
            if fn_lower.endswith(".pdf"):
                mime_type = "application/pdf"
            elif fn_lower.endswith((".jpg", ".jpeg")):
                mime_type = "image/jpeg"
            elif fn_lower.endswith(".png"):
                mime_type = "image/png"
            elif fn_lower.endswith(".webp"):
                mime_type = "image/webp"
            else:
                mime_type = "application/octet-stream"

        body = {
            "AttachableRef": [{"EntityRef": {"type": entity_type, "value": entity_id}}],
            "FileName": filename,
            "ContentType": mime_type,
            "Note": "Original document — auto-attached by AP Automation",
        }
        token = await self._ensure_token()
        upload_url = f"{self.base_url}/v3/company/{self.realm_id}/upload"
        resp = await self._http.post(
            upload_url,
            params={"minorversion": "70"},
            headers={"Authorization": f"Bearer {token}"},
            files={
                "file_metadata_01": (None, _json.dumps(body), "application/json"),
                "file_content_01":  (filename, file_bytes, mime_type),
            },
        )
        if resp.status_code not in (200, 201):
            raise ValueError(f"Attachment upload failed: {resp.status_code} {resp.text[:200]}")

    async def _attach_file_to_bill(self, bill_id: str, file_bytes: bytes, filename: str) -> None:
        """Attach a file to a QBO Bill. Delegates to _attach_file."""
        await self._attach_file(bill_id, "Bill", file_bytes, filename)

    # ── Purchase (credit card charge) creation ────────────────────────────────

    async def post_purchase(
        self,
        invoice: Invoice,
        gl_account: str,
        payment_account: str = None,   # None → use settings.MASTERCARD_GL
        employee_name: str = None,
        file_bytes: bytes = None,
        filename: str = None,
    ) -> str:
        """
        Create a Purchase (CreditCardCharge) in QBO for a MasterCard receipt.

        payment_account: the QBO account code for the company MasterCard (default 2240)
        gl_account:      the expense GL account to charge (from vendor rule or fallback)

        Returns the QBO Purchase Id.
        """
        # ── Resolve payment account (MasterCard liability) ────────────────────
        if payment_account is None:
            payment_account = settings.MASTERCARD_GL
        pay_account = await self.find_account(payment_account)
        if not pay_account:
            raise ValueError(
                f"Payment account '{payment_account}' not found in QBO chart of accounts."
            )
        pay_account_ref = {"value": pay_account["Id"], "name": pay_account["Name"]}

        # ── Resolve expense GL account ────────────────────────────────────────
        account = await self.find_account(gl_account)
        if not account:
            raise ValueError(
                f"GL account '{gl_account}' not found in QBO chart of accounts."
            )
        account_ref = {"value": account["Id"], "name": account["Name"]}

        # ── Build single expense line + explicit tax detail ───────────────────
        lines, txn_tax_detail, global_tax_calc = await self._build_line_and_taxes(invoice, account_ref)

        # ── Build purchase payload ────────────────────────────────────────────
        # QBO rejects explicit null for optional fields — omit them entirely
        employee_note = f" | Purchased by: {employee_name}" if employee_name else ""
        purchase_body = {
            "PaymentType": "CreditCard",
            "AccountRef": pay_account_ref,
            "CurrencyRef": {"value": invoice.currency or "CAD"},
            "TxnDate": _to_qbo_date(invoice.invoice_date),
            "PrivateNote": (
                f"Auto-posted by AP Automation | "
                f"{'Company Debit Card' if getattr(invoice, 'doc_type', None) == 'debit_card' else 'MasterCard'} receipt"
                f"{employee_note} | "
                f"Source: {invoice.intake_source or 'upload'} | "
                f"PDF: {invoice.pdf_filename or 'n/a'}"
            ),
            "Line": lines,
            "GlobalTaxCalculation": global_tax_calc,
        }
        if txn_tax_detail:
            purchase_body["TxnTaxDetail"] = txn_tax_detail
        if invoice.invoice_number:
            purchase_body["DocNumber"] = invoice.invoice_number

        # Optional: link to employee/vendor as EntityRef on the purchase
        if invoice.vendor_name:
            vendor = await self.find_vendor(invoice.vendor_name)
            if vendor:
                purchase_body["EntityRef"] = {
                    "value": vendor["Id"],
                    "name": vendor["DisplayName"],
                    "type": "Vendor",
                }

        logger.info(
            f"Posting QBO purchase (MC) — vendor: {invoice.vendor_name}, "
            f"amount: {invoice.total_amount} CAD, GL: {gl_account}"
        )
        logger.debug(f"QBO purchase payload: {purchase_body}")

        try:
            result = await self._post("purchase", purchase_body)
        except httpx.HTTPStatusError as e:
            error_body = e.response.text
            logger.error(f"QBO purchase POST failed — status {e.response.status_code}")
            logger.error(f"QBO error response: {error_body}")
            logger.error(f"QBO purchase payload: {purchase_body}")
            raise
        except Exception as e:
            logger.error(f"QBO purchase POST failed: {e}")
            raise

        purchase = result.get("Purchase", {})
        purchase_id = purchase.get("Id")

        if not purchase_id:
            raise ValueError(f"QBO purchase creation returned no Id. Response: {result}")

        qbo_amount = purchase.get("TotalAmt")
        logger.info(f"QBO purchase created — Id: {purchase_id}, TotalAmt: {qbo_amount}")

        # ── Attach original receipt file ──────────────────────────────────────
        if file_bytes and filename:
            try:
                await self._attach_file(purchase_id, "Purchase", file_bytes, filename)
                logger.info(f"Attached '{filename}' to QBO purchase {purchase_id}")
            except Exception as e:
                logger.warning(f"Could not attach file to QBO purchase {purchase_id}: {e}")

        return purchase_id, qbo_amount

    # ── Vendor credit creation ────────────────────────────────────────────────

    async def post_vendor_credit(self, invoice: Invoice, gl_account: str, file_bytes: bytes = None, filename: str = None) -> str:
        """
        Create a VendorCredit in QBO for a vendor credit memo / store return.
        Uses TaxInclusive with the full absolute total so QBO back-calculates
        tax — avoids rate-mismatch 400 errors from negative extracted amounts.
        Returns (credit_id, qbo_amount).
        """
        vendor = await self.find_or_create_vendor(invoice.vendor_name)
        vendor_ref = {"value": vendor["Id"], "name": vendor["DisplayName"]}

        account = await self.find_account(gl_account)
        if not account:
            raise ValueError(f"GL account '{gl_account}' not found in QBO chart of accounts.")
        account_ref = {"value": account["Id"], "name": account["Name"]}

        # Use the full absolute total as the line amount with TaxInclusive so QBO
        # back-calculates the tax split.  This avoids 400 errors from negative
        # extracted tax amounts or rate-mismatch issues on the credit side.
        total_abs = abs(invoice.total_amount or invoice.subtotal or 0)

        # Build description from line items (same logic as _build_line_and_taxes)
        if invoice.line_items:
            parts = [li.description for li in invoice.line_items if li.description]
            summary = "; ".join(parts[:5])
            if len(invoice.line_items) > 5:
                summary += f" (+{len(invoice.line_items) - 5} more)"
            inv_ref = f"Invoice {invoice.invoice_number}" if invoice.invoice_number else invoice.vendor_name
            description = f"{inv_ref} — {summary}"
        else:
            description = f"Invoice {invoice.invoice_number}" if invoice.invoice_number else invoice.vendor_name

        # Resolve tax code (same pattern as _build_line_and_taxes)
        has_tax = bool(invoice.tax_amount and invoice.tax_amount != 0)
        tax_code_id = await self._resolve_tax_code(has_tax, has_tax) if has_tax else None

        line: dict = {
            "Amount": total_abs,
            "DetailType": "AccountBasedExpenseLineDetail",
            "Description": description,
            "AccountBasedExpenseLineDetail": {
                "AccountRef": account_ref,
                "BillableStatus": "NotBillable",
            },
        }
        if tax_code_id:
            line["AccountBasedExpenseLineDetail"]["TaxCodeRef"] = {"value": tax_code_id}
            global_tax_calc = "TaxInclusive"
        else:
            global_tax_calc = "NotApplicable"

        credit_body = {
            "VendorRef": vendor_ref,
            "CurrencyRef": {"value": "CAD"},
            "TxnDate": _to_qbo_date(invoice.invoice_date),
            "PrivateNote": (
                f"Auto-posted by AP Automation | Credit memo / return | "
                f"Source: {invoice.intake_source or 'field'} | "
                f"PDF: {invoice.pdf_filename or 'n/a'}"
            ),
            "Line": [line],
            "GlobalTaxCalculation": global_tax_calc,
        }
        if invoice.invoice_number:
            credit_body["DocNumber"] = invoice.invoice_number

        logger.info(
            f"Posting QBO vendor credit — vendor: {invoice.vendor_name}, "
            f"amount: {invoice.total_amount} CAD, GL: {gl_account}"
        )

        try:
            result = await self._post("vendorcredit", credit_body)
        except httpx.HTTPStatusError as e:
            body = e.response.text
            logger.error(f"QBO vendor credit POST failed — status {e.response.status_code}: {body}")

            # Recover from duplicate DocNumber — the credit already exists in QBO
            # (posted in a previous attempt that crashed before we saved the ID).
            # Error code 6140, detail contains "TxnId=XXXXXX"
            import json as _json, re as _re
            try:
                fault = _json.loads(body)
                errors = fault.get("Fault", {}).get("Error", [])
                if any(err.get("code") == "6140" for err in errors):
                    detail = " ".join(err.get("Detail", "") for err in errors)
                    m = _re.search(r"TxnId=(\d+)", detail)
                    if m:
                        existing_id = m.group(1)
                        logger.warning(
                            f"VendorCredit DocNumber={invoice.invoice_number} already exists "
                            f"in QBO as TxnId={existing_id} — recovering existing record"
                        )
                        # Fetch the existing credit to get TotalAmt
                        existing = await self._get(f"vendorcredit/{existing_id}", {})
                        existing_credit = existing.get("VendorCredit", {})
                        return existing_id, existing_credit.get("TotalAmt")
            except Exception:
                pass  # fall through to re-raise original
            raise

        credit = result.get("VendorCredit", {})
        credit_id = credit.get("Id")
        if not credit_id:
            raise ValueError(f"QBO vendor credit creation returned no Id. Response: {result}")

        qbo_amount = credit.get("TotalAmt")
        logger.info(f"QBO vendor credit created — Id: {credit_id}, DocNumber: {invoice.invoice_number}, TotalAmt: {qbo_amount}")

        if file_bytes and filename:
            try:
                await self._attach_file(credit_id, "VendorCredit", file_bytes, filename)
                logger.info(f"Attached '{filename}' to QBO vendor credit {credit_id}")
            except Exception as e:
                logger.warning(f"Could not attach file to QBO vendor credit {credit_id}: {e}")

        return credit_id, qbo_amount

    # ── Chart of accounts ─────────────────────────────────────────────────────

    async def list_expense_accounts(self) -> list[dict]:
        """
        Return all active expense/overhead/COGS accounts from the QBO chart of accounts.
        Used for GL suggestion when a vendor is unknown or the user wants to correct the GL.
        """
        # QBO query language doesn't support OR with parentheses — run separate queries
        expense_result = await self._get(
            "query",
            {"query": "SELECT Id, Name, AcctNum, AccountType, AccountSubType FROM Account WHERE Active = true AND AccountType = 'Expense' MAXRESULTS 200"},
        )
        other_result = await self._get(
            "query",
            {"query": "SELECT Id, Name, AcctNum, AccountType, AccountSubType FROM Account WHERE Active = true AND AccountType = 'Other Expense' MAXRESULTS 200"},
        )
        cogs_result = await self._get(
            "query",
            {"query": "SELECT Id, Name, AcctNum, AccountType, AccountSubType FROM Account WHERE Active = true AND AccountType = 'Cost of Goods Sold' MAXRESULTS 200"},
        )
        accounts = (
            expense_result.get("QueryResponse", {}).get("Account", []) +
            other_result.get("QueryResponse", {}).get("Account", []) +
            cogs_result.get("QueryResponse", {}).get("Account", [])
        )
        return accounts

    # ── Vendor statement reconciliation (future) ──────────────────────────────

    async def search_vendors(self, q: str) -> list[dict]:
        """Search QBO vendors by name fragment — active and inactive.
        Inactive vendors are included so that reconciliation can link to the
        vendor record that actually holds the bills (common when a vendor was
        deactivated but old bills were never migrated to the new record).
        Active vendors are returned first; inactive ones are labelled.
        """
        escaped = q.replace("&", "&amp;").replace("'", "\\'")
        result = await self._get(
            "query",
            {"query": f"SELECT Id, DisplayName, Active FROM Vendor WHERE DisplayName LIKE '%{escaped}%' MAXRESULTS 40"},
        )
        vendors = result.get("QueryResponse", {}).get("Vendor", [])
        # Sort: active first, then inactive
        vendors.sort(key=lambda v: (0 if v.get("Active") else 1, v.get("DisplayName", "")))
        return vendors

    async def get_vendor_bills(
        self,
        vendor_name: str,
        from_date: str,
        to_date: str,
        vendor_id: str = None,
    ) -> dict:
        """
        Fetch bills and vendor credits for a vendor as of to_date.
        Used for vendor statement reconciliation — moment-in-time snapshot.

        Returns:
          {
            "bills":   [...],   # open bills with _balance_as_of_date (net of payments + applied credits)
            "credits": [...],   # vendor credits with _balance_as_of_date (unapplied portion)
          }

        A bill is "open as of to_date" if:
          TxnDate <= to_date  AND balance_as_of_date > 0
          (balance = TotalAmt − payments − applied credits, all dated <= to_date)

        Applied credits reduce the specific bill they're linked to.
        Unapplied credits (no LinkedTxn to a bill) are returned separately so the
        caller can subtract them from the vendor's net payable balance.
        """
        if not vendor_id:
            vendor = await self.find_vendor(vendor_name)
            if not vendor:
                return {"bills": [], "credits": []}
            vendor_id = vendor["Id"]

        # ── Fetch bills, payments, and credits ───────────────────────────────
        # _ensure_token now uses a lock so concurrent calls across vendors are safe.
        # Lower bound: 5 years before to_date.
        # Wide window so old-but-still-open bills are included in reconciliation.
        from_dt   = date.fromisoformat(to_date) - __import__('datetime').timedelta(days=1825)
        from_date_qbo = from_dt.isoformat()

        await self._ensure_token()
        bill_result, pay_result, credit_result = await asyncio.gather(
            self._get("query", {"query": (
                f"SELECT * FROM Bill "
                f"WHERE VendorRef = '{vendor_id}' "
                f"AND TxnDate >= '{from_date_qbo}' "
                f"AND TxnDate <= '{to_date}' "
                f"MAXRESULTS 200"
            )}),
            self._get("query", {"query": (
                f"SELECT * FROM BillPayment "
                f"WHERE VendorRef = '{vendor_id}' "
                f"AND TxnDate >= '{from_date_qbo}' "
                f"AND TxnDate <= '{to_date}' "
                f"MAXRESULTS 200"
            )}),
            self._get("query", {"query": (
                f"SELECT * FROM VendorCredit "
                f"WHERE VendorRef = '{vendor_id}' "
                f"AND TxnDate >= '{from_date_qbo}' "
                f"AND TxnDate <= '{to_date}' "
                f"MAXRESULTS 200"
            )}),
        )

        all_bills   = bill_result.get("QueryResponse",   {}).get("Bill",         [])
        payments    = pay_result.get("QueryResponse",    {}).get("BillPayment",   [])
        all_credits = credit_result.get("QueryResponse", {}).get("VendorCredit",  [])

        if not all_bills and not all_credits:
            return {"bills": [], "credits": []}

        # ── Build map: bill_id → total payments received on or before to_date ─
        paid_by_date: dict[str, float] = {}
        for pmt in payments:
            for line in pmt.get("Line", []):
                for linked in line.get("LinkedTxn", []):
                    if linked.get("TxnType") == "Bill":
                        bill_id = linked.get("TxnId")
                        if bill_id:
                            paid_by_date[bill_id] = (
                                paid_by_date.get(bill_id, 0.0)
                                + float(line.get("Amount") or 0)
                            )

        # ── Annotate credits with their unapplied balance as of to_date ────────
        # Use QBO's Balance field (not LinkedTxn) — Balance is reliably 0 when a
        # credit is fully applied regardless of *how* it was applied in QBO.
        # LinkedTxn type varies by workflow and cannot be used as a reliable signal.
        for credit in all_credits:
            credit["_balance_as_of_date"] = float(credit.get("Balance") or 0)

        # ── Keep only bills that had an outstanding balance as of to_date ─────
        # balance_as_of_date = TotalAmt − payments received on or before to_date.
        # Bills paid AFTER to_date are correctly treated as open (paid = 0).
        # Applied credits are handled at the total level via credit._balance_as_of_date.
        open_bills = []
        for bill in all_bills:
            total = float(bill.get("TotalAmt") or 0)
            paid  = paid_by_date.get(bill["Id"], 0.0)
            balance_as_of_date = round(total - paid, 2)
            if balance_as_of_date > 0.01:
                bill["_balance_as_of_date"] = balance_as_of_date
                open_bills.append(bill)

        unapplied_count = sum(1 for c in all_credits if float(c.get("Balance") or 0) > 0.01)
        logger.info(
            f"get_vendor_bills: {len(open_bills)} open bills, "
            f"{len(all_credits)} credits ({unapplied_count} unapplied) "
            f"for vendor {vendor_id} as of {to_date}"
        )
        return {"bills": open_bills, "credits": all_credits}

    async def get_transaction_amount(self, entity_id: str, doc_type: Optional[str]) -> Optional[float]:
        """
        Fetch TotalAmt for a single QBO transaction by ID.
        Uses doc_type as a hint but falls back through all entity types if the
        first attempt returns a 400/404 (e.g. doc_type is NULL but entity is a VendorCredit).
        Returns None only if all three types fail.
        """
        if doc_type == "credit_memo":
            candidates = [("vendorcredit", "VendorCredit"), ("bill", "Bill"), ("purchase", "Purchase")]
        elif doc_type in ("mastercard", "debit_card"):
            candidates = [("purchase", "Purchase"), ("bill", "Bill"), ("vendorcredit", "VendorCredit")]
        else:
            candidates = [("bill", "Bill"), ("vendorcredit", "VendorCredit"), ("purchase", "Purchase")]

        for path_prefix, key in candidates:
            try:
                result = await self._get(f"{path_prefix}/{entity_id}")
                amount = result.get(key, {}).get("TotalAmt")
                if amount is not None:
                    return amount
            except Exception:
                continue
        return None

    async def find_bill_by_doc_number(self, doc_number: str) -> tuple[Optional[str], Optional[float]]:
        """
        Search QBO for a Bill with the given DocNumber (invoice number).
        Returns (bill_id, total_amount) or (None, None) if not found.
        Used to sync QBO amounts for forwarded invoices that were manually entered.
        """
        escaped = doc_number.replace("'", "\\'").replace("&", "&amp;")
        try:
            result = await self._get(
                "query",
                {"query": f"SELECT * FROM Bill WHERE DocNumber = '{escaped}' MAXRESULTS 1"},
            )
            bills = result.get("QueryResponse", {}).get("Bill", [])
            if bills:
                bill = bills[0]
                return bill.get("Id"), bill.get("TotalAmt")
        except Exception as e:
            logger.warning(f"QBO DocNumber search failed for '{doc_number}': {e}")
        return None, None

    async def get_attachment_url(self, entity_id: str, doc_type: Optional[str]) -> Optional[str]:
        """
        Return the TempDownloadUri for the first attachment on a QBO transaction.
        QBO's TempDownloadUri is valid for a short window (~30 minutes).
        Returns None if no attachment found.
        """
        if doc_type == "credit_memo":
            entity_type = "VendorCredit"
        elif doc_type in ("mastercard", "debit_card", "mc_purchase"):
            entity_type = "Purchase"
        else:
            entity_type = "Bill"

        escaped_id = entity_id.replace("'", "\\'")
        try:
            result = await self._get(
                "query",
                {"query": f"SELECT * FROM Attachable WHERE AttachableRef.EntityRef.Type = '{entity_type}' AND AttachableRef.EntityRef.value = '{escaped_id}' MAXRESULTS 1"},
            )
            attachables = result.get("QueryResponse", {}).get("Attachable", [])
            if attachables:
                return attachables[0].get("TempDownloadUri")
        except Exception as e:
            logger.warning(f"Could not fetch QBO attachment for {entity_type} {entity_id}: {e}")
        return None

    async def close(self):
        await self._http.aclose()


# ── OAuth2 setup router ───────────────────────────────────────────────────────
# Mount this in main.py: app.include_router(qbo_auth_router)
# Run ONCE to get your initial refresh token, then store it in .env / secrets.

qbo_auth_router = APIRouter(prefix="/auth/qbo", tags=["auth"])


_STATE_TTL = 15 * 60


def _make_oauth_state() -> str:
    """Signed, short-lived state so only a flow started from /connect can complete."""
    ts = str(int(time.time()))
    sig = hmac.new(settings.SECRET_KEY.encode(), f"qbo:{ts}".encode(), hashlib.sha256).hexdigest()
    return f"{ts}.{sig}"


def _valid_oauth_state(state: str) -> bool:
    try:
        ts, sig = state.split(".", 1)
        good = hmac.new(settings.SECRET_KEY.encode(), f"qbo:{ts}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, good) and 0 <= time.time() - int(ts) <= _STATE_TTL
    except (ValueError, AttributeError):
        return False


@qbo_auth_router.get("/connect-url", dependencies=[Depends(_require_admin)])
async def qbo_connect_url():
    """Admin-only: mint a short-lived signed link to start the QBO OAuth flow. The /connect
    redirect itself carries no bearer (it's a browser navigation), so it's gated by this token
    instead. Open the returned URL in a browser to authorise QuickBooks."""
    return {"url": f"/auth/qbo/connect?{signed_query('qbo-connect', ttl=600)}"}


@qbo_auth_router.get("/connect")
async def qbo_connect(exp: Optional[int] = Query(None), sig: Optional[str] = Query(None)):
    """
    Step 1: Redirect the user to QBO's OAuth2 authorisation page.
    Requires a signed token from /auth/qbo/connect-url (admin-only) — this kicks off a QBO
    reconnect, so it shouldn't be startable by anyone with the URL.
    """
    if not valid_signature("qbo-connect", exp, sig):
        raise HTTPException(status_code=403, detail="Invalid or expired connect link. Get a fresh one from /auth/qbo/connect-url (admin).")
    params = {
        "client_id":     settings.QBO_CLIENT_ID,
        "response_type": "code",
        "scope":         SCOPE,
        "redirect_uri":  "https://ap-automation-production.up.railway.app/auth/qbo/callback",
        "state":         _make_oauth_state(),
    }
    return RedirectResponse(f"{INTUIT_AUTH_URL}?{urlencode(params)}")


@qbo_auth_router.get("/callback")
async def qbo_callback(code: str, realmId: str, state: str):
    """
    Step 2: QBO redirects here with an auth code.
    Exchange it for access + refresh tokens, then print them.
    Store the refresh_token as QBO_REFRESH_TOKEN in your .env.
    Store realmId as QBO_REALM_ID in your .env.
    """
    from fastapi import HTTPException
    if not _valid_oauth_state(state):
        raise HTTPException(status_code=400, detail="This QuickBooks link has expired. Start again from /auth/qbo/connect.")
    if settings.QBO_REALM_ID and realmId != settings.QBO_REALM_ID:
        # Only Darios's own QuickBooks company may be connected.
        logger.warning(f"QBO callback refused for realm {realmId}")
        raise HTTPException(status_code=403, detail="That isn't the Darios QuickBooks company.")
    async with httpx.AsyncClient() as http:
        resp = await http.post(
            INTUIT_TOKEN_URL,
            data={
                "grant_type":   "authorization_code",
                "code":          code,
                "redirect_uri": "https://ap-automation-production.up.railway.app/auth/qbo/callback",
            },
            auth=(settings.QBO_CLIENT_ID, settings.QBO_CLIENT_SECRET),
            headers={"Accept": "application/json"},
        )
        resp.raise_for_status()
        tokens = resp.json()

    refresh_token = tokens["refresh_token"]
    access_token  = tokens["access_token"]

    logger.info(f"QBO OAuth complete — realmId: {realmId}")

    # Save the new refresh token to D1 immediately so the running app picks it up
    from app.services.d1_settings import set_setting
    await set_setting("QBO_REFRESH_TOKEN", refresh_token)
    logger.info("New QBO refresh token saved to D1")

    # Never echo the token back — it's saved to D1, where the app reads it.
    return {
        "message": "✅ QBO reconnected successfully. Token saved — no manual steps needed.",
        "QBO_REALM_ID": realmId,
    }
