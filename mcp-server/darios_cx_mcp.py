"""
Darios CX — a local MCP server for Claude Desktop.

Turns the portal into tools Claude can use so you can say "review the client emails
that are due and help me send them." Claude reads the worklist, drafts each email,
and sends only the ones you approve.

It talks to the portal's existing HTTP API (no database access of its own):
  - GET  /construction/cx/action-review          → what's due (the worklist)
  - GET  /customer/search                          → find a customer (company or contact)
  - GET  /customer/{id}/360 | /customer/contact/{id}/360  → one customer's full picture
  - POST /construction/cx/project/{opp}/render     → draft an email (no send)
  - POST /construction/cx/project/{opp}/send       → SEND an email (gated)
  - POST /construction/cx/skip                     → dismiss an action as not necessary

Two ways to run it (see README.md):
  - LOCAL (stdio, default): Claude Code / Desktop on one PC, identity from DARIOS_ACT_AS.
  - HOSTED (MCP_TRANSPORT=http): a Claude Team custom connector on Railway. Each person
    signs in with their Darios portal login (oauth_provider.py) and acts as themselves.

Config via env vars:
  DARIOS_API       base URL (default: the production backend)
  DARIOS_API_KEY   the backend SERVICE_API_KEY, sent as X-API-Key
  DARIOS_ACT_AS    local mode only: the rep this connector acts as
  MCP_TRANSPORT    'http' to host it; MCP_PUBLIC_URL (its https URL), MCP_SIGNING_KEY
                   (random secret, 32+ chars) and PORT are then required
"""
import os
from typing import Optional

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.fastmcp import FastMCP, Image

API = os.environ.get("DARIOS_API", "https://ap-automation-production.up.railway.app").rstrip("/")
KEY = os.environ.get("DARIOS_API_KEY", "")
# Identity this connector acts as (a rep's email or user id). On Claude Team this is set per rep
# so "my tasks / my worklist" resolve to that person; with the service key it is sent as the
# X-Act-As-User header. Leave unset for the generic service principal.
ACT_AS = os.environ.get("DARIOS_ACT_AS", "").strip()
TIMEOUT = 120.0
HOSTED = os.environ.get("MCP_TRANSPORT", "stdio").lower() == "http"

if HOSTED:
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
    from oauth_provider import SCOPE, DariosOAuthProvider

    PUBLIC_URL = os.environ["MCP_PUBLIC_URL"].rstrip("/")
    _oauth = DariosOAuthProvider(os.environ["MCP_SIGNING_KEY"], API, PUBLIC_URL)
    mcp = FastMCP(
        "Darios CX",
        host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
        stateless_http=True,
        auth_server_provider=_oauth,
        auth=AuthSettings(
            issuer_url=PUBLIC_URL,
            resource_server_url=f"{PUBLIC_URL}/mcp",
            validate_token_resource=False,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            revocation_options=RevocationOptions(enabled=True),
        ),
    )
    mcp.custom_route("/login", methods=["GET", "POST"])(_oauth.login_page)
else:
    mcp = FastMCP("Darios CX")


def _headers() -> dict:
    h: dict = {}
    if KEY:
        h["X-API-Key"] = KEY
    if HOSTED:
        # Hosted: ALWAYS the signed-in person — never fall back to a shared identity.
        tok = get_access_token()
        if not tok or not tok.subject:
            raise RuntimeError("Not signed in to Darios")
        h["X-Act-As-User"] = tok.subject
    elif ACT_AS:
        h["X-Act-As-User"] = ACT_AS
    return h


async def _get(path: str, params: dict | None = None):
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get(f"{API}{path}", params=params, headers=_headers())
        r.raise_for_status()
        return r.json()


async def _post(path: str, body: dict):
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.post(f"{API}{path}", json=body, headers=_headers())
        r.raise_for_status()
        return r.json()


async def _patch(path: str, body: dict):
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.patch(f"{API}{path}", json=body, headers=_headers())
        r.raise_for_status()
        return r.json()


async def _post_form(path: str, fields: dict):
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.post(f"{API}{path}", data={k: str(v) for k, v in fields.items() if v is not None},
                         headers=_headers())
        r.raise_for_status()
        return r.json()


async def _put(path: str, body: dict):
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.put(f"{API}{path}", json=body, headers=_headers())
        r.raise_for_status()
        return r.json()


async def _delete(path: str):
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.delete(f"{API}{path}", headers=_headers())
        r.raise_for_status()
        return r.json()


# ── Read tools (safe) ──────────────────────────────────────────────────────────

@mcp.tool()
async def list_due_actions() -> dict:
    """List every client-communication action currently due across construction jobs,
    prioritised overdue → due → soon. Start here. Each item has: opportunity_id, the
    job/property, the action (e.g. 'Send welcome email'), its severity, the suggested
    template_key, and when that template was last sent. Several jobs on the same
    property are separate items — group them by property when presenting to the user."""
    return await _get("/construction/cx/action-review")


@mcp.tool()
async def search_customers(query: str) -> dict:
    """Find a customer by name. Returns `results`, each {kind: 'company'|'contact', id,
    name, sub}. Use the id + kind with get_customer_360."""
    return await _get("/customer/search", {"q": query})


@mcp.tool()
async def get_customer_360(kind: str, id: int) -> dict:
    """The full picture of one customer: contacts, properties, every job across all
    divisions, and the portal activity attached (stage, schedule, prep, PHA, comms) plus
    an activity timeline. `kind` is 'company' or 'contact'; `id` is from search_customers."""
    path = f"/customer/contact/{id}/360" if kind == "contact" else f"/customer/{id}/360"
    return await _get(path)


@mcp.tool()
async def list_purchase_orders(
    status: str = "open",
    vendor: str = "",
    vendor_id: int | None = None,
    since: str | None = None,
    limit: int = 50,
) -> dict:
    """List Purchase Orders (Aspire Purchase Receipts) live from Aspire. Read-only.

    Each receipt returns: receipt_id, display_number (the PO # shown in Aspire),
    vendor_id, vendor_name, status, received_date, note_snippet, total, and aspire_url
    (deep link to the receipt in the Aspire web app).

    Args:
      status: 'open' (default, = New + Received), 'new', 'received', or 'all'.
      vendor: filter by vendor name (contains match); ignored if vendor_id is given.
      vendor_id: filter by a specific Aspire VendorID.
      since: only receipts received on/after this date, 'YYYY-MM-DD'.
      limit: max receipts to return (1–200, default 50).

    Use display_number or receipt_id with get_purchase_order to see line items.
    """
    params: dict = {"status": status, "limit": limit}
    if vendor:
        params["vendor"] = vendor
    if vendor_id is not None:
        params["vendor_id"] = vendor_id
    if since:
        params["since"] = since
    return await _get("/aspire/field/purchase-order/list", params)


@mcp.tool()
async def get_purchase_order(number: int | None = None, receipt_id: int | None = None) -> dict:
    """Full detail for one Purchase Order (Aspire Purchase Receipt) live from Aspire,
    including every line item (name, type, quantity, unit_cost, line_total, and its
    work-ticket / inventory allocations) plus any extra costs (tax, freight) and the note.
    Read-only.

    Look it up by `number` (the PO number shown in Aspire = ReceiptNumber) or by
    `receipt_id` (the internal Aspire ReceiptID from list_purchase_orders). Pass exactly one.
    """
    params: dict = {}
    if receipt_id is not None:
        params["receipt_id"] = receipt_id
    elif number is not None:
        params["number"] = number
    return await _get("/aspire/field/purchase-order/detail", params)


