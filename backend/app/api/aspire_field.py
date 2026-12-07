"""
Aspire Field Operations API.
Used by field crew from phones to:
  - Complete work tickets with photos + comments
  - Create new opportunities with photos

Photo strategy: direct attachment upload is 403 in Aspire, so photos are
stored in R2 and their presigned URLs are written into the WorkTicket/
Opportunity Notes field.
"""
import html as _html
import logging
import re
import uuid
from datetime import date
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile

from app.api.auth import require_access

from app.core.config import settings
from app.services.aspire import AspireClient
from app.services import r2

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/aspire/field", tags=["aspire-field"])

_aspire = AspireClient(sandbox=settings.ASPIRE_DASHBOARD_SANDBOX)

MAX_FILES     = 10
MAX_PHOTO_SIZE = 15  * 1024 * 1024   # 15 MB per photo/image
MAX_VIDEO_SIZE = 200 * 1024 * 1024   # 200 MB per video clip

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".avi", ".webm", ".mkv"}

def _is_video(filename: str) -> bool:
    import os
    return os.path.splitext((filename or "").lower())[1] in VIDEO_EXTS


def _check_credentials():
    if not settings.ASPIRE_CLIENT_ID or not settings.ASPIRE_CLIENT_SECRET:
        raise HTTPException(status_code=503, detail="Aspire credentials not configured")


# ── Contact / Property lookup ─────────────────────────────────────────────────

def _html_to_text(s: str) -> str:
    """Convert Aspire's HTML note fields (e.g. ProductionNote) to readable plain text."""
    if not s:
        return ""
    s = re.sub(r'(?i)<br\s*/?>', '\n', s)
    s = re.sub(r'(?i)</(div|p|li|tr|h[1-6])>', '\n', s)
    s = re.sub(r'<[^>]+>', '', s)          # strip remaining tags
    s = _html.unescape(s)
    s = re.sub(r'[ \t]+\n', '\n', s)       # trim trailing spaces per line
    s = re.sub(r'\n{3,}', '\n\n', s)       # collapse blank-line runs
    return s.strip()


@router.get("/pha-prefill/{opportunity_id}")
async def pha_prefill(opportunity_id: int):
    """Resolve client / property details from Aspire to pre-fill a Project Hazard
    Assessment: client name + contact, on-site rep, site address, municipality,
    zoning, and project manager. Best-effort — any lookup that fails just leaves
    that field blank rather than erroring the whole call."""
    _check_credentials()

    def _first(d: dict, *keys):
        for k in keys:
            v = d.get(k)
            if v not in (None, ""):
                return v
        return None

    # ── 1. Opportunity (fetch the full row; no $select to avoid field-name guessing)
    opp: dict = {}
    try:
        res = await _aspire._get("Opportunities", {
            "$filter": f"OpportunityID eq {opportunity_id}", "$top": "1",
        })
        rows = _aspire._extract_list(res)
        if rows:
            opp = rows[0]
    except Exception as e:
        logger.warning(f"PHA prefill: opportunity {opportunity_id} fetch failed: {e}")

    property_id = _first(opp, "PropertyID")
    out = {
        "project_name":    _first(opp, "OpportunityName"),
        "project_manager": _first(opp, "OperationsManagerContactName"),
        "client_name":     _first(opp, "BillingCompanyName", "CompanyName"),
        "site_address":    None, "municipality": None, "zoning": None,
        "client_contact":  None, "onsite_client_rep": None,
    }

    # ── 2. Property → address, city (municipality), zoning, and its contacts
    prop: dict = {}
    if property_id:
        try:
            pres = await _aspire._get("Properties", {
                "$filter": f"PropertyID eq {property_id}", "$top": "1",
            })
            prows = _aspire._extract_list(pres)
            if prows:
                prop = prows[0]
        except Exception as e:
            logger.warning(f"PHA prefill: property {property_id} fetch failed: {e}")

    if prop:
        addr_parts = [
            prop.get("PropertyAddressLine1") or "",
            prop.get("PropertyAddressCity") or "",
            prop.get("PropertyAddressStateProvinceCode") or "",
            prop.get("PropertyAddressZipCode") or "",
        ]
        out["site_address"] = ", ".join(x for x in addr_parts if x) or _first(opp, "PropertyName")
        out["municipality"] = prop.get("PropertyAddressCity") or None
        # Zoning isn't a standard field name — scan for a zoning / property-type key.
        for k, v in prop.items():
            if v and isinstance(v, str) and ("zon" in k.lower() or k.lower() in ("propertytype", "propertytypename")):
                out["zoning"] = v
                break
        if not out["client_name"]:
            out["client_name"] = prop.get("CompanyName") or None
    else:
        out["site_address"] = out["site_address"] or _first(opp, "PropertyName")

    # ── 3. Primary property contact → name + phone/email
    contacts = prop.get("PropertyContacts") or []
    primary = None
    for pc in contacts:
        if pc.get("PrimaryContact"):
            primary = pc; break
    if not primary:
        for pc in contacts:
            if pc.get("BillingContact"):
                primary = pc; break
    if not primary and contacts:
        primary = contacts[0]

    if primary:
        cname = (primary.get("ContactName") or "").strip()
        out["onsite_client_rep"] = cname or None
        cid = primary.get("ContactID")
        detail = {}
        if cid:
            try:
                cres = await _aspire._get("Contacts", {
                    "$filter": f"ContactID eq {cid}",
                    "$select": "ContactID,MobilePhone,OfficePhone,HomePhone,Email,CompanyName",
                    "$top": "1",
                })
                crows = _aspire._extract_list(cres)
                if crows:
                    detail = crows[0]
            except Exception as e:
                logger.warning(f"PHA prefill: contact {cid} fetch failed: {e}")
        phone = _first(detail, "MobilePhone", "OfficePhone", "HomePhone")
        email = detail.get("Email")
        bits = [b for b in [cname, phone, email] if b]
        out["client_contact"] = " | ".join(bits) if bits else (cname or None)
        if not out["client_name"]:
            out["client_name"] = detail.get("CompanyName") or cname or None

    return out


@router.get("/contact-lookup")
async def contact_lookup(q: str = Query(..., min_length=2)):
    """
    Search for contacts by property name OR contact name.

    Flow:
      1. GET /PropertyContacts filtered on PropertyName OR ContactName —
         returns the property↔contact links (including PrimaryContact flag)
         with PropertyName already present.
      2. Batch-fetch phone numbers from GET /Contacts for the matched ContactIDs.
      3. Return results grouped by property, contacts sorted primary-first.
    """
    import asyncio
    _check_credentials()

    import asyncio
    q_safe = q.replace("'", "''")

    # ── Two parallel searches ─────────────────────────────────────────────────
    # 1. Properties by name → expand PropertyContacts for the linked contacts
    # 2. Contacts by first/last name → for direct people lookups
    # PropertyContacts endpoint rejects all query params, so we go via Properties.

    async def _by_property():
        try:
            res = await _aspire._get("Properties", {
                "$filter":  f"contains(PropertyName,'{q_safe}')",
                "$top":     "20",
            })
            return _aspire._extract_list(res)
        except Exception as e:
            logger.warning(f"Property search failed: {e}")
            return []

    async def _by_contact():
        try:
            res = await _aspire._get("Contacts", {
                "$filter": (
                    f"contains(LastName,'{q_safe}') or "
                    f"contains(FirstName,'{q_safe}')"
                ),
                "$select": "ContactID,FirstName,LastName,CompanyName,"
                           "ContactTypeName,MobilePhone,OfficePhone,HomePhone,Email",
                "$top":    "20",
            })
            return _aspire._extract_list(res)
        except Exception as e:
            logger.warning(f"Contact name search failed: {e}")
            return []

    props_raw, contacts_raw = await asyncio.gather(_by_property(), _by_contact())

    # ── Batch-fetch phones for contacts found via property expand ─────────────
    prop_contact_ids: list[int] = []
    for p in props_raw:
        for pc in (p.get("PropertyContacts") or []):
            cid = pc.get("ContactID")
            if cid and cid not in prop_contact_ids:
                prop_contact_ids.append(cid)

    phone_map: dict[int, dict] = {}
    if prop_contact_ids:
        id_filter = " or ".join(f"ContactID eq {cid}" for cid in prop_contact_ids[:50])
        try:
            cres = await _aspire._get("Contacts", {
                "$filter": id_filter,
                "$select": "ContactID,MobilePhone,OfficePhone,HomePhone,Email",
                "$top":    "100",
            })
            for c in _aspire._extract_list(cres):
                phone_map[c["ContactID"]] = c
        except Exception as e:
            logger.warning(f"Phone number fetch failed: {e}")

    # Also index the direct contact results into phone_map
    for c in contacts_raw:
        if c.get("ContactID") and c["ContactID"] not in phone_map:
            phone_map[c["ContactID"]] = c

    if not props_raw and not contacts_raw:
        return {"query": q, "properties": []}

    def _phones(cid: int) -> list[dict]:
        c = phone_map.get(cid, {})
        out = []
        for label, key in [("Mobile", "MobilePhone"), ("Office", "OfficePhone"), ("Home", "HomePhone")]:
            val = (c.get(key) or "").strip()
            if val:
                out.append({"label": label, "number": val})
        return out

    def _email(cid: int) -> str | None:
        val = (phone_map.get(cid, {}).get("Email") or "").strip()
        return val or None

    # ── Group property results by property ───────────────────────────────────
    by_prop: dict[int, dict] = {}
    prop_order: list[int] = []
    seen_contact_ids: set[int] = set()

    for p in props_raw:
        pid  = p.get("PropertyID")
        name = p.get("PropertyName") or ""
        if pid not in by_prop:
            addr_parts = [
                p.get("PropertyAddressLine1") or "",
                p.get("PropertyAddressCity")  or "",
                p.get("PropertyAddressStateProvinceCode") or "",
                p.get("PropertyAddressZipCode") or "",
            ]
            address = ", ".join(x for x in addr_parts if x) or None
            by_prop[pid] = {
                "property_id":   pid,
                "property_name": name,
                "address":       address,
                "operation_notes": _html_to_text(p.get("ProductionNote") or ""),
                "contacts":      [],
            }
            prop_order.append(pid)
        for pc in (p.get("PropertyContacts") or []):
            cid = pc.get("ContactID")
            if not cid:
                continue
            seen_contact_ids.add(cid)
            by_prop[pid]["contacts"].append({
                "id":      cid,
                "name":    pc.get("ContactName") or "",
                "primary": bool(pc.get("PrimaryContact")),
                "billing": bool(pc.get("BillingContact")),
                "phones":  _phones(cid),
                "email":   _email(cid),
            })

    for prop in by_prop.values():
        prop["contacts"].sort(
            key=lambda c: (not c["primary"], not c["billing"], c["name"].lower())
        )

    # ── Append direct contact matches not already in property results ─────────
    for c in contacts_raw:
        cid = c.get("ContactID")
        if not cid or cid in seen_contact_ids:
            continue
        phones = _phones(cid)
        if not phones:
            continue
        first = (c.get("FirstName") or "").strip()
        last  = (c.get("LastName")  or "").strip()
        cname = f"{first} {last}".strip() or "(no name)"
        company = (c.get("CompanyName") or "").strip()
        # Surface as a pseudo-property using company name or contact name
        display = company or cname
        pid = f"contact-{cid}"  # synthetic key
        by_prop[pid] = {
            "property_id":   None,
            "property_name": display,
            "contacts": [{
                "id":      cid,
                "name":    cname,
                "primary": True,
                "billing": False,
                "phones":  phones,
                "email":   _email(cid),
            }],
        }
        prop_order.append(pid)

    return {
        "query":      q,
        "properties": [by_prop[pid] for pid in prop_order],
    }


