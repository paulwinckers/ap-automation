"""
Construction Weekly Schedule board — crew × day grid (replaces the spreadsheet).

The portal is the source of truth for scheduling. A job is scheduled as a
*block*: total hours ÷ (employees × hours/day) = the number of working days it
spans. Crews work 10-hour days, Mon–Thu by default; Fridays are optional per
block. The block stretches across the chosen employees' rows automatically and
can be edited afterwards (move start, toggle Fridays, add/remove employees) —
the span recomputes.

GET    /construction/schedule/week?start=YYYY-MM-DD   — week: days, crew, blocks, labels, backlog
POST   /construction/schedule/block                   — schedule a job (employees + hours → span)
PUT    /construction/schedule/block/{id}              — move / edit a block (span recomputes)
DELETE /construction/schedule/block/{id}              — remove a block
POST   /construction/schedule/assignment              — a free label on a cell (Away/Shop)
DELETE /construction/schedule/assignment/{id}         — remove a free label
"""
import json
import logging
import math
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from app.core.config import settings
from app.core.database import Database
from app.services.aspire import AspireClient

router = APIRouter(prefix="/construction/schedule", tags=["construction-schedule"])
logger = logging.getLogger(__name__)

_aspire = AspireClient(sandbox=settings.ASPIRE_DASHBOARD_SANDBOX)
DEFAULT_HOURS_PER_DAY = 10.0

# Shared, connect-once DB. A fresh Database()+connect() per request re-runs the
# entire schema.sql over D1 (dozens of HTTP round-trips ≈ 8s/request); reusing a
# single connected instance makes each call fast.
_DB = Database()


async def _db() -> Database:
    if _DB._db is None:
        await _DB.connect()
    return _DB


def _row(r) -> dict:
    return dict(r) if r else {}