@mcp.tool()
async def get_job_margin(opportunity_id: int) -> dict:
    """Margin cockpit for ONE construction job — shows where the margin goes. Read-only.

    Returns, for the given opportunity:
      - revenue.contract (won contract, else estimate price) + basis
      - budget: estimated cost by category (labor, materials, equipment, subcontractor,
        other, overhead), total cost, gross margin $ and %, budgeted labor hours
      - labor: implied labor rate (est labor cost / est hours), estimated vs SCHEDULED
        hours (from the construction board), the hours variance, committed labor cost,
        and the labor cost variance (positive = over-budget = margin erosion)
      - actual: Aspire job-to-date cost, earned revenue, gross margin %
      - committed: Purchase Receipts (POs) ALREADY RAISED against this job's work tickets —
        real spend to date by category (materials/equipment/sub/other), direct_total,
        receipt_count, and the receipts themselves (vendor, number, cost). extra_costs_total
        is receipt tax/freight (kept out of the category totals)
      - projection.schedule_adjusted_margin: budgeted margin moved by the cost of labor
        booked above/below the estimate — the mid-job margin if labor tracks the schedule
      - projection.committed_adjusted_margin: labour at the scheduled cost + each non-labour
        category at the higher of committed-so-far or budget (reflects POs already placed)
      - service_lines: per-service cost / price / margin %
      - assumptions: how the numbers are derived

    Use this to answer "where is the margin on job X going?", to spot labor over/under-
    scheduling, or to brief a PM. Render it as a margin waterfall (revenue -> minus each
    cost category -> margin) when the user wants a visual. Get opportunity_id from
    list_estimates / search, or the construction tools.
    """
    return await _get(f"/construction/schedule/job-margin/{opportunity_id}")


@mcp.tool()
async def plan_job_margin(
    opportunity_id: int,
    materials: Optional[list[dict]] = None,
    labor_hours: Optional[float] = None,
    labor_days: Optional[float] = None,
    labor_crew: Optional[float] = None,
    hours_per_day: Optional[float] = None,
    equipment_cost: Optional[float] = None,
    sub_cost: Optional[float] = None,
    other_cost: Optional[float] = None,
    notes: Optional[str] = None,
) -> dict:
    """What-if margin planner for ONE construction job — model purchasing + labour decisions and
    see where the margin lands, BEFORE anything is bought. Read-only: nothing is written to Aspire.

    This is the planning layer on top of get_job_margin. The PM describes the plan; you pass it in:
      - materials: list of planned purchases, each a dict {description, vendor, qty, unit_cost}
        (or {description, vendor, amount} for a lump sum). These are ADDITIONAL buys layered on top
        of POs already raised — the response's committed block + plan.materials.committed/
        planned_additional/remaining_budget show committed-so-far vs what's left of the material
        budget, and a per-vendor breakdown shows where the spend goes. Once you turn a line into a
        real PO with raise_purchase_order, re-send that line with "raised": true and its "receipt_id"
        so it stays visible but is counted via committed (not double-counted as planned).
      - labour (any one): labor_hours (direct), OR labor_days + labor_crew (+ hours_per_day, default
        the board's day length) to model "run N crew for D days". If you give neither, it uses the
        job's current board schedule, else the estimate.
      - equipment_cost / sub_cost / other_cost: optional overrides; each category not supplied falls
        back to the estimate budget, so a partial plan (e.g. just materials) still projects a full margin.
      - notes: free-text scenario label to echo back.

    Returns budget (estimate) vs committed (raised POs) vs plan (your decisions) vs projected GROSS
    margin $ and %, projected net profit, and vs_budget deltas (margin, material, labour). Projected
    materials = committed + your planned additions; equipment/sub/other use your override if given,
    else the higher of committed-so-far or budget. Use it to answer "I've already committed $18k of
    materials — if I buy $5k more from Amrize and run 3 crew for 5 days, where does the margin go?"
    Render the before/after as a waterfall or a budget-vs-plan comparison. Get opportunity_id from
    list_estimates / search / the construction tools; drill into the raised POs with get_purchase_order.
    """
    body: dict = {"materials": materials or []}
    for k, v in (
        ("labor_hours", labor_hours), ("labor_days", labor_days), ("labor_crew", labor_crew),
        ("hours_per_day", hours_per_day), ("equipment_cost", equipment_cost),
        ("sub_cost", sub_cost), ("other_cost", other_cost), ("notes", notes),
    ):
        if v is not None:
            body[k] = v
    return await _post(f"/construction/schedule/job-margin/{opportunity_id}/plan", body)


@mcp.tool()
async def raise_purchase_order(
    opportunity_id: int,
    lines: list[dict],
    vendor: Optional[str] = None,
    vendor_id: Optional[int] = None,
    work_ticket_id: Optional[int] = None,
    notes: Optional[str] = None,
    requester_name: Optional[str] = None,
    confirm: bool = False,
) -> dict:
    """Lock in a planned material line as a REAL Purchase Order in Aspire — the write that turns a
    what-if (plan_job_margin) into committed spend. This WRITES to Aspire, so it is two-step and you
    MUST confirm with the user first.

    Args:
      - lines: the PO line items, each {description, qty, unit_cost, catalog_item_id?}. Use the same
        descriptions/costs from the plan the user approved. catalog_item_id (optional) links the line
        back to the estimate's work-ticket item in Aspire — include it when you have it.
      - vendor: vendor NAME (resolved against Aspire), or vendor_id for an exact Aspire VendorID.
      - work_ticket_id: which of the job's work tickets to allocate the PO to.
      - notes / requester_name: optional; requester defaults to the margin cockpit.
      - confirm: leave FALSE first.

    How to use it (do NOT skip the preview):
      1. Call with confirm=false. The response status tells you what to do next:
         • "needs_vendor"  → show the candidates and ask which vendor (resend with vendor_id), or get
           an exact name. Never guess the vendor.
         • "needs_work_ticket" → show the job's tickets and ask which one (resend with work_ticket_id).
         • "preview" → show the user would_create (vendor, work ticket, line items, total) and ask
           for an explicit yes.
      2. Only after the user says yes, call again with the SAME args plus confirm=true. The response
         status "created" returns the ReceiptID / PO number.
      3. After it's created, re-run plan_job_margin with that line marked "raised": true and its
         "receipt_id" so the margin counts it via committed (not twice).

    A raised PO is a 'New' receipt in Aspire — reversible (void/delete) until the vendor invoice is
    received. Never pass confirm=true without the user's explicit go-ahead on the preview."""
    body: dict = {"lines": lines, "confirm": bool(confirm)}
    for k, v in (("vendor", vendor), ("vendor_id", vendor_id),
                 ("work_ticket_id", work_ticket_id), ("notes", notes),
                 ("requester_name", requester_name)):
        if v is not None:
            body[k] = v
    return await _post(f"/construction/schedule/job-margin/{opportunity_id}/raise-po", body)