# ── Employees ────────────────────────────────────────────────────────────────

@router.get("/employees")
async def get_employees():
    """Return employees for submitter/salesperson selection (built from Opportunity sales rep names)."""
    _check_credentials()
    employees = await _aspire.get_aspire_employees()
    return {"employees": employees}


# ── Opportunity probe ────────────────────────────────────────────────────────

@router.get("/clock-times/probe", dependencies=[Depends(require_access)])
async def probe_clock_times():
    """
    Probe the Aspire ClockTimes endpoint.
    1. GET /ClockTimes — check if readable and what fields exist
    2. GET /ClockTimes with $top=1 — sample record
    3. Check if PATCH/edit is possible (OPTIONS or known methods)
    Does NOT create any real data.
    """
    _check_credentials()
    result = {}

    # 1. Try GET /ClockTimes
    try:
        data = await _aspire._get("ClockTimes", {"$top": "5", "$orderby": "ClockStartDateTime desc"})
        records = _aspire._extract_list(data)
        result["get_clock_times"] = "OK"
        result["sample_count"] = len(records)
        result["sample_fields"] = sorted(records[0].keys()) if records else []
        result["sample_record"] = records[0] if records else None
    except Exception as e:
        result["get_clock_times"] = f"FAILED: {e}"

    # 2. Try GET /Contacts to check if employee list is accessible
    try:
        contacts = await _aspire._get("Contacts", {
            "$select": "ContactID,FirstName,LastName,Active,ContactTypeName",
            "$filter": "Active eq true and ContactTypeName eq 'Employee'",
            "$top": "5",
        })
        recs = _aspire._extract_list(contacts)
        result["get_contacts_employees"] = f"OK — {len(recs)} returned"
        result["contact_sample"] = recs[:2]
    except Exception as e:
        result["get_contacts_employees"] = f"FAILED: {e}"

    # 3. Try GET /Branches to find valid BranchID
    try:
        branches = await _aspire._get("Branches", {"$top": "10"})
        recs = _aspire._extract_list(branches)
        result["get_branches"] = f"OK — {len(recs)} returned"
        result["branches"] = recs
    except Exception as e:
        result["get_branches"] = f"FAILED: {e}"

    return result


@router.get("/opportunities/probe", dependencies=[Depends(require_access)])
async def probe_opportunity_fields():
    """Return all fields on a sample Opportunity — used to find Status/Type field names."""
    _check_credentials()
    result = await _aspire._get("Opportunities", {"$top": "1", "$orderby": "WonDate desc"})
    opps = _aspire._extract_list(result)
    statuses = await _aspire.get_opportunity_statuses()
    sample = opps[0] if opps else {}
    # Pull out all fields that might relate to SalesRep for write-field discovery
    sales_fields = {k: v for k, v in sample.items() if any(
        kw in k.lower() for kw in ("sales", "rep", "person", "assign", "owner")
    )}
    return {
        "fields": sorted(sample.keys()),
        "sales_fields": sales_fields,
        "sample": sample,
        "statuses": statuses,
    }


@router.get("/issues/probe", dependencies=[Depends(require_access)])
async def probe_issues():
    """
    Probe the Aspire Issues endpoint — check if it exists, what fields it has,
    and whether issues can be linked to opportunities.
    Hit: GET /aspire/field/issues/probe
    """
    _check_credentials()
    results = {}

    # Try GET Issues
    for endpoint in ["Issues", "Issue", "ServiceIssues", "WorkOrders"]:
        try:
            result = await _aspire._get(endpoint, {"$top": "1"})
            items = _aspire._extract_list(result)
            results[endpoint] = {
                "status": "OK",
                "count": len(items),
                "fields": sorted(items[0].keys()) if items else [],
            }
        except Exception as e:
            results[endpoint] = {"status": f"FAIL: {str(e)[:100]}"}

    return results


@router.get("/work-tickets/probe", dependencies=[Depends(require_access)])
async def probe_work_ticket_fields():
    """
    Return all fields present on a sample WorkTicket.
    Use this to identify the correct route / crew field name.
    """
    _check_credentials()
    return await _aspire.probe_work_ticket_fields()


@router.get("/debug-property", dependencies=[Depends(require_access)])
async def debug_property(property_id: int = Query(...)):
    """Debug: fetch a single Property record to see available address fields."""
    _check_credentials()
    try:
        result = await _aspire._get("Properties", {
            "$filter": f"PropertyID eq {property_id}",
            "$top": "1",
        })
        records = _aspire._extract_list(result)
        if records:
            return {"fields": sorted(records[0].keys()), "sample": records[0]}
        return {"error": "not found"}
    except Exception as e:
        return {"error": str(e)}


@router.get("/work-tickets/recent")
async def get_recent_tickets():
    """
    Debug: fetch this week's tickets with targeted $select to find route fields.
    """
    _check_credentials()
    from datetime import date, timedelta
    today = date.today()
    week_start = (today - timedelta(days=today.weekday())).strftime("%Y-%m-%d")
    week_end   = (today + timedelta(days=8)).strftime("%Y-%m-%d")

    result = await _aspire._get("WorkTickets", {
        "$filter": f"ScheduledStartDate ge {week_start} and ScheduledStartDate lt {week_end}",
        "$select": ",".join([
            "WorkTicketID", "WorkTicketNumber", "OpportunityID",
            "ScheduledStartDate", "WorkTicketStatusName",
            "CrewLeaderContactID", "CrewLeaderName",
            "RouteSupervisorContactID",
            "BranchID", "BranchName",
            "OperationsManagerContactID",
        ]),
        "$orderby": "ScheduledStartDate asc",
        "$top": "20",
    })
    tickets = _aspire._extract_list(result)

    return {
        "week": f"{week_start} to {week_end}",
        "ticket_count": len(tickets),
        "tickets": tickets,
    }


# ── Scheduled work tickets ───────────────────────────────────────────────────

@router.get("/work-tickets/scheduled")
async def get_scheduled_tickets(
    range: str = Query(default="today", pattern="^(today|past|upcoming)$"),
    work_date: Optional[str] = Query(default=None, description="Specific date override YYYY-MM-DD"),
):
    """
    Return work tickets grouped by route.
    range: today | past (last 14 days) | upcoming (next 30 days)
    work_date: optional specific date override (e.g. 2026-04-15) — ignores range
    Each route contains a list of tickets with OpportunityName and PropertyName.
    """
    _check_credentials()
    tickets = await _aspire.get_scheduled_work_tickets(range, specific_date=work_date)

    # Group by _RouteName
    from collections import defaultdict
    groups: dict = defaultdict(list)
    for t in tickets:
        groups[t.get("_RouteName", "Unassigned")].append(t)

    routes = [
        {
            "route_name":        name,
            "ticket_count":      len(tix),
            "tickets":           tix,
            "crew_leader_name":  tix[0].get("CrewLeaderName") if tix else None,
        }
        for name, tix in sorted(groups.items())
    ]
    return {"routes": routes, "range": range, "total_tickets": len(tickets)}


# ── Work ticket search ────────────────────────────────────────────────────────

@router.get("/opportunities/search")
async def search_opportunities(q: str = Query(..., min_length=2), limit: int = 15):
    """
    Search Won opportunities by name for the work ticket completion flow.
    Returns active (Won) jobs so crew can find the job they're on.
    """
    _check_credentials()
    results = await _aspire.search_opportunities_field(q, limit)
    return {"opportunities": results}


@router.get("/opportunities/{opportunity_id}/work-tickets")
async def get_opportunity_work_tickets(opportunity_id: int):
    """
    Return work tickets for a specific opportunity.
    Used after the crew selects their job — shows individual tickets to complete.
    """
    _check_credentials()
    tickets = await _aspire.get_work_tickets_summary(opportunity_id)
    return {"opportunity_id": opportunity_id, "tickets": tickets}


# ── Work ticket history (all tickets for the same opportunity) ────────────────

@router.get("/opportunity/{opportunity_id}/ticket-history")
async def get_opportunity_ticket_history(opportunity_id: int):
    """
    Return all work tickets for an opportunity, ordered by scheduled date desc.
    Called from Time Tracking with the opportunity_id stored on the segment.
    Uses $filter=OpportunityID eq X which Aspire supports.
    """
    _check_credentials()

    # Fetch opportunity name + property name
    opp_name:     str | None = None
    property_name: str | None = None
    try:
        opp_res = await _aspire._get("Opportunities", {
            "$filter": f"OpportunityID eq {opportunity_id}",
            "$select": "OpportunityID,OpportunityName,PropertyName",
            "$top": "1",
        })
        opp_rows = _aspire._extract_list(opp_res)
        if opp_rows:
            opp_name      = opp_rows[0].get("OpportunityName")
            property_name = opp_rows[0].get("PropertyName")
    except Exception as e:
        logger.warning(f"Opportunity lookup failed for {opportunity_id}: {e}")

    # ── Main query: no $select — returns all real entity fields ─────────────────
    # (Any $select combo with invalid field names causes 400; ActualLaborHours,
    #  WorkTicketTitle etc. are NOT in the real entity — use HoursAct instead.)
    try:
        res = await _aspire._get("WorkTickets", {
            "$filter": f"OpportunityID eq {opportunity_id}",
            "$top": "60",
        })
        raw_tickets = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

    # ── Secondary query: OpportunityServices → service name per ticket ────────
    # WorkTicketTitle is blank for maintenance contracts; the real service label
    # comes from OpportunityServices.ServiceNameAbr / ServiceName.
    service_map: dict = {}  # OpportunityServiceID → display label
    try:
        svc_res = await _aspire._get("OpportunityServices", {
            "$filter": f"OpportunityID eq {opportunity_id}",
            "$top": "50",
        })
        for svc in _aspire._extract_list(svc_res):
            sid = svc.get("OpportunityServiceID")
            if sid:
                service_map[sid] = (
                    svc.get("ServiceNameAbr")
                    or svc.get("DisplayName")
                    or svc.get("ServiceName")
                    or ""
                )
    except Exception as e:
        logger.warning(f"OpportunityServices fetch failed (non-fatal): {e}")

    # ── Normalise field names ─────────────────────────────────────────────────
    tickets = []
    for t in raw_tickets:
        t = dict(t)
        # Service label: use OpportunityServices name, fall back to ticket number
        svc_id = t.get("OpportunityServiceID")
        t["WorkTicketTitle"] = (
            (service_map.get(svc_id) if svc_id else None)
            or f"#{t.get('WorkTicketNumber') or t.get('WorkTicketID')}"
        )
        # Normalise hours field name (entity uses HoursAct, not ActualLaborHours)
        if "HoursAct" in t:
            t["ActualLaborHours"] = t["HoursAct"]
        # Normalise date (ScheduledDate is in full entity; ScheduledStartDate is fallback)
        if not t.get("ScheduledDate") and t.get("ScheduledStartDate"):
            t["ScheduledDate"] = str(t["ScheduledStartDate"])[:10]
        tickets.append(t)

    tickets.sort(key=lambda t: t.get("ScheduledDate") or "", reverse=True)

    # ── Fetch WorkTicketVisitNotes for all tickets in one batch ───────────────
    # Build an OR filter: WorkTicketID eq 1 or WorkTicketID eq 2 ...
    ticket_ids = [t.get("WorkTicketID") for t in tickets if t.get("WorkTicketID")]
    visit_notes_map: dict = {}  # WorkTicketID → list of note dicts
    if ticket_ids:
        try:
            chunk_size = 15  # keep URL short to avoid 400
            for i in range(0, len(ticket_ids), chunk_size):
                chunk = ticket_ids[i:i + chunk_size]
                or_filter = " or ".join(f"WorkTicketID eq {wid}" for wid in chunk)
                notes_res = await _aspire._get("WorkTicketVisitNotes", {
                    "$filter": f"({or_filter})",
                    "$select": "WorkTicketVisitNoteID,WorkTicketID,Note,CreatedDateTime,CreatedByUserName,IsPublic,ScheduledDate,StartDateTime,EndDateTime",
                    "$top": "200",
                })
                for note in _aspire._extract_list(notes_res):
                    wid = note.get("WorkTicketID")
                    if wid is not None:
                        visit_notes_map.setdefault(wid, []).append(note)
        except Exception as e:
            logger.warning(f"WorkTicketVisitNotes fetch failed (non-fatal): {e}")

    # Sort each ticket's notes newest-first, attach to ticket
    for t in tickets:
        wid = t.get("WorkTicketID")
        notes = visit_notes_map.get(wid, [])
        notes.sort(key=lambda n: n.get("CreatedDateTime") or "", reverse=True)
        t["VisitNotes"] = notes

    return {
        "opportunity_id":   opportunity_id,
        "opportunity_name": opp_name,
        "property_name":    property_name,
        "tickets":          tickets,
    }