def _monday(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _parse(iso: str) -> date:
    return datetime.strptime(iso[:10], "%Y-%m-%d").date()


def _working_dates(start: date, count: int, include_friday: bool, skip: Optional[set] = None) -> list[str]:
    """Return `count` working dates from `start`. Working = Mon–Thu, plus Fri when
    include_friday. Sat/Sun excluded, and any date in `skip` (a hold/pause) is
    skipped too — so the same number of work-days resumes after the hold and the
    end date moves out. If start lands on a non-working day, the span begins on
    the next working day."""
    skip = skip or set()
    out: list[str] = []
    d = start
    guard = 0
    while len(out) < count and guard < 400:
        wd = d.weekday()  # Mon=0 … Sun=6
        working = wd <= 3 or (wd == 4 and include_friday)
        iso = d.isoformat()
        if working and iso not in skip:
            out.append(iso)
        d += timedelta(days=1)
        guard += 1
    return out


def _expand_pauses(pauses) -> set:
    """Expand hold ranges into the set of ISO dates a job skips. Each entry is a
    [start, end] inclusive pair (also tolerates {"start","end"} or a bare date).
    Bad or reversed ranges are repaired rather than raising."""
    out: set = set()
    for p in pauses or []:
        try:
            if isinstance(p, dict):
                a = _parse(p.get("start")); b = _parse(p.get("end") or p.get("start"))
            elif isinstance(p, (list, tuple)) and len(p) >= 2:
                a = _parse(p[0]); b = _parse(p[1])
            elif isinstance(p, (list, tuple)) and len(p) == 1:
                a = b = _parse(p[0])
            elif isinstance(p, str):
                a = b = _parse(p)
            else:
                continue
        except Exception:
            continue
        if b < a:
            a, b = b, a
        d = a
        guard = 0
        while d <= b and guard < 400:
            out.add(d.isoformat())
            d += timedelta(days=1)
            guard += 1
    return out


def _budget_days(hours, emp_count: int, hours_per_day) -> int:
    try:
        h = float(hours or 0)
    except (TypeError, ValueError):
        h = 0.0
    try:
        hpd = float(hours_per_day or DEFAULT_HOURS_PER_DAY) or DEFAULT_HOURS_PER_DAY
    except (TypeError, ValueError):
        hpd = DEFAULT_HOURS_PER_DAY
    emp = max(1, emp_count)
    return max(1, math.ceil(h / (emp * hpd))) if h > 0 else 1


def _active_cells(b: dict) -> int:
    """Person-day cells a shaped block actually schedules: every (employee, date)
    pair minus the per-day exceptions that match one, plus one-day additions
    (extra bodies booked on a single day). Stale exceptions (dates no longer in
    the span, removed employees) don't count."""
    emps = b.get("employees") or []
    dates = b.get("dates") or []
    cells = {f"{e}|{d}" for e in emps for d in dates}
    cells -= set(b.get("exceptions") or [])
    cells |= set(b.get("additions") or [])
    return len(cells)


def _is_effective(b: dict) -> bool:
    """A block is effective when it schedules at least one person-day. An empty
    block — no employees, or every day removed via exceptions — schedules no work,
    so it must not keep its job out of the Unscheduled backlog."""
    return _active_cells(b) > 0


def _shape_block(r: dict) -> dict:
    try:
        employees = json.loads(r.get("employees") or "[]")
    except Exception:
        employees = []
    try:
        exceptions = json.loads(r.get("exceptions") or "[]")
    except Exception:
        exceptions = []
    try:
        additions = json.loads(r.get("additions") or "[]")
    except Exception:
        additions = []
    try:
        pauses = json.loads(r.get("pauses") or "[]")
    except Exception:
        pauses = []
    inc_fri = bool(r.get("include_friday"))
    extra = int(r.get("extra_days") or 0)
    # The span is driven ONLY by the core crew (employees); one-day additions add
    # capacity but never shorten or lengthen the job (per ops decision).
    budget = _budget_days(r.get("hours"), len(employees), r.get("hours_per_day"))
    total_days = max(1, budget + max(0, extra))
    skip = _expand_pauses(pauses)
    dates = _working_dates(_parse(r.get("start_date")), total_days, inc_fri, skip)
    # Scheduled capacity = core person-day cells (minus exceptions) + one-day
    # additions, × hours/day.
    hpd = float(r.get("hours_per_day") or DEFAULT_HOURS_PER_DAY) or DEFAULT_HOURS_PER_DAY
    cells = max(0, len(employees) * len(dates) - len(exceptions)) + len(additions)
    scheduled_hours = cells * hpd
    try:
        budget_hours = float(r.get("hours") or 0)
    except (TypeError, ValueError):
        budget_hours = 0.0
    # over_budget / catch_up are finalised in get_week once the Aspire ACTUAL
    # labour hours are attached: over budget means actual hours have passed the
    # estimate (the job really cost more), whereas catch-up means we added day(s)
    # to recover time lost to per-day exceptions while actuals are still within
    # budget. Defaults here are placeholders for the create/update single-block
    # responses, which the next full board reload replaces with the real values.
    return {
        "id": r["id"],
        "opportunity_id": r.get("opportunity_id"),
        "job_label": r.get("job_label"),
        "start_date": r.get("start_date"),
        "hours": r.get("hours"),
        "hours_per_day": hpd,
        "include_friday": inc_fri,
        "employees": employees,
        "lead_name": r.get("lead_name") or "",
        "exceptions": exceptions,
        "additions": additions,
        "pauses": pauses,
        "extra_days": extra,
        "note": r.get("note"),
        "status": r.get("status") or "tentative",
        "dates": dates,
        "days_needed": len(dates),
        "budget_days": budget,
        "end_date": dates[-1] if dates else r.get("start_date"),
        "scheduled_hours": scheduled_hours,
        "budget_hours": budget_hours,
        "over_budget": False,
        "catch_up": extra > 0,
        # Actual labour hours / % complete are filled in by get_week from the
        # Aspire opportunity (job-level), so the board shows real progress.
        "actual_hours": None,
        "pct_complete": None,
    }


# ── Crew roster (portal-owned, independent of Aspire) ─────────────────────────────

_crew_seeded = False


async def _ensure_crew_seeded(db: Database) -> None:
    """On first use, seed the schedule crew from the existing construction leads
    so the board isn't empty. After that the roster is managed in the portal.
    Runs at most once per process."""
    global _crew_seeded
    if _crew_seeded:
        return
    try:
        existing = await db._q("SELECT COUNT(*) AS n FROM schedule_crew", [])
        if existing and (existing[0].get("n") or 0) > 0:
            _crew_seeded = True
            return
        leads = await db._q("SELECT aspire_name, display_name FROM construction_leads ORDER BY aspire_name", [])
        seen = set()
        i = 0
        for r in leads:
            name = (r.get("display_name") or r.get("aspire_name") or "").strip()
            if not name or name.lower() in seen:
                continue
            seen.add(name.lower())
            await db._x("INSERT INTO schedule_crew (name, active, sort_order) VALUES (?, 1, ?)", [name, i])
            i += 1
        if i:
            logger.info(f"schedule: seeded {i} crew from construction_leads")
        _crew_seeded = True
    except Exception as e:
        logger.warning(f"schedule crew seed skipped: {e}")


async def _active_crew(db: Database) -> list[dict]:
    rows = await db._q("SELECT id, name, active, sort_order FROM schedule_crew WHERE active = 1 ORDER BY sort_order, name", [])
    return [{"id": r["id"], "name": r["name"]} for r in rows]


@router.get("/crew")
async def list_crew(include_inactive: bool = Query(False)):
    db = await _db()
    try:
        await _ensure_crew_seeded(db)
        where = "" if include_inactive else "WHERE active = 1"
        rows = await db._q(f"SELECT id, name, active, sort_order FROM schedule_crew {where} ORDER BY active DESC, sort_order, name", [])
        return {"crew": [{"id": r["id"], "name": r["name"], "active": bool(r["active"]), "sort_order": r.get("sort_order") or 0} for r in rows]}
    finally:
        pass  # shared connection — do not close


class CrewBody(BaseModel):
    name: str


@router.post("/crew")
async def add_crew(body: CrewBody):
    name = (body.name or "").strip()
    if not name:
        raise HTTPException(400, "name is required")
    db = await _db()
    try:
        mx = await db._q("SELECT COALESCE(MAX(sort_order), 0) AS m FROM schedule_crew", [])
        order = (mx[0].get("m") or 0) + 1 if mx else 0
        rows = await db._q("INSERT INTO schedule_crew (name, active, sort_order) VALUES (?, 1, ?) RETURNING id", [name, order])
        return {"id": rows[0]["id"], "name": name, "active": True}
    finally:
        pass  # shared connection — do not close


class CrewPatch(BaseModel):
    name:   Optional[str] = None
    active: Optional[bool] = None


@router.delete("/crew/{crew_id}")
async def delete_crew(crew_id: int):
    """Hard-delete a roster entry (for a typo/test). Existing blocks store the
    name as text, so their history is unaffected. Prefer deactivate for real staff."""
    db = await _db()
    try:
        await db._x("DELETE FROM schedule_crew WHERE id = ?", [crew_id])
        return {"ok": True, "id": crew_id}
    finally:
        pass  # shared connection — do not close


@router.put("/crew/{crew_id}")
async def update_crew(crew_id: int, body: CrewPatch):
    sets, params = [], []
    if body.name is not None:   sets.append("name = ?");   params.append(body.name.strip())
    if body.active is not None: sets.append("active = ?"); params.append(1 if body.active else 0)
    if not sets:
        return {"ok": True, "id": crew_id}
    params.append(crew_id)
    db = await _db()
    try:
        await db._x(f"UPDATE schedule_crew SET {', '.join(sets)} WHERE id = ?", params)
        return {"ok": True, "id": crew_id}
    finally:
        pass  # shared connection — do not close


# ── Week view ───────────────────────────────────────────────────────────────────

@router.get("/week")
async def get_week(start: Optional[str] = Query(None), weeks: int = Query(1)):
    try:
        base = _parse(start) if start else date.today()
    except ValueError:
        base = date.today()
    weeks = max(1, min(14, weeks))
    mon = _monday(base)
    days = [(mon + timedelta(days=7 * w + i)).isoformat() for w in range(weeks) for i in range(6)]  # Mon..Sat per week
    wk_set = set(days)
    lower = (mon - timedelta(days=60)).isoformat()
    upper = days[-1]

    db = await _db()
    try:
        await _ensure_crew_seeded(db)
        try:
            crew = await _active_crew(db)
        except Exception as e:
            logger.warning(f"schedule: crew load failed: {e}")
            crew = []

        # Load every block once so we can tell which jobs are genuinely scheduled.
        # An *empty* block (no employees, or every person-day removed via per-day
        # exceptions) schedules no work: it is not drawn on the grid and does NOT
        # hold its job out of the Unscheduled backlog — deleting all of a job's
        # days returns it to Unscheduled just like deleting the block.
        all_rows = await db._q("SELECT * FROM schedule_blocks ORDER BY start_date, id", [])
        blocks = []
        scheduled_ids: set = set()
        for r in all_rows:
            b = _shape_block(_row(r))
            if not _is_effective(b):
                continue
            if b.get("opportunity_id") is not None:
                scheduled_ids.add(b["opportunity_id"])
            if any(d in wk_set for d in b["dates"]):
                blocks.append(b)

        asg_rows = await db._q(
            "SELECT * FROM schedule_assignments WHERE work_date >= ? AND work_date <= ? ORDER BY id",
            [days[0], upper],
        )
        labels = [{
            "id": r["id"], "work_date": r["work_date"], "lead_name": r["lead_name"],
            "job_label": r.get("job_label"), "note": r.get("note"),
        } for r in (_row(x) for x in asg_rows)]

        try:
            arch = await db._q("SELECT opportunity_id FROM schedule_archived_jobs", [])
            archived_ids = {r["opportunity_id"] for r in arch}
        except Exception:
            archived_ids = set()
    finally:
        pass  # shared connection — do not close

    # One Aspire pull drives both the Unscheduled backlog and the per-job actual
    # hours shown on each block (actual labour hours + % complete come free in the
    # same opportunities payload — no extra Aspire call).
    try:
        opps = await _aspire.get_construction_opportunities(year=date.today().year)
    except Exception as e:
        logger.warning(f"schedule opps fetch failed: {e}")
        opps = []
    hours_map = {}
    for o in opps:
        oid = o.get("OpportunityID")
        if oid is not None:
            hours_map[oid] = {"actual": o.get("ActualLaborHours"), "pct": o.get("PercentComplete")}
    for b in blocks:
        m = hours_map.get(b.get("opportunity_id"))
        if m:
            b["actual_hours"] = m.get("actual")
            b["pct_complete"] = m.get("pct")
        # Over budget is judged on ACTUAL hours vs the estimate (the job really
        # cost more), NOT on how many hours we blocked out on the calendar.
        bh = b.get("budget_hours") or 0
        ah = b.get("actual_hours")
        over = ah is not None and bh and ah > bh + 0.5
        b["over_budget"] = bool(over)
        b["catch_up"] = (b.get("extra_days") or 0) > 0 and not over

    raw = [j for j in await _backlog(opps) if j.get("opportunity_id") not in scheduled_ids]
    backlog  = [j for j in raw if j.get("opportunity_id") not in archived_ids]
    archived = [j for j in raw if j.get("opportunity_id") in archived_ids]
    return {"week_start": mon.isoformat(), "days": days, "crew": crew,
            "blocks": blocks, "labels": labels, "backlog": backlog, "archived": archived}


# ── Scheduled revenue (monthly) ───────────────────────────────────────────────

_opp_values_cache: Optional[tuple[dict, float]] = None
_OPP_VALUES_TTL = 300  # 5 min — month-toggling the widget shouldn't re-hit Aspire


def _pos(x) -> Optional[float]:
    """Parse to a positive float, else None (treats 0 / blank / non-numeric as absent)."""
    try:
        v = float(x)
        return v if v > 0 else None
    except (TypeError, ValueError):
        return None


def _f(x) -> Optional[float]:
    """Parse to a float (sign preserved; change orders can be negative), else None."""
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


async def _opp_values() -> dict:
    """Map opportunity_id → {"dollars": contract $, "est_hours": estimated labour hours}.
    Dollars = WonDollars (won contract), else EstimatedDollars. Hours = EstimatedLaborHours.
    Cached briefly; serves the stale map on an Aspire failure rather than zeros."""
    global _opp_values_cache
    import time as _t
    if _opp_values_cache and (_t.time() - _opp_values_cache[1]) < _OPP_VALUES_TTL:
        return _opp_values_cache[0]
    out: dict = {}
    try:
        opps = await _aspire.get_construction_opportunities(year=date.today().year)
        for o in opps:
            oid = o.get("OpportunityID")
            if oid is None:
                continue
            out[oid] = {
                "dollars": _pos(o.get("WonDollars")) or _pos(o.get("EstimatedDollars")),
                "est_hours": _pos(o.get("EstimatedLaborHours")),
                "est_margin": _f(o.get("EstimatedGrossMarginDollars")),
                "est_margin_pct": _f(o.get("EstimatedGrossMarginPercent")),
                "act_margin_pct": _f(o.get("ActualGrossMarginPercent")),
            }
    except Exception as e:
        logger.warning(f"revenue: opp values fetch failed: {e}")
        if _opp_values_cache:
            return _opp_values_cache[0]  # serve stale on failure
    _opp_values_cache = (out, _t.time())
    return out


def _block_hours(b: dict, month_key: Optional[str] = None) -> float:
    """Scheduled labour hours for a block. With `month_key`, only the hours booked on
    that month's days; otherwise the block's whole-span scheduled hours. Hours =
    person-day cells (core crew on span days minus per-day exceptions) + one-day
    additions, × hours/day — the same cell math the board uses for capacity, so crew
    size, holds, per-day removals and add-ons are all reflected."""
    dates = b.get("dates") or []
    if month_key is not None:
        dates = [d for d in dates if (d or "")[:7] == month_key]
    if not dates:
        return 0.0
    dset = set(dates)
    emps = b.get("employees") or []
    ex = set(b.get("exceptions") or [])
    hpd = float(b.get("hours_per_day") or DEFAULT_HOURS_PER_DAY) or DEFAULT_HOURS_PER_DAY
    cells = sum(1 for e in emps for d in dates if f"{e}|{d}" not in ex)
    for a in (b.get("additions") or []):
        parts = (a or "").rsplit("|", 1)
        if len(parts) == 2 and parts[1] in dset:
            cells += 1
    return cells * hpd


@router.get("/revenue")
async def scheduled_revenue(month: Optional[str] = Query(None)):
    """Revenue + crew hours scheduled in a calendar month.

    Revenue is pro-rated by LABOUR HOURS (crew-size aware — a 3-crew day earns more
    than a 1-crew day, unlike a day count), aggregated per job:

        job revenue = job $ × (hours scheduled in the month ÷ job's total estimate hours)

    Job $ = Aspire WonDollars (won contract), else EstimatedDollars. Estimate hours =
    Aspire EstimatedLaborHours, falling back to the job's total scheduled hours when
    Aspire has none. Jobs are aggregated by opportunity, so a job split across several
    blocks counts its contract once. Blocks with no linked opportunity, or a job with
    no $ / no estimate hours, contribute 0 revenue and are counted in `missing_value`
    (they still count toward crew hours). NOTE: because the denominator is the ESTIMATE,
    a job scheduled for fewer/more hours than estimated earns proportionally less/more
    than its full contract across its months — this intentionally surfaces under/over-
    scheduling rather than always summing to 100% of contract.
    """
    try:
        ym = datetime.strptime(month[:7], "%Y-%m") if month else datetime.today()
    except (ValueError, TypeError):
        ym = datetime.today()
    month_key = f"{ym.year:04d}-{ym.month:02d}"

    db = await _db()
    all_rows = await db._q("SELECT * FROM schedule_blocks ORDER BY start_date, id", [])
    values = await _opp_values()

    # Aggregate by job: an opportunity (all its blocks together) or a single manual
    # block with no opportunity. sched_hours spans ALL the job's blocks (needed for
    # the estimate-hours fallback); month_hours is just this month's.
    agg: dict = {}
    for r in all_rows:
        b = _shape_block(_row(r))
        if not _is_effective(b):
            continue
        oid = b.get("opportunity_id")
        key = ("opp", oid) if oid is not None else ("blk", b["id"])
        g = agg.get(key)
        if g is None:
            g = {"opportunity_id": oid, "job_label": b.get("job_label"),
                 "month_hours": 0.0, "sched_hours": 0.0}
            agg[key] = g
        g["month_hours"] += _block_hours(b, month_key)
        g["sched_hours"] += _block_hours(b, None)
        if not g["job_label"] and b.get("job_label"):
            g["job_label"] = b.get("job_label")

    jobs = []
    total_rev = 0.0
    total_est_margin = 0.0
    total_hours = 0.0
    missing = 0
    for g in agg.values():
        month_hours = g["month_hours"]
        if month_hours <= 0:
            continue  # job has no work booked in this month
        total_hours += month_hours
        oid = g["opportunity_id"]
        v = values.get(oid) if oid is not None else None
        val = v.get("dollars") if v else None
        est_hours = (v.get("est_hours") if v else None) or g["sched_hours"] or None
        if not val or not est_hours:
            missing += 1
            revenue = 0.0
            est_margin = 0.0
        else:
            ratio = month_hours / est_hours
            revenue = val * ratio
            # Allocate the job's estimated gross margin $ by the same hours ratio as
            # revenue, so the month's margin is internally consistent with its revenue.
            est_margin_total = v.get("est_margin") if v else None
            est_margin = est_margin_total * ratio if est_margin_total is not None else 0.0
        total_rev += revenue
        total_est_margin += est_margin
        jobs.append({
            "opportunity_id": oid,
            "job_label": g["job_label"],
            "total_value": val,
            "estimate_hours": round(est_hours, 1) if est_hours else None,
            "hours": round(month_hours, 1),
            "revenue": round(revenue, 2),
            "est_margin": round(est_margin, 2),
            "est_margin_pct": (v.get("est_margin_pct") if v else None),
            "act_margin_pct": (v.get("act_margin_pct") if v else None),
        })
    jobs.sort(key=lambda j: j["revenue"], reverse=True)

    # ── Capacity: crew-hours available to schedule this month ────────────────────
    # Baseline = active crew (excluding Dustin) × the month's Mon–Thu working days ×
    # the standard 10 h/day, minus any day a crew member is marked OFF with a label
    # (Away/Shop/Vacation…). Mon–Thu matches the scheduler's default work week and the
    # same 10 h/day that total_hours is built from, so total_hours ÷ available reads as
    # utilisation. Fridays are overflow (not part of the baseline), so Friday work can
    # push utilisation past 100% — intentional, it surfaces dipping into Fridays.
    import calendar as _cal
    ndays = _cal.monthrange(ym.year, ym.month)[1]
    work_day_iso = {date(ym.year, ym.month, d).isoformat()
                    for d in range(1, ndays + 1)
                    if date(ym.year, ym.month, d).weekday() <= 3}  # Mon–Thu
    try:
        crew_rows = await _active_crew(db)
    except Exception:
        crew_rows = []
    cap_names = {c["name"] for c in crew_rows
                 if (c["name"] or "").strip().lower().split(" ")[0] != "dustin"}

    off_days = 0
    if cap_names and work_day_iso:
        lab_rows = await db._q(
            "SELECT DISTINCT lead_name, work_date FROM schedule_assignments "
            "WHERE work_date >= ? AND work_date <= ?",
            [f"{month_key}-01", f"{month_key}-{ndays:02d}"])
        for r in lab_rows:
            rr = _row(r)
            if rr.get("lead_name") in cap_names and (rr.get("work_date") or "")[:10] in work_day_iso:
                off_days += 1

    cap_crew = len(cap_names)
    avail_crew_days = max(0, cap_crew * len(work_day_iso) - off_days)
    available_hours = avail_crew_days * DEFAULT_HOURS_PER_DAY

    return {
        "month": month_key,
        "total_revenue": round(total_rev, 2),
        "total_est_margin": round(total_est_margin, 2),
        "total_est_margin_pct": round(100 * total_est_margin / total_rev, 1) if total_rev else None,
        "total_hours": round(total_hours, 1),
        "available_hours": round(available_hours, 1),
        "capacity_crew": cap_crew,
        "working_days": len(work_day_iso),
        "off_crew_days": off_days,
        "hours_per_day": DEFAULT_HOURS_PER_DAY,
        "utilization_pct": round(100 * total_hours / available_hours, 1) if available_hours else None,
        "jobs": jobs,
        "job_count": len(jobs),
        "missing_value": missing,
    }


# ── Job margin cockpit (one job: budget vs actual vs schedule-adjusted) ───────

async def _scheduled_hours_for_opp(db, oid: int) -> float:
    """Total effective labour hours currently booked on the board for one opportunity
    (all its blocks, whole-span). Same cell math as the revenue widget."""
    rows = await db._q("SELECT * FROM schedule_blocks ORDER BY start_date, id", [])
    total = 0.0
    for r in rows:
        b = _shape_block(_row(r))
        if not _is_effective(b):
            continue
        if b.get("opportunity_id") == oid:
            total += _block_hours(b, None)
    return total


@router.get("/job-margin/{opportunity_id}")
async def job_margin(opportunity_id: int):
    """Read-only margin cockpit for ONE construction job.

    Shows where the margin goes: the estimate's budgeted cost by category (labour,
    materials, equipment, subs, other, overhead) → gross margin, the Aspire actuals
    to-date, and a schedule-adjusted projection that reflects the labour hours
    currently booked on the construction board. Flags labour over/under-scheduling,
    which is the biggest controllable margin lever mid-job.

    All figures are read-only (Aspire estimate/actuals + the local schedule). PO /
    material purchasing decisions ("plan out POs") are a planned Phase-2 what-if.
    """
    from app.api.estimates import _fetch_header, _shape_header, _fetch_lines
    from app.api.aspire_field import committed_pos_for_opp

    o = await _fetch_header(opportunity_id)
    if not o:
        raise HTTPException(status_code=404, detail=f"No opportunity {opportunity_id}")
    h = _shape_header(o)
    est = h["estimate"]
    act = h["actual"]

    contract = h.get("won_dollars") or est.get("price")
    basis = "won_contract" if h.get("won_dollars") else "estimate"

    est_hours = est.get("labor_hours")
    est_labor = est.get("labor_cost")
    implied_rate = round(est_labor / est_hours, 2) if (est_labor and est_hours) else None

    db = await _db()
    sched_hours = await _scheduled_hours_for_opp(db, opportunity_id)

    committed_labor = round(sched_hours * implied_rate, 2) if (implied_rate and sched_hours) else None
    hours_var = round(sched_hours - est_hours, 1) if est_hours is not None else None
    labor_cost_var = (
        round(committed_labor - est_labor, 2)
        if (committed_labor is not None and est_labor is not None) else None
    )

    budget_margin = est.get("gross_margin")
    budget_margin_pct = est.get("gross_margin_pct")
    # Schedule-adjusted margin: booking more/less labour than budgeted moves the
    # margin by that labour cost; all other categories held at budget for now.
    sched_adj_margin = (
        round(budget_margin - labor_cost_var, 2)
        if (budget_margin is not None and labor_cost_var is not None) else budget_margin
    )
    sched_adj_pct = (
        round(100 * sched_adj_margin / contract, 1)
        if (sched_adj_margin is not None and contract) else None
    )

    # Committed POs already raised against this job's work tickets (real spend to date).
    try:
        committed = await committed_pos_for_opp(opportunity_id)
    except Exception as e:
        logger.warning(f"job_margin: committed-PO rollup failed for opp {opportunity_id}: {e}")
        committed = None

    def _z(x) -> float:
        return float(x) if x else 0.0

    # DIRECT cost categories only — these sum to EstimatedTotalCost and drive GROSS
    # margin. Overhead is a SEPARATE layer below gross margin (gross margin − overhead
    # = net profit), so it is kept out of this list to avoid double-counting.
    # committed_cost per row: scheduled labour for Labor; raised-PO spend for the rest.
    direct_categories = [
        {"category": "Labor",         "budget_cost": est.get("labor_cost"), "budget_hours": est_hours,
         "committed_cost": committed_labor},
        {"category": "Materials",     "budget_cost": est.get("material_cost"),
         "committed_cost": committed["materials"] if committed else None},
        {"category": "Equipment",     "budget_cost": est.get("equipment_cost"),
         "committed_cost": committed["equipment"] if committed else None},
        {"category": "Subcontractor", "budget_cost": est.get("sub_cost"),
         "committed_cost": committed["sub"] if committed else None},
        {"category": "Other",         "budget_cost": est.get("other_cost"),
         "committed_cost": round(committed["other"] + committed["labor"], 2) if committed else None},
    ]

    # Committed-adjusted projection: labour at the scheduled cost, and each non-labour
    # direct category at the HIGHER of committed-so-far or budget (an honest floor — you
    # have at least committed this much, and the budget may still be spent on top).
    committed_adj_margin = committed_adj_pct = None
    if committed is not None and contract is not None:
        proj_labor = committed_labor if committed_labor is not None else _z(est_labor)
        proj_cost = (
            _z(proj_labor)
            + max(committed["materials"], _z(est.get("material_cost")))
            + max(committed["equipment"], _z(est.get("equipment_cost")))
            + max(committed["sub"], _z(est.get("sub_cost")))
            + max(committed["other"] + committed["labor"], _z(est.get("other_cost")))
        )
        committed_adj_margin = round(contract - proj_cost, 2)
        committed_adj_pct = round(100 * committed_adj_margin / contract, 1) if contract else None

    try:
        lines = await _fetch_lines(opportunity_id)
    except Exception:
        lines = []

    return {
        "opportunity_id": opportunity_id,
        "name": h.get("name"),
        "number": h.get("number"),
        "property": h.get("property"),
        "status": h.get("status"),
        "percent_complete": o.get("PercentComplete"),
        "revenue": {"contract": contract, "basis": basis},
        "budget": {
            "direct_cost": est.get("cost"),          # EstimatedTotalCost = sum of direct categories (excl overhead)
            "direct_categories": direct_categories,
            "gross_margin": budget_margin,           # revenue − direct cost
            "gross_margin_pct": budget_margin_pct,
            "overhead": est.get("overhead"),         # separate layer below gross margin
            "net_profit": est.get("net_profit"),     # gross margin − overhead
            "net_profit_pct": est.get("net_profit_pct"),
            "labor_hours": est_hours,
            "labor_cost": est_labor,
        },
        "labor": {
            "implied_rate": implied_rate,
            "estimated_hours": est_hours,
            "scheduled_hours": round(sched_hours, 1),
            "hours_variance": hours_var,
            "committed_cost": committed_labor,
            "cost_variance": labor_cost_var,
            "actual_hours": act.get("labor_hours"),
        },
        "actual": {
            "cost": act.get("cost"),
            "earned_revenue": act.get("revenue"),
            "gross_margin_pct": act.get("gross_margin_pct"),
        },
        "committed": ({
            "by_category": committed["by_category"],
            "materials": committed["materials"],
            "equipment": committed["equipment"],
            "sub": committed["sub"],
            "other": committed["other"],
            "labor": committed["labor"],
            "direct_total": committed["total"],
            "extra_costs_total": committed["extra_costs_total"],
            "receipt_count": committed["receipt_count"],
            "ticket_count": committed["ticket_count"],
            "receipts": committed["receipts"],
        } if committed is not None else None),
        "projection": {
            "schedule_adjusted_margin": sched_adj_margin,
            "schedule_adjusted_pct": sched_adj_pct,
            "committed_adjusted_margin": committed_adj_margin,
            "committed_adjusted_pct": committed_adj_pct,
        },
        "service_lines": lines,
        "assumptions": [
            "GROSS margin = revenue − direct cost (labour/materials/equipment/sub/other). "
            "Overhead is a separate layer below it: gross margin − overhead = net profit.",
            "Labour rate is derived from the estimate (EstimatedLaborCost / EstimatedLaborHours).",
            "Schedule-adjusted margin moves the budgeted GROSS margin by the cost of labour "
            "hours booked on the board above/below the estimate; other direct costs stay at budget.",
            "Committed = Purchase Receipts (POs) already raised against this job's work tickets, "
            "by category (pre-tax line cost; receipt tax/freight is in extra_costs_total). "
            "Committed-adjusted margin = labour at the scheduled cost + each non-labour category at "
            "the higher of committed-so-far or budget.",
            "Actuals are Aspire job-to-date totals and grow as costs post.",
        ],
        "aspire_url": h.get("aspire_url"),
    }


# ── Job margin what-if planning (Phase 2): plan POs/labour, see the margin move ─

class PlannedMaterial(BaseModel):
    description: Optional[str] = None
    vendor:      Optional[str] = None
    qty:         Optional[float] = None
    unit_cost:   Optional[float] = None
    amount:      Optional[float] = None   # explicit line total; overrides qty × unit_cost
    raised:      bool = False             # this line is now a real PO → counted via committed, not planned
    receipt_id:  Optional[int] = None     # the Aspire ReceiptID once raised


class JobMarginPlan(BaseModel):
    materials:      list[PlannedMaterial] = []
    labor_hours:    Optional[float] = None   # direct hours override
    labor_days:     Optional[float] = None   # with labor_crew → hours = days × crew × hours_per_day
    labor_crew:     Optional[float] = None
    hours_per_day:  Optional[float] = None
    equipment_cost: Optional[float] = None
    sub_cost:       Optional[float] = None
    other_cost:     Optional[float] = None
    notes:          Optional[str] = None


@router.post("/job-margin/{opportunity_id}/plan")
async def job_margin_plan(opportunity_id: int, plan: JobMarginPlan):
    """What-if margin planning for ONE job (read-only — nothing is written to Aspire).

    The PM supplies planned purchasing/resource decisions — materials (with vendor,
    qty, unit cost), and optionally a labour plan (hours, or crew × days) and
    equipment/sub/other overrides. Returns the projected GROSS margin with those
    decisions applied, next to the estimate budget, plus a per-vendor material
    breakdown so you can see where the spend — and the margin — goes.

    Any category not supplied falls back to the estimate budget, so a partial plan
    (e.g. just materials) still projects a full margin.
    """
    from app.api.estimates import _fetch_header, _shape_header
    from app.api.aspire_field import committed_pos_for_opp

    o = await _fetch_header(opportunity_id)
    if not o:
        raise HTTPException(status_code=404, detail=f"No opportunity {opportunity_id}")
    h = _shape_header(o)
    est = h["estimate"]

    contract = h.get("won_dollars") or est.get("price")
    est_hours = est.get("labor_hours")
    est_labor = est.get("labor_cost")
    implied_rate = round(est_labor / est_hours, 2) if (est_labor and est_hours) else None

    # Committed POs already raised against this job (real spend the plan layers on top of).
    try:
        committed = await committed_pos_for_opp(opportunity_id)
    except Exception as e:
        logger.warning(f"job_margin_plan: committed-PO rollup failed for opp {opportunity_id}: {e}")
        committed = None

    # ── Labour: scenario hours > crew×days > current schedule > estimate ──────
    hpd = plan.hours_per_day or DEFAULT_HOURS_PER_DAY
    if plan.labor_hours is not None:
        planned_hours, labor_source = plan.labor_hours, "scenario_hours"
    elif plan.labor_days is not None and plan.labor_crew is not None:
        planned_hours, labor_source = plan.labor_days * plan.labor_crew * hpd, "scenario_crew_days"
    else:
        sched = await _scheduled_hours_for_opp(await _db(), opportunity_id)
        if sched > 0:
            planned_hours, labor_source = sched, "current_schedule"
        else:
            planned_hours, labor_source = (est_hours or 0.0), "estimate"
    planned_labor_cost = round(planned_hours * implied_rate, 2) if implied_rate else None

    def _z(x) -> float:
        return float(x) if x else 0.0

    committed_material  = _z(committed["materials"]) if committed else 0.0
    committed_equipment = _z(committed["equipment"]) if committed else 0.0
    committed_sub       = _z(committed["sub"]) if committed else 0.0
    committed_other     = round(_z(committed["other"]) + _z(committed["labor"]), 2) if committed else 0.0

    # ── Materials: planned lines are ADDITIONAL purchases on top of what's committed ──
    # A line marked `raised` is already a real PO, so it has flowed into `committed`; we
    # keep showing it (badged) but exclude it from planned_additional to avoid double-count.
    mat_lines, by_vendor, mat_total, raised_total = [], {}, 0.0, 0.0
    for m in plan.materials:
        amt = m.amount if m.amount is not None else ((m.qty or 0) * (m.unit_cost or 0))
        amt = round(float(amt or 0), 2)
        ven = (m.vendor or "").strip() or "Unassigned"
        mat_lines.append({"description": m.description, "vendor": ven,
                          "qty": m.qty, "unit_cost": m.unit_cost, "amount": amt,
                          "raised": bool(m.raised), "receipt_id": m.receipt_id})
        if m.raised:
            raised_total += amt
            continue   # counted via committed, not planned_additional
        mat_total += amt
        bv = by_vendor.setdefault(ven, {"vendor": ven, "cost": 0.0, "items": 0})
        bv["cost"] = round(bv["cost"] + amt, 2)
        bv["items"] += 1
    has_materials = any(not m.raised for m in plan.materials)
    planned_additional_material = round(mat_total, 2)
    budget_material = _z(est.get("material_cost"))
    if committed_material > 0 or has_materials:
        projected_material = round(committed_material + planned_additional_material, 2)
        material_basis = "committed_plus_plan"
    else:
        projected_material = est.get("material_cost")
        material_basis = "budget"
    remaining_material_budget = round(budget_material - committed_material, 2)

    # Equipment/sub/other: an explicit override sets the total; otherwise the higher of
    # committed-so-far or budget (an honest floor when POs are already out against them).
    planned_equipment = plan.equipment_cost if plan.equipment_cost is not None else max(committed_equipment, _z(est.get("equipment_cost")))
    planned_sub       = plan.sub_cost       if plan.sub_cost       is not None else max(committed_sub,       _z(est.get("sub_cost")))
    planned_other     = plan.other_cost     if plan.other_cost     is not None else max(committed_other,     _z(est.get("other_cost")))

    projected_direct = round(
        _z(planned_labor_cost) + _z(projected_material)
        + _z(planned_equipment) + _z(planned_sub) + _z(planned_other), 2)
    projected_gm = round(contract - projected_direct, 2) if contract is not None else None
    projected_gm_pct = round(100 * projected_gm / contract, 1) if (projected_gm is not None and contract) else None
    overhead = est.get("overhead")
    projected_net = round(projected_gm - _z(overhead), 2) if projected_gm is not None else None

    budget_gm = est.get("gross_margin")
    budget_gm_pct = est.get("gross_margin_pct")
    margin_delta = round(projected_gm - budget_gm, 2) if (projected_gm is not None and budget_gm is not None) else None
    material_delta = round(_z(projected_material) - budget_material, 2)
    labor_delta = (
        round(_z(planned_labor_cost) - _z(est_labor), 2)
        if (planned_labor_cost is not None and est_labor is not None) else None
    )

    return {
        "opportunity_id": opportunity_id,
        "name": h.get("name"),
        "number": h.get("number"),
        "property": h.get("property"),
        "revenue": {"contract": contract, "basis": "won_contract" if h.get("won_dollars") else "estimate"},
        "budget": {
            "gross_margin": budget_gm,
            "gross_margin_pct": budget_gm_pct,
            "direct_cost": est.get("cost"),
            "labor_cost": est_labor,
            "material_cost": est.get("material_cost"),
            "equipment_cost": est.get("equipment_cost"),
            "sub_cost": est.get("sub_cost"),
            "other_cost": est.get("other_cost"),
            "overhead": overhead,
            "net_profit": est.get("net_profit"),
        },
        "plan": {
            "labor": {
                "hours": round(planned_hours, 1),
                "source": labor_source,
                "rate": implied_rate,
                "cost": planned_labor_cost,
            },
            "materials": {
                "total": projected_material,              # committed + planned additions
                "basis": material_basis,
                "committed": round(committed_material, 2),
                "planned_additional": planned_additional_material,   # excludes raised lines
                "raised_from_plan": round(raised_total, 2),          # plan lines already turned into POs
                "budget": est.get("material_cost"),
                "remaining_budget": remaining_material_budget,   # budget − committed (neg = already over)
                "from_plan": has_materials,
                "by_vendor": sorted(by_vendor.values(), key=lambda x: -x["cost"]),
                "lines": mat_lines,
            },
            "equipment_cost": planned_equipment,
            "sub_cost": planned_sub,
            "other_cost": planned_other,
            "direct_cost": projected_direct,
            "projected_gross_margin": projected_gm,
            "projected_gross_margin_pct": projected_gm_pct,
            "projected_net_profit": projected_net,
        },
        "committed": ({
            "by_category": committed["by_category"],
            "materials": committed["materials"],
            "equipment": committed["equipment"],
            "sub": committed["sub"],
            "other": committed["other"],
            "labor": committed["labor"],
            "direct_total": committed["total"],
            "extra_costs_total": committed["extra_costs_total"],
            "receipt_count": committed["receipt_count"],
            "ticket_count": committed["ticket_count"],
            "receipts": committed["receipts"],
        } if committed is not None else None),
        "vs_budget": {
            "margin_delta": margin_delta,
            "margin_pct_delta": round(projected_gm_pct - budget_gm_pct, 1) if (projected_gm_pct is not None and budget_gm_pct is not None) else None,
            "material_delta": material_delta,
            "labor_delta": labor_delta,
        },
        "notes": plan.notes,
        "assumptions": [
            "Read-only what-if — nothing is written to Aspire.",
            "GROSS margin = revenue − direct cost (labour/materials/equipment/sub/other); overhead is below it.",
            "Labour cost = planned hours × rate derived from the estimate (EstLaborCost / EstLaborHours). "
            "Hours come from the scenario, else the current board schedule, else the estimate.",
            "Committed = Purchase Receipts already raised against this job's work tickets (pre-tax). "
            "Projected materials = committed + your planned additions; remaining_budget = estimate "
            "material budget − committed (negative means materials are already over budget).",
            "Equipment/sub/other use your override if given, else the higher of committed-so-far or "
            "budget. Any category with no commitment and no override stays at the estimate budget.",
        ],
        "aspire_url": h.get("aspire_url"),
    }


# ── Lock in a plan line as a real PO (Aspire write) — confirm-first ───────────

class RaisePOLine(BaseModel):
    description:     str
    qty:             float = 1
    unit_cost:       float = 0
    catalog_item_id: Optional[int] = None   # links the line back to the estimate's WorkTicketItem


class RaisePORequest(BaseModel):
    lines:          list[RaisePOLine] = []
    vendor:         Optional[str] = None    # vendor name (resolved to a VendorID)
    vendor_id:      Optional[int] = None    # explicit VendorID (skips name resolution)
    work_ticket_id: Optional[int] = None    # which of the job's tickets to allocate to
    requester_name: Optional[str] = None
    notes:          Optional[str] = None
    confirm:        bool = False            # must be true to actually write to Aspire


@router.post("/job-margin/{opportunity_id}/raise-po")
async def job_margin_raise_po(opportunity_id: int, req: RaisePORequest):
    """Turn a planned material line into a REAL Purchase Order in Aspire (write).

    Two-step by design, so nothing is written by accident:
      • confirm=false (default) → resolves the vendor + work ticket and returns a PREVIEW
        (status "preview") of exactly what would be created, OR asks for a missing piece
        (status "needs_vendor" with candidates, or "needs_work_ticket" with the job's tickets).
      • confirm=true → creates the Aspire Receipt (PO) and returns status "created" with the
        ReceiptID / PO number. The new PO then shows up in the job's committed spend.

    The caller (the agent) must show the preview to the user and get an explicit yes before
    sending confirm=true. A raised PO is a 'New' receipt in Aspire — reversible (void/delete)
    until the vendor invoice is received.
    """
    from app.api.estimates import _fetch_header, _shape_header
    from app.api.aspire_field import (
        _resolve_vendors, create_field_purchase_order, _aspire,
    )
    import json as _json

    lines = [l for l in req.lines if (l.description or "").strip()]
    if not lines:
        raise HTTPException(status_code=400, detail="At least one line with a description is required")

    o = await _fetch_header(opportunity_id)
    if not o:
        raise HTTPException(status_code=404, detail=f"No opportunity {opportunity_id}")
    h = _shape_header(o)
    job_name = h.get("name")

    # ── Resolve vendor ───────────────────────────────────────────────────────
    vendor_id = req.vendor_id
    vendor_name = None
    if vendor_id is not None:
        cands = []
        try:
            vres = _aspire._extract_list(await _aspire._get("Vendors", {
                "$filter": f"VendorID eq {vendor_id}", "$select": "VendorID,VendorName", "$top": "1"}))
            if vres:
                vendor_name = vres[0].get("VendorName")
        except Exception as e:
            logger.warning(f"raise-po: vendor id lookup failed: {e}")
    else:
        cands = await _resolve_vendors(req.vendor or "")
        if not cands:
            return {"status": "needs_vendor", "opportunity_id": opportunity_id,
                    "message": f"No Aspire vendor matches '{(req.vendor or '').strip()}'. "
                               "Give an exact vendor name or a vendor_id.",
                    "candidates": []}
        if len(cands) > 1:
            return {"status": "needs_vendor", "opportunity_id": opportunity_id,
                    "message": f"{len(cands)} vendors match '{(req.vendor or '').strip()}'. "
                               "Pick one and resend with vendor_id.",
                    "candidates": cands[:20]}
        vendor_id = cands[0]["vendor_id"]
        vendor_name = cands[0]["vendor_name"]

    # ── Resolve work ticket (required for a job PO — never auto-pick) ─────────
    if req.work_ticket_id is None:
        try:
            tix = _aspire._extract_list(await _aspire._get("WorkTickets", {
                "$filter": f"OpportunityID eq {opportunity_id}",
                "$select": "WorkTicketID,WorkTicketNumber,WorkTicketStatusName,ScheduledStartDate",
                "$orderby": "ScheduledStartDate", "$top": "100"}))
        except Exception as e:
            logger.warning(f"raise-po: ticket list failed: {e}")
            tix = []
        return {"status": "needs_work_ticket", "opportunity_id": opportunity_id,
                "job_name": job_name,
                "message": "Which work ticket should this PO allocate to? Resend with work_ticket_id.",
                "tickets": [{"work_ticket_id": t.get("WorkTicketID"),
                             "number": t.get("WorkTicketNumber"),
                             "status": t.get("WorkTicketStatusName"),
                             "scheduled_start": (t.get("ScheduledStartDate") or "")[:10]}
                            for t in tix]}

    # ── Build the line preview ────────────────────────────────────────────────
    preview_lines, total = [], 0.0
    for l in lines:
        amt = round(float(l.qty or 0) * float(l.unit_cost or 0), 2)
        total += amt
        preview_lines.append({"description": l.description.strip(), "qty": l.qty,
                              "unit_cost": l.unit_cost, "amount": amt,
                              "catalog_item_id": l.catalog_item_id})
    total = round(total, 2)

    if not req.confirm:
        return {
            "status": "preview",
            "opportunity_id": opportunity_id,
            "job_name": job_name,
            "would_create": {
                "vendor_id": vendor_id,
                "vendor_name": vendor_name,
                "work_ticket_id": req.work_ticket_id,
                "lines": preview_lines,
                "total": total,
            },
            "message": f"Ready to raise a PO to {vendor_name or vendor_id} for ${total:,.2f} "
                       f"({len(preview_lines)} line(s)) on work ticket {req.work_ticket_id}. "
                       "Confirm with the user, then resend with confirm=true.",
        }

    # ── Confirmed → write to Aspire via the proven field-PO path ───────────────
    items_json = _json.dumps([
        {"description": l.description.strip(), "qty": l.qty, "unit_cost": l.unit_cost,
         **({"catalog_item_id": l.catalog_item_id} if l.catalog_item_id else {})}
        for l in lines
    ])
    result = await create_field_purchase_order(
        requester_name=req.requester_name or "Claude (margin cockpit)",
        vendor_id=vendor_id,
        vendor_name=vendor_name or str(vendor_id),
        work_ticket_id=req.work_ticket_id,
        opportunity_id=opportunity_id,
        job_name=job_name,
        notes=req.notes or "",
        items_json=items_json,
    )
    return {
        "status": "created",
        "opportunity_id": opportunity_id,
        "job_name": job_name,
        "receipt_id": result.get("receipt_id"),
        "po_number": result.get("display_number") or result.get("receipt_number"),
        "vendor_name": vendor_name,
        "work_ticket_id": req.work_ticket_id,
        "total": result.get("total", total),
        "lines": len(lines),
        "note": "PO raised in Aspire (status New). It now counts in this job's committed spend; "
                "re-run the margin plan with this line marked raised to avoid double-counting.",
    }


# ── Portfolio margin-fade scan (P3 core): which jobs are losing margin? ───────

@router.get("/margin-portfolio")
async def margin_portfolio(
    min_complete:   float = Query(10, description="ignore jobs below this %% complete — no meaningful actuals yet"),
    fade_threshold: float = Query(5,  description="flag when actual GM%% is this many points below budget"),
    min_risk_dollars: float = Query(500, description="also flag when the GM erosion is at least this many $, even under the point threshold"),
    labour_overrun: float = Query(10, description="flag when actual labour hours exceed estimate by this %%"),
    min_est_hours:  float = Query(40, description="only judge labour overrun when the estimate has at least this many hours (ignores placeholder estimates)"),
    min_contract:   float = Query(0,  description="ignore jobs below this contract $ (0 = no floor)"),
    limit:          int   = Query(100),
):
    """Scan every in-production construction job and rank them by MARGIN FADE — worst first.

    One pass over the Aspire construction opportunities (budget GM%, actual GM%, labour
    hours, % complete all come off the header), so it answers "which jobs are losing
    margin and why?" across the whole book without opening each cockpit. Two header-level
    fade signals (no per-job calls):
      • actuals lagging — actual GM% below budget by >= fade_threshold (only once a job is
        >= min_complete, so barely-started jobs with no actuals aren't flagged)
      • labour over-running — actual labour hours above the estimate by >= labour_overrun %%

    Returns every active job (ranked, each with a `fading` flag + `drivers`) plus a summary
    of how many are fading and the total gross margin $ at risk. Drill into any one with
    get_job_margin, and plan the recovery with plan_job_margin / raise_purchase_order.
    (Committed-PO and board-schedule fade are a deeper per-job enrichment, not in this fast scan.)
    """
    try:
        opps = await _aspire.get_construction_opportunities(year=date.today().year)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to fetch construction opportunities: {e}")

    web_base = (settings.ASPIRE_WEB_URL or "https://cloud.youraspire.com/app").rstrip("/")
    jobs = []
    for o in opps:
        # Active in-production jobs only: Won, not yet complete (no CompleteDate and
        # PercentComplete < 100%). Complete/Lost and finished jobs are excluded.
        if (o.get("OpportunityStatusName") or "").lower() != "won":
            continue
        if (o.get("CompleteDate") or "").strip():
            continue

        pc       = _f(o.get("PercentComplete"))          # Aspire fraction 0..1
        if pc is not None and pc >= 1.0:
            continue
        pc_pct   = round(pc * 100, 1) if pc is not None else None
        contract = _f(o.get("WonDollars")) or _f(o.get("EstimatedDollars"))
        if min_contract and (contract or 0) < min_contract:
            continue
        bgm      = _f(o.get("EstimatedGrossMarginPercent"))
        agm      = _f(o.get("ActualGrossMarginPercent"))
        est_h    = _f(o.get("EstimatedLaborHours"))
        act_h    = _f(o.get("ActualLaborHours"))

        drivers: list[str] = []

        # 1) Actuals lagging budget (needs enough progress to be meaningful)
        fade_points = fade_dollars = None
        has_actuals = pc_pct is not None and pc_pct >= min_complete and agm is not None and agm != 0
        if has_actuals and bgm is not None:
            fade_points = round(bgm - agm, 1)
            if contract:
                fade_dollars = round((bgm - agm) / 100.0 * contract)
        # Margin $ at risk = the erosion only (jobs beating budget don't count against us)
        at_risk = fade_dollars if (fade_dollars is not None and fade_points is not None and fade_points > 0) else 0
        # Flag on EITHER a meaningful point drop OR a material $ erosion (so a big job
        # fading just under the point threshold still surfaces).
        if fade_points is not None and fade_points > 0 and (fade_points >= fade_threshold or at_risk >= min_risk_dollars):
            risk_txt = f", ~${at_risk:,.0f} at risk" if at_risk else ""
            drivers.append(f"Actual GM {round(agm, 1)}% vs budget {round(bgm, 1)}% (-{fade_points:.0f} pts{risk_txt})")

        # 2) Labour hours over-running the estimate (ignore placeholder estimates)
        labour_overrun_pct = None
        if est_h and est_h >= min_est_hours and act_h:
            labour_overrun_pct = round((act_h - est_h) / est_h * 100)
            if labour_overrun_pct >= labour_overrun:
                drivers.append(f"Labour {round(act_h)}h actual vs {round(est_h)}h est (+{labour_overrun_pct:.0f}%)")

        fading = len(drivers) > 0

        jobs.append({
            "opportunity_id":   o.get("OpportunityID"),
            "name":             o.get("OpportunityName"),
            "number":           o.get("OpportunityNumber"),
            "property":         o.get("PropertyName"),
            "status":           o.get("OpportunityStatusName"),
            "percent_complete": pc_pct,
            "contract":         contract,
            "budget_gm_pct":    round(bgm, 1) if bgm is not None else None,
            "actual_gm_pct":    round(agm, 1) if agm is not None else None,
            "fade_points":      fade_points,
            "margin_at_risk":   at_risk,
            "labour":           {"estimated_hours": est_h, "actual_hours": act_h,
                                 "overrun_pct": labour_overrun_pct},
            "fading":           fading,
            "drivers":          drivers,
            "aspire_url":       f"{web_base}/opportunities/details/{o.get('OpportunityID')}" if o.get("OpportunityID") else None,
        })

    # Worst first — by GM $ at risk, then labour overrun (magnitude leads, so a big job
    # eroding margin tops the list whether or not it tripped the point threshold).
    jobs.sort(key=lambda j: (
        j["margin_at_risk"] or 0,
        j["labour"]["overrun_pct"] or 0,
    ), reverse=True)

    fading = [j for j in jobs if j["fading"]]
    return {
        "scanned": len(jobs),
        "active_count": len(jobs),
        "fading_count": len(fading),
        "total_margin_at_risk": round(sum(j["margin_at_risk"] or 0 for j in fading)),
        "thresholds": {"min_complete": min_complete, "fade_threshold": fade_threshold,
                       "min_risk_dollars": min_risk_dollars, "labour_overrun": labour_overrun,
                       "min_est_hours": min_est_hours, "min_contract": min_contract},
        "jobs": jobs[:limit],
        "assumptions": [
            "In-production construction jobs only (Aspire status 'Won').",
            "GROSS margin fade = budget GM%% − actual GM%%, from the Aspire opportunity header; "
            "only counted once a job is past min_complete so new jobs aren't flagged on empty actuals.",
            "Labour overrun = actual labour hours vs estimate, also from the header.",
            "Margin $ at risk = fade points × contract, erosion only. For the full picture on one job "
            "(committed POs, board schedule, what-if), use get_job_margin / plan_job_margin.",
        ],
    }


def _fade_money(x) -> str:
    try:
        return f"${float(x):,.0f}"
    except (TypeError, ValueError):
        return "—"


def _fade_digest_html(r: dict) -> str:
    """Render the margin-fade portfolio scan as an HTML email body (the weekly digest)."""
    d = date.today()
    today = f"{d:%B} {d.day}, {d.year}"
    fading = [j for j in r.get("jobs", []) if j.get("fading")]
    NAVY, TEAL, RED, GREY = "#1A5376", "#0f766e", "#dc2626", "#64748b"

    if fading:
        rows = ""
        for j in fading:
            bgm, agm = j.get("budget_gm_pct"), j.get("actual_gm_pct")
            gm_trail = (
                f"<span style='color:{TEAL};font-weight:700'>{round(bgm)}%</span>"
                f"<span style='color:#cbd5e1'> &rarr; </span>"
                f"<span style='color:{RED};font-weight:700'>{round(agm)}%</span>"
                if (bgm is not None and agm is not None) else "&mdash;"
            )
            drivers = "<br>".join(j.get("drivers") or [])
            rows += f"""
          <tr>
            <td style="padding:10px 12px;border-bottom:1px solid #eef2f7">
              <a href="{j.get('aspire_url')}" style="color:{NAVY};font-weight:700;text-decoration:none">{j.get('name') or '(unnamed)'}</a>
              <div style="color:{GREY};font-size:12px">{j.get('property') or ''} &middot; {round(j.get('percent_complete') or 0)}% complete &middot; {_fade_money(j.get('contract'))} contract</div>
              <div style="color:#334155;font-size:12px;margin-top:3px">{drivers}</div>
            </td>
            <td style="padding:10px 12px;border-bottom:1px solid #eef2f7;text-align:center;white-space:nowrap">{gm_trail}</td>
            <td style="padding:10px 12px;border-bottom:1px solid #eef2f7;text-align:right;font-weight:800;color:{RED};white-space:nowrap">{_fade_money(j.get('margin_at_risk'))}</td>
          </tr>"""
        body = f"""
      <p style="font-size:15px;margin:0 0 16px">
        <b>{r['fading_count']}</b> of <b>{r['active_count']}</b> active construction jobs are fading &mdash;
        about <b style="color:{RED}">{_fade_money(r['total_margin_at_risk'])}</b> of gross margin at risk.
      </p>
      <table style="width:100%;border-collapse:collapse;font-size:14px">
        <tr style="color:{GREY};font-size:11px;text-transform:uppercase;letter-spacing:.04em;text-align:left">
          <th style="padding:6px 12px">Job</th>
          <th style="padding:6px 12px;text-align:center">Budget &rarr; Actual GM</th>
          <th style="padding:6px 12px;text-align:right">At risk</th>
        </tr>{rows}
      </table>
      <p style="font-size:13px;color:{GREY};margin:18px 0 0">
        Open any job in Aspire from the links above, or ask Claude &ldquo;show me the margin on &lt;job&gt;&rdquo; to drill in and plan a recovery.
      </p>"""
    else:
        body = f"""<p style="font-size:15px;margin:0">All <b>{r['active_count']}</b> active construction jobs are tracking at or above budget margin. Nothing fading this week.</p>"""

    return f"""
<html><body style="font-family:Arial,Helvetica,sans-serif;color:#1a1d23;max-width:680px;margin:0 auto">
  <div style="background:{NAVY};padding:20px 24px;border-radius:10px 10px 0 0">
    <h2 style="color:#fff;margin:0;font-size:18px">Construction Margin Watch</h2>
    <div style="color:#cfe0ec;font-size:13px;margin-top:3px">Weekly fade digest &middot; {today}</div>
  </div>
  <div style="border:1px solid #e5e7eb;border-top:none;border-radius:0 0 10px 10px;padding:20px 24px">
{body}
  </div>
</body></html>"""


@router.post("/margin-digest")
async def send_margin_digest(
    to:             str   = Query(..., description="recipient email(s), comma-separated"),
    fade_threshold: float = Query(5),
    min_risk_dollars: float = Query(500),
    labour_overrun: float = Query(10),
    min_complete:   float = Query(10),
    min_contract:   float = Query(0),
):
    """Build the margin-fade digest and EMAIL it (from the company mailbox) to `to`.

    This sends a real internal email — call it only when the user asked to send the digest.
    Runs the same scan as /margin-portfolio, renders it as the weekly digest, and sends via
    the shared mailer (same sender the training digests use, with the app-wide fallback).
    """
    recips = [a.strip() for a in (to or "").split(",") if a.strip()]
    if not recips:
        raise HTTPException(status_code=400, detail="Provide at least one recipient in `to`")

    r = await margin_portfolio(min_complete=min_complete, fade_threshold=fade_threshold,
                               min_risk_dollars=min_risk_dollars, labour_overrun=labour_overrun,
                               min_est_hours=40, min_contract=min_contract, limit=200)
    html = _fade_digest_html(r)
    subject = f"Construction margin watch — {r['fading_count']} job(s) fading (~${r['total_margin_at_risk']:,.0f} at risk)"

    from app.api.training import _Mailer
    sent_from = await _Mailer().email(recips, subject, html, who="margin-digest")
    if not sent_from:
        raise HTTPException(status_code=502, detail="Email could not be sent (mail not configured or Graph refused the sender).")

    return {"sent": True, "to": recips, "from": sent_from, "subject": subject,
            "active_count": r["active_count"], "fading_count": r["fading_count"],
            "total_margin_at_risk": r["total_margin_at_risk"]}


# ── Pipeline (whole queue: schedule + crew + $ + billing) ─────────────────────

_pipeline_inv_cache: dict[int, tuple[dict, float]] = {}
_PIPELINE_INV_TTL = 600  # 10 min — invoice totals per job


async def _opp_invoice_totals(opp_id: int) -> dict:
    """Invoiced / collected / outstanding + last invoice date for one job (Aspire,
    non-void, this opportunity's line share). Cached 10 min."""
    import time as _t
    hit = _pipeline_inv_cache.get(opp_id)
    if hit and (_t.time() - hit[1]) < _PIPELINE_INV_TTL:
        return hit[0]
    from app.api.customer_dashboard import _fetch_opp_invoices

    def _num(v):
        try:
            return float(v) if v is not None else 0.0
        except (TypeError, ValueError):
            return 0.0
    inv = out = 0.0
    last = None
    count = 0
    for i in await _fetch_opp_invoices(opp_id):
        if str(i.get("InvoiceVoid")).upper() == "Y":
            continue
        line = next((o for o in (i.get("InvoiceOpportunities") or []) if o.get("OpportunityID") == opp_id), {})
        inv += _num(line.get("TotalAmount") or line.get("Amount"))
        out += _num(i.get("AmountRemaining"))
        count += 1
        d = (i.get("InvoiceDate") or "")[:10] or None
        if d and (last is None or d > last):
            last = d
    res = {"invoiced": round(inv, 2), "collected": round(inv - out, 2),
           "outstanding": round(out, 2), "invoice_count": count, "last_invoice_date": last}
    _pipeline_inv_cache[opp_id] = (res, _t.time())
    return res


async def _month_capacity(db: Database, y: int, m: int, cap_names: set) -> dict:
    """Same capacity basis as /revenue: active crew (excl. Dustin) × Mon–Thu days ×
    10 h, minus labelled-off Mon–Thu crew-days."""
    import calendar as _cal
    ndays = _cal.monthrange(y, m)[1]
    work_days = {date(y, m, d).isoformat() for d in range(1, ndays + 1) if date(y, m, d).weekday() <= 3}
    off = 0
    if cap_names and work_days:
        rows = await db._q(
            "SELECT DISTINCT lead_name, work_date FROM schedule_assignments WHERE work_date >= ? AND work_date <= ?",
            [f"{y:04d}-{m:02d}-01", f"{y:04d}-{m:02d}-{ndays:02d}"])
        for r in rows:
            rr = _row(r)
            if rr.get("lead_name") in cap_names and (rr.get("work_date") or "")[:10] in work_days:
                off += 1
    avail = max(0, len(cap_names) * len(work_days) - off) * DEFAULT_HOURS_PER_DAY
    return {"working_days": len(work_days), "off_crew_days": off, "available_hours": avail}


@router.get("/pipeline")
async def pipeline(months: int = Query(6), include_backlog: bool = Query(True),
                   include_invoices: bool = Query(True)):
    """The whole construction queue in one flat payload, for planning views:

    jobs        one row per job (aggregated by opportunity): schedule status, lead, crew,
                start/end, working days, scheduled vs estimate hours, contract $, earned,
                actual hours, % complete and — with include_invoices — invoiced /
                collected / outstanding to date. Won-but-unscheduled jobs are included
                (scheduled=false) when include_backlog.
    job_months  per job per month: scheduled hours + revenue (same rule as /revenue:
                job $ × month hours ÷ estimate hours, fallback = scheduled hours).
    crew_weeks  per crew member per week (Monday): hours booked and on which job — the
                resource-loading view. Uses the board's cell math (exceptions removed,
                one-day additions added).
    capacity    per month for `months` months from the current one: available crew
                hours (same basis as the board's ribbon), scheduled hours, utilisation.
    """
    months = max(1, min(12, months))
    today = date.today()
    db = await _db()
    rows = await db._q("SELECT * FROM schedule_blocks ORDER BY start_date, id", [])
    try:
        crew_rows = await _active_crew(db)
    except Exception:
        crew_rows = []
    try:
        opps = await _aspire.get_construction_opportunities(year=today.year)
    except Exception as e:
        logger.warning(f"pipeline: opps fetch failed: {e}")
        opps = []
    opp_by_id = {o.get("OpportunityID"): o for o in opps if o.get("OpportunityID") is not None}

    agg: dict = {}
    job_month_hours: dict = {}
    crew_weeks: dict = {}
    for r in rows:
        b = _shape_block(_row(r))
        if not _is_effective(b):
            continue
        oid = b.get("opportunity_id")
        key = f"opp-{oid}" if oid is not None else f"blk-{b['id']}"
        g = agg.setdefault(key, {
            "key": key, "opportunity_id": oid, "job": b.get("job_label") or "",
            "statuses": set(), "leads": [], "crew": [], "start_date": None, "end_date": None,
            "dates": set(), "scheduled_hours": 0.0, "hold_days": 0, "blocks": 0,
            "block_hours_budget": 0.0, "notes": [],
        })
        g["blocks"] += 1
        g["statuses"].add(b.get("status") or "tentative")
        if b.get("lead_name") and b["lead_name"] not in g["leads"]:
            g["leads"].append(b["lead_name"])
        for e in b.get("employees") or []:
            if e not in g["crew"]:
                g["crew"].append(e)
        ds = b.get("dates") or []
        if ds:
            g["start_date"] = min(filter(None, [g["start_date"], ds[0]]))
            g["end_date"] = max(filter(None, [g["end_date"], ds[-1]]))
        g["dates"].update(ds)
        g["scheduled_hours"] += _block_hours(b, None)
        g["block_hours_budget"] += float(b.get("budget_hours") or 0)
        g["hold_days"] += len([d for d in _expand_pauses(b.get("pauses")) if _parse(d).weekday() <= 4])
        if b.get("note"):
            g["notes"].append(b["note"])
        for mk in {d[:7] for d in ds}:
            job_month_hours[(key, mk)] = job_month_hours.get((key, mk), 0.0) + _block_hours(b, mk)
        # per-crew, per-day cells → weekly hours
        hpd = float(b.get("hours_per_day") or DEFAULT_HOURS_PER_DAY) or DEFAULT_HOURS_PER_DAY
        ex = set(b.get("exceptions") or [])
        cells = {f"{e}|{d}" for e in (b.get("employees") or []) for d in ds} - ex
        cells |= set(b.get("additions") or [])
        for c in cells:
            name, _, d = c.rpartition("|")
            try:
                wk = _monday(_parse(d)).isoformat()
            except Exception:
                continue
            ck = (name, wk, key)
            crew_weeks[ck] = crew_weeks.get(ck, 0.0) + hpd

    def _money(o, *ks):
        for k in ks:
            v = _pos(o.get(k)) if o else None
            if v:
                return v
        return None

    jobs = []
    for g in agg.values():
        o = opp_by_id.get(g["opportunity_id"])
        st = g["statuses"]
        status = "confirmed" if st == {"confirmed"} else ("tentative" if st == {"tentative"} else "mixed")
        est = _pos(o.get("EstimatedLaborHours")) if o else None
        jobs.append({
            "key": g["key"], "opportunity_id": g["opportunity_id"],
            "job": (o.get("PropertyName") if o else None) or g["job"],
            "opportunity_name": o.get("OpportunityName") if o else None,
            "scheduled": True, "status": status,
            "lead": ", ".join(g["leads"]), "crew": ", ".join(g["crew"]), "crew_size": len(g["crew"]),
            "start_date": g["start_date"], "end_date": g["end_date"],
            "working_days": len(g["dates"]), "hold_days": g["hold_days"],
            "scheduled_hours": round(g["scheduled_hours"], 1),
            "estimate_hours": round(est, 1) if est else (round(g["block_hours_budget"], 1) or None),
            "contract_value": _money(o, "WonDollars", "EstimatedDollars"),
            "earned_to_date": _pos(o.get("ActualEarnedRevenue")) if o else None,
            "actual_hours": _pos(o.get("ActualLaborHours")) if o else None,
            "pct_complete": round(float(o.get("PercentComplete") or 0) * 100, 1) if o else None,
            "job_status": o.get("JobStatusName") if o else None,
            "sales_rep": o.get("SalesRepContactName") if o else None,
            "customer": (o.get("BillingCompanyName") or None) if o else None,
            "note": " | ".join(g["notes"]) or None,
        })

    if include_backlog:
        try:
            arch = await db._q("SELECT opportunity_id FROM schedule_archived_jobs", [])
            archived = {r["opportunity_id"] for r in arch}
        except Exception:
            archived = set()
        sched_ids = {j["opportunity_id"] for j in jobs if j["opportunity_id"] is not None}
        for bl in await _backlog(opps):
            oid = bl.get("opportunity_id")
            if oid in sched_ids or oid in archived:
                continue
            o = opp_by_id.get(oid)
            est = _pos(o.get("EstimatedLaborHours")) if o else None
            jobs.append({
                "key": f"opp-{oid}", "opportunity_id": oid, "job": bl.get("label"),
                "opportunity_name": bl.get("opportunity_name"),
                "scheduled": False, "status": "unscheduled", "lead": "", "crew": "", "crew_size": 0,
                "start_date": bl.get("start_date"), "end_date": (o.get("EndDate") or "")[:10] or None if o else None,
                "working_days": 0, "hold_days": 0, "scheduled_hours": 0.0,
                "estimate_hours": round(est, 1) if est else None,
                "contract_value": _money(o, "WonDollars", "EstimatedDollars"),
                "earned_to_date": _pos(o.get("ActualEarnedRevenue")) if o else None,
                "actual_hours": _pos(o.get("ActualLaborHours")) if o else None,
                "pct_complete": round(float(o.get("PercentComplete") or 0) * 100, 1) if o else None,
                "job_status": o.get("JobStatusName") if o else None,
                "sales_rep": o.get("SalesRepContactName") if o else None,
            "customer": (o.get("BillingCompanyName") or None) if o else None,
                "note": None,
            })

    if include_invoices:
        import asyncio
        ids = [j["opportunity_id"] for j in jobs if j["opportunity_id"] is not None]
        sem = asyncio.Semaphore(6)

        async def _one(i):
            async with sem:
                try:
                    return i, await _opp_invoice_totals(i)
                except Exception as e:
                    logger.warning(f"pipeline invoices failed for {i}: {e}")
                    return i, None
        inv = dict(await asyncio.gather(*[_one(i) for i in ids]))
    else:
        inv = {}
    for j in jobs:
        t = inv.get(j["opportunity_id"]) or {}
        j["invoiced_to_date"] = t.get("invoiced")
        j["collected_to_date"] = t.get("collected")
        j["outstanding"] = t.get("outstanding")
        j["last_invoice_date"] = t.get("last_invoice_date")

    job_by_key = {j["key"]: j for j in jobs}
    job_months = []
    for (key, mk), hrs in sorted(job_month_hours.items(), key=lambda x: (x[0][1], x[0][0])):
        if hrs <= 0:
            continue
        j = job_by_key.get(key) or {}
        val = j.get("contract_value")
        est = j.get("estimate_hours") or j.get("scheduled_hours") or None
        job_months.append({
            "key": key, "job": j.get("job"), "month": mk, "hours": round(hrs, 1),
            "revenue": round(val * hrs / est, 2) if val and est else 0.0,
        })

    crew_out = [{"crew": n, "week": wk, "key": k, "job": (job_by_key.get(k) or {}).get("job"),
                 "hours": round(h, 1)}
                for (n, wk, k), h in sorted(crew_weeks.items(), key=lambda x: (x[0][1], x[0][0]))]

    cap_names = {c["name"] for c in crew_rows if (c["name"] or "").strip().lower().split(" ")[0] != "dustin"}
    capacity = []
    y, m = today.year, today.month
    for _ in range(months):
        mk = f"{y:04d}-{m:02d}"
        c = await _month_capacity(db, y, m, cap_names)
        sched = sum(r["hours"] for r in job_months if r["month"] == mk)
        capacity.append({
            "month": mk, "available_hours": c["available_hours"], "scheduled_hours": round(sched, 1),
            "open_hours": round(max(0.0, c["available_hours"] - sched), 1),
            "utilization_pct": round(100 * sched / c["available_hours"], 1) if c["available_hours"] else None,
            "capacity_crew": len(cap_names), "working_days": c["working_days"], "off_crew_days": c["off_crew_days"],
        })
        m += 1
        if m > 12:
            y, m = y + 1, 1

    jobs.sort(key=lambda j: (not j["scheduled"], j["start_date"] or "9999", j["job"] or ""))
    return {
        "today": today.isoformat(),
        "hours_per_day": DEFAULT_HOURS_PER_DAY,
        "crew": [c["name"] for c in crew_rows],
        "jobs": jobs,
        "job_months": job_months,
        "crew_weeks": crew_out,
        "capacity": capacity,
    }


_scope_cache: dict[int, tuple[str, float]] = {}
_SCOPE_TTL = 24 * 3600  # 1 day


@router.get("/job/{opp_id}/scope")
async def job_scope(opp_id: int):
    """Scope for the board popup — the SAME summary shown on the Construction Job
    (Projects) tab, so they match. Cached in-memory for a day so repeat clicks
    are instant and we don't re-summarise on every open."""
    import time as _t
    hit = _scope_cache.get(opp_id)
    if hit and (_t.time() - hit[1]) < _SCOPE_TTL:
        return {"opportunity_id": opp_id, "scope": hit[0], "cached": True}
    scope = ""
    try:
        from app.api.project_checkin import _fetch_scope_notes
        scope = await _fetch_scope_notes(opp_id)
    except Exception as e:
        logger.warning(f"scope fetch failed for {opp_id}: {e}")
    _scope_cache[opp_id] = (scope or "", _t.time())
    return {"opportunity_id": opp_id, "scope": scope or "", "cached": False}


async def _backlog(opps: Optional[list[dict]] = None) -> list[dict]:
    if opps is None:
        try:
            opps = await _aspire.get_construction_opportunities(year=date.today().year)
        except Exception as e:
            logger.warning(f"schedule backlog fetch failed: {e}")
            return []
    out = []
    for o in opps:
        if (o.get("OpportunityStatusName") or "").lower() != "won":
            continue
        js = (o.get("JobStatusName") or "").lower()
        # Skip finished or cancelled jobs (Aspire keeps these as Won opportunities
        # with JobStatusName "Complete" / "Canceled").
        if o.get("CompleteDate") or "complete" in js or "cancel" in js or float(o.get("PercentComplete") or 0) >= 1:
            continue
        out.append({
            "opportunity_id": o.get("OpportunityID"),
            "label": o.get("PropertyName") or o.get("OpportunityName") or "(unnamed)",
            "opportunity_name": o.get("OpportunityName"),
            "opp_number": o.get("OpportunityNumber"),
            "hours_est": o.get("EstimatedLaborHours"),
            "start_date": (o.get("StartDate") or "")[:10] or None,
        })
    out.sort(key=lambda x: (x["start_date"] or "9999", -(x["hours_est"] or 0)))
    return out


# ── Blocks ──────────────────────────────────────────────────────────────────────

class BlockBody(BaseModel):
    opportunity_id: Optional[int] = None
    job_label:      str
    start_date:     str
    hours:          Optional[float] = None
    hours_per_day:  Optional[float] = DEFAULT_HOURS_PER_DAY
    include_friday: bool = False
    employees:      list[str] = []
    lead_name:      Optional[str] = None
    note:           Optional[str] = None
    status:         str = "tentative"
    extra_days:     int = 0
    exceptions:     list[str] = []
    additions:      list[str] = []
    pauses:         list = []


@router.post("/block")
async def create_block(body: BlockBody):
    if not body.job_label or not body.start_date:
        raise HTTPException(400, "job_label and start_date are required")
    status = body.status if body.status in ("tentative", "confirmed") else "tentative"
    db = await _db()
    try:
        rows = await db._q(
            """INSERT INTO schedule_blocks
               (opportunity_id, job_label, start_date, hours, hours_per_day, include_friday, employees, lead_name, note, status, extra_days, exceptions, additions, pauses, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), datetime('now'))
               RETURNING *""",
            [body.opportunity_id, body.job_label.strip(), body.start_date[:10],
             body.hours, body.hours_per_day or DEFAULT_HOURS_PER_DAY,
             1 if body.include_friday else 0, json.dumps(body.employees or []),
             (body.lead_name or "").strip() or None,
             (body.note or "").strip() or None, status,
             max(0, int(body.extra_days or 0)), json.dumps(body.exceptions or []),
             json.dumps(body.additions or []), json.dumps(body.pauses or [])],
        )
        return _shape_block(_row(rows[0]))
    finally:
        pass  # shared connection — do not close


class BlockPatch(BaseModel):
    job_label:      Optional[str] = None
    start_date:     Optional[str] = None
    hours:          Optional[float] = None
    hours_per_day:  Optional[float] = None
    include_friday: Optional[bool] = None
    employees:      Optional[list[str]] = None
    lead_name:      Optional[str] = None
    note:           Optional[str] = None
    status:         Optional[str] = None
    extra_days:     Optional[int] = None
    exceptions:     Optional[list[str]] = None
    additions:      Optional[list[str]] = None
    pauses:         Optional[list] = None


@router.put("/block/{block_id}")
async def update_block(block_id: int, body: BlockPatch):
    sets, params = ["updated_at = datetime('now')"], []
    if body.lead_name is not None:     sets.append("lead_name = ?");     params.append((body.lead_name or "").strip() or None)
    if body.job_label is not None:     sets.append("job_label = ?");     params.append(body.job_label.strip())
    if body.start_date is not None:    sets.append("start_date = ?");    params.append(body.start_date[:10])
    if body.hours is not None:         sets.append("hours = ?");         params.append(body.hours)
    if body.hours_per_day is not None: sets.append("hours_per_day = ?"); params.append(body.hours_per_day or DEFAULT_HOURS_PER_DAY)
    if body.include_friday is not None:sets.append("include_friday = ?");params.append(1 if body.include_friday else 0)
    if body.employees is not None:     sets.append("employees = ?");     params.append(json.dumps(body.employees))
    if body.note is not None:          sets.append("note = ?");          params.append((body.note or "").strip() or None)
    if body.status is not None and body.status in ("tentative", "confirmed"):
        sets.append("status = ?"); params.append(body.status)
    if body.extra_days is not None:    sets.append("extra_days = ?");    params.append(max(0, int(body.extra_days)))
    if body.exceptions is not None:    sets.append("exceptions = ?");    params.append(json.dumps(body.exceptions))
    if body.additions is not None:     sets.append("additions = ?");     params.append(json.dumps(body.additions))
    if body.pauses is not None:        sets.append("pauses = ?");        params.append(json.dumps(body.pauses))
    params.append(block_id)
    db = await _db()
    try:
        rows = await db._q(f"UPDATE schedule_blocks SET {', '.join(sets)} WHERE id = ? RETURNING *", params)
        if not rows:
            raise HTTPException(404, "Block not found")
        return _shape_block(_row(rows[0]))
    finally:
        pass  # shared connection — do not close


@router.delete("/block/{block_id}")
async def delete_block(block_id: int):
    db = await _db()
    try:
        await db._x("DELETE FROM schedule_blocks WHERE id = ?", [block_id])
        return {"ok": True, "id": block_id}
    finally:
        pass  # shared connection — do not close


# ── Free labels (Away / Shop / Vacation) ──────────────────────────────────────────

class LabelBody(BaseModel):
    work_date: str
    lead_name: str
    job_label: str
    note:      Optional[str] = None


@router.post("/assignment")
async def create_label(body: LabelBody):
    if not body.work_date or not body.lead_name:
        raise HTTPException(400, "work_date and lead_name are required")
    db = await _db()
    try:
        rows = await db._q(
            """INSERT INTO schedule_assignments
               (work_date, lead_name, opportunity_id, job_label, note, sort_order, created_at, updated_at)
               VALUES (?, ?, NULL, ?, ?, 0, datetime('now'), datetime('now'))
               RETURNING id""",
            [body.work_date[:10], body.lead_name, (body.job_label or "").strip(), (body.note or "").strip() or None],
        )
        return {"id": rows[0]["id"]}
    finally:
        pass  # shared connection — do not close


@router.delete("/assignment/{assignment_id}")
async def delete_label(assignment_id: int):
    db = await _db()
    try:
        await db._x("DELETE FROM schedule_assignments WHERE id = ?", [assignment_id])
        return {"ok": True, "id": assignment_id}
    finally:
        pass  # shared connection — do not close


# ── Archive (hide queue jobs we're ignoring) ──────────────────────────────────────

class ArchiveBody(BaseModel):
    opportunity_id: int


@router.post("/archive")
async def archive_job(body: ArchiveBody):
    db = await _db()
    try:
        await db._x("INSERT OR IGNORE INTO schedule_archived_jobs (opportunity_id) VALUES (?)", [body.opportunity_id])
        return {"ok": True, "opportunity_id": body.opportunity_id}
    finally:
        pass  # shared connection — do not close


@router.delete("/archive/{opportunity_id}")
async def unarchive_job(opportunity_id: int):
    db = await _db()
    try:
        await db._x("DELETE FROM schedule_archived_jobs WHERE opportunity_id = ?", [opportunity_id])
        return {"ok": True, "opportunity_id": opportunity_id}
    finally:
        pass  # shared connection — do not close