@mcp.tool()
async def list_fading_jobs(
    fade_threshold: float = 5,
    min_risk_dollars: float = 500,
    labour_overrun: float = 10,
    min_complete: float = 10,
    min_contract: float = 0,
) -> dict:
    """Portfolio margin-fade scan — which construction jobs are LOSING margin, worst first. Read-only.

    Scans every in-production construction job (Aspire status Won, not yet complete) in one pass and
    ranks them by gross-margin $ at risk. Use it to answer "which jobs are bleeding margin?", for a
    PM's Monday review, or to find where to spend attention. Two header-level fade signals:
      - actuals lagging: actual GM% below budget, flagged at >= fade_threshold points OR >= min_risk_dollars
        of erosion (so a big job fading just under the point threshold still surfaces)
      - labour over-running: actual labour hours above the estimate by >= labour_overrun %

    Tunables (sensible defaults): fade_threshold (pts), min_risk_dollars ($), labour_overrun (%),
    min_complete (ignore jobs below this % complete — no real actuals yet), min_contract ($ floor to
    hide tiny quick-ticket jobs, 0 = off).

    Returns every active job ranked worst-first, each with budget vs actual GM%, % complete, contract,
    margin_at_risk, labour hours est/actual, a `fading` flag and human-readable `drivers`; plus a
    summary (active_count, fading_count, total_margin_at_risk). For the full picture on any one job —
    committed POs, board schedule, what-if, lock-in — follow up with get_job_margin / plan_job_margin /
    raise_purchase_order on its opportunity_id."""
    from urllib.parse import urlencode
    qs = urlencode({"fade_threshold": fade_threshold, "min_risk_dollars": min_risk_dollars,
                    "labour_overrun": labour_overrun, "min_complete": min_complete,
                    "min_contract": min_contract})
    return await _get(f"/construction/schedule/margin-portfolio?{qs}")


@mcp.tool()
async def send_margin_digest(
    to: str,
    fade_threshold: float = 5,
    min_risk_dollars: float = 500,
    labour_overrun: float = 10,
    min_complete: float = 10,
    min_contract: float = 0,
) -> dict:
    """EMAIL the construction margin-fade digest to `to` (a real internal email from the company mailbox).

    Only call this when the user has asked to send the digest. It runs the same scan as list_fading_jobs,
    renders it as the weekly digest (summary + a ranked table of fading jobs with drivers and Aspire
    links) and sends it. `to` is one or more comma-separated email addresses. Confirm the recipient
    with the user before calling. Returns {sent, to, from, subject, fading_count, total_margin_at_risk}.
    The same tunables as list_fading_jobs are accepted."""
    from urllib.parse import urlencode
    qs = urlencode({"to": to, "fade_threshold": fade_threshold, "min_risk_dollars": min_risk_dollars,
                    "labour_overrun": labour_overrun, "min_complete": min_complete,
                    "min_contract": min_contract})
    return await _post(f"/construction/schedule/margin-digest?{qs}", {})


@mcp.tool()
async def get_month_financials(month: Optional[str] = None) -> dict:
    """All-divisions revenue for a month: expected (budgeted) vs earned-to-date, total AND
    by division (maintenance / construction / snow / irrigation). `month` = 'YYYY-MM'
    (default current month). Rolls up every work ticket, so it answers 'what's our expected
    earned revenue this month' and 'how is maintenance vs construction tracking'. Earned is
    partial mid-month (rises as tickets complete)."""
    return await _get("/spine/month-financials" + (f"?month={month}" if month else ""))


@mcp.tool()
async def get_time_efficiency(start: Optional[str] = None, end: Optional[str] = None,
                              approved: bool = False) -> dict:
    """Billable hours by department from Aspire crew labor (WorkTicketTimes). Department = each
    entry's SERVICE TYPE — the same division Aspire's own time-entry grid shows per line (it follows
    the service, so irrigation on a maintenance property lands in Irrigation & Lighting, and the
    monthly drive/overhead ticket lands in 'Indirect/Overhead', which is non-billable). `start`/`end`
    are 'YYYY-MM-DD' inclusive; omit both for last week (Sun–Sat, matching Aspire's week). Counts ALL
    time entries by default (matching an Aspire grid export); pass approved=True for approved-only.
    Returns by_department, direct vs indirect hours, OT, approved_hours, and billable_pct (direct ÷
    total). Answers 'what were our billable hours by department last week'."""
    params = {}
    if start: params["start"] = start
    if end:   params["end"] = end
    if approved: params["approved"] = "true"
    return await _get("/time/efficiency", params or None)


@mcp.tool()
async def get_carryover_tickets(month: str) -> dict:
    """Carry-over revenue: work tickets SCHEDULED in `month` (YYYY-MM) but NOT completed that month —
    the revenue that spills into later months. Use it to answer 'how much of this month's revenue came
    from last month's jobs' (pass last month) or to see what scheduled work slipped past its month.

    Each ticket returns: work_ticket #, property, division, service, status, scheduled/completed dates,
    revenue (total), earned_to_date (Aspire's own earned figure), estimated_hours, hours_by_month (actual
    crew hours split by the calendar month each entry was logged), and earned_after_scheduled_month — the
    revenue recognised AFTER the scheduled month. Also totals + a by_division breakdown.

    Earned-split rule: earned_after_scheduled_month = Aspire EarnedRevenue-to-date −
    revenue×min(1, hours-logged-through-month-end ÷ estimated_hours). The month carve-out uses logged
    hours, but the total always reconciles to Aspire's own earned number. Overhead/zero-revenue tickets
    are excluded."""
    return await _get(f"/time/carryover-tickets?month={month}")


@mcp.tool()
async def get_service_hours(property: Optional[str] = None, property_id: Optional[int] = None,
                            year: Optional[int] = None, start: Optional[str] = None,
                            end: Optional[str] = None, service_contains: str = "") -> dict:
    """Actual-vs-ESTIMATED labor hours (and revenue) for a property's service work tickets, optionally
    narrowed to one service and a time period. Use for 'how are we tracking time vs estimate on
    <property>'s maintenance contract', 'how many hours did the <property> <service> take [in <year>]',
    'what did we bill for <property> <service>', or totals of any recurring service at a site.
    `property` is a name to resolve (e.g. 'Mission Flats') — if it matches more than one property the
    tool returns the candidates (resolved=False) so you can re-call with `property_id`. Period: pass
    `year` (e.g. 2025) OR `start`/`end` ('YYYY-MM-DD'); omit both for all years. `service_contains` is a
    case-insensitive substring of the service name (e.g. 'blowout', 'irrigation', 'maintenance'); leave
    blank for every service. Returns tickets_matched; total_hours_est, total_hours_act, total_variance
    (actual − estimate; positive = OVER) and variance_pct; total_revenue; a by_service breakdown (each
    with est/act/variance); and the ticket list (each ticket has hours_est, hours_act, variance).
    hours_act is Aspire's booked actual hours; wtt_hours re-sums the time entries as a cross-check."""
    params: dict = {}
    if property:          params["property_query"]   = property
    if property_id:       params["property_id"]      = property_id
    if year:              params["year"]             = year
    if start:             params["start"]            = start
    if end:               params["end"]              = end
    if service_contains:  params["service_contains"] = service_contains
    return await _get("/time/service-hours", params or None)


@mcp.tool()
async def get_maintenance_summary(year: Optional[int] = None, start: Optional[str] = None,
                                  end: Optional[str] = None, service_contains: str = "maintenance",
                                  division_contains: Optional[str] = None,
                                  sort: str = "variance_pct", limit: int = 200) -> dict:
    """Book-wide actual-vs-estimated summary across EVERY maintenance contract — answers 'how are our
    maintenance contracts tracking on time vs estimate' and 'which contracts are most over'. Aggregates
    work-ticket HoursEst/HoursAct by opportunity (the contract) for the period and ranks them. Period:
    `year` (default current year) OR `start`/`end` ('YYYY-MM-DD'). `service_contains` defines the
    contract work (default 'maintenance'; change it to summarize another recurring service book-wide).
    `division_contains` optionally limits to e.g. 'commercial' or 'residential'. `sort` = 'variance_pct'
    (default, most over estimate first), 'variance' (most over by hours), or 'hours_act'. Returns a
    totals block (hours_est, hours_act, variance, variance_pct, revenue) and a ranked `contracts` list,
    each with opportunity, property, division, tickets, hours_est, hours_act, variance, variance_pct,
    revenue. For a single site's detail use get_service_hours instead."""
    params: dict = {}
    if year:              params["year"]              = year
    if start:             params["start"]             = start
    if end:               params["end"]               = end
    if service_contains:  params["service_contains"]  = service_contains
    if division_contains: params["division_contains"] = division_contains
    if sort:              params["sort"]              = sort
    if limit:             params["limit"]             = limit
    return await _get("/time/maintenance-summary", params or None)