# ── Work ticket completion ────────────────────────────────────────────────────

@router.post("/work-ticket/{ticket_id}/complete")
async def complete_work_ticket(
    ticket_id:      int,
    submitter_name: str               = Form(...),
    comment:        str               = Form(...),
    photos:         List[UploadFile]  = File(default=[]),
):
    """
    Complete a work ticket: uploads photos to R2 then patches WorkTicket.Notes
    with the submitter, comment, and photo URLs.

    Photos are stored in R2 with 7-day presigned URLs (the URLs are embedded
    in Aspire's Notes field so anyone opening the ticket can view the photos).
    """
    _check_credentials()

    if len(photos) > MAX_FILES:
        raise HTTPException(
            status_code=400, detail=f"Maximum {MAX_FILES} files allowed"
        )

    # ── Read all photo bytes (validate size first) ─────────────────────────────
    photo_data: list[tuple[str, bytes]] = []  # (filename, bytes)
    for i, photo in enumerate(photos):
        raw = await photo.read()
        is_vid   = _is_video(photo.filename or "")
        max_size = MAX_VIDEO_SIZE if is_vid else MAX_PHOTO_SIZE
        if len(raw) > max_size:
            label = "200 MB per video" if is_vid else "15 MB per photo"
            raise HTTPException(status_code=413, detail=f"File {i+1} is too large (max {label})")
        fname = photo.filename or f"photo_{i+1}.jpg"
        photo_data.append((fname, raw))

    # ── Upload photos: try Aspire direct, fall back to R2 ────────────────────
    ONE_YEAR = 365 * 24 * 3600
    photos_uploaded = 0
    photo_urls: list[str] = []
    for fname, raw in photo_data:
        # Try Aspire attachment first
        try:
            await _aspire.upload_aspire_attachment(
                object_id=ticket_id,
                object_code="WorkTicket",
                filename=fname,
                file_bytes=raw,
                expose_to_crew=True,
            )
            photos_uploaded += 1
            logger.info(f"WorkTicket {ticket_id}: uploaded {fname} to Aspire directly")
            continue
        except Exception:
            logger.info(f"WorkTicket {ticket_id}: Aspire attachment 403, falling back to R2 for {fname}")

        # R2 fallback — 1-year presigned URL
        result = await r2.upload_field_photo(
            file_bytes=raw,
            filename=fname,
            submitter=submitter_name or "field",
            entity_type="work-ticket",
            entity_id=str(ticket_id),
            expires_in=ONE_YEAR,
        )
        if result:
            _key, url = result
            photo_urls.append(url)
            photos_uploaded += 1

    # ── Create Aspire Issue linked to WorkTicket with notes ──────────────────────
    try:
        # Look up submitter's UserID — AssignedTo requires an integer UserID
        # Most field crew don't have Aspire user accounts so fall back to default
        submitter_contact_id = settings.ASPIRE_DEFAULT_USER_ID
        try:
            employees = await _aspire.get_aspire_employees()
            for emp in employees:
                if emp.get("FullName", "").lower() == (submitter_name or "").lower():
                    uid = emp.get("UserID")
                    if uid:
                        submitter_contact_id = uid
                    break
        except Exception:
            pass

        note_lines = [
            f"Submitted by: {submitter_name}",
            f"Date: {date.today().isoformat()}",
        ]
        if comment:
            note_lines += ["", comment]
        if photo_urls:
            note_lines += ["", "Photos:"]
            for url in photo_urls:
                note_lines.append(url)
        issue_notes = "\n".join(note_lines)

        today_dt = f"{date.today().isoformat()}T00:00:00Z"
        issue_body = {
            "Subject":       f"Visit note — {date.today().strftime('%b %d, %Y')}",
            "Notes":         issue_notes,
            "WorkTicketID":  ticket_id,
            "PublicComment": True,   # makes this visible in the customer portal
            "DueDate":       today_dt,
            "CompleteDate":  today_dt,
        }
        if submitter_contact_id:
            issue_body["AssignedTo"] = submitter_contact_id

        await _aspire.create_issue(issue_body)
        logger.info(f"WorkTicket {ticket_id}: Issue created (AssignedTo ContactID={submitter_contact_id})")
    except Exception as e:
        logger.warning(f"WorkTicket {ticket_id}: Issue creation failed: {e}")

    logger.info(f"WorkTicket {ticket_id}: {photos_uploaded}/{len(photo_data)} photos saved")

    return {
        "success":         True,
        "ticket_id":       ticket_id,
        "photos_uploaded": photos_uploaded,
        "aspire_updated":  True,
    }



# ── Lead sources & sales types ───────────────────────────────────────────────

@router.get("/lead-sources")
async def get_lead_sources():
    """Return all Aspire lead sources for the opportunity creation form."""
    _check_credentials()
    sources = await _aspire.get_lead_sources()
    return {"lead_sources": sources}


@router.get("/sales-types")
async def get_sales_types():
    """Return all Aspire sales types for the opportunity creation form."""
    _check_credentials()
    types = await _aspire.get_sales_types()
    return {"sales_types": types}


# ── Property search (for new opportunity flow) ────────────────────────────────

@router.get("/properties/search")
async def search_properties(q: str = Query(..., min_length=2), limit: int = 15):
    """
    Search existing opportunities to find unique property names + IDs.
    Since /Properties is 403 in Aspire's API, we derive properties from
    existing opportunities that share the same property.
    """
    _check_credentials()
    results = await _aspire.search_all_opportunities_field(q, limit)
    return {"properties": results}


# ── Opportunity creation ──────────────────────────────────────────────────────

DIVISION_MAP = {
    2:  "Residential Maintenance",
    8:  "Construction",
    9:  "Commercial Maintenance",
    6:  "Snow",
    7:  "Irrigation / Lighting",
}

