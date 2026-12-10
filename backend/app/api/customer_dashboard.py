"""
Customer Dashboard — an internal report for a commercial customer (an Aspire
Company) that owns multiple properties.

The customer link is BillingCompanyID / BillingCompanyName on the Opportunity
(confirmed via live probe — there is no CompanyID on Opportunities). One Company
(e.g. "Devon Properties", CompanyID 30) bills many Opportunities across divisions,
each tied to a Property.

Sections:
  1. This week  — completed work tickets, grouped by division (excl. Construction)
  2. Next week  — scheduled look-ahead, grouped by division (excl. Construction)
  3. Construction — the customer's won/committed construction projects (start/end,
     % complete) plus completed + scheduled construction visits.

Photos: crew site photos are pulled from the D1 `job_attachments` table
(work_ticket_id / opp_id → r2_key) and served as R2 presigned thumbnails.

This module is self-contained and does NOT touch the invoice-routing core.
"""

import html as _html
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from app.core.config import settings
from app.core.database import Database
from app.api.construction_plan import _aspire, get_db
from app.api.auth import require_access, optional_actor
from app.core.signing import valid_signature, signed_query
from app.api.aspire_attachments import signed_attachment_url
from app.api.daily_schedule import _DIV_ORDER
from app.services import r2

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/customer", tags=["customer-dashboard"])

# Non-construction divisions, in _DIV_ORDER order, for the weekly sections.
_MAINT_DIVISIONS = [d for d in _DIV_ORDER if d.lower() != "construction"]


def _div_sort_key(div: str):
    try:
        return (0, _DIV_ORDER.index(div))
    except ValueError:
        return (1, div.lower())


def _tz() -> ZoneInfo:
    return ZoneInfo(settings.CONSTRUCTION_REPORT_TIMEZONE or "America/Vancouver")


def _week_bounds(week_start: str | None):
    """Return (this_start, next_start, next_end) as dates; Saturday–Friday weeks."""
    tz = _tz()
    if week_start:
        try:
            anchor = datetime.strptime(week_start, "%Y-%m-%d")
        except ValueError:
            raise HTTPException(status_code=400, detail="week_start must be YYYY-MM-DD")
    else:
        anchor = datetime.now(tz)
    d = anchor.date() if hasattr(anchor, "date") else anchor
    # Saturday on/before the anchor. weekday(): Mon=0..Sat=5..Sun=6
    this_sat = d - timedelta(days=(d.weekday() - 5) % 7)
    return this_sat, this_sat + timedelta(days=7), this_sat + timedelta(days=14)


# ── Aspire fetch helpers ──────────────────────────────────────────────────────

async def _search_companies(q: str) -> list[dict]:
    q_safe = (q or "").replace("'", "''")
    rows = _aspire._extract_list(await _aspire._get("Companies", {
        "$filter": f"contains(CompanyName,'{q_safe}') and Active eq true",
        "$select": "CompanyID,CompanyName,Active",
        "$orderby": "CompanyName asc",
        "$top": "25",
    }))
    return [{"company_id": r.get("CompanyID"), "company_name": r.get("CompanyName")}
            for r in rows if r.get("CompanyID")]


async def _fetch_customer_opps(company_id: int) -> list[dict]:
    """All opportunities billed to this company, across divisions."""
    rows = _aspire._extract_list(await _aspire._get("Opportunities", {
        "$filter": f"BillingCompanyID eq {company_id}",
        "$select": (
            "OpportunityID,OpportunityName,OpportunityNumber,BillingCompanyName,"
            "DivisionName,PropertyID,PropertyName,OpportunityType,SalesTypeName,"
            "OpportunityStatusName,StartDate,EndDate,CompleteDate,WonDate,"
            "PercentComplete,WonDollars,ActualEarnedRevenue"
        ),
        "$top": "500",
    }))
    return rows


async def _fetch_opps_by_property_name(name: str) -> list[dict]:
    """Opportunities whose PROPERTY name exactly matches `name`, regardless of which company is
    billed. Catches jobs at a customer's own property that bill through a management company —
    e.g. the strata 'Iron Horse Estates' whose work bills to 'Lifestyles Strata Management', so
    a company-360 keyed on BillingCompanyID alone would show zero jobs. Exact match (not
    contains/startswith) so we never pull unrelated properties. Same shape as _fetch_customer_opps."""
    if not name:
        return []
    esc = name.replace("'", "''")
    try:
        return _aspire._extract_list(await _aspire._get("Opportunities", {
            "$filter": f"PropertyName eq '{esc}'",
            "$select": (
                "OpportunityID,OpportunityName,OpportunityNumber,BillingCompanyName,"
                "DivisionName,PropertyID,PropertyName,OpportunityType,SalesTypeName,"
                "OpportunityStatusName,StartDate,EndDate,CompleteDate,WonDate,"
                "PercentComplete,WonDollars,ActualEarnedRevenue"
            ),
            "$top": "500",
        }))
    except Exception as e:
        logger.warning(f"property-name opp fetch failed for {name!r}: {e}")
        return []


async def _fetch_customer_tickets(opp_ids: list[int], since: str, until: str) -> list[dict]:
    """Work tickets for the given opportunities scheduled in [since, until).
    Customer-scoped (by OpportunityID) so we never hit the company-wide $top cap."""
    if not opp_ids:
        return []
    tickets: list[dict] = []
    for i in range(0, len(opp_ids), 15):
        chunk = opp_ids[i:i + 15]
        or_f = " or ".join(f"OpportunityID eq {x}" for x in chunk)
        try:
            rows = _aspire._extract_list(await _aspire._get("WorkTickets", {
                "$filter": f"({or_f}) and ScheduledStartDate ge {since} and ScheduledStartDate lt {until}",
                "$select": ("WorkTicketID,WorkTicketNumber,OpportunityID,OpportunityServiceID,"
                            "WorkTicketStatusName,ScheduledStartDate,CompleteDate,"
                            "CrewLeaderName,Notes"),
                "$orderby": "ScheduledStartDate asc",
                "$top": "500",
            }))
            tickets.extend(rows)
        except Exception as e:
            logger.warning(f"Customer ticket fetch failed for chunk {chunk}: {e}")
    return tickets


async def _fetch_service_names(opp_ids: list[int]) -> dict[int, str]:
    """OpportunityServiceID → service label."""
    out: dict[int, str] = {}
    for i in range(0, len(opp_ids), 10):
        chunk = opp_ids[i:i + 10]
        or_f = " or ".join(f"OpportunityID eq {x}" for x in chunk)
        try:
            for svc in _aspire._extract_list(await _aspire._get("OpportunityServices", {
                "$filter": f"({or_f})", "$top": "300",
            })):
                sid = svc.get("OpportunityServiceID")
                if sid:
                    out[sid] = (svc.get("ServiceNameAbr") or svc.get("DisplayName")
                                or svc.get("ServiceName") or "")
        except Exception as e:
            logger.warning(f"Service name fetch failed: {e}")
    return out