@mcp.tool()
async def list_estimates(division: Optional[str] = None, status: Optional[str] = None,
                         query: Optional[str] = None, year: Optional[int] = None, limit: int = 100) -> dict:
    """List/filter Aspire estimates with their header totals (price, gross-margin %, labor hours).
    Use to review a batch or find estimates to compare. `division` is a name substring (e.g. 'Snow',
    'Construction', 'Maintenance'; blank = all). `status` is one or more exact Aspire statuses,
    comma-separated (e.g. 'Reviewed,Estimated'). `query` matches the opportunity or property name.
    `year` limits to estimates created that calendar year. Each result has opportunity_id (use it
    with get_estimate / compare_estimates), name, number, division, status, property, sales_rep,
    created/start dates, price, gross_margin_pct, labor_hours, and an aspire_url."""
    params: dict = {}
    if division: params["division"] = division
    if status:   params["status"]   = status
    if query:    params["query"]    = query
    if year:     params["year"]     = year
    if limit:    params["limit"]    = limit
    return await _get("/estimates", params or None)


@mcp.tool()
async def get_estimate(opportunity_id: int) -> dict:
    """Full detail of one Aspire estimate: header totals (estimate price, cost, gross-margin $/%,
    net-profit $/%, labor hours, and cost by category — labor/material/equipment/sub/other/overhead),
    the matching actuals once the job runs, and the service-LINE breakdown (each line's hours, cost,
    price, margin %). Includes an aspire_url to open the estimate. Answers 'break down estimate X'."""
    return await _get(f"/estimates/{opportunity_id}")


@mcp.tool()
async def compare_estimates(a: int, b: int) -> dict:
    """Compare two Aspire estimates side by side (Darios builds a separate opportunity per option/
    revision, so pass the two opportunity_ids). Returns both estimates' header totals, the b−a
    DELTAS (price, cost, gross margin $/%, net profit, labor hours, and each cost category; positive
    = the second is higher), and a line-by-line comparison matched on service name (with only_in
    flagging a line present in just one). Use for 'compare these two revisions for [client]' or a
    year-over-year maintenance comparison (last year's vs this year's opportunity)."""
    return await _get("/estimates/compare", {"a": a, "b": b})


@mcp.tool()
async def record_items(items: list[dict], customer_key: Optional[str] = None,
                       email_receipt: bool = True) -> dict:
    """Record MULTIPLE notes/tasks in ONE call and get back exactly what was written, plus an email
    receipt to the user. Use this whenever they ask to log more than one thing at once, so nothing is
    missed. Each entry in `items` is an object: a TASK = {"kind":"task","title":"...","assignee":
    "<name>" or "assignee_user_id":<id>,"due_date":"YYYY-MM-DD","detail":"..."}; a NOTE = {"kind":
    "note","type":"note|call|meeting|email|site_visit","body":"...","next_action_date":"YYYY-MM-DD"}.
    Put "customer_key" on each item, or pass a top-level `customer_key` that applies to all. Returns
    created[] (what was actually recorded, with ids), skipped[] (anything that could NOT be recorded
    — re-check these with the user), count, and receipt_emailed. ALWAYS read created[] back to the
    user so they can confirm every item landed; call out anything in skipped[]."""
    body: dict = {"items": items, "email_receipt": email_receipt}
    if customer_key:
        body["customer_key"] = customer_key
    return await _post("/sales/capture", body)


@mcp.tool()
async def search_ticket_notes(query: str = "", service_contains: str = "",
                              property: Optional[str] = None, property_id: Optional[int] = None,
                              year: Optional[int] = None, start: Optional[str] = None,
                              end: Optional[str] = None, include_empty_notes: bool = False,
                              limit: int = 300) -> dict:
    """Search/review Aspire work tickets (any service/division) and their Notes — for loose ends,
    follow-ups, or anything crews recorded. `query` is case-insensitive free text matched in the note
    body. Narrow with `service_contains` (service name, e.g. 'blowout', 'irrigation', 'maintenance'),
    a `property` name (or `property_id`; an ambiguous name returns candidates with resolved=False),
    and a period (`year`, or `start`/`end` 'YYYY-MM-DD'). Must pass at least one filter so the search
    stays bounded. By default only tickets that HAVE a note are returned — pass include_empty_notes=
    True for a FULL review of every matching ticket (commercial site tickets often have no note, so
    use this to avoid missing them). Returns tickets_returned, tickets_with_notes, a by_division
    breakdown, and a list of {work_ticket, property, service, division, scheduled, completed, status,
    hours_act, has_note, notes}. Examples: review ALL irrigation blowouts this year across both
    divisions → service_contains='blowout', year=2026, include_empty_notes=True; find tickets
    mentioning a broken part → query='broken'."""
    params: dict = {}
    if query:               params["query"]               = query
    if service_contains:    params["service_contains"]    = service_contains
    if property:            params["property_query"]      = property
    if property_id:         params["property_id"]         = property_id
    if year:                params["year"]                = year
    if start:               params["start"]               = start
    if end:                 params["end"]                 = end
    if include_empty_notes: params["include_empty_notes"] = "true"
    if limit:               params["limit"]               = limit
    return await _get("/time/ticket-notes", params or None)


@mcp.tool()
async def get_work_tickets(
    opportunity_id: Optional[int] = None,
    opportunity_number: Optional[int] = None,
) -> dict:
    """Work tickets (site visits) for one job, from Aspire: each ticket's status,
    scheduled/complete dates, crew leader, estimated vs actual hours and cost, visit notes and
    photos — plus roll-up totals. Answers 'what's the status of job X', 'how many hours have we
    logged', 'what did the crew note on the last visit'.

    Pass EXACTLY ONE of:
      - opportunity_number: the job number a user reads off Aspire or asks about (e.g. 1518).
        SAFE default when someone gives you a job number — it resolves the number to the real
        internal id first, so you never pull the wrong job. The reply echoes
        `resolved_opportunity_id` + `opportunity` (name/property/billing). If the number maps to
        several jobs you get `ambiguous: true` + `candidates` (pick an opportunity_id).
      - opportunity_id: Aspire's INTERNAL OpportunityID (from list_due_actions, get_customer_360,
        etc.). Only use this when you have the true internal id — a job NUMBER passed here returns
        a different job (or nothing), because number ≠ id.
    """
    if (opportunity_id is None) == (opportunity_number is None):
        return {"error": "Pass exactly one of opportunity_number (what users see) or "
                         "opportunity_id (the internal id from get_customer_360 etc.)."}
    if opportunity_number is not None:
        return await _get(f"/customer/opportunity-by-number/{opportunity_number}/tickets")
    return await _get(f"/customer/opportunity/{opportunity_id}/tickets")