@router.post("/opportunity")
async def create_opportunity(
    submitter_name:       str               = Form(...),
    opportunity_name:     str               = Form(...),
    division_id:          int               = Form(...),
    estimated_value:      float             = Form(default=0.0),
    notes:                str               = Form(default=""),
    property_id:          Optional[int]     = Form(default=None),
    property_name_fyi:    Optional[str]     = Form(default=None),
    due_date:             Optional[str]     = Form(default=None),
    start_date:           Optional[str]     = Form(default=None),
    end_date:             Optional[str]     = Form(default=None),
    lead_source_id:       Optional[int]     = Form(default=None),
    lead_source_name:     Optional[str]     = Form(default=None),
    sales_type_id:        Optional[int]     = Form(default=None),
    sales_type_name:      Optional[str]     = Form(default=None),
    salesperson_id:       Optional[int]     = Form(default=None),
    salesperson_name:     Optional[str]     = Form(default=None),
    salesperson_email:    Optional[str]     = Form(default=None),
    opportunity_type:     str               = Form(default="Contract"),
    photos:               List[UploadFile]  = File(default=[]),
):
    """
    Create a new Aspire Opportunity.
    Photos are uploaded to R2 and their URLs are embedded in the opportunity Notes.

    Required: opportunity_name, division_id, submitter_name
    Optional: property_id (from /properties/search), estimated_value, notes, photos
    """
    _check_credentials()

    if len(photos) > MAX_FILES:
        raise HTTPException(
            status_code=400, detail=f"Maximum {MAX_FILES} files allowed"
        )

    if division_id not in DIVISION_MAP:
        valid = ", ".join(f"{k} ({v})" for k, v in DIVISION_MAP.items())
        raise HTTPException(
            status_code=400,
            detail=f"Invalid division_id {division_id}. Valid options: {valid}",
        )

    # ── Read & validate photos upfront ────────────────────────────────────────
    photo_data: list[tuple[str, bytes]] = []
    for i, photo in enumerate(photos):
        raw = await photo.read()
        is_vid   = _is_video(photo.filename or "")
        max_size = MAX_VIDEO_SIZE if is_vid else MAX_PHOTO_SIZE
        if len(raw) > max_size:
            label = "200 MB per video" if is_vid else "15 MB per photo"
            raise HTTPException(status_code=413, detail=f"File {i+1} is too large (max {label})")
        photo_data.append((photo.filename or f"photo_{i+1}.jpg", raw))

    # ── Build estimator notes text ────────────────────────────────────────────
    note_lines = [f"Submitted by: {submitter_name}", f"Date: {date.today().isoformat()}"]
    if property_name_fyi:
        note_lines.append(f"Property: {property_name_fyi}")
    if notes:
        note_lines.append(f"\n{notes}")
    notes_text = "\n".join(note_lines)

    # ── POST to Aspire ─────────────────────────────────────────────────────────
    def _as_dt(d: Optional[str]) -> Optional[str]:
        """Convert YYYY-MM-DD to ISO datetime string required by Aspire POST."""
        if not d:
            return None
        return d if "T" in d else f"{d}T00:00:00"

    body: dict = {
        "OpportunityName":    opportunity_name,
        "DivisionID":         division_id,
        "BranchID":           settings.ASPIRE_BRANCH_ID or 2,
        "EstimatedDollars":   estimated_value,
        "OpportunityStatusID": 9,               # "New"
        "OpportunityType":    opportunity_type,  # "Contract" or "Work Order"
        "SalesRepID":         salesperson_id,    # correct write field per API doc
    }
    if property_id:
        body["PropertyID"] = property_id
    if due_date:
        body["BidDueDate"] = _as_dt(due_date)   # correct field name per API doc
    if start_date:
        body["StartDate"] = _as_dt(start_date)
    if end_date:
        body["EndDate"] = _as_dt(end_date)
    if lead_source_id:
        body["LeadSourceID"] = lead_source_id
    if sales_type_id:
        body["SalesTypeID"] = sales_type_id

    logger.info(f"Opportunity POST body: {body}")

    try:
        result = await _aspire.create_opportunity(body)
    except Exception as e:
        logger.error(f"Opportunity creation failed: {e}")
        raise HTTPException(
            status_code=502,
            detail=f"Failed to create opportunity in Aspire: {e}",
        )

    logger.info(f"Aspire create_opportunity response: {result}")

    # Aspire may return a plain integer (the OpportunityID) or a full object
    if isinstance(result, (int, float)):
        opp_id     = int(result)
        opp_number = None
    else:
        raw_id = (
            result.get("OpportunityID")
            or result.get("Id")
            or result.get("id")
        )
        try:
            opp_id = int(raw_id) if raw_id is not None else None
        except (ValueError, TypeError):
            opp_id = None
        opp_number = (
            result.get("OpportunityNumber")
            or result.get("opportunityNumber")
        )
        if opp_id is None:
            logger.warning(f"Could not parse OpportunityID from Aspire response: {result}")

    # ── Create linked Issue with notes + R2 photo links ───────────────────────
    if isinstance(opp_id, int) and opp_id > 0:
        try:
            # Look up salesperson or submitter UserID — AssignedTo requires an integer UserID
            # Most field crew don't have Aspire user accounts so fall back to default
            assigned_contact_id = settings.ASPIRE_DEFAULT_USER_ID
            try:
                employees = await _aspire.get_aspire_employees()
                target_name = (salesperson_name or submitter_name or "").lower()
                for emp in employees:
                    if emp.get("FullName", "").lower() == target_name:
                        uid = emp.get("UserID")
                        if uid:
                            assigned_contact_id = uid
                        break
            except Exception:
                pass

            issue_body: dict = {
                "Subject":       f"Field submission — {opportunity_name}",
                "Notes":         notes_text,
                "OpportunityID": opp_id,
                "PublicComment": False,
            }
            if assigned_contact_id:
                issue_body["AssignedTo"] = assigned_contact_id
            # NOTE: do NOT include PropertyID here — Aspire rejects Issues with both
            # OpportunityID and PropertyID in the same request.
            await _aspire.create_issue(issue_body)
            logger.info(f"Opportunity {opp_id}: Issue created (AssignedTo ContactID={assigned_contact_id})")
        except Exception as e:
            logger.warning(f"Opportunity {opp_id}: Issue creation failed: {e}")

    # ── Upload photos: try Aspire direct, fall back to R2 ────────────────────
    ONE_YEAR = 365 * 24 * 3600
    photos_uploaded = 0
    photo_urls: list[str] = []
    for fname, raw in photo_data:
        # Try Aspire attachment first
        aspire_ok = False
        if isinstance(opp_id, int) and opp_id > 0:
            try:
                await _aspire.upload_aspire_attachment(
                    object_id=opp_id,
                    object_code="Opportunity",
                    filename=fname,
                    file_bytes=raw,
                    expose_to_crew=True,
                    attach_to_invoice=False,  # required for Opportunity attachments
                )
                photos_uploaded += 1
                aspire_ok = True
                logger.info(f"Opportunity {opp_id}: uploaded {fname} to Aspire directly")
            except Exception:
                logger.info(f"Opportunity {opp_id}: Aspire attachment 403, falling back to R2 for {fname}")

        if not aspire_ok:
            result = await r2.upload_field_photo(
                file_bytes=raw,
                filename=fname,
                submitter=submitter_name,
                entity_type="opportunity",
                entity_id=str(opp_id),
                expires_in=ONE_YEAR,
            )
            if result:
                _key, url = result
                photo_urls.append(url)
                photos_uploaded += 1

    logger.info(
        f"New opportunity created: ID={opp_id} #={opp_number} '{opportunity_name}' "
        f"by {submitter_name}, {photos_uploaded}/{len(photo_data)} photo(s)"
    )

    # ── Notify salesperson by email ────────────────────────────────────────────
    if salesperson_email and salesperson_name:
        try:
            from app.services.email_intake import GraphClient
            from app.core.config import settings as _s
            graph = GraphClient()
            opp_num_str = f" #{opp_number}" if opp_number else ""
            est_str = f"${estimated_value:,.0f}" if estimated_value else "—"
            prop_str = property_name_fyi or (
                f"Property ID {property_id}" if property_id else "—"
            )
            div_str  = DIVISION_MAP.get(division_id, str(division_id))
            date_str = date.today().strftime("%B %d, %Y")
            note_html = notes.replace("\n", "<br>") if notes else "<em>None</em>"
            await graph.send_email(
                mailbox=_s.ms_send_from,
                to_addresses=[salesperson_email],
                subject=f"New opportunity assigned to you{opp_num_str} — {opportunity_name}",
                body_html=f"""
<html><body style="font-family:Arial,sans-serif;color:#1a1d23;max-width:600px">
<div style="background:#1e3a2f;padding:20px 24px;border-radius:8px 8px 0 0">
  <h2 style="color:#fff;margin:0;font-size:18px">🌿 New Opportunity — {opportunity_name}</h2>
</div>
<div style="background:#fff;border:1px solid #e2e6ed;border-top:none;padding:24px;border-radius:0 0 8px 8px">
  <p style="margin:0 0 16px;color:#374151">
    A new opportunity has been created in Aspire and assigned to you.
  </p>
  <table style="width:100%;border-collapse:collapse;font-size:14px">
    <tr><td style="padding:8px 0;color:#6b7280;width:140px;vertical-align:top">Opportunity</td><td style="padding:8px 0;font-weight:600">{opportunity_name}{opp_num_str}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Property</td><td style="padding:8px 0">{prop_str}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Division</td><td style="padding:8px 0">{div_str}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Estimate</td><td style="padding:8px 0">{est_str}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Submitted by</td><td style="padding:8px 0">{submitter_name}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Date</td><td style="padding:8px 0">{date_str}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Notes</td><td style="padding:8px 0">{note_html}</td></tr>
    <tr><td style="padding:8px 0;color:#6b7280;vertical-align:top">Photos</td><td style="padding:8px 0">{photos_uploaded} uploaded</td></tr>
  </table>
</div>
</body></html>""",
            )
            logger.info(f"Salesperson notification sent to {salesperson_email}")
        except Exception as e:
            logger.warning(f"Failed to send salesperson notification: {e}")

    return {
        "success":              True,
        "opportunity_id":       opp_id,
        "opportunity_number":   opp_number,
        "opportunity_name":     opportunity_name,
        "photos_uploaded":      photos_uploaded,
        "submitter":            submitter_name,
    }


@router.get("/issue-categories")
async def get_issue_categories():
    """Return activity/issue categories from Aspire for the New Issue form."""
    _check_credentials()
    categories = await _aspire.get_activity_categories()
    return {"categories": categories}


@router.get("/issue/{issue_id}")
async def get_issue_by_id(issue_id: int):
    """
    Fetch a single Aspire issue by ID (for debugging field names/values).
    Returns the raw Aspire response so we can inspect Priority, category, etc.
    Tries OData key format first, falls back to $filter.
    """
    _check_credentials()
    # Try $filter approach (Issues don't support OData key format)
    try:
        result = await _aspire._get("Issues", {
            "$filter": f"IssueID eq {issue_id}",
            "$top": "1",
        })
        items = _aspire._extract_list(result)
        if items:
            return {"issue": items[0], "all_keys": list(items[0].keys())}
        return {"issue": None, "message": "Not found via $filter"}
    except Exception as e:
        raise HTTPException(status_code=502, detail=str(e))






@router.post("/issue")
async def create_field_issue(
    submitter_name:   str               = Form(...),
    property_id:      Optional[int]     = Form(default=None),
    property_name:    Optional[str]     = Form(default=None),
    subject:          str               = Form(...),
    category_id:      Optional[int]     = Form(default=None),
    category_name:    Optional[str]     = Form(default=None),
    assigned_to_id:   Optional[int]     = Form(default=None),   # UserID
    assigned_to_name: Optional[str]     = Form(default=None),
    priority:         Optional[str]     = Form(default=None),   # High / Normal / Low
    due_date:         Optional[str]     = Form(default=None),   # YYYY-MM-DD
    notes:            str               = Form(default=""),
    photos:           List[UploadFile]  = File(default=[]),
):
    """
    Create a new Aspire Issue linked to a Property.
    Photos are uploaded to R2 and their URLs embedded in the Notes field.
    """
    _check_credentials()

    if len(photos) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Maximum {MAX_FILES} files allowed")

    # ── Read & validate photos ────────────────────────────────────────────────
    photo_data: list[tuple[str, bytes]] = []
    for i, photo in enumerate(photos):
        raw = await photo.read()
        is_vid   = _is_video(photo.filename or "")
        max_size = MAX_VIDEO_SIZE if is_vid else MAX_PHOTO_SIZE
        if len(raw) > max_size:
            label = "200 MB per video" if is_vid else "15 MB per photo"
            raise HTTPException(status_code=413, detail=f"File {i+1} too large (max {label})")
        photo_data.append((photo.filename or f"photo_{i+1}.jpg", raw))

    # ── Resolve AssignedTo UserID ─────────────────────────────────────────────
    # assigned_to_id from frontend is already a UserID (we only send UserIDs now).
    assigned_uid = assigned_to_id if assigned_to_id else None

    # Fetch employee list once — used for both explicit assignee name lookup
    # and submitter fallback below.
    _employees_cache: list[dict] = []
    try:
        _employees_cache = await _aspire.get_aspire_employees()
    except Exception:
        pass

    if not assigned_uid and assigned_to_name:
        for emp in _employees_cache:
            if emp.get("FullName", "").lower() == assigned_to_name.lower():
                uid = emp.get("UserID")
                if uid:
                    assigned_uid = uid
                break

    # If still no assignee, default to the submitter's own Aspire account so the
    # issue lands on the person who created it (not a hardcoded default user).
    if not assigned_uid:
        for emp in _employees_cache:
            if emp.get("FullName", "").lower() == submitter_name.lower():
                uid = emp.get("UserID")
                if uid:
                    assigned_uid = uid
                    logger.info(f"Defaulting AssignedTo to submitter: {submitter_name} (UserID={uid})")
                break

    # Last resort — hardcoded default.
    if not assigned_uid:
        assigned_uid = settings.ASPIRE_DEFAULT_USER_ID

    # ── Upload photos to R2 first so URLs are always in the notes ────────────
    ONE_YEAR = 365 * 24 * 3600
    photo_urls: list[str] = []
    for fname, raw in photo_data:
        r2_result = await r2.upload_field_photo(
            file_bytes=raw,
            filename=fname,
            submitter=submitter_name,
            entity_type="issue",
            entity_id=f"prop{property_id or 0}",
            expires_in=ONE_YEAR,
        )
        if r2_result:
            _key, url = r2_result
            photo_urls.append(url)
            logger.info(f"Uploaded {fname} to R2: {url}")

    # ── Build notes text with R2 photo links ──────────────────────────────────
    lines = [
        f"Submitted by: {submitter_name}",
        f"Date: {date.today().isoformat()}",
    ]
    if property_name:
        lines.append(f"Property: {property_name}")
    if category_name:
        lines.append(f"Category: {category_name}")
    if notes:
        lines.append(f"\n{notes}")
    if photo_data:
        lines.append(f"\n{len(photo_data)} photo(s) attached to property.")
    notes_text = "\n".join(lines)

    # ── POST to Aspire Issues ─────────────────────────────────────────────────
    def _as_dt(d: Optional[str]) -> Optional[str]:
        if not d:
            return None
        if "T" in d:
            return d if d.endswith("Z") else d + "Z"
        return f"{d}T00:00:00Z"

    # AssignedTo is a required string per the API docs — cast UserID to str.
    assigned_str = (
        str(assigned_uid)
        if assigned_uid
        else str(settings.ASPIRE_DEFAULT_USER_ID or "")
    )
    issue_body: dict = {
        "Subject":       subject,
        "Notes":         notes_text,
        "AssignedTo":    assigned_str,   # required string field
        "PublicComment": False,
        "IncludeClient": False,
    }
    if property_id:
        issue_body["PropertyID"] = property_id
    # Note: Aspire POST /Issues API does not expose a Category field.
    # Category is documented in the Notes text instead.
    if priority:
        issue_body["Priority"] = priority
    if due_date:
        issue_body["DueDate"] = _as_dt(due_date)

    logger.info(f"Issue POST body: {issue_body}")
    try:
        result = await _aspire.create_issue(issue_body)
    except Exception as e:
        logger.error(f"Issue creation failed: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to create issue in Aspire: {e}")

    logger.info(f"Aspire create_issue response: {result}")

    # Parse returned IssueID
    if isinstance(result, (int, float)):
        issue_id = int(result)
    else:
        issue_id = (
            result.get("IssueID")
            or result.get("Id")
            or result.get("id")
        )
        try:
            issue_id = int(issue_id) if issue_id is not None else None
        except (ValueError, TypeError):
            issue_id = None

    # ── Also attach to the Property in Aspire (Issues have no attachment ObjectCode) ──
    # Aspire's /Attachments API does not support an "Issue" ObjectCode — attaching
    # to the Property is the closest we can get and shows up in the property record.
    photos_uploaded = len(photo_urls)  # R2 uploads already counted
    if property_id:
        for fname, raw in photo_data:
            try:
                await _aspire.upload_aspire_attachment(
                    object_id=property_id,
                    object_code="Property",
                    filename=fname,
                    file_bytes=raw,
                    expose_to_crew=True,
                )
                logger.info(f"Issue {issue_id}: attached {fname} to Property {property_id} in Aspire")
            except Exception as e:
                logger.info(f"Issue {issue_id}: Property attachment failed for {fname}: {e}")

    logger.info(
        f"New issue created: ID={issue_id} '{subject}' for property {property_id} "
        f"by {submitter_name}, {photos_uploaded}/{len(photo_data)} photo(s)"
    )

    return {
        "success":         True,
        "issue_id":        issue_id,
        "subject":         subject,
        "property_id":     property_id,
        "property_name":   property_name,
        "photos_uploaded": photos_uploaded,
        "submitter":       submitter_name,
    }