async def _fetch_ticket_photos(db: Database, ticket_ids: list[int]) -> dict[int, list[dict]]:
    """work_ticket_id → [{url, file_name}] from job_attachments (R2 presigned).
    Degrades gracefully to {} if D1/R2 is unavailable."""
    if not ticket_ids:
        return {}
    out: dict[int, list[dict]] = defaultdict(list)
    try:
        ph = ",".join("?" for _ in ticket_ids)
        rows = await db._q(
            f"""SELECT work_ticket_id, r2_key, file_name, file_extension
                FROM job_attachments
                WHERE work_ticket_id IN ({ph}) AND is_active = 1
                ORDER BY uploaded_at ASC""",
            ticket_ids,
        )
    except Exception as e:
        logger.warning(f"job_attachments lookup failed (photos omitted): {e}")
        return {}

    MAX_PER_VISIT = 4
    for r in rows:
        ext = (r.get("file_extension") or "").lstrip(".").lower()
        if ext and ext not in ("jpg", "jpeg", "png", "heic", "webp", "gif"):
            continue  # only image attachments become thumbnails
        if len(out[r["work_ticket_id"]]) >= MAX_PER_VISIT:
            continue  # cap at the first 4 photos per visit
        try:
            url = await r2.get_presigned_url(r["r2_key"], expires_in=6 * 3600)
        except Exception as e:
            logger.warning(f"presign failed for {r.get('r2_key')}: {e}")
            url = None
        if url:
            out[r["work_ticket_id"]].append({"url": url, "file_name": r.get("file_name")})
    return dict(out)


# ── Report assembly ───────────────────────────────────────────────────────────

def _clean_notes(s: str | None) -> str:
    """Aspire stores work-ticket Notes as rich-text HTML. Reduce to readable
    plain text: <br>/<p> → newlines, strip tags, decode entities (&amp; → &)."""
    if not s:
        return ""
    s = re.sub(r"<\s*br\s*/?>", "\n", s, flags=re.I)
    s = re.sub(r"</\s*p\s*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)          # strip remaining tags
    s = _html.unescape(s)                   # &amp; → &, &lt; → <, etc.
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s)
    return s.strip()


def _clean_visit_note(text: str) -> str:
    """Reduce a visit note to readable plain text: strip the Aspire photo-attachment
    BBCode ([Attachments][Attachment]NNN[/Attachment][/Attachments]) entirely, drop any
    stray HTML, and decode entities."""
    if not text:
        return ""
    text = re.sub(r"\[Attachments\].*?\[/Attachments\]", "", text, flags=re.I | re.S)
    text = re.sub(r"\[/?Attachments?\]", "", text, flags=re.I)
    text = re.sub(r"\[/?Attachment\]", "", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    text = _html.unescape(text)
    text = re.sub(r"[ \t]{2,}", " ", text).strip()
    return text


async def _fetch_visit_notes_bulk(ticket_ids: list[int], public_only: bool = True) -> dict[int, list[dict]]:
    """WorkTicketVisitNotes for the given tickets → {ticket_id: [{note, by, date}]}.
    Customer-facing: by default only notes marked IsPublic are returned."""
    import asyncio as _a
    out: dict[int, list[dict]] = {}
    if not ticket_ids:
        return out
    pub = " and IsPublic eq true" if public_only else ""

    async def _chunk(chunk: list[int]) -> list[dict]:
        or_filter = " or ".join(f"WorkTicketID eq {tid}" for tid in chunk)
        try:
            res = await _aspire._get("WorkTicketVisitNotes", {
                "$filter":  f"({or_filter}){pub}",
                "$orderby": "CreatedDateTime asc",
                "$top":     "500",
                "$select":  "WorkTicketVisitNoteID,WorkTicketID,Note,CreatedDateTime,CreatedByUserName,IsPublic",
            })
            return _aspire._extract_list(res)
        except Exception as e:
            logger.warning(f"Visit notes fetch failed: {e}")
            return []

    chunks = [ticket_ids[i:i + 20] for i in range(0, len(ticket_ids), 20)]
    for rows in await _a.gather(*[_chunk(c) for c in chunks]):
        for vn in rows:
            tid = vn.get("WorkTicketID")
            note = _clean_visit_note(vn.get("Note") or "")
            if not tid or not note:
                continue
            out.setdefault(tid, []).append({
                "note": note,
                "by":   vn.get("CreatedByUserName") or "",
                "date": (vn.get("CreatedDateTime") or "")[:10],
            })
    return out


def _is_construction(div: str) -> bool:
    return (div or "").strip().lower() == "construction"


def _pct(v) -> float | None:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f * 100, 1) if f <= 1.0 else round(f, 1)


async def get_customer_report(company_id: int, week_start: str | None, db: Database) -> dict:
    this_mon, next_mon, next_end = _week_bounds(week_start)
    # Fetch window: 30 days back (to catch tickets completed this week but scheduled
    # earlier) through 60 days out (construction look-ahead).
    fetch_since = (this_mon - timedelta(days=30)).strftime("%Y-%m-%d")
    fetch_until = (this_mon + timedelta(days=60)).strftime("%Y-%m-%d")

    opps = await _fetch_customer_opps(company_id)
    if not opps:
        raise HTTPException(status_code=404, detail="No opportunities found for this customer")

    company_name = next((o.get("BillingCompanyName") for o in opps if o.get("BillingCompanyName")), "")
    opp_ids = [o["OpportunityID"] for o in opps if o.get("OpportunityID")]
    opp_by_id = {o["OpportunityID"]: o for o in opps}

    tickets = await _fetch_customer_tickets(opp_ids, fetch_since, fetch_until)
    svc_ids = [t.get("OpportunityServiceID") for t in tickets if t.get("OpportunityServiceID")]
    service_map = await _fetch_service_names(list({o["OpportunityID"] for o in opps})) if svc_ids else {}
    photo_map = await _fetch_ticket_photos(db, [t["WorkTicketID"] for t in tickets if t.get("WorkTicketID")])

    def _shape(t: dict) -> dict:
        opp = opp_by_id.get(t.get("OpportunityID"), {})
        wt = t.get("WorkTicketID")
        return {
            "work_ticket_id":     wt,
            "work_ticket_number": t.get("WorkTicketNumber"),
            "opp_id":             t.get("OpportunityID"),
            "property":           opp.get("PropertyName") or "",
            "division":           opp.get("DivisionName") or "",
            "service":            service_map.get(t.get("OpportunityServiceID"), ""),
            "status":             t.get("WorkTicketStatusName") or "",
            "scheduled_date":     (t.get("ScheduledStartDate") or "")[:10],
            "complete_date":      (t.get("CompleteDate") or "")[:10],
            "crew":               t.get("CrewLeaderName") or "",
            "notes":              _clean_notes(t.get("Notes")),
            "photos":             photo_map.get(wt, []),
            "visit_notes":        [],
        }

    shaped = [_shape(t) for t in tickets]

    # Work visit notes (WorkTicketVisitNotes) for COMPLETED tickets.
    # NOTE: in this Aspire tenant crews don't mark notes IsPublic, so public_only=True would
    # return nothing. Showing all notes on this (internally viewed) dashboard. If the emailed
    # report is sent to customers, revisit filtering to public-only.
    completed_ids = [s["work_ticket_id"] for s in shaped if s["complete_date"] and s["work_ticket_id"]]
    visit_notes_map = await _fetch_visit_notes_bulk(completed_ids, public_only=False)
    for s in shaped:
        s["visit_notes"] = visit_notes_map.get(s["work_ticket_id"], [])
    this_s, next_s = this_mon.strftime("%Y-%m-%d"), next_mon.strftime("%Y-%m-%d")
    next_e = next_end.strftime("%Y-%m-%d")

    def _group_by_division(items: list[dict]) -> list[dict]:
        by_div: dict[str, list] = defaultdict(list)
        for it in items:
            by_div[it["division"]].append(it)
        out = []
        for div in sorted(by_div.keys(), key=_div_sort_key):
            rows = sorted(by_div[div], key=lambda x: (x["property"].lower(), x["scheduled_date"]))
            out.append({"division": div, "count": len(rows), "tickets": rows})
        return out

    # 1. This week — completed, non-construction (CompleteDate in this week)
    this_week = [s for s in shaped
                 if not _is_construction(s["division"])
                 and s["complete_date"] and this_s <= s["complete_date"] < next_s]
    # 2. Next week — scheduled, non-construction (ScheduledStartDate in next week)
    next_week = [s for s in shaped
                 if not _is_construction(s["division"])
                 and s["scheduled_date"] and next_s <= s["scheduled_date"] < next_e]

    # 3. Construction — projects + visits (completed this week + scheduled out)
    # Active construction projects only — exclude completed jobs (status 'delivered'
    # or 100% complete) so the customer sees what's in progress / upcoming.
    constr_opps = [o for o in opps if _is_construction(o.get("DivisionName"))
                   and (o.get("OpportunityStatusName") or "").lower() in ("won", "in progress", "in production")
                   and float(o.get("PercentComplete") or 0) < 1.0]
    constr_projects = [{
        "opp_id":         o.get("OpportunityID"),
        "name":           o.get("OpportunityName") or "",
        "property":       o.get("PropertyName") or "",
        "status":         o.get("OpportunityStatusName") or "",
        "start_date":     (o.get("StartDate") or "")[:10],
        "end_date":       (o.get("EndDate") or "")[:10],
        "percent_complete": _pct(o.get("PercentComplete")),
    } for o in sorted(constr_opps, key=lambda x: (x.get("StartDate") or ""))]

    constr_completed = [s for s in shaped if _is_construction(s["division"])
                        and s["complete_date"] and this_s <= s["complete_date"] < next_s]
    constr_scheduled = [s for s in shaped if _is_construction(s["division"])
                        and s["scheduled_date"] and s["scheduled_date"] >= this_s
                        and s["status"].lower() not in ("complete", "completed", "canceled", "cancelled")]

    photo_count = sum(len(s["photos"]) for s in shaped)
    return {
        "company_id":   company_id,
        "company_name": company_name,
        "week_start":   this_s,
        "week_end":     (next_mon - timedelta(days=1)).strftime("%Y-%m-%d"),
        "next_week_start": next_s,
        "next_week_end":   (next_end - timedelta(days=1)).strftime("%Y-%m-%d"),
        "property_count":  len({o.get("PropertyName") for o in opps if o.get("PropertyName")}),
        "this_week":    _group_by_division(this_week),
        "next_week":    _group_by_division(next_week),
        "construction": {
            "projects":  constr_projects,
            "completed": sorted(constr_completed, key=lambda x: x["complete_date"]),
            "scheduled": sorted(constr_scheduled, key=lambda x: x["scheduled_date"]),
        },
        "summary": {
            "this_week_visits":  len(this_week),
            "next_week_visits":  len(next_week),
            "construction_projects": len(constr_projects),
            "photos": photo_count,
        },
    }