@mcp.tool()
async def get_ticket_photos(
    work_ticket_id: Optional[int] = None,
    ticket_number: Optional[int] = None,
    images_only: bool = True,
) -> dict:
    """Photos (and docs) crew attached to an Aspire work ticket in the field. Returns `count`
    and `photos`, each with attachment_id, file_name, is_image, type_name, date_uploaded,
    lat/lon (geotag if the photo carried one), show_customer / expose_to_crew flags, and
    work_ticket_visit_id. Metadata only — to see an image, call view_ticket_photo with its
    attachment_id. Set images_only=False to include non-image attachments (PDFs, docs). These
    are the crew's Aspire-app photos (separate from portal-uploaded job photos).

    Pass EXACTLY ONE of:
      - ticket_number: the ticket number a user reads off Aspire or asks about (e.g. 21902).
        This is the SAFE default when someone gives you a ticket number — it resolves the
        number to the real internal id first, so you never fetch the wrong ticket's photos.
        The reply echoes `resolved_work_ticket_id` and `opportunity_id`. If the number maps
        to several tickets you get `ambiguous: true` + `candidates` (pick a work_ticket_id).
      - work_ticket_id: Aspire's INTERNAL WorkTicketID (from get_work_tickets). Only use this
        when you have the true internal id — a ticket NUMBER passed here can silently return a
        different ticket's photos.
    """
    if (work_ticket_id is None) == (ticket_number is None):
        return {"error": "Pass exactly one of ticket_number (what users see) or "
                         "work_ticket_id (the internal id from get_work_tickets)."}
    if ticket_number is not None:
        return await _get(f"/aspire/ticket-by-number/{ticket_number}/photos",
                          {"images_only": "true" if images_only else "false"})
    return await _get(f"/aspire/ticket/{work_ticket_id}/photos",
                      {"images_only": "true" if images_only else "false"})


@mcp.tool()
async def view_ticket_photo(attachment_id: int) -> Image:
    """View one Aspire work-ticket photo by its `attachment_id` (from get_ticket_photos) —
    returns the actual image so you can describe or review it (e.g. a daily field review,
    checking a reported turf/irrigation issue). Use get_ticket_photos first to find the id."""
    async with httpx.AsyncClient(timeout=TIMEOUT) as c:
        r = await c.get(f"{API}/aspire/attachment/{attachment_id}/file", headers=_headers())
        r.raise_for_status()
        ct = r.headers.get("content-type", "image/jpeg")
        fmt = ct.split("/")[-1].split(";")[0] or "jpeg"
        return Image(data=r.content, format=fmt)


@mcp.tool()
async def attach_photos_to_email(attachment_ids: Optional[list[int]] = None,
                                 collages: Optional[list[dict]] = None,
                                 draft_id: Optional[str] = None,
                                 to: Optional[list[str]] = None, cc: Optional[list[str]] = None,
                                 subject: Optional[str] = None, body_html: Optional[str] = None) -> dict:
    """Put Aspire crew photos on an Outlook email, in the signed-in person's OWN Drafts folder.
    Nothing is sent: they review and send from Outlook. Photo ids are the attachment_ids from
    get_ticket_photos.

    Two ways to include photos (use either or both):
      attachment_ids  individual photos attached as files (max 10), resized to email size.
      collages        photos merged into ONE labelled grid image, shown in the email body and
                      also attached. Max 6 photos per collage, up to 4 collages.
                      DEFAULT: one collage of COMPLETED WORK, e.g.
                      [{"label": "Completed work", "attachment_ids": [..up to 6]}]
                      Use view_ticket_photo to look at the photos first. Pick only shots of the
                      finished result: clean, tidy and showing the work well. Leave out
                      in-progress shots, bare dirt or base prep, material piles, tools and
                      equipment, hands or people, and blurry or dark photos. If more than 6
                      qualify, choose the 6 best and most varied (different angles and areas).
                      If none look finished, say so instead of building a collage. Only make
                      other groups (e.g. Before / After) when the user asks for them.
    Where collages appear: put the text [[PHOTOS]] in the body where they should go. If it isn't
    there, they go at the end of the body.

    Existing draft: pass `draft_id` = the exact `id` the Microsoft 365 connector returned when you
      created the draft (copy it character for character; its Outlook link also works). Photos and
      collages are added to it; to and subject are left alone. If this returns "not found", the
      draft was sent, deleted or the id was wrong: call again WITHOUT draft_id, passing subject, to
      and body_html, to make a fresh draft with the photos, and tell the user to delete the old one.
    New draft: omit draft_id and pass `subject`, `to`, optional `cc`, and `body_html`. Use simple
      HTML: <p>, <ul>/<li>, <b>.
    Use this whenever the user wants photos IN an email. Don't paste photo links instead. Confirm
    which photos go in each group before calling. Returns web_link to open the draft."""
    return await _post("/mail/draft-with-photos", {
        "attachment_ids": attachment_ids or [], "collages": collages or [],
        "draft_id": draft_id, "to": to or [], "cc": cc or [],
        "subject": subject, "body_html": body_html,
    })


@mcp.tool()
async def get_construction_pipeline(months: int = 6, include_backlog: bool = True,
                                    include_invoices: bool = True) -> dict:
    """The WHOLE construction queue for planning — 'what's in the pipeline?', 'when does X start?',
    'who's on what next month?', 'how full are the crews?', 'what will we bill in January?'.
    Read-only. Returns flat tables:
      jobs        one row per job (by opportunity): scheduled true/false, status
                  confirmed/tentative/mixed/unscheduled, lead, crew, crew_size, start/end date,
                  working_days, hold_days, scheduled vs estimate hours, contract_value, earned_to_date,
                  actual_hours, pct_complete, job_status, invoiced/collected/outstanding to date,
                  last_invoice_date. Won-but-unscheduled jobs included when include_backlog.
      job_months  per job per month: scheduled hours + revenue (job $ × month hours ÷ estimate hours).
      crew_weeks  per crew member per week (Monday): hours booked on each job.
      capacity    per month (`months` from the current one): available crew hours, scheduled,
                  open hours, utilisation % — same basis as the Construction Board ribbon
                  (Mon–Thu × 10h, Dustin excluded, labelled days off removed)."""
    return await _get("/construction/schedule/pipeline", {
        "months": months, "include_backlog": str(include_backlog).lower(),
        "include_invoices": str(include_invoices).lower()})


@mcp.tool()
async def get_schedule(date: Optional[str] = None, days: int = 1) -> dict:
    """What's SCHEDULED on a day — 'what's on tomorrow?', 'who's working Thursday?', 'what does
    next week look like?'. `date` = YYYY-MM-DD (default today, Vancouver time; the response's
    `today` tells you the date so you can work out 'tomorrow'); `days` = 1–7 consecutive days.
    Per day:
      visits.divisions  Aspire work-ticket visits, Division → crew lead → sites (property, type
                        maintenance/project/other, work ticket #; projects carry their plan stage)
      construction      construction board jobs working that day: job, lead, the crew actually on
                        it that day, 'day 2 of 5', and status tentative/confirmed
      notes             per-lead notes/labels on the construction board for that day
    Summarise by division and crew lead; call out construction crews and tentative dates.
    Weekends usually have nothing scheduled."""
    params: dict = {"days": days}
    if date:
        params["date"] = date
    return await _get("/schedule/agenda", params)


@mcp.tool()
async def get_invoices(opportunity_id: int) -> dict:
    """Invoices billed to one job, from Aspire: each invoice's number, date, this job's
    amount, and paid/open balance — plus totals (invoiced, collected, outstanding,
    paid_count). Pair with get_work_tickets for a full 'actual vs budget vs billed'
    picture of a job."""
    return await _get(f"/customer/opportunity/{opportunity_id}/invoices")


# ── Sales activity tools ─────────────────────────────────────────────────────────