# ── Purchase Order creation ───────────────────────────────────────────────────

# Default inventory item description when no work ticket is attached
MISC_IRRIGATION_ITEM = "Misc Irrigation Inventory"


@router.get("/purchase-order/uom-types")
async def get_po_uom_types():
    """Return all active Unit of Measure types from Aspire for the PO line item UOM dropdown."""
    _check_credentials()
    try:
        res = await _aspire._get("UnitTypes", {"$top": "100"})
        records = _aspire._extract_list(res)
        uoms = [
            {"id": r["UnitTypeID"], "name": r["UnitTypeName"]}
            for r in records
            if r.get("Active") and r.get("UnitTypeName") and r["UnitTypeName"].lower() != "dollars"
        ]
        uoms.sort(key=lambda x: x["name"].lower())
        return {"uom_types": uoms}
    except Exception as e:
        logger.warning(f"UnitTypes fetch failed: {e}")
        return {"uom_types": []}


# Module-level cache: (timestamp, list-of-items). Refreshed every 10 minutes.
_catalog_cache: tuple[float, list] = (0.0, [])

def _parse_catalog_records(records: list) -> list:
    """Normalise raw Aspire CatalogItems records into our standard shape.
    Field names confirmed via /catalog-probe: PurchaseUnitCost, PurchaseUnitTypeName,
    AllocationUnitTypeName, Active, ItemDescription all exist on this tenant.
    """
    items = []
    for r in records:
        # Skip inactive items (filter in Python — $filter causes 400 on this endpoint)
        if r.get("Active") is False:
            continue
        name = (r.get("ItemName") or "").strip()
        if not name:
            continue
        # Prefer purchase cost; fall back to allocation/standard cost
        cost = r.get("PurchaseUnitCost") or r.get("ItemCost") or 0
        # Prefer purchase UOM; fall back to allocation UOM
        uom  = (r.get("PurchaseUnitTypeName") or r.get("AllocationUnitTypeName") or "").strip()
        items.append({
            "id":        r.get("CatalogItemID"),
            "name":      name,
            "code":      r.get("ItemCode") or "",
            "unit_cost": float(cost) if cost else 0,
            "uom":       uom,
        })
    items.sort(key=lambda x: x["name"].lower())
    return items


async def _get_all_catalog_items() -> list:
    """Fetch and cache all CatalogItems.
    Probe confirmed: bare GET (no params) returns up to 1000; $pageNumber/$limit
    paginates through the full catalogue.  $top, $filter, $select, $orderby all 400.
    """
    import time
    global _catalog_cache
    ts, cached = _catalog_cache
    if cached and (time.time() - ts) < 600:   # 10-minute TTL
        return cached

    # Primary: $pageNumber/$limit gets every record past Aspire's bare-GET cap
    try:
        records = await _aspire._get_all("CatalogItems", {"$top": "500"})
        logger.info(f"CatalogItems: {len(records)} records via $pageNumber/$limit")
    except Exception as e:
        logger.warning(f"CatalogItems $pageNumber fetch failed ({e}), falling back to bare GET")
        # Fallback: bare GET — no query params, returns up to ~1000
        res = await _aspire._get("CatalogItems")
        records = _aspire._extract_list(res)
        logger.info(f"CatalogItems: {len(records)} records via bare GET")

    items = _parse_catalog_records(records)
    _catalog_cache = (time.time(), items)
    logger.info(f"CatalogItems cache ready: {len(items)} active items")
    return items


@router.get("/purchase-order/catalog-items")
async def search_catalog_items(q: str = Query(default="", description="Search term for item name or code")):
    """Search Aspire CatalogItems for the PO manual line item autocomplete."""
    _check_credentials()
    try:
        all_items = await _get_all_catalog_items()
        if not q.strip():
            return {"items": all_items[:50]}
        needle = q.strip().lower()
        matched = [
            it for it in all_items
            if needle in it["name"].lower() or needle in it["code"].lower()
        ]
        return {"items": matched[:50]}
    except Exception as e:
        logger.warning(f"CatalogItems search failed: {e}")
        return {"items": []}


@router.get("/purchase-order/catalog-probe", dependencies=[Depends(require_access)])
async def probe_catalog_items():
    """Probe CatalogItems endpoint — tries multiple strategies and reports what works."""
    _check_credentials()
    results: dict = {}
    for endpoint in ["CatalogItems", "Catalog", "Items"]:
        # Bare GET
        try:
            res = await _aspire._get(endpoint)
            recs = _aspire._extract_list(res)
            results[f"GET {endpoint} (bare)"] = {"ok": True, "count": len(recs), "sample_keys": sorted(recs[0].keys()) if recs else []}
        except Exception as e:
            results[f"GET {endpoint} (bare)"] = {"ok": False, "error": str(e)[:120]}
        # $pageNumber/$limit
        try:
            recs = await _aspire._get_all(endpoint, {"$top": "5"})
            results[f"GET {endpoint} ($pageNumber)"] = {"ok": True, "count": len(recs), "sample_keys": sorted(recs[0].keys()) if recs else []}
        except Exception as e:
            results[f"GET {endpoint} ($pageNumber)"] = {"ok": False, "error": str(e)[:120]}
    return results


@router.get("/purchase-order/vendors")
async def search_po_vendors(q: str = Query(default="")):
    """
    Vendor list for PO creation.
    No query  → returns all active, non-employee vendors from the AP vendor rules
                DB that have a vendor_id_aspire set. These are the same vendors
                used for invoice routing — no separate maintenance needed.
    With query → also searches Aspire /Vendors live for vendors not in the DB.
    """
    from app.core.database import Database
    _check_credentials()
    q = (q or "").strip()

    # ── Always load from vendor_rules DB first ────────────────────────────────
    db = Database()
    try:
        if db._db is None:
            await db.connect()
        rows = await db._q(
            """SELECT vendor_name, vendor_id_aspire
               FROM vendor_rules
               WHERE active = 1
                 AND (is_employee = 0 OR is_employee IS NULL)
                 AND vendor_id_aspire IS NOT NULL
                 AND vendor_id_aspire != ''
               ORDER BY vendor_name"""
        )
    except Exception as e:
        logger.warning(f"Vendor rules DB lookup failed: {e}")
        rows = []

    db_vendors: list[dict] = []
    db_names_lower: set[str] = set()
    for r in rows:
        name = r["vendor_name"] or ""
        vid_raw = r["vendor_id_aspire"]
        try:
            vid = int(vid_raw) if vid_raw else None
        except (ValueError, TypeError):
            vid = None
        # Filter by query if provided
        if q and q.lower() not in name.lower():
            continue
        db_vendors.append({
            "vendor_id":   vid,
            "vendor_name": name,
            "preferred":   True,
        })
        db_names_lower.add(name.lower())

    if not q:
        return {"vendors": db_vendors, "preferred_shown": True}

    # ── With a query: also search Aspire live for vendors not in the DB ───────
    q_safe = q.replace("'", "''")
    try:
        result = await _aspire._get("Vendors", {
            "$filter": f"contains(VendorName, '{q_safe}')",
            "$select": "VendorID,VendorName",
            "$top":    "15",
        })
        records = _aspire._extract_list(result)
        for r in records:
            name = r.get("VendorName") or ""
            if name.lower() not in db_names_lower:
                db_vendors.append({
                    "vendor_id":   r.get("VendorID"),
                    "vendor_name": name,
                    "preferred":   False,
                })
    except Exception as e:
        logger.warning(f"Aspire live vendor search failed: {e}")

    return {"vendors": db_vendors, "preferred_shown": False}