# ── Endpoints ─────────────────────────────────────────────────────────────────

# Aspire ContactTypeName values that mark a sales prospect / lead (matched as substrings,
# case-insensitive, so "Prospect", "Lead", "Sales Lead" all count).
_PROSPECT_TYPE_HINTS = ("prospect", "lead")


def _is_prospect_type(contact_type: str) -> bool:
    t = (contact_type or "").lower()
    return any(h in t for h in _PROSPECT_TYPE_HINTS)


async def _search_customer_contacts(q: str, prospects_only: bool = False) -> list[dict]:
    """Search Aspire Contacts by name — for residential customers that bill to a
    person, not a company. Name filter server-side (single OR predicate, safe);
    exclude Employees in memory to avoid the combined-filter OData quirk.
    prospects_only=True keeps only prospect/lead contact types (for surfacing leads
    with no opportunity yet, which never reach the spine cache)."""
    q_safe = (q or "").replace("'", "''")
    try:
        rows = _aspire._extract_list(await _aspire._get("Contacts", {
            "$filter": f"contains(FirstName,'{q_safe}') or contains(LastName,'{q_safe}')",
            "$select": "ContactID,FirstName,LastName,Email,CompanyName,ContactTypeName,Active",
            "$orderby": "LastName asc",
            "$top": "40",
        }))
    except Exception as e:
        logger.warning(f"Contact search failed: {e}")
        return []
    out = []
    for r in rows:
        if r.get("Active") is False:
            continue
        ctype = r.get("ContactTypeName") or ""
        if ctype.lower() in ("employee", "vendor"):
            continue
        if prospects_only and not _is_prospect_type(ctype):
            continue
        name = " ".join(filter(None, [r.get("FirstName"), r.get("LastName")])).strip()
        if not r.get("ContactID") or not name:
            continue
        out.append({"contact_id": r.get("ContactID"), "name": name,
                    "email": r.get("Email"), "company": r.get("CompanyName"), "type": ctype})
    return out[:25]


@router.get("/search", dependencies=[Depends(require_access)])
async def search_customers(q: str = Query(..., min_length=2), db: Database = Depends(get_db)):
    """Customer search — served from the SPINE CACHE (companies + residential contacts,
    one query, no live Aspire). Falls back to live Aspire only if the cache has no match
    (e.g. a brand-new customer added since last night's refresh). `customers` keeps the
    old company-only shape for the weekly report; `results` is the unified picker list."""
    ql = q.lower().strip()
    companies: list[dict] = []
    results: list[dict] = []
    try:
        custs = await db._q("SELECT customer_key, kind, aspire_id, name FROM spine_customers", [])
        jc: dict = {}
        for r in await db._q(
                "SELECT customer_key, COUNT(*) AS n FROM spine_jobs WHERE customer_key IS NOT NULL GROUP BY customer_key", []):
            jc[r["customer_key"]] = r["n"]
        hits = [c for c in custs if c.get("name") and ql in c["name"].lower()]
        hits.sort(key=lambda c: c["name"].lower())
        for c in hits[:25]:
            n = jc.get(c["customer_key"], 0)
            if c["kind"] == "company":
                companies.append({"company_id": c["aspire_id"], "company_name": c["name"]})
            results.append({
                "kind": c["kind"], "id": c["aspire_id"], "name": c["name"],
                "sub": f"{n} job{'' if n == 1 else 's'} · {'Company' if c['kind'] == 'company' else 'Contact'}",
            })
    except Exception as e:
        logger.warning(f"spine search failed, falling back to live Aspire: {e}")
        results = []
    # Always surface Aspire prospect/lead contacts: they have no jobs, so they never land in
    # the spine cache, and a company hit above would otherwise suppress the live fallback.
    try:
        seen = {(r["kind"], r["id"]) for r in results}
        for c in await _search_customer_contacts(q, prospects_only=True):
            if ("contact", c["contact_id"]) in seen:
                continue
            extra = c.get("company") or c.get("email")
            results.append({
                "kind": "contact", "id": c["contact_id"], "name": c["name"], "prospect": True,
                "sub": (c.get("type") or "Prospect") + (f" · {extra}" if extra else ""),
            })
    except Exception as e:
        logger.warning(f"prospect contact search failed (non-fatal): {e}")
    if not results:
        # Cache miss (new customer, or cache not yet populated) → live Aspire.
        companies = await _search_companies(q)
        contacts = await _search_customer_contacts(q)
        results = (
            [{"kind": "company", "id": c["company_id"], "name": c["company_name"], "sub": "Company"} for c in companies]
            + [{"kind": "contact", "id": c["contact_id"], "name": c["name"],
                "sub": c.get("company") or c.get("email") or "Contact"} for c in contacts]
        )
    return {"customers": companies, "results": results}