@mcp.tool()
async def log_sales_activity(customer_key: str, body: str, type: str = "note",
                             subject: Optional[str] = None, opportunity_id: Optional[int] = None,
                             next_action_date: Optional[str] = None, next_action_note: Optional[str] = None,
                             created_by: Optional[str] = None, direction: Optional[str] = None,
                             occurred_at: Optional[str] = None) -> dict:
    """Log a sales activity for a customer — a conversation note, call, meeting, email, or
    SITE VISIT. `customer_key` is 'company:{id}' | 'contact:{id}' (from search_customers;
    works for a brand-new lead too). `type`: note|call|meeting|email|site_visit. Set
    next_action_date (YYYY-MM-DD) + next_action_note to schedule a followup. `created_by` =
    the salesperson's name. Returns the created activity (note its id to attach photos or
    spawn tasks). Photos/videos are added from the field app, not here.
    For an EMAIL: type='email', subject = the email's subject, body = who it was from/to plus
    the message text (trim long quoted threads/signatures), direction = 'in' (customer → us) or
    'out' (us → customer), occurred_at = when it was sent/received (ISO 8601, from the email
    itself — not now)."""
    return await _post("/sales/activity", {
        "customer_key": customer_key, "type": type, "subject": subject, "body": body,
        "opportunity_id": opportunity_id, "next_action_date": next_action_date,
        "next_action_note": next_action_note, "created_by": created_by,
        "direction": direction, "occurred_at": occurred_at})


@mcp.tool()
async def list_sales_activities(customer_key: str) -> dict:
    """A customer's sales timeline (notes/calls/visits/emails), newest first, with attachments."""
    return await _get(f"/sales/activities?customer_key={customer_key}")


@mcp.tool()
async def create_sales_task(title: str, due_date: str, customer_key: Optional[str] = None,
                            assignee: Optional[str] = None, detail: Optional[str] = None,
                            activity_id: Optional[int] = None, opportunity_id: Optional[int] = None,
                            created_by: Optional[str] = None) -> dict:
    """Create a task for a coworker (e.g. from a site visit: 'have Dustin verify the grade').
    `due_date` is REQUIRED: YYYY-MM-DD. If the user hasn't said when it's due, ASK them before
    calling this ("When should Paul have this done by?"); only pass "none" if they say it has no
    due date. `assignee` = who does it — their name or email as the user said it; it's matched to
    the person's portal account so the task lands on their My Action Items. If the result has
    assignee_linked=false, tell the user that name didn't match anyone with a portal login (check
    get_assignees / ask who they meant) and fix it with update_task. `activity_id` links it to the
    visit that spawned it. Returns the task (note its id)."""
    due = None if (due_date or "").strip().lower() in ("", "none", "no date", "null") else due_date
    return await _post("/sales/task", {
        "title": title, "customer_key": customer_key, "assignee": assignee, "due_date": due,
        "detail": detail, "activity_id": activity_id, "opportunity_id": opportunity_id, "created_by": created_by})


@mcp.tool()
async def get_assignees() -> dict:
    """Everyone a task can be assigned to (active portal users: id, name, email). Use it when a
    name is ambiguous or didn't link (assignee_linked=false)."""
    return await _get("/sales/assignees")


@mcp.tool()
async def add_task_update(task_id: int, body: str, author: Optional[str] = None) -> dict:
    """Append a progress note to a task's thread (the living log)."""
    return await _post(f"/sales/task/{task_id}/update", {"body": body, "author": author})


@mcp.tool()
async def get_task(task_id: int) -> dict:
    """Open ONE task: its details (title, customer_key, assignee, due date, status), the full
    conversation thread (updates from each person) and attached photos. Use this first when the
    user asks to act on a task (e.g. from a "Handle with Claude" link)."""
    return await _get(f"/sales/task/{task_id}")


@mcp.tool()
async def create_aspire_issue(subject: str, property_id: int, notes: str, confirmed: bool,
                              property_name: Optional[str] = None, assigned_to_name: Optional[str] = None,
                              priority: Optional[str] = None, due_date: Optional[str] = None) -> dict:
    """CREATE an Issue in Aspire against a property (e.g. an irrigation problem a customer called
    about). This writes to Aspire: first show the user the property, subject, notes, assignee,
    priority and due date, and only call with confirmed=True after they approve. Get property_id
    from get_customer_360 (the customer's properties). assigned_to_name = the Aspire user's full
    name (defaults to you). priority: High | Normal | Low. due_date: YYYY-MM-DD. Returns the new
    IssueID. Afterwards, offer to note it on the task thread (add_task_update) or the customer's
    history (log_sales_activity)."""
    if not confirmed:
        return {"ok": False, "error": "Not created. Set confirmed=True only after the user approves the issue details."}
    me = await _get("/auth/me")
    return await _post_form("/aspire/field/issue", {
        "submitter_name": me.get("name") or me.get("email"), "property_id": property_id,
        "property_name": property_name, "subject": subject, "notes": notes,
        "assigned_to_name": assigned_to_name, "priority": priority, "due_date": due_date,
    })


@mcp.tool()
async def update_task(task_id: int, status: Optional[str] = None, assignee: Optional[str] = None,
                      due_date: Optional[str] = None, title: Optional[str] = None,
                      detail: Optional[str] = None) -> dict:
    """Edit a task — reassign, change the due date, or set status to 'done' (or 'cancelled').
    Marking done stamps done_at and drops it off the due worklist."""
    patch = {k: v for k, v in {"status": status, "assignee": assignee, "due_date": due_date,
                               "title": title, "detail": detail}.items() if v is not None}
    return await _patch(f"/sales/task/{task_id}", patch)


@mcp.tool()
async def complete_followup(activity_id: int) -> dict:
    """Mark an activity's followup done so it drops off the due list."""
    return await _patch(f"/sales/activity/{activity_id}", {"next_action_done": True})


@mcp.tool()
async def whoami() -> dict:
    """Return the person this connector is acting as (id, email, name, role). Use to confirm
    identity for 'my tasks / my worklist'. If it returns the 'service' principal or errors, the
    connector has no rep identity set (DARIOS_ACT_AS) — say so rather than guessing a person."""
    return await _get("/auth/me")


@mcp.tool()
async def get_my_worklist() -> dict:
    """THE signed-in person's own dashboard ('what's on my plate'), bucketed overdue / today /
    this week / later. Each item has a `lane`:
      daily     their own tasks + follow-ups
      workflow  steps of a set process — today the construction client emails they own
      project   upcoming construction jobs — prep items + tasks tied to a planned job
    Tasks carry `waiting` (who that task is waiting on) and `blocking` (someone waiting on it — do
    these first). The top-level `waiting` list is everything they're waiting on others for, with
    `late` flags; `feed_unread` counts unread chats (see get_my_feed). Present it lane by lane.
    Scoped to the signed-in user; 400 if no identity is set (call whoami to check)."""
    return await _get("/sales/worklist/mine")


@mcp.tool()
async def get_my_feed(days: int = 30) -> dict:
    """The signed-in person's Feed: every chat they're part of — field chats they watch and task
    threads they're on — newest first, each with the last message and an `unread` flag. Use for
    'what's new', 'any messages', 'catch me up'. To read a whole task thread use get_task; field
    chats open in the portal at the item's `url`."""
    return await _get("/sales/feed/mine", {"days": days})


@mcp.tool()
async def wait_on(task_id: int, who: str, what: Optional[str] = None, need_by: Optional[str] = None,
                  outside_portal: bool = False) -> dict:
    """Mark task `task_id` as WAITING ON someone (a dependency) — e.g. 'my quote task is waiting on
    Jenna for the estimate'.
      Coworker (default): `who` = their name/email; `what` = what you need from them (required);
        `need_by` = YYYY-MM-DD. They get their own linked task ('Paul is waiting on this') and a
        notification; when they finish it, this task's owner is notified it's unblocked.
      Someone outside the portal (customer, supplier): outside_portal=True, `who` = their name,
        `need_by` = the date to chase them.
    Ask for the need-by date if the user didn't give one. Confirm the details before calling."""
    if outside_portal:
        return await _post(f"/sales/task/{task_id}/waiting-on", {"external": who, "followup_date": need_by})
    return await _post(f"/sales/task/{task_id}/waiting-on",
                       {"assignee": who, "title": what, "due_date": need_by})