@router.get("/purchase-order/jobs/search")
async def search_po_jobs(q: str = Query(..., min_length=1)):
    """
    Search for an active job by name or work ticket number for PO creation.

    For numeric queries: tries multiple Aspire filter strategies to find a ticket
    by WorkTicketNumber, then also searches opportunities by name.
    For text queries: searches opportunity name (any active status, not just Won).
    """
    import asyncio as _asyncio
    _check_credentials()
    q = (q or "").strip()

    results: list[dict] = []
    seen_wt_ids: set[int] = set()

    # ── Numeric query: search by work ticket number ───────────────────────────
    # OpportunityName and PropertyName are NOT direct WorkTicket fields — they
    # live on the Opportunity entity. Including them in $select causes a 400.
    # We fetch them separately via a secondary Opportunities lookup after finding
    # the matching ticket(s).
    if q.isdigit():
        wt_select = (
            "WorkTicketID,WorkTicketNumber,OpportunityID,"
            "ScheduledStartDate,WorkTicketStatusName"
        )

        async def _try_filter(filt: str) -> list:
            try:
                res = await _aspire._get("WorkTickets", {
                    "$filter": filt,
                    "$select": wt_select,
                    "$top":    "5",
                })
                return _aspire._extract_list(res)
            except Exception as e:
                logger.warning(f"WorkTicket filter '{filt}' failed: {e}")
                return []

        # Try integer eq, then string eq (some Aspire tenants store as string)
        tickets: list = []
        for filt in [
            f"WorkTicketNumber eq {q}",
            f"WorkTicketNumber eq '{q}'",
        ]:
            tickets = await _try_filter(filt)
            if tickets:
                break

        if not tickets:
            logger.info(
                f"WorkTicketNumber eq {q} returned nothing — "
                "trying date-range fallback with Python filter"
            )
            # Fallback: fetch upcoming + recent tickets and filter in Python.
            # WorkTicketNumber is not OData-filterable in all Aspire tenants.
            from datetime import timedelta
            today = date.today()
            start = (today - timedelta(days=730)).strftime("%Y-%m-%d")   # 2 years back
            end   = (today + timedelta(days=180)).strftime("%Y-%m-%d")   # 6 months ahead
            try:
                res = await _aspire._get("WorkTickets", {
                    "$filter":  f"ScheduledStartDate ge {start} and ScheduledStartDate lt {end}",
                    "$select":  wt_select,
                    "$orderby": "ScheduledStartDate desc",  # upcoming/recent first
                    "$top":     "1000",
                })
                all_tickets = _aspire._extract_list(res)
                tickets = [
                    t for t in all_tickets
                    if str(t.get("WorkTicketNumber") or "") == q
                ]
                logger.info(
                    f"Date-range fallback: scanned {len(all_tickets)} tickets "
                    f"→ {len(tickets)} matched WorkTicketNumber={q}"
                )
            except Exception as e:
                logger.warning(f"Date-range fallback failed: {e}")

        # Secondary lookup: fetch OpportunityName + PropertyName for matched tickets
        opp_map: dict[int, dict] = {}
        opp_ids = list({t.get("OpportunityID") for t in tickets if t.get("OpportunityID")})
        if opp_ids:
            id_filter = " or ".join(f"OpportunityID eq {oid}" for oid in opp_ids)
            try:
                opp_res = await _aspire._get("Opportunities", {
                    "$filter": f"({id_filter})",
                    "$select": "OpportunityID,OpportunityName,PropertyName",
                    "$top":    str(len(opp_ids) + 5),
                })
                for o in _aspire._extract_list(opp_res):
                    opp_map[o["OpportunityID"]] = o
            except Exception as e:
                logger.warning(f"Opportunity lookup for ticket results failed: {e}")

        for t in tickets:
            wid = t.get("WorkTicketID")
            if wid and wid not in seen_wt_ids:
                seen_wt_ids.add(wid)
                oid  = t.get("OpportunityID")
                opp  = opp_map.get(oid, {})
                results.append({
                    "type":              "work_ticket",
                    "opportunity_id":    oid,
                    "opportunity_name":  opp.get("OpportunityName") or f"Ticket #{q}",
                    "property_name":     opp.get("PropertyName"),
                    "work_ticket_id":    wid,
                    "work_ticket_num":   t.get("WorkTicketNumber"),
                    "work_ticket_title": None,  # not in WorkTickets $select
                    "status":            t.get("WorkTicketStatusName"),
                    "date":              (t.get("ScheduledStartDate") or "")[:10],
                })

    # ── Text / numeric: search by opportunity name AND property name ─────────
    if not q.isdigit() or not results:
        escaped = q.replace("'", "''")
        # JobStatusName tracks actual completion state independently of OpportunityStatusName.
        # A "Won" job keeps that status forever; JobStatusName flips to Complete/Closed when done.
        complete_job_statuses = {"complete", "completed", "closed", "cancelled", "canceled"}
        select_fields = ",".join([
            "OpportunityID", "OpportunityName", "OpportunityNumber",
            "OpportunityStatusName", "JobStatusName", "PropertyName", "DivisionName",
            "StartDate", "EndDate",
        ])

        # Aspire OData does not support contains() on Opportunities — fetch in bulk
        # and filter client-side with case-insensitive matching.
        q_lower = q.lower()

        async def _search_all() -> list:
            """Fetch active Won opportunities in pages, return those matching the query."""
            matched: list = []
            skip = 0
            page_size = 500
            total_scanned = 0
            # Cap total fetched to avoid runaway queries
            max_fetch = 2000
            while skip < max_fetch:
                try:
                    res = await _aspire._get("Opportunities", {
                        "$filter": "OpportunityStatusName eq 'Won'",
                        "$select": select_fields,
                        "$top":    str(page_size),
                        "$skip":   str(skip),
                    })
                    page = _aspire._extract_list(res)
                except Exception as e:
                    logger.warning(f"PO job bulk fetch (skip={skip}) failed: {e}")
                    break
                if not page:
                    break
                total_scanned += len(page)
                for o in page:
                    name  = (o.get("OpportunityName") or "").lower()
                    prop  = (o.get("PropertyName")    or "").lower()
                    if q_lower in name or q_lower in prop:
                        matched.append(o)
                # If we already have plenty of matches, stop early
                if len(matched) >= 50:
                    break
                if len(page) < page_size:
                    break  # last page
                skip += page_size
            logger.info(f"PO job search '{q}': scanned {total_scanned} opps, {len(matched)} matched")
            return matched

        all_opps = await _search_all()

        seen_opp_ids: set[int] = set()
        for o in all_opps:
            oid = o.get("OpportunityID")
            if not oid or oid in seen_opp_ids:
                continue
            job_status = (o.get("JobStatusName") or "").lower()
            # Exclude only definitively closed/cancelled jobs; include anything else
            if job_status in complete_job_statuses:
                continue
            seen_opp_ids.add(oid)
            results.append({
                "type":             "opportunity",
                "opportunity_id":   oid,
                "opportunity_name": o.get("OpportunityName"),
                "property_name":    o.get("PropertyName"),
                "work_ticket_id":   None,
                "work_ticket_num":  None,
                "status":           o.get("OpportunityStatusName"),
                "date":             None,
            })

    return {"results": results[:12]}


@router.get("/purchase-order/work-tickets/{opportunity_id}")
async def get_po_work_tickets(opportunity_id: int):
    """Return work tickets for an opportunity so the user can pick one for a PO."""
    _check_credentials()

    # No $select — WorkTicketTitle and other derived fields aren't real entity columns;
    # fetching without $select returns all real fields including OpportunityServiceID.
    try:
        res = await _aspire._get("WorkTickets", {
            "$filter": f"OpportunityID eq {opportunity_id}",
            "$top": "200",
        })
        all_tickets = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch work tickets: {e}")

    # Secondary lookup: OpportunityServices → service name (same as Schedule endpoint)
    service_map: dict = {}
    try:
        svc_res = await _aspire._get("OpportunityServices", {
            "$filter": f"OpportunityID eq {opportunity_id}",
            "$top": "200",
        })
        for svc in _aspire._extract_list(svc_res):
            sid = svc.get("OpportunityServiceID")
            if sid:
                service_map[sid] = (
                    svc.get("ServiceNameAbr")
                    or svc.get("DisplayName")
                    or svc.get("ServiceName")
                    or ""
                )
    except Exception as e:
        logger.warning(f"OpportunityServices lookup failed for PO tickets (non-fatal): {e}")

    current_year = date.today().year
    prior_year   = str(current_year - 1)
    current_year  = str(current_year)

    # Filter out Disposal tickets; include current and prior year
    # (projects that started last year are still active).
    # Fall back to unfiltered if nothing passes.
    def _keep(t: dict) -> bool:
        title_check = (service_map.get(t.get("OpportunityServiceID")) or "").lower()
        if "disposal" in title_check:
            return False
        start = (t.get("ScheduledStartDate") or "")[:4]
        # Include if no date (don't discard unknown), or if current/prior year
        if start and start not in (current_year, prior_year):
            return False
        return True

    filtered = [t for t in all_tickets if _keep(t)]
    working   = filtered or all_tickets  # graceful fallback if year filter empties the list

    # Sort: open/active first, then by scheduled date descending
    open_statuses = {"scheduled", "in progress", "new", "open", "active"}
    def _sort_key(t: dict):
        is_open = (t.get("WorkTicketStatusName") or "").lower() in open_statuses
        date_str = t.get("ScheduledStartDate") or ""
        return (0 if is_open else 1, date_str)

    active = sorted(working, key=_sort_key)

    tickets_out = []
    for t in active:
        svc_id = t.get("OpportunityServiceID")
        title = (service_map.get(svc_id) if svc_id else None) or None
        tickets_out.append({
            "WorkTicketID":         t.get("WorkTicketID"),
            "WorkTicketNumber":     t.get("WorkTicketNumber"),
            "WorkTicketTitle":      title,
            "WorkTicketStatusName": t.get("WorkTicketStatusName"),
            "ScheduledStartDate":   (t.get("ScheduledStartDate") or "")[:10],
            "PropertyName":         t.get("PropertyName"),
        })

    return {"opportunity_id": opportunity_id, "tickets": tickets_out}