async def _fetch_property_contacts(property_ids: list[int]) -> list[dict]:
    """Contacts attached to the given properties (name/email/phone/role). Best-effort —
    returns [] on any failure so the 360 view still renders. Two reads: PropertyContacts
    (property↔contact links + roles) then Contacts (email/phone), chunked to dodge $filter limits."""
    if not property_ids:
        return []
    links: list[dict] = []
    for i in range(0, len(property_ids), 15):
        or_f = " or ".join(f"PropertyID eq {x}" for x in property_ids[i:i + 15])
        try:
            links += _aspire._extract_list(await _aspire._get("PropertyContacts", {
                "$filter": f"({or_f})",
                "$select": "PropertyID,ContactID,ContactName,PrimaryContact,BillingContact,EmailNotificationsContact",
                "$top": "300",
            }))
        except Exception as e:
            logger.warning(f"PropertyContacts fetch failed for chunk: {e}")
    contact_ids = sorted({l.get("ContactID") for l in links if l.get("ContactID")})
    details: dict[int, dict] = {}
    for i in range(0, len(contact_ids), 15):
        or_f = " or ".join(f"ContactID eq {x}" for x in contact_ids[i:i + 15])
        try:
            for c in _aspire._extract_list(await _aspire._get("Contacts", {
                "$filter": f"({or_f})",
                "$select": "ContactID,FirstName,LastName,Email,MobilePhone,OfficePhone,Title",
                "$top": "300",
            })):
                details[c.get("ContactID")] = c
        except Exception as e:
            logger.warning(f"Contacts fetch failed for chunk: {e}")
    out, seen = [], set()
    for l in links:
        cid = l.get("ContactID")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        c = details.get(cid, {})
        name = (l.get("ContactName") or " ".join(filter(None, [c.get("FirstName"), c.get("LastName")]))).strip()
        out.append({
            "contact_id": cid,
            "name": name or None,
            "email": c.get("Email"),
            "phone": c.get("MobilePhone") or c.get("OfficePhone"),
            "title": c.get("Title"),
            "primary": bool(l.get("PrimaryContact")),
            "billing": bool(l.get("BillingContact")),
        })
    out.sort(key=lambda x: (not x["primary"], (x["name"] or "").lower()))
    return out


async def _fetch_contact_opps(contact_id: int) -> list[dict]:
    """All opportunities at the properties where this contact is the PRIMARY contact.
    We build the residential customer on the primary contact (not the billing contact),
    so this returns their whole footprint — every job on their property, across divisions."""
    # 1. Properties where this contact is primary (single-predicate filter; primary flag in memory).
    try:
        pcs = _aspire._extract_list(await _aspire._get("PropertyContacts", {
            "$filter": f"ContactID eq {contact_id}",
            "$select": "PropertyID,PrimaryContact",
            "$top": "200"}))
    except Exception as e:
        logger.warning(f"PropertyContacts for contact {contact_id} failed: {e}")
        return []
    pids = sorted({p.get("PropertyID") for p in pcs if p.get("PrimaryContact") and p.get("PropertyID")})
    if not pids:
        return []
    # 2. Opportunities on those properties (chunked OR to dodge $filter length limits).
    opps: list[dict] = []
    for i in range(0, len(pids), 15):
        or_f = " or ".join(f"PropertyID eq {x}" for x in pids[i:i + 15])
        try:
            opps += _aspire._extract_list(await _aspire._get("Opportunities", {
                "$filter": f"({or_f})",
                "$select": (
                    "OpportunityID,OpportunityName,OpportunityNumber,BillingCompanyName,BillingContactName,"
                    "DivisionName,PropertyID,PropertyName,OpportunityType,SalesTypeName,"
                    "OpportunityStatusName,StartDate,EndDate,CompleteDate,WonDate,"
                    "PercentComplete,WonDollars,ActualEarnedRevenue"),
                "$top": "500"}))
        except Exception as e:
            logger.warning(f"Opp fetch for properties {pids[i:i + 15]} failed: {e}")
    return opps


async def _fetch_contact(contact_id: int) -> dict:
    """One contact's detail (name/email/phone/title)."""
    try:
        rows = _aspire._extract_list(await _aspire._get("Contacts", {
            "$filter": f"ContactID eq {contact_id}",
            "$select": "ContactID,FirstName,LastName,Email,MobilePhone,OfficePhone,Title,CompanyName",
            "$top": "1"}))
        return rows[0] if rows else {}
    except Exception:
        return {}


async def _spine_jobs_for(db: Database, customer_key: str) -> list[dict]:
    """A customer's jobs from the spine cache, reshaped to look like Aspire opportunities
    so the existing 360 assembly can consume them unchanged. [] if the cache has none
    (caller then falls back to live Aspire)."""
    try:
        rows = await db._q("SELECT payload FROM spine_jobs WHERE customer_key = ?", [customer_key])
    except Exception:
        return []
    out = []
    for r in rows:
        try:
            p = json.loads(r["payload"])
        except Exception:
            continue
        out.append({
            "OpportunityID": p.get("opportunity_id"), "OpportunityNumber": p.get("opp_number"),
            "OpportunityName": p.get("name"), "PropertyName": p.get("property_name"),
            "PropertyID": p.get("property_id"), "DivisionName": p.get("division"),
            "OpportunityStatusName": p.get("status"), "StartDate": p.get("start_date"),
            "EndDate": p.get("end_date"), "WonDate": p.get("won_date"),
            "CompleteDate": p.get("complete_date"), "PercentComplete": p.get("pct_complete"),
            "WonDollars": p.get("won_dollars"), "ActualEarnedRevenue": p.get("earned_revenue"),
            "BillingCompanyName": p.get("billing_company_name"), "BillingContactName": p.get("billing_contact_name"),
        })
    return out