@mcp.tool()
async def nudge_task(task_id: int) -> dict:
    """Remind the person on a task you're waiting on: pushes them a 'still waiting' notification and
    notes it on the task thread. `task_id` is THEIR task (the `task_id` in get_my_worklist's
    `waiting` list). For someone outside the portal, draft an email instead."""
    return await _post(f"/sales/task/{task_id}/nudge", {})


@mcp.tool()
async def get_my_due_items() -> dict:
    """The signed-in rep's own due items — their open tasks + pending followups matched by their
    user id and name, each with a due bucket. Narrower than get_my_worklist (sales items only).
    Scoped to the connector's identity; 400 if no identity is set (see whoami)."""
    return await _get("/sales/due/mine")


@mcp.tool()
async def list_due_items(assignee: Optional[str] = None, due_before: Optional[str] = None) -> dict:
    """What's due on the sales side: open tasks + pending followups, merged and sorted by
    date. Filter by `assignee` (a coworker, or a rep's own followups) and `due_before`
    (YYYY-MM-DD, e.g. today for 'due now'). Use this to prompt 'here's what's due'. For the
    CURRENT rep's own list, prefer get_my_worklist / get_my_due_items."""
    qs = []
    if assignee:
        qs.append(f"assignee={assignee}")
    if due_before:
        qs.append(f"due_before={due_before}")
    return await _get("/sales/due" + ("?" + "&".join(qs) if qs else ""))


@mcp.tool()
async def get_all_tasks(source: Optional[str] = None, bucket: Optional[str] = None,
                        hot: Optional[bool] = None, assignee_user_id: Optional[int] = None) -> dict:
    """TEAM-WIDE 'All Tasks' board — every OPEN item across all four worklist sources AND all
    people (not just the signed-in person; for that use get_my_worklist). The management
    'who owes what' view behind the /all-tasks screen. Each item carries: source
    (sales_task | sales_followup | cx_comms | prep), who (assignee) + who_user_id, customer_name,
    job, a due bucket, `hot` (on the Hot List?) and `hot_key` ('{source}:{id}', pass to
    set_task_hot). Also returns summary counts per bucket, per source and per assignee, and the
    hot total.
    Filters (all optional — omit for the whole team): source; bucket
    (overdue | today | week | later | none); hot=true for only Hot-List items; assignee_user_id
    for one person (get ids from get_assignees). Sorted hot-first, then bucket then due date."""
    params: dict = {}
    if source:
        params["source"] = source
    if bucket:
        params["bucket"] = bucket
    if hot is not None:
        params["hot"] = hot
    if assignee_user_id is not None:
        params["assignee_user_id"] = assignee_user_id
    return await _get("/sales/worklist/all", params)


@mcp.tool()
async def set_task_hot(item_key: str, hot: bool = True) -> dict:
    """Flag (hot=True) or unflag (hot=False) a worklist item on the shared '🔥 Hot List' for
    prioritization — flagged items float to the top of the All Tasks board for everyone.
    `item_key` is the `hot_key` from get_all_tasks ('{source}:{id}', e.g. 'sales_task:42',
    'cx_comms:2999:welcome'). Works for any of the four sources."""
    return await _post("/sales/worklist/hot", {"item_key": item_key, "hot": hot})


@mcp.tool()
async def list_completed_tasks(days: int = 30, source: Optional[str] = None,
                               assignee_user_id: Optional[int] = None) -> dict:
    """Recently COMPLETED tasks + follow-ups (done or cancelled), newest first — the items that
    dropped off the All Tasks board when marked Done/N-A, so finished work can be reviewed or
    REOPENED. `days` windows by completion date (default 30). Optional `source` /
    `assignee_user_id` filters. To reopen a task, call update_task(task_id, status='open');
    follow-ups are reopened from the board. (cx_comms + prep aren't listed here — they live in
    their own surfaces.)"""
    params: dict = {"days": days}
    if source:
        params["source"] = source
    if assignee_user_id is not None:
        params["assignee_user_id"] = assignee_user_id
    return await _get("/sales/worklist/completed", params)


@mcp.tool()
async def create_sales_opportunity(opportunity_name: str, opportunity_type: str, confirmed: bool,
                                   property_id: Optional[int] = None, division_id: Optional[int] = None,
                                   sales_rep_id: Optional[int] = None, start_date: Optional[str] = None,
                                   activity_id: Optional[int] = None) -> dict:
    """Create a real Aspire Opportunity from a site visit (the sales → construction handoff).
    IRREVERSIBLE — Aspire can't delete opportunities via API — so only call with confirmed=true
    AFTER the user approves the name, type, property and division. `opportunity_type` is an
    Aspire value (confirm the valid options with the user on first use). `activity_id` links
    the new opportunity back to the visit. Estimate lines are built in Aspire by the estimator;
    this creates the opportunity header only."""
    return await _post("/sales/opportunity", {
        "opportunity_name": opportunity_name, "opportunity_type": opportunity_type, "confirmed": confirmed,
        "property_id": property_id, "division_id": division_id, "sales_rep_id": sales_rep_id,
        "start_date": start_date, "activity_id": activity_id})


# ── Safety Program authoring (draft → the user publishes) ────────────────────────

SAFETY_CATEGORIES = ("overview", "manual", "swp", "pha", "fhsp", "signoff", "policy")
SAFETY_LAYER = {"overview": 0, "manual": 1, "policy": 1, "signoff": 1,
                "swp": 2, "pha": 3, "fhsp": 4}


@mcp.tool()
async def list_safety_docs() -> dict:
    """List every Safety Program document, including drafts: id, code, title, category, layer,
    status (draft|published), field_visible, version. This is the OH&S handbook crews read and
    search on the field app. Use an id with get_safety_doc / update_safety_doc."""
    return await _get("/safety/program/admin/all")


@mcp.tool()
async def get_safety_doc(doc_id: int) -> dict:
    """Read one Safety Program document in full — its HTML body, metadata and version_count.
    `doc_id` comes from list_safety_docs. Read before update_safety_doc so you revise the real
    content rather than rewriting from scratch."""
    return await _get(f"/safety/program/admin/{doc_id}")


@mcp.tool()
async def draft_safety_doc(title: str, html: str, category: str = "policy",
                           code: Optional[str] = None, summary: Optional[str] = None,
                           version: Optional[str] = None, layer: Optional[int] = None,
                           field_visible: bool = True) -> dict:
    """Create a NEW Safety Program document as a DRAFT (never auto-published). Use this to
    author a new procedure or policy with the user — e.g. a winter de-icing or snow-plow SWP.
      category: one of overview|manual|swp|pha|fhsp|signoff|policy. SWPs use 'swp'; layer is
                inferred from category if you omit it.
      code:     the doc number if it has one, e.g. 'SWP-16'.
      html:     the body, in the house style — <p class="lead"> intro with the applicable roles,
                <h2> section heads, a <table> for Hazards (Hazard | Risk level, risk HIGH/MEDIUM/
                LOW), a <ul> for Required PPE, a <table> for the Step-by-step procedure
                (# | Action | Key control), <h2>Emergency response</h2> paragraphs, and a
                <p class="footer-note"> sign-off line. Match an existing SWP's structure.
    Returns {id, slug}. It stays a DRAFT and is NOT visible to crews until the user opens the
    Safety Program admin page (office portal → Operations → Safety Program) and clicks Publish —
    tell them that is the next step."""
    if category not in SAFETY_CATEGORIES:
        return {"error": f"category must be one of {list(SAFETY_CATEGORIES)}"}
    if layer is None:
        layer = SAFETY_LAYER.get(category)
    r = await _post("/safety/program/admin", {
        "title": title, "html": html, "category": category, "code": code,
        "summary": summary, "version": version, "layer": layer,
        "field_visible": field_visible, "status": "draft", "updated_by": "Claude (draft)"})
    r["next"] = ("Draft saved. Review it in the Safety Program admin page and click Publish to "
                 "make it live on the field app.")
    return r