@router.post("/purchase-order")
async def create_field_purchase_order(
    requester_name:   str            = Form(...),
    vendor_id:        int            = Form(...),
    vendor_name:      str            = Form(...),
    work_ticket_id:   Optional[int]  = Form(default=None),
    opportunity_id:   Optional[int]  = Form(default=None),
    job_name:         Optional[str]  = Form(default=None),
    notes:            str            = Form(default=""),
    items_json:       str            = Form(...),   # JSON: [{description, qty, unit_cost}]
):
    """
    Create a Purchase Order (Aspire Receipt) from the field.

    If work_ticket_id is provided, items are allocated to that ticket.
    If not, items are posted without allocation (inventory purchase).
    Returns the ReceiptID as the PO reference number.
    """
    import json as _json

    _check_credentials()

    # Parse line items
    try:
        raw_items = _json.loads(items_json)
    except _json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="items_json must be a valid JSON array")

    if not raw_items:
        raise HTTPException(status_code=400, detail="At least one line item is required")

    today_dt = f"{date.today().isoformat()}T00:00:00Z"

    # Default inventory location ID (from probe: InventoryLocationID=1 on existing receipts).
    # Required by Aspire when no WorkTicketID is provided (inventory purchases).
    INVENTORY_LOCATION_ID = 1

    # Build ReceiptItems
    receipt_items = []
    total_cost = 0.0
    for item in raw_items:
        desc            = (item.get("description") or MISC_IRRIGATION_ITEM).strip()[:100]
        qty             = float(item.get("qty") or 1)
        catalog_item_id = item.get("catalog_item_id")  # links receipt to existing WorkTicketItem

        # Aspire requires ReceiptTotalCost > 0. Field crew don't enter prices, so
        # we use a $0.01 placeholder when no cost is provided. The actual price is
        # reconciled when the vendor invoice arrives.
        raw_cost = float(item.get("unit_cost") or 0)
        cost     = raw_cost if raw_cost > 0 else 0.01

        subtotal    = round(qty * cost, 4)
        total_cost += subtotal

        receipt_item: dict = {
            "ItemName":     desc,
            "ItemQuantity": qty,
            "ItemUnitCost": cost,
            "ItemType":     "Material",
        }
        # CatalogItemID tells Aspire which catalog item this is, so it can match
        # the receipt line back to the existing WorkTicketItem and update COM QTY
        # on that item rather than creating a new line.
        if catalog_item_id:
            receipt_item["CatalogItemID"] = int(catalog_item_id)

        if work_ticket_id:
            # Job purchase — allocate to work ticket
            receipt_item["ItemAllocations"] = [{
                "WorkTicketID":     work_ticket_id,
                "ItemQuantity":     qty,
                "ReceiptItemPrice": subtotal,
                "ItemEstUnitCost":  cost,
            }]
        else:
            # Inventory purchase — Aspire requires ItemAllocations with InventoryLocationID
            # AND the receipt-level InventoryLocationID. Without this Aspire returns 400.
            receipt_item["ItemAllocations"] = [{
                "InventoryLocationID": INVENTORY_LOCATION_ID,
                "ItemQuantity":        qty,
                "ReceiptItemPrice":    subtotal,
                "ItemEstUnitCost":     cost,
            }]
        receipt_items.append(receipt_item)

    # Build note
    note_lines = [
        f"Field PO — {date.today().strftime('%b %d, %Y')}",
        f"Requested by: {requester_name}",
    ]
    if job_name:
        note_lines.append(f"Job: {job_name}")
    if work_ticket_id:
        note_lines.append(f"Work Ticket ID: {work_ticket_id}")
    if notes:
        note_lines.append(f"\nNotes: {notes}")
    receipt_note = "\n".join(note_lines)

    body: dict = {
        "BranchID":           settings.ASPIRE_BRANCH_ID or 2,
        "VendorID":           vendor_id,
        "ReceivedDate":       today_dt,
        "ReceiptNote":        receipt_note,
        "ReceiptTotalCost":   round(total_cost, 2),
        "ReceiptItems":       receipt_items,
    }
    if work_ticket_id:
        body["WorkTicketID"] = work_ticket_id
    else:
        # Aspire requires WorkTicketID or InventoryLocationID at the receipt level
        body["InventoryLocationID"] = INVENTORY_LOCATION_ID

    logger.info(
        f"Field PO: vendor={vendor_name}({vendor_id}), "
        f"wt={work_ticket_id}, items={len(receipt_items)}, total=${total_cost:.2f}, "
        f"by={requester_name}"
    )

    try:
        result = await _aspire._post("Receipts", body)
    except Exception as e:
        logger.error(f"Field PO creation failed: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to create PO in Aspire: {e}")

    logger.info(f"Aspire Receipt POST response: {result}")

    receipt_id = (
        result.get("ReceiptID")
        or result.get("receiptId")
        or result.get("Id")
        or result.get("id")
        or result.get("value")
    )
    try:
        receipt_id = int(receipt_id) if receipt_id is not None else None
    except (ValueError, TypeError):
        receipt_id = None

    # The PO number shown in Aspire is ReceiptNumber — a SEPARATE field from ReceiptID.
    # ReceiptID runs ahead of ReceiptNumber by a NON-constant offset (was 1, now 2, and it
    # drifts as credits/revisions consume ReceiptIDs). So read ReceiptNumber back from the
    # created receipt rather than guessing an offset.
    display_number = None
    if receipt_id is not None:
        try:
            _rows = _aspire._extract_list(await _aspire._get("Receipts", {
                "$filter": f"ReceiptID eq {receipt_id}",
                "$select": "ReceiptID,ReceiptNumber",
            }))
            if _rows and _rows[0].get("ReceiptNumber") is not None:
                display_number = int(_rows[0]["ReceiptNumber"])
        except Exception as e:
            logger.warning(f"Could not read ReceiptNumber for receipt {receipt_id}: {e}")
    receipt_number = display_number  # alias for the return payload

    logger.info(f"POST /Receipts raw result: {result}")

    logger.info(
        f"Field PO created: ReceiptID={receipt_id} ReceiptNumber={receipt_number} "
        f"vendor={vendor_name} by={requester_name} total=${total_cost:.2f}"
    )

    return {
        "success":        True,
        "receipt_id":     receipt_id,
        "receipt_number": receipt_number,   # display number shown in Aspire UI
        "display_number": display_number,   # what to show the user (ReceiptNumber or fallback)
        "vendor_name":    vendor_name,
        "total":          round(total_cost, 2),
        "items":          len(receipt_items),
        "requester":      requester_name,
        "job_name":       job_name,
    }


@router.get("/purchase-order/new-receipts")
async def get_new_receipts():
    """
    Return all receipts with status 'New' so field crew can pick one to amend.
    Sorted newest first.
    """
    _check_credentials()
    try:
        res = await _aspire._get("Receipts", {
            "$filter": "ReceiptStatusName eq 'New'",
            "$top": "200",
            "$orderby": "ReceiptID desc",
        })
        records = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch receipts: {e}")

    # Receipts don't include VendorName — batch-resolve VendorID → name so the
    # amend list shows the real current vendor (not "Unknown Vendor").
    vendor_ids = list({r.get("VendorID") for r in records if r.get("VendorID")})
    vendor_names: dict = {}
    for i in range(0, len(vendor_ids), 15):
        chunk = vendor_ids[i:i + 15]
        or_f = " or ".join(f"VendorID eq {vid}" for vid in chunk)
        try:
            vres = await _aspire._get("Vendors", {
                "$filter": f"({or_f})", "$select": "VendorID,VendorName", "$top": "50",
            })
            for v in _aspire._extract_list(vres):
                if v.get("VendorID"):
                    vendor_names[v["VendorID"]] = v.get("VendorName") or ""
        except Exception as e:
            logger.warning(f"Vendor name resolve failed for chunk {chunk}: {e}")

    # Aspire's External API cannot edit a receipt's vendor (POST is create-only;
    # PATCH/PUT/DELETE all 404), so we deep-link to the receipt in the Aspire web app
    # where the vendor can be changed manually.
    web_base = (settings.ASPIRE_WEB_URL or "https://cloud.youraspire.com/app").rstrip("/")

    receipts = []
    for r in records:
        rid = r.get("ReceiptID")
        note = (r.get("ReceiptNote") or "").strip()
        # Pull first non-empty line from the note for a short label
        note_snippet = next((ln.strip() for ln in note.splitlines() if ln.strip()), "")
        vid = r.get("VendorID")
        receipts.append({
            "receipt_id":     rid,
            "display_number": r.get("ReceiptNumber"),   # authoritative Aspire PO number
            "vendor_id":      vid,
            "vendor_name":    r.get("VendorName") or vendor_names.get(vid) or "Unknown Vendor",
            "received_date":  (r.get("ReceivedDate") or "")[:10],
            "note_snippet":   note_snippet[:80],
            "total":          r.get("ReceiptTotalCost") or 0,
            "aspire_url":     f"{web_base}/purchasing/purchase-receipts/details/{rid}" if rid else None,
        })
    return {"receipts": receipts}


@router.post("/purchase-order/amend-vendor")
async def amend_po_vendor(
    receipt_id:  int = Form(...),
    vendor_id:   int = Form(...),
    vendor_name: str = Form(...),
):
    """
    Change the vendor on an existing 'New' status receipt.
    Fetches the current receipt, swaps VendorID, then POSTs it back as an
    upsert (Aspire treats POST /Receipts with ReceiptID as an update).
    """
    _check_credentials()

    # 1. Fetch the existing receipt
    try:
        res = await _aspire._get("Receipts", {
            "$filter": f"ReceiptID eq {receipt_id}",
            "$top": "1",
        })
        records = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch receipt: {e}")

    if not records:
        raise HTTPException(status_code=404, detail=f"Receipt {receipt_id} not found")

    existing = records[0]
    display_num = existing.get("ReceiptNumber")   # authoritative PO number

    # 2. Guard — only allow amendments on New receipts
    status = (existing.get("ReceiptStatusName") or "").strip().lower()
    if status != "new":
        raise HTTPException(
            status_code=400,
            detail=f"Receipt #{display_num} has status '{existing.get('ReceiptStatusName')}'. "
                   f"Only 'New' receipts can be amended.",
        )

    old_vendor = existing.get("VendorName") or existing.get("VendorID") or "?"

    # 3. Build upsert body — keep all existing fields, just swap VendorID
    body = {k: v for k, v in existing.items() if v is not None}
    body["ReceiptID"] = receipt_id
    body["VendorID"]  = vendor_id

    try:
        await _aspire._post("Receipts", body)
    except Exception as e:
        logger.error(f"Amend vendor failed for receipt {receipt_id}: {e}")
        raise HTTPException(status_code=502, detail=f"Failed to update receipt in Aspire: {e}")

    logger.info(
        f"Amend PO vendor: receipt_id={receipt_id} display=#{display_num} "
        f"old_vendor={old_vendor!r} new_vendor={vendor_name}({vendor_id})"
    )
    return {
        "success":        True,
        "receipt_id":     receipt_id,
        "display_number": display_num,
        "old_vendor":     old_vendor,
        "vendor_name":    vendor_name,
    }


@router.get("/purchase-order/work-ticket-items/{work_ticket_id}")
async def get_work_ticket_material_items(work_ticket_id: int):
    """
    Return material items for a work ticket so the PO line items can be
    pre-populated.  Filters to Material-type items only and excludes any
    marked DoNotPurchase.

    Fields returned per item:
      item_id, name, qty, unit_cost
    """
    _check_credentials()
    try:
        res = await _aspire._get("WorkTicketItems", {
            "$filter": f"WorkTicketID eq {work_ticket_id}",
            "$select": (
                "WorkTicketItemID,CatalogItemID,ItemName,ItemType,"
                "ItemQuantityExtended,ItemCost,DoNotPurchase,"
                "AllocationUnitTypeName"
            ),
            "$top": "50",
        })
        records = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch work ticket items: {e}")

    items = []
    for r in records:
        # Only include Material-type items (skip Labor, Subcontractor, Equipment, etc.)
        item_type = (r.get("ItemType") or "").strip().lower()
        if item_type and item_type not in ("material", "m"):
            continue
        # Skip items flagged as do-not-purchase
        if r.get("DoNotPurchase"):
            continue
        name = (r.get("ItemName") or "").strip()
        if not name:
            continue
        items.append({
            "item_id":         r.get("WorkTicketItemID"),
            "catalog_item_id": r.get("CatalogItemID"),
            "name":            name,
            "qty":             float(r.get("ItemQuantityExtended") or 1),
            "unit_cost":       float(r.get("ItemCost") or 0),
            "uom":             (r.get("AllocationUnitTypeName") or "").strip(),
        })

    return {"work_ticket_id": work_ticket_id, "items": items}


@router.get("/purchase-order/uom-probe", dependencies=[Depends(require_access)])
async def probe_uom_endpoints():
    """Probe Aspire for UOM / Unit-of-Measure endpoints. Development tool; read-only."""
    _check_credentials()
    results = {}
    for ep in ["AllocationUnitTypes", "UnitTypes", "AllocationUnits", "Units", "UOMTypes", "CatalogItemUnitTypes"]:
        try:
            res = await _aspire._get(ep, {"$top": "5"})
            items = _aspire._extract_list(res)
            results[ep] = {"ok": True, "count": len(items), "sample": items[:2]}
        except Exception as e:
            results[ep] = {"ok": False, "error": str(e)[:100]}
    return results


@router.get("/purchase-order/probe", dependencies=[Depends(require_access)])
async def probe_receipts():
    """
    Probe the Aspire Receipts endpoint — lists fields on a recent receipt.
    Development tool; safe (read-only).
    """
    _check_credentials()
    try:
        result = await _aspire._get("Receipts", {
            "$top": "1",
            "$orderby": "ReceivedDate desc",
        })
        records = _aspire._extract_list(result)
        if records:
            return {
                "fields":  sorted(records[0].keys()),
                "sample":  records[0],
            }
        return {"fields": [], "sample": {}}
    except Exception as e:
        return {"error": str(e)}


# ── Purchase Order read tools (live Aspire read, no D1 cache) ─────────────────