async def _portal_activity_and_jobs(
    opps: list[dict], db: Database, customer_key: str | None = None,
) -> tuple[list[dict], list[dict], int, dict]:
    """Join the portal's D1 activity (comms, stage/lead, prep, schedule, PHA) onto the
    given Aspire opportunities by OpportunityID, and — when `customer_key` is given — the
    customer-keyed sales activity (notes/calls/meetings/emails/site-visits + tasks) so the
    activity timeline is the customer's whole story, not just the construction comms.
    Returns (jobs, timeline, comms_total, sales_counts). Reads whole small tables and filters
    in memory (D1 caps a query at 100 bound params)."""
    opp_ids = {o.get("OpportunityID") for o in opps if o.get("OpportunityID") is not None}
    comms: dict[int, list] = defaultdict(list)
    planning: dict[int, dict] = {}
    prep: dict[int, dict] = {}
    sched: dict[int, dict] = {}
    pha: dict[int, dict] = {}
    try:
        for r in await db._q("SELECT opportunity_id, template_key, subject, to_addresses, from_name, sent_at FROM cx_sends ORDER BY sent_at", []):
            if r["opportunity_id"] in opp_ids:
                comms[r["opportunity_id"]].append({
                    "template": r.get("template_key"), "subject": r.get("subject"),
                    "to": r.get("to_addresses"), "from": r.get("from_name"), "sent_at": r.get("sent_at")})
    except Exception:
        pass
    try:
        for r in await db._q("SELECT opportunity_id, lead_name, schedule_confirmed, stage FROM job_planning", []):
            if r["opportunity_id"] in opp_ids:
                planning[r["opportunity_id"]] = {"stage": r.get("stage"), "lead": r.get("lead_name"),
                                                 "schedule_confirmed": bool(r.get("schedule_confirmed"))}
    except Exception:
        pass
    try:
        for r in await db._q("SELECT opportunity_id, item_key, checked, status FROM job_prep_checklist", []):
            if r["opportunity_id"] not in opp_ids:
                continue
            st = (r.get("status") or "").lower()
            if st == "na":
                continue  # N/A items don't count toward prep progress
            c = prep.setdefault(r["opportunity_id"], {"done": 0, "total": 0})
            c["total"] += 1
            if r.get("checked") or st in ("complete", "uploaded"):
                c["done"] += 1
    except Exception:
        pass
    try:
        for r in await db._q("SELECT opportunity_id, start_date, status FROM schedule_blocks WHERE opportunity_id IS NOT NULL", []):
            oid = r["opportunity_id"]
            if oid not in opp_ids:
                continue
            st = r.get("status") or "tentative"
            sd = (r.get("start_date") or "")[:10]
            cur = sched.get(oid)
            if not cur:
                sched[oid] = {"status": st, "start": sd}
            elif st == "confirmed" and cur["status"] != "confirmed":
                sched[oid] = {"status": "confirmed", "start": sd}
            elif st == cur["status"] and sd and (not cur["start"] or sd < cur["start"]):
                cur["start"] = sd
    except Exception:
        pass
    try:
        for r in await db._q("SELECT opportunity_id, pha_number, status, submitted_at, created_at FROM project_hazard_assessments WHERE opportunity_id IS NOT NULL ORDER BY id", []):
            if r["opportunity_id"] in opp_ids:
                pha[r["opportunity_id"]] = {"status": r.get("status"), "number": r.get("pha_number"),
                                            "date": (r.get("submitted_at") or r.get("created_at") or "")[:10] or None}
    except Exception:
        pass

    def _num(v):
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    jobs = []
    for o in opps:
        oid = o.get("OpportunityID")
        p = planning.get(oid, {})
        jobs.append({
            "opportunity_id": oid,
            "number": o.get("OpportunityNumber"),
            "name": o.get("OpportunityName"),
            "property": o.get("PropertyName"),
            "property_id": o.get("PropertyID"),
            "division": o.get("DivisionName"),
            "status": o.get("OpportunityStatusName"),
            "start_date": (o.get("StartDate") or "")[:10] or None,
            "end_date": (o.get("EndDate") or "")[:10] or None,
            "won_date": (o.get("WonDate") or "")[:10] or None,
            "complete_date": (o.get("CompleteDate") or "")[:10] or None,
            "pct_complete": _num(o.get("PercentComplete")),
            "won_dollars": _num(o.get("WonDollars")),
            "earned_revenue": _num(o.get("ActualEarnedRevenue")),
            "stage": p.get("stage"),
            "lead": p.get("lead"),
            "schedule_confirmed": p.get("schedule_confirmed", False),
            "prep": prep.get(oid),
            "schedule": sched.get(oid),
            "pha": pha.get(oid),
            "comms": comms.get(oid, []),
        })
    jobs.sort(key=lambda j: (j["start_date"] or j["won_date"] or ""), reverse=True)

    # ── Unified activity timeline (merge everything datable, newest first)
    timeline = []
    for o in opps:
        oid = o.get("OpportunityID")
        label = o.get("PropertyName") or o.get("OpportunityName") or f"Opp {oid}"
        for ev in comms.get(oid, []):
            if ev.get("sent_at"):
                timeline.append({"when": (ev["sent_at"] or "")[:10], "type": "comms",
                                 "summary": f"Email '{ev.get('template') or ev.get('subject') or 'message'}' sent — {label}",
                                 "opportunity_id": oid})
        s = sched.get(oid)
        if s and s.get("start"):
            timeline.append({"when": s["start"], "type": "schedule",
                             "summary": f"{'Confirmed' if s['status'] == 'confirmed' else 'Tentative'} start {s['start']} — {label}",
                             "opportunity_id": oid})
        ph = pha.get(oid)
        if ph and ph.get("date"):
            timeline.append({"when": ph["date"], "type": "pha",
                             "summary": f"PHA {ph.get('status') or ''}{(' ' + ph['number']) if ph.get('number') else ''} — {label}".strip(),
                             "opportunity_id": oid})
    # ── Sales activity + tasks (customer-keyed) merged into the same story ──
    sales_counts = {"activities": 0, "open_tasks": 0}
    if customer_key:
        _ACT_LABEL = {"note": "Note", "call": "Call", "meeting": "Meeting",
                      "email": "Email", "site_visit": "Site visit"}
        try:
            acts = await db._q(
                "SELECT id, opportunity_id, type, subject, body, direction, occurred_at, "
                "created_at, created_by FROM sales_activities WHERE customer_key = ?",
                [customer_key])
            sales_counts["activities"] = len(acts)
            for a in acts:
                when = (a.get("occurred_at") or a.get("created_at") or "")[:10]
                if not when:
                    continue
                t = (a.get("type") or "note")
                lbl = _ACT_LABEL.get(t, "Note")
                if t == "email":
                    d = a.get("direction")
                    lbl = "Email received" if d == "in" else "Email sent" if d == "out" else "Email"
                detail = (a.get("subject") or (a.get("body") or "").strip().replace("\n", " ")[:80]
                          or lbl)
                summary = f"{lbl}: {detail}" if detail != lbl else lbl
                if a.get("created_by"):
                    summary += f" (by {a['created_by']})"
                timeline.append({"when": when, "type": f"sales_{t}", "summary": summary,
                                 "activity_id": a.get("id"), "opportunity_id": a.get("opportunity_id")})
        except Exception:
            pass
        try:
            tasks = await db._q(
                "SELECT id, title, status, created_at, done_at, assignee FROM sales_tasks "
                "WHERE customer_key = ?", [customer_key])
            sales_counts["open_tasks"] = sum(1 for tk in tasks if (tk.get("status") or "open") == "open")
            for tk in tasks:
                if (tk.get("status") or "open") == "cancelled":
                    continue  # cancelled tasks are noise in the customer story
                title = tk.get("title") or "task"
                ca = (tk.get("created_at") or "")[:10]
                if ca:
                    s = f"Task created: {title}"
                    if tk.get("assignee"):
                        s += f" → {tk['assignee']}"
                    timeline.append({"when": ca, "type": "task", "summary": s, "task_id": tk.get("id")})
                if (tk.get("status") or "") == "done" and tk.get("done_at"):
                    timeline.append({"when": (tk["done_at"] or "")[:10], "type": "task",
                                     "summary": f"Task completed: {title}", "task_id": tk.get("id")})
        except Exception:
            pass

    timeline = [t for t in timeline if t.get("when")]
    timeline.sort(key=lambda t: t["when"], reverse=True)
    return jobs, timeline, sum(len(v) for v in comms.values()), sales_counts