@mcp.tool()
async def update_safety_doc(doc_id: int, html: Optional[str] = None, title: Optional[str] = None,
                            summary: Optional[str] = None, code: Optional[str] = None,
                            version: Optional[str] = None, category: Optional[str] = None,
                            layer: Optional[int] = None, field_visible: Optional[bool] = None) -> dict:
    """Revise an existing Safety Program document (e.g. update the Safety Policy, or amend an SWP).
    Pass ONLY the fields you're changing — the rest are preserved. The previous version is
    snapshotted automatically (audit trail). The document KEEPS its current publish state: editing
    a PUBLISHED doc makes the change live immediately; editing a DRAFT leaves it a draft for the
    user to publish. Call get_safety_doc first to compose the revised html. Bump `version` on any
    substantive change."""
    cur = await _get(f"/safety/program/admin/{doc_id}")
    body = {
        "title": title if title is not None else cur.get("title"),
        "html": html if html is not None else cur.get("html"),
        "category": category if category is not None else cur.get("category"),
        "layer": layer if layer is not None else cur.get("layer"),
        "code": code if code is not None else cur.get("code"),
        "summary": summary if summary is not None else cur.get("summary"),
        "version": version if version is not None else cur.get("version"),
        "status": cur.get("status"),
        "field_visible": field_visible if field_visible is not None else cur.get("field_visible"),
        "sort_order": cur.get("sort_order"),
        "updated_by": "Claude (edit)",
    }
    r = await _put(f"/safety/program/admin/{doc_id}", body)
    r["status"] = cur.get("status")
    r["note"] = ("This document is PUBLISHED — the change is now live on the field app."
                 if cur.get("status") == "published"
                 else "This document is a DRAFT — publish it in the Safety Program admin page to make it live.")
    return r


# ── Company documents ──────────────────────────────────────────────────────────

@mcp.tool()
async def list_documents() -> dict:
    """List the company documents in the portal (Documents): id, title, folder, filename,
    file_size, uploaded_by, created_at. Use this to find a document's id before delete_document."""
    return await _get("/documents")


@mcp.tool()
async def delete_document(doc_id: int) -> dict:
    """Remove a company document from the portal's Documents library by id. This is a SOFT delete
    (the record is hidden, not erased) so it can be restored later if needed. Get the id from
    list_documents. Only delete a document the user has explicitly asked you to remove — confirm
    the exact title with them first, then call this. Returns {status, id}."""
    r = await _delete(f"/documents/{doc_id}")
    r["note"] = ("Soft-deleted — the document no longer appears in the Documents library, but the "
                 "record is retained and can be restored by an admin if this was a mistake.")
    return r


# ── Draft (no side effects) ──────────────────────────────────────────────────────

@mcp.tool()
async def draft_email(opportunity_id: int, template_key: str) -> dict:
    """Draft (render) a client email for a job from a template — e.g. template_key
    'handoff' for a welcome. Returns the merged {subject, body, to, cc, from_email,
    from_name, from_role}. This does NOT send anything. Show the draft to the user and
    let them edit it before any send."""
    return await _post(f"/construction/cx/project/{opportunity_id}/render", {"template_key": template_key})


# ── Send (gated — real outbound email) ─────────────────────────────────────────────

@mcp.tool()
async def send_email(
    opportunity_id: int,
    template_key: str,
    subject: str,
    body: str,
    to: str,
    from_email: str,
    from_name: str,
    confirmed: bool,
    from_role: str = "scheduler",
    cc: Optional[str] = None,
    sent_by: Optional[str] = None,
) -> dict:
    """SEND a client email for real (via the company mailbox) and log it. This is an
    irreversible outbound action: only call it after the user has, in this conversation,
    explicitly approved the exact recipient, subject and body — and pass confirmed=True
    to acknowledge that. Prefer draft_email first so the user can review/edit. `to` is a
    comma-separated recipient list; signature is added automatically by the server."""
    if not confirmed:
        return {"ok": False, "error": "Not sent. Set confirmed=True only after the user approves the recipient, subject and body."}
    return await _post(f"/construction/cx/project/{opportunity_id}/send", {
        "template_key": template_key, "subject": subject, "body": body, "to": to,
        "cc": cc, "from_email": from_email, "from_name": from_name,
        "from_role": from_role, "sent_by": sent_by or "CX agent (Claude)",
    })


@mcp.tool()
async def dismiss_action(opportunity_id: int, action_key: str, reason: Optional[str] = None) -> dict:
    """Mark a due action as 'not necessary' so it stops appearing in the worklist. Use
    only when the user says this action isn't needed for that job. `action_key` is the
    item's action_key from list_due_actions (e.g. 'welcome')."""
    return await _post("/construction/cx/skip", {
        "opportunity_id": opportunity_id, "action_key": action_key,
        "skipped_by": reason or "CX agent (Claude)",
    })


# ── A ready-made starting prompt ────────────────────────────────────────────────

@mcp.prompt()
def cx_review() -> str:
    """Start the morning client-experience review."""
    return (
        "You're my client-experience assistant. Call list_due_actions, then group the "
        "items by property and show me the overdue and due ones, most urgent first. For "
        "each, say which customer and which email is suggested. When I pick one, use "
        "draft_email to draft it, show it to me to review, and only send with send_email "
        "after I explicitly approve the recipient, subject and body. Never send without "
        "my go-ahead."
    )


@mcp.prompt(title="Save email to Darios")
def save_email(which_email: str = "") -> str:
    """Save an email (from your Outlook) to a customer's history in Darios."""
    target = f" The email: {which_email}." if which_email else ""
    return (
        "Save an email to a customer's history in Darios." + target + " Steps:\n"
        "1. Find the email in my Outlook (if I haven't said which, ask, or show my 5 most recent "
        "customer emails to pick from). If it's a thread, use the specific message I mean.\n"
        "2. Find the customer with search_customers (try the sender's company, then the person's "
        "name, then the property/address mentioned). If more than one match, or none, ask me — "
        "never guess the account.\n"
        "3. Show me what you'll save in one short block: customer, subject, in/out, date, and a "
        "1-2 line summary. Wait for my OK.\n"
        "4. Save it with log_sales_activity: type='email', subject, body = from/to + the message "
        "text (drop long quoted history and signatures), direction 'in' if the customer sent it or "
        "'out' if we did, occurred_at = the email's own sent/received time. Link opportunity_id only "
        "if the email is clearly about one job.\n"
        "5. Then ask whether to set a follow-up (next_action_date + next_action_note) or create a "
        "task for someone."
    )


if HOSTED:
    @mcp.custom_route("/health", methods=["GET"])
    async def health(request):
        from starlette.responses import JSONResponse
        return JSONResponse({"ok": True})


if __name__ == "__main__":
    mcp.run(transport="streamable-http" if HOSTED else "stdio")