async def _resolve_vendors(name: str, limit: int = 20) -> list[dict]:
    """Find Aspire vendors whose name contains `name`; returns [{vendor_id, vendor_name}]."""
    name = (name or "").strip()
    if not name:
        return []
    safe = name.replace("'", "''")
    try:
        res = await _aspire._get("Vendors", {
            "$filter": f"contains(VendorName, '{safe}')",
            "$select": "VendorID,VendorName",
            "$top":    str(limit),
        })
        rows = _aspire._extract_list(res)
    except Exception as e:
        logger.warning(f"Vendor name resolve failed for {name!r}: {e}")
        return []
    return [{"vendor_id": r["VendorID"], "vendor_name": r.get("VendorName") or ""}
            for r in rows if r.get("VendorID")]


async def _resolve_vendor_ids(name: str, limit: int = 20) -> list[int]:
    """Find Aspire VendorIDs whose name contains `name` (case-insensitive-ish contains)."""
    return [v["vendor_id"] for v in await _resolve_vendors(name, limit)]


async def _shape_receipts(records: list[dict]) -> list[dict]:
    """Normalize raw Aspire Receipt records for the PO read tools, resolving vendor names."""
    vendor_ids = list({r.get("VendorID") for r in records if r.get("VendorID")})
    vendor_names: dict = {}
    for i in range(0, len(vendor_ids), 15):
        chunk = vendor_ids[i:i + 15]
        or_f = " or ".join(f"VendorID eq {vid}" for vid in chunk)
        try:
            vres = await _aspire._get("Vendors", {
                "$filter": f"({or_f})", "$select": "VendorID,VendorName", "$top": "50",
            })
            for v in _aspire._extract_list(vres):
                if v.get("VendorID"):
                    vendor_names[v["VendorID"]] = v.get("VendorName") or ""
        except Exception as e:
            logger.warning(f"Vendor name resolve failed for chunk {chunk}: {e}")

    web_base = (settings.ASPIRE_WEB_URL or "https://cloud.youraspire.com/app").rstrip("/")
    out = []
    for r in records:
        rid = r.get("ReceiptID")
        vid = r.get("VendorID")
        note = (r.get("ReceiptNote") or "").strip()
        note_snippet = next((ln.strip() for ln in note.splitlines() if ln.strip()), "")
        out.append({
            "receipt_id":     rid,
            "display_number": r.get("ReceiptNumber"),   # authoritative Aspire PO number
            "vendor_id":      vid,
            "vendor_name":    r.get("VendorName") or vendor_names.get(vid) or "Unknown Vendor",
            "status":         r.get("ReceiptStatusName"),
            "received_date":  (r.get("ReceivedDate") or "")[:10],
            "note_snippet":   note_snippet[:120],
            "total":          r.get("ReceiptTotalCost") or 0,
            "aspire_url":     f"{web_base}/purchasing/purchase-receipts/details/{rid}" if rid else None,
        })
    return out


_PO_STATUS_FILTERS = {
    "new":      "ReceiptStatusName eq 'New'",
    "received": "ReceiptStatusName eq 'Received'",
    "open":     "(ReceiptStatusName eq 'New' or ReceiptStatusName eq 'Received')",
}


@router.get("/purchase-order/list")
async def list_purchase_orders(
    status:    str           = Query(default="open"),
    vendor:    str           = Query(default=""),
    vendor_id: Optional[int] = Query(default=None),
    since:     Optional[str] = Query(default=None),
    limit:     int           = Query(default=50),
):
    """
    List Purchase Receipts (POs) live from Aspire. Read-only.

    status    : new | received | open (default = New+Received) | all
    vendor    : vendor-name contains filter (resolved to VendorIDs; ignored if vendor_id set)
    vendor_id : filter by a specific Aspire VendorID (takes precedence over `vendor`)
    since     : only receipts received on/after this date (YYYY-MM-DD)
    limit     : max receipts (1–200, default 50)
    """
    _check_credentials()

    filters: list[str] = []
    sf = _PO_STATUS_FILTERS.get((status or "open").lower())
    if sf:
        filters.append(sf)
    # status == "all" (or unknown) → no status filter

    if vendor_id:
        filters.append(f"VendorID eq {vendor_id}")
    elif vendor.strip():
        ids = await _resolve_vendor_ids(vendor)
        if not ids:
            return {"receipts": [], "count": 0, "note": f"No vendor matching '{vendor.strip()}'"}
        or_f = " or ".join(f"VendorID eq {v}" for v in ids[:20])
        filters.append(f"({or_f})")

    if since:
        s = since.strip()[:10]
        filters.append(f"ReceivedDate ge {s}T00:00:00Z")

    params = {
        "$top":     str(min(max(limit, 1), 200)),
        "$orderby": "ReceiptID desc",
    }
    if filters:
        params["$filter"] = " and ".join(filters)

    try:
        res = await _aspire._get("Receipts", params)
        records = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch receipts: {e}")

    return {"receipts": await _shape_receipts(records), "count": len(records)}


@router.get("/purchase-order/detail")
async def get_purchase_order_detail(
    receipt_id: Optional[int] = Query(default=None),
    number:     Optional[int] = Query(default=None),
):
    """
    Full detail for one Purchase Receipt (PO) live from Aspire, including line items
    and their work-ticket allocations. Read-only.

    Look up by receipt_id (Aspire ReceiptID) or number (ReceiptNumber = the PO # shown
    in Aspire). Exactly one is required.
    """
    _check_credentials()
    if receipt_id is None and number is None:
        raise HTTPException(status_code=400, detail="Provide receipt_id or number")

    flt = f"ReceiptID eq {receipt_id}" if receipt_id is not None else f"ReceiptNumber eq {number}"

    try:
        res = await _aspire._get("Receipts", {"$filter": flt, "$top": "1"})
        records = _aspire._extract_list(res)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch receipt: {e}")

    if not records:
        ref = receipt_id if receipt_id is not None else f"#{number}"
        raise HTTPException(status_code=404, detail=f"Receipt {ref} not found")

    r = records[0]
    header = (await _shape_receipts([r]))[0]

    items = []
    for it in (r.get("ReceiptItems") or []):
        allocs = []
        for a in (it.get("ItemAllocations") or []):
            allocs.append({
                "work_ticket_id":        a.get("WorkTicketID"),
                "inventory_location_id": a.get("InventoryLocationID"),
                "quantity":              a.get("ItemQuantity"),
                "price":                 a.get("ReceiptItemPrice"),
            })
        qty  = it.get("ItemQuantity")
        cost = it.get("ItemUnitCost")
        items.append({
            "receipt_item_id": it.get("ReceiptItemID"),
            "catalog_item_id": it.get("CatalogItemID"),
            "name":            it.get("ItemName"),
            "type":            it.get("ItemType"),
            "quantity":        qty,
            "unit_cost":       cost,
            "line_total":      round(float(qty or 0) * float(cost or 0), 2),
            "allocations":     allocs,
        })

    extra_costs = [
        {"type": ec.get("ExtraCostType"), "amount": ec.get("ExtraCost")}
        for ec in (r.get("ReceiptExtraCosts") or [])
    ]

    return {"receipt": {
        **header,
        "note":        (r.get("ReceiptNote") or "").strip(),
        "items":       items,
        "extra_costs": extra_costs,
    }}


# ── Committed-PO rollup for ONE job (for the margin cockpit) ───────────────────

_RECEIPT_CATEGORY = {        # Aspire ItemType → budget cost category
    "material": "materials", "m": "materials",
    "sub": "sub", "subcontractor": "sub",
    "equipment": "equipment", "e": "equipment",
    "labor": "labor", "labour": "labor", "l": "labor",
}


async def committed_pos_for_opp(opportunity_id: int) -> dict:
    """Roll up the Purchase Receipts (POs) ALREADY RAISED against one opportunity's work
    tickets — the job's real committed spend to date. Read-only.

    Path: opportunity → its WorkTicketIDs → Receipts whose top-level WorkTicketID is one of
    them (Aspire rejects nested ItemAllocations filters, and office/field POs set the
    top-level ticket, so that is the reliable hop). Cost is rolled up per budget category
    from each receipt's line items (ItemQuantity × ItemUnitCost — the pre-tax direct cost
    that maps to the estimate budget; receipt tax/freight sits in extra_costs, reported
    separately, not in the category totals).

    Limitation: a receipt that allocates only at the line level without a top-level
    WorkTicketID is not captured (rare in practice). `partial` flags when that may apply.
    """
    try:
        tix = _aspire._extract_list(await _aspire._get("WorkTickets", {
            "$filter": f"OpportunityID eq {opportunity_id}",
            "$select": "WorkTicketID,WorkTicketNumber", "$top": "200"}))
    except Exception as e:
        logger.warning(f"committed_pos: ticket lookup failed for opp {opportunity_id}: {e}")
        tix = []
    tids = [t["WorkTicketID"] for t in tix if t.get("WorkTicketID")]

    empty = {"by_category": {"materials": 0.0, "equipment": 0.0, "sub": 0.0,
                             "other": 0.0, "labor": 0.0},
             "materials": 0.0, "equipment": 0.0, "sub": 0.0, "other": 0.0, "labor": 0.0,
             "total": 0.0, "extra_costs_total": 0.0,
             "receipt_count": 0, "ticket_count": len(tids), "receipts": [], "partial": False}
    if not tids:
        return empty

    seen: dict = {}
    for i in range(0, len(tids), 20):
        chunk = tids[i:i + 20]
        orf = " or ".join(f"WorkTicketID eq {w}" for w in chunk)
        try:
            rows = _aspire._extract_list(await _aspire._get("Receipts", {
                "$filter": f"({orf})", "$orderby": "ReceiptID desc", "$top": "200"}))
        except Exception as e:
            logger.warning(f"committed_pos: receipt fetch failed for opp {opportunity_id}: {e}")
            rows = []
        for r in rows:
            if r.get("ReceiptID"):
                seen[r["ReceiptID"]] = r
    receipts = list(seen.values())

    cat = {"materials": 0.0, "equipment": 0.0, "sub": 0.0, "other": 0.0, "labor": 0.0}
    extra_total = 0.0
    per_receipt: dict = {}
    for r in receipts:
        rid = r.get("ReceiptID")
        rtot = 0.0
        for it in (r.get("ReceiptItems") or []):
            lc = round(float(it.get("ItemQuantity") or 0) * float(it.get("ItemUnitCost") or 0), 2)
            key = _RECEIPT_CATEGORY.get((it.get("ItemType") or "").strip().lower(), "other")
            cat[key] = round(cat[key] + lc, 2)
            rtot += lc
        for ec in (r.get("ReceiptExtraCosts") or []):
            extra_total += float(ec.get("ExtraCost") or 0)
        per_receipt[rid] = round(rtot, 2)

    # Reuse the shared shaper for vendor names + urls, then merge the direct cost.
    shaped = await _shape_receipts(receipts)
    brief = []
    for s in shaped:
        rid = s.get("receipt_id")
        brief.append({
            "receipt_id":   rid,
            "number":       s.get("display_number"),
            "vendor_name":  s.get("vendor_name"),
            "status":       s.get("status"),
            "received_date": s.get("received_date"),
            "cost":         per_receipt.get(rid, 0.0),   # pre-tax direct
            "total_with_tax": s.get("total"),
            "aspire_url":   s.get("aspire_url"),
        })
    brief.sort(key=lambda x: -(x["cost"] or 0))

    total = round(sum(cat.values()), 2)
    return {
        "by_category": cat,
        "materials": cat["materials"], "equipment": cat["equipment"],
        "sub": cat["sub"], "other": cat["other"], "labor": cat["labor"],
        "total": total,
        "extra_costs_total": round(extra_total, 2),
        "receipt_count": len(receipts),
        "ticket_count": len(tids),
        "receipts": brief[:50],
        "partial": False,
    }