@router.get("/{company_id}/360", dependencies=[Depends(require_access)])
async def customer_360(company_id: int, db: Database = Depends(get_db)):
    """Customer 360 for a commercial customer (Aspire Company, BillingCompanyID).
    Read-only; this payload is also the context object the CX agent will consume."""
    opps = await _spine_jobs_for(db, f"company:{company_id}")
    from_cache = bool(opps)
    if not opps:  # cache miss (new company, or cache not populated) → live Aspire
        opps = await _fetch_customer_opps(company_id)

    # Canonical company name from the company's OWN record (not a billing name on a merged opp).
    company_name = None
    try:
        co = _aspire._extract_list(await _aspire._get("Companies", {
            "$filter": f"CompanyID eq {company_id}", "$select": "CompanyID,CompanyName", "$top": "1"}))
        company_name = co[0].get("CompanyName") if co else None
    except Exception:
        company_name = None

    # Also surface jobs at a property that shares this customer's name but bills through a
    # management company (strata pattern) — otherwise a company-360 keyed on BillingCompanyID
    # alone shows zero jobs. Additive, deduped by OpportunityID, exact name match only.
    if company_name:
        by_prop = await _fetch_opps_by_property_name(company_name)
        if by_prop:
            have = {o.get("OpportunityID") for o in opps}
            added = [o for o in by_prop if o.get("OpportunityID") not in have]
            if added:
                opps = opps + added
                from_cache = False  # supplemented from live Aspire

    if not company_name:  # company record gone → fall back to a billing name, else 404
        company_name = next((o.get("BillingCompanyName") for o in opps if o.get("BillingCompanyName")), None)
        if not company_name:
            raise HTTPException(status_code=404, detail="Customer (company) not found")
    properties: dict[int, dict] = {}
    for o in opps:
        pid = o.get("PropertyID")
        if pid and pid not in properties:
            properties[pid] = {"property_id": pid, "name": o.get("PropertyName")}
    contacts = await _fetch_property_contacts(sorted(properties.keys()))
    jobs, timeline, comms_total, sales_counts = await _portal_activity_and_jobs(
        opps, db, customer_key=f"company:{company_id}")
    return {
        "customer": {"kind": "company", "company_id": company_id, "name": company_name,
                     "contacts": contacts, "jobs_source": "spine-cache" if from_cache else "aspire-live",
                     "properties": sorted(properties.values(), key=lambda p: (p.get("name") or "").lower())},
        "jobs": jobs, "activity_timeline": timeline,
        "counts": {"jobs": len(jobs), "properties": len(properties), "contacts": len(contacts),
                   "comms": comms_total, "activities": sales_counts["activities"],
                   "open_tasks": sales_counts["open_tasks"]},
    }


@router.get("/contact/{contact_id}/360", dependencies=[Depends(require_access)])
async def customer_360_contact(contact_id: int, db: Database = Depends(get_db)):
    """Customer 360 for a residential customer that bills to a person (BillingContactID)."""
    opps = await _spine_jobs_for(db, f"contact:{contact_id}")
    from_cache = bool(opps)
    if not opps:  # cache miss → live (primary-contact → properties → opps)
        opps = await _fetch_contact_opps(contact_id)
    c = await _fetch_contact(contact_id)
    name = " ".join(filter(None, [c.get("FirstName"), c.get("LastName")])).strip() or c.get("CompanyName")
    if not opps and not name:
        raise HTTPException(status_code=404, detail="Customer (contact) not found")
    properties: dict[int, dict] = {}
    for o in opps:
        pid = o.get("PropertyID")
        if pid and pid not in properties:
            properties[pid] = {"property_id": pid, "name": o.get("PropertyName")}
    contacts: list[dict] = []
    if c:
        contacts.append({"contact_id": contact_id, "name": name, "email": c.get("Email"),
                         "phone": c.get("MobilePhone") or c.get("OfficePhone"), "title": c.get("Title"),
                         "primary": True, "billing": True})
    for pc in await _fetch_property_contacts(sorted(properties.keys())):
        if pc.get("contact_id") != contact_id:
            contacts.append(pc)
    jobs, timeline, comms_total, sales_counts = await _portal_activity_and_jobs(
        opps, db, customer_key=f"contact:{contact_id}")
    return {
        "customer": {"kind": "contact", "contact_id": contact_id, "name": name,
                     "contacts": contacts, "jobs_source": "spine-cache" if from_cache else "aspire-live",
                     "properties": sorted(properties.values(), key=lambda p: (p.get("name") or "").lower())},
        "jobs": jobs, "activity_timeline": timeline,
        "counts": {"jobs": len(jobs), "properties": len(properties), "contacts": len(contacts),
                   "comms": comms_total, "activities": sales_counts["activities"],
                   "open_tasks": sales_counts["open_tasks"]},
    }


async def _fetch_opp_tickets(opp_id: int) -> list[dict]:
    """All work tickets (site visits) for one opportunity, with hours/cost/status/dates."""
    try:
        return _aspire._extract_list(await _aspire._get("WorkTickets", {
            "$filter": f"OpportunityID eq {opp_id}",
            "$select": ("WorkTicketID,WorkTicketNumber,OpportunityID,OpportunityServiceID,"
                        "WorkTicketStatusName,ScheduledStartDate,CompleteDate,CrewLeaderName,"
                        "HoursEst,HoursAct,HourCostEst,MaterialCostEst,EquipCostEst,SubCostEst,OtherCostEst,"
                        "TotalCostAct,Price,EarnedRevenue,PercentComplete,Notes"),
            "$orderby": "ScheduledStartDate asc",
            "$top": "300",
        }))
    except Exception as e:
        logger.warning(f"opp tickets fetch failed for {opp_id}: {e}")
        return []


async def _resolve_opp_id_from_number(number: int) -> list[dict]:
    """Resolve a user-facing OpportunityNumber (what shows in Aspire) to its internal
    OpportunityID(s). OpportunityNumber IS OData-filterable (unlike WorkTicketNumber), so a
    direct filter suffices; we still try int then quoted for tenants that store it as a string.
    Returns a list (normally one) with opportunity_id / opportunity_number / name / property /
    status so the caller can disambiguate rather than guess."""
    sel = ("OpportunityID,OpportunityNumber,OpportunityName,PropertyName,"
           "BillingCompanyName,OpportunityStatusName,DivisionName")
    rows: list = []
    for filt in (f"OpportunityNumber eq {number}", f"OpportunityNumber eq '{number}'"):
        try:
            res = await _aspire._get("Opportunities", {"$filter": filt, "$select": sel, "$top": "10"})
            rows = _aspire._extract_list(res)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Opportunity filter '{filt}' failed: {e}")
            rows = []
        if rows:
            break
    out: list[dict] = []
    seen: set[int] = set()
    for o in rows:
        oid = o.get("OpportunityID")
        if oid and oid not in seen:
            seen.add(oid)
            out.append({
                "opportunity_id":     oid,
                "opportunity_number": o.get("OpportunityNumber"),
                "name":               o.get("OpportunityName"),
                "property_name":      o.get("PropertyName"),
                "billing_company":    o.get("BillingCompanyName"),
                "status":             o.get("OpportunityStatusName"),
                "division":           o.get("DivisionName"),
            })
    return out


async def _opp_tickets_payload(opp_id: int) -> dict:
    """Build the work-ticket roll-up for one opportunity (by internal OpportunityID)."""
    rows = await _fetch_opp_tickets(opp_id)
    svc = await _fetch_service_names([opp_id]) if rows else {}
    tids = [r.get("WorkTicketID") for r in rows if r.get("WorkTicketID")]
    notes = await _fetch_visit_notes_bulk(tids, public_only=False) if tids else {}

    # Crew photos attached in the Aspire mobile app, keyed by WorkTicketID (signed URLs so
    # the browser can load them directly). Separate from our R2 job_attachments.
    aspire_photos: dict[int, list[dict]] = {}
    if tids:
        try:
            raw_photos = await _aspire.get_work_ticket_attachments_bulk(tids, images_only=True)
            for wt, atts in raw_photos.items():
                aspire_photos[wt] = [{
                    "attachment_id": a["attachment_id"],
                    "url":           signed_attachment_url(a["attachment_id"]),
                    "file_name":     a.get("file_name"),
                    "date_uploaded": a.get("date_uploaded"),
                    "lat":           a.get("lat"),
                    "lon":           a.get("lon"),
                } for a in atts]
        except Exception as e:
            logger.warning(f"Aspire ticket photos unavailable for opp {opp_id}: {e}")

    def _num(v):
        try:
            return float(v) if v is not None else None
        except (TypeError, ValueError):
            return None

    tickets = []
    tot = {"est_hours": 0.0, "act_hours": 0.0, "est_cost": 0.0, "act_cost": 0.0, "price": 0.0, "revenue": 0.0}
    for r in rows:
        eh, ah = _num(r.get("HoursEst")), _num(r.get("HoursAct"))
        ac, rev = _num(r.get("TotalCostAct")), _num(r.get("EarnedRevenue"))
        ec = sum((_num(r.get(f)) or 0) for f in
                 ("HourCostEst", "MaterialCostEst", "EquipCostEst", "SubCostEst", "OtherCostEst"))
        pr = _num(r.get("Price"))
        tot["est_hours"] += eh or 0; tot["act_hours"] += ah or 0
        tot["est_cost"]  += ec;      tot["act_cost"]  += ac or 0
        tot["price"]     += pr or 0; tot["revenue"]   += rev or 0
        tickets.append({
            "work_ticket_id": r.get("WorkTicketID"),
            "number": r.get("WorkTicketNumber"),
            "service": svc.get(r.get("OpportunityServiceID")),
            "status": r.get("WorkTicketStatusName"),
            "scheduled_date": (r.get("ScheduledStartDate") or "")[:10] or None,
            "complete_date": (r.get("CompleteDate") or "")[:10] or None,
            "crew_leader": r.get("CrewLeaderName"),
            "est_hours": eh, "act_hours": ah, "est_cost": round(ec, 2), "act_cost": ac,
            "price": pr, "revenue": rev,
            "pct_complete": _num(r.get("PercentComplete")),
            "notes": (r.get("Notes") or None),
            "visit_notes": notes.get(r.get("WorkTicketID"), []),
            "photos": aspire_photos.get(r.get("WorkTicketID"), []),
        })
    for k in tot:
        tot[k] = round(tot[k], 2)
    photo_count = sum(len(p) for p in aspire_photos.values())
    return {"opportunity_id": opp_id, "ticket_count": len(tickets), "totals": tot,
            "tickets": tickets, "photo_count": photo_count}


@router.get("/opportunity/{opp_id}/tickets", dependencies=[Depends(require_access)])
async def opportunity_tickets(opp_id: int):
    """Work tickets (site visits) for one job: status, scheduled/complete dates, crew lead,
    estimated vs actual hours and cost, and visit notes, plus roll-up totals. Powers the agent's
    work-ticket queries ('what's the status / how many hours on job X').

    NOTE: `opp_id` is Aspire's internal OpportunityID, NOT the OpportunityNumber shown in the
    Aspire UI (they differ). To look up by the number a user sees, use
    /opportunity-by-number/{opp_number}/tickets instead."""
    return await _opp_tickets_payload(opp_id)


@router.get("/opportunity-by-number/{opp_number}/tickets", dependencies=[Depends(require_access)])
async def opportunity_tickets_by_number(opp_number: int):
    """Work tickets for a job looked up by the OpportunityNumber a user reads off Aspire (not the
    internal OpportunityID). Resolves the number to its real OpportunityID first, so a number can
    never be silently mistaken for an ID. Returns the resolved opportunity alongside the tickets.

    - No match  → 404.
    - One match → the tickets, with `resolved_opportunity_id` + `opportunity` (name/property/etc).
    - Several   → `ambiguous: true` + `candidates` (caller picks an opportunity_id)."""
    matches = await _resolve_opp_id_from_number(opp_number)
    if not matches:
        raise HTTPException(status_code=404, detail=f"No opportunity found with number {opp_number}.")
    if len(matches) > 1:
        return {"opportunity_number": opp_number, "ambiguous": True, "candidates": matches}
    m = matches[0]
    payload = await _opp_tickets_payload(m["opportunity_id"])
    payload["opportunity_number"] = opp_number
    payload["resolved_opportunity_id"] = m["opportunity_id"]
    payload["opportunity"] = m
    return payload


async def _fetch_opp_invoices(opp_id: int) -> list[dict]:
    """All (non-void handled by caller) invoices that bill this opportunity. Uses the
    nested-opportunity filter so it catches every invoice regardless of date window.
    No $select — we need the InvoiceOpportunities sub-objects for this job's line amount."""
    try:
        return _aspire._extract_list(await _aspire._get("Invoices", {
            "$filter": f"InvoiceOpportunities/any(o: o/OpportunityID eq {opp_id})",
            "$orderby": "InvoiceDate asc",
            "$top": "500",
        }))
    except Exception as e:
        logger.warning(f"opp invoices fetch failed for {opp_id}: {e}")
        return []


@router.get("/opportunity/{opp_id}/invoices", dependencies=[Depends(require_access)])
async def opportunity_invoices(opp_id: int):
    """Invoices billed to one job (from Aspire): each invoice's number, date, this job's
    line amount, and paid/open balance, plus totals. `amount` is this opportunity's share
    of the invoice (incl. tax); `balance` is the invoice-level outstanding (so on a rare
    multi-job invoice the balance may span more than this job). Powers the agent's billing
    queries alongside the work-ticket actual-vs-budget view."""
    def _num(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0
    invoices, tot_inv, tot_out, paid = [], 0.0, 0.0, 0
    for i in await _fetch_opp_invoices(opp_id):
        if str(i.get("InvoiceVoid")).upper() == "Y":
            continue
        line = next((o for o in (i.get("InvoiceOpportunities") or []) if o.get("OpportunityID") == opp_id), {})
        amt = _num(line.get("TotalAmount") or line.get("Amount"))
        bal = _num(i.get("AmountRemaining"))
        is_paid = bal < 0.005
        tot_inv += amt; tot_out += bal; paid += 1 if is_paid else 0
        invoices.append({
            "invoice_number": i.get("InvoiceNumber"),
            "date": (i.get("InvoiceDate") or "")[:10] or None,
            "amount": round(amt, 2),
            "balance": round(bal, 2),
            "paid": is_paid,
            "description": line.get("Description") or None,
        })
    invoices.sort(key=lambda x: x.get("date") or "")
    return {
        "opportunity_id": opp_id,
        "invoice_count": len(invoices),
        "totals": {"invoiced": round(tot_inv, 2), "collected": round(tot_inv - tot_out, 2),
                   "outstanding": round(tot_out, 2), "paid_count": paid},
        "invoices": invoices,
    }


@router.get("/{company_id}/report", dependencies=[Depends(require_access)])
async def customer_report(company_id: int, week_start: str | None = None, db: Database = Depends(get_db)):
    # Office-only (CustomerDashboard, customers area). Fetched with the bearer token, so a
    # login gate is safe here — unlike /email-preview below, which is opened as a plain link.
    data = await get_customer_report(company_id, week_start, db)
    # Hand back a signed link for the "preview email" new-tab (that endpoint has no bearer).
    wk = week_start or ""
    qs = signed_query(f"cust-email:{company_id}:{wk}")
    data["email_preview_url"] = f"/customer/{company_id}/email-preview?" + (f"week_start={wk}&" if wk else "") + qs
    return data


class EmailBody(BaseModel):
    to: list[str] | str
    subject: str | None = None


@router.get("/{company_id}/email-preview", response_class=None)
async def email_preview(company_id: int, week_start: str | None = None,
                        exp: int | None = None, sig: str | None = None,
                        actor: dict | None = Depends(optional_actor),
                        db: Database = Depends(get_db)):
    # Opened as a plain new-tab link (no bearer), so allow a logged-in actor OR a valid signed
    # token bound to this exact customer+week. Without either it's no longer world-readable.
    if actor is None and not valid_signature(f"cust-email:{company_id}:{week_start or ''}", exp, sig):
        raise HTTPException(status_code=401, detail="Not authorized — open this from the Customer dashboard.")
    from fastapi.responses import HTMLResponse
    report = await get_customer_report(company_id, week_start, db)
    return HTMLResponse(_render_report_html(report))


@router.post("/{company_id}/email", dependencies=[Depends(require_access)])
async def email_report(company_id: int, body: EmailBody, week_start: str | None = None,
                       db: Database = Depends(get_db)):
    """Send the customer report by email. The frontend previews and requires an
    explicit confirm before calling this — never auto-sent."""
    recipients = [body.to] if isinstance(body.to, str) else list(body.to)
    recipients = [r.strip() for r in recipients if r and r.strip()]
    if not recipients:
        raise HTTPException(status_code=400, detail="At least one recipient is required")
    if not settings.MS_AP_INBOX:
        raise HTTPException(status_code=503, detail="Email is not configured (MS_AP_INBOX unset)")

    report = await get_customer_report(company_id, week_start, db)
    html = _render_report_html(report)
    subject = body.subject or f"Service Report — {report['company_name']} — week of {report['week_start']}"

    from app.services.email_intake import GraphClient
    graph = GraphClient()
    try:
        await graph.send_email(mailbox=settings.ms_send_from, to_addresses=recipients,
                               subject=subject, body_html=html)
    finally:
        await graph.close()
    logger.info(f"Customer report emailed: company={company_id} to={recipients}")
    return {"ok": True, "recipients": recipients, "subject": subject}


# ── HTML render (shared by email + print preview) ─────────────────────────────

_DIV_EMOJI = {
    "Commercial Maintenance": "🏢", "Residential Maintenance": "🏡",
    "Irrigation/Lighting": "💧", "Snow": "❄️", "Construction": "🏗️",
}


def _render_report_html(r: dict) -> str:
    def esc(s):
        return (str(s or "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    def ticket_row(t: dict) -> str:
        photos = "".join(
            f'<img src="{p["url"]}" alt="" style="width:64px;height:64px;object-fit:cover;'
            f'border-radius:6px;margin:2px" />' for p in t.get("photos", [])
        )
        meta = " · ".join(x for x in [t.get("crew"), t.get("service")] if x)
        date = t.get("complete_date") or t.get("scheduled_date") or ""
        return f"""
        <tr>
          <td style="padding:8px 10px;border-top:1px solid #eef2f7;vertical-align:top;width:120px">
            <div style="font-weight:700;color:#111827">{esc(t.get('property'))}</div>
            <div style="font-size:12px;color:#6b7280">{esc(date)}</div>
          </td>
          <td style="padding:8px 10px;border-top:1px solid #eef2f7;vertical-align:top">
            <span style="font-size:11px;font-weight:700;color:#15803d">{esc(t.get('status'))}</span>
            {f'<span style="font-size:12px;color:#6b7280"> — {esc(meta)}</span>' if meta else ''}
            {f'<div style="font-size:13px;color:#374151;margin-top:3px">{esc(t.get("notes"))}</div>' if t.get('notes') else ''}
            {"".join(f'<div style="font-size:13px;color:#374151;margin-top:4px;padding-left:8px;border-left:2px solid #d1d5db">🗒️ {esc(vn["note"])}<span style="color:#9ca3af;font-size:11px"> — {esc(vn.get("by"))}{(" · " + esc(vn.get("date"))) if vn.get("date") else ""}</span></div>' for vn in t.get("visit_notes", []))}
            <div style="margin-top:4px">{photos}</div>
          </td>
        </tr>"""

    def division_block(section: list[dict]) -> str:
        blocks = []
        for grp in section:
            div = grp["division"]
            rows = "".join(ticket_row(t) for t in grp["tickets"])
            blocks.append(f"""
            <div style="margin:14px 0">
              <div style="font-size:15px;font-weight:800;color:#111827;margin-bottom:4px">
                {_DIV_EMOJI.get(div,'📍')} {esc(div)}
                <span style="font-size:12px;font-weight:600;color:#9ca3af"> · {grp['count']} visit{'s' if grp['count']!=1 else ''}</span>
              </div>
              <table style="width:100%;border-collapse:collapse">{rows}</table>
            </div>""")
        return "".join(blocks) or '<div style="color:#9ca3af;font-size:13px;padding:6px 0">No visits.</div>'

    c = r["construction"]
    constr_projects = "".join(
        f"""<tr>
          <td style="padding:6px 10px;border-top:1px solid #eef2f7"><b>{esc(p['name'])}</b><br>
            <span style="font-size:12px;color:#6b7280">{esc(p['property'])}</span></td>
          <td style="padding:6px 10px;border-top:1px solid #eef2f7;font-size:12px">{esc(p['start_date'])} → {esc(p['end_date'] or '—')}</td>
          <td style="padding:6px 10px;border-top:1px solid #eef2f7;text-align:right;font-weight:700">
            {('%.0f%%' % p['percent_complete']) if p['percent_complete'] is not None else '—'}</td>
        </tr>""" for p in c["projects"]
    ) or '<tr><td style="padding:6px 10px;color:#9ca3af;font-size:13px">No active construction projects.</td></tr>'

    constr_visits = "".join(ticket_row(t) for t in (c["completed"] + c["scheduled"]))

    return f"""<div style="font-family:-apple-system,Segoe UI,Roboto,sans-serif;max-width:820px;margin:0 auto;color:#111827">
  <div style="background:#14532d;color:#fff;padding:20px 24px;border-radius:10px 10px 0 0">
    <div style="font-size:22px;font-weight:800">{esc(r['company_name'])}</div>
    <div style="opacity:.85;font-size:14px">Service Report · week of {esc(r['week_start'])} – {esc(r['week_end'])} · {r['property_count']} properties</div>
  </div>
  <div style="border:1px solid #e5e7eb;border-top:none;padding:20px 24px;border-radius:0 0 10px 10px">
    <h2 style="font-size:17px;margin:4px 0 2px">This week</h2>
    {division_block(r['this_week'])}
    <h2 style="font-size:17px;margin:22px 0 2px">Next week (scheduled)</h2>
    {division_block(r['next_week'])}
    <h2 style="font-size:17px;margin:22px 0 6px">🏗️ Construction</h2>
    <table style="width:100%;border-collapse:collapse;margin-bottom:10px">
      <tr style="font-size:11px;text-transform:uppercase;color:#6b7280;text-align:left">
        <th style="padding:4px 10px">Project</th><th style="padding:4px 10px">Timeline</th><th style="padding:4px 10px;text-align:right">Complete</th></tr>
      {constr_projects}
    </table>
    {f'<table style="width:100%;border-collapse:collapse">{constr_visits}</table>' if constr_visits else ''}
  </div>
</div>"""
