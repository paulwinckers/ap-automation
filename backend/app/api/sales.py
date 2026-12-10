"""
Sales activity layer — own-D1 CRUD for the sales team.

Scope (locked plan, see memory project-sales-activity-tracking):
  - sales_activities   notes / calls / meetings / emails / SITE VISITS, each anchored on the
                       spine customer_key (so PRE-opportunity leads work), with an optional
                       next_action_date (followup).
  - sales_tasks        LIVING work items spawned from a visit/note (assignee, due, status) —
                       held here (not Aspire) so they can be appended to, carry photos, be
                       marked done, and be surfaced by the agent as a "due" worklist.
  - sales_task_updates append log / progress thread on a task.
  - sales_attachments  pics/videos (R2) on an activity OR a task (shared pattern).

Step 2 = the capture API (create/append/attach/complete). The fan-out (create Aspire
opportunity / task / followup), the Claude tools, and the field form build on these.
"""
import json
import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel

from app.core.config import settings
from app.core.database import Database
from app.services import r2
from app.services.aspire import AspireClient
from app.api.auth import require_access, _get_current_user, current_actor, _require_admin
from app.api.construction_plan import get_db

router = APIRouter(prefix="/sales", tags=["sales"])
logger = logging.getLogger(__name__)
_aspire = AspireClient(sandbox=settings.ASPIRE_DASHBOARD_SANDBOX)

_TABLES = ("sales_activities", "sales_tasks", "sales_task_updates", "sales_attachments")
_ACTIVITY_TYPES = ("note", "call", "meeting", "email", "site_visit")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _actor(user: dict, provided: Optional[str]) -> Optional[str]:
    """Who to attribute a write to: an explicit value (the agent can pass the salesperson's
    name) wins; else the logged-in user; else None (e.g. service key with nothing supplied)."""
    if provided and provided.strip():
        return provided.strip()
    if user and user.get("email") and user.get("email") != "service":
        return user.get("name") or user.get("email")
    return None


def _actor_id(user: dict, provided_id: Optional[int]) -> Optional[int]:
    """The real user id to stamp on a write (directory identity): an explicit id wins (the
    agent/app can name the coworker); else the logged-in user's id; else None (service key)."""
    if provided_id:
        return provided_id
    if user and user.get("id") and user.get("id") != 0 and user.get("email") != "service":
        return user.get("id")
    return None


async def _user_name(db: Database, user_id: Optional[int]) -> Optional[str]:
    """Resolve a user id → display name (for stamping assignee text alongside the id)."""
    if not user_id:
        return None
    rows = await db._q("SELECT name, email FROM users WHERE id = ?", [user_id])
    if not rows:
        return None
    return rows[0].get("name") or rows[0].get("email")


def task_claude_prompt(task: dict) -> str:
    """What a 'Handle with Claude' button pre-types for a task (Darios connector does the rest)."""
    bits = [f"Darios task #{task.get('id')}: {task.get('title')}"]
    if task.get("customer_key"):
        bits.append(f"customer {task['customer_key']}")
    if task.get("due_date"):
        bits.append(f"due {task['due_date']}")
    if task.get("created_by"):
        bits.append(f"from {task['created_by']}")
    return (" · ".join(bits) + ". Open it with get_task (details + thread) and check the customer's "
            "history, then help me act on it — e.g. reply on the thread, update or finish the task, "
            "or create an Aspire issue. Confirm with me before changing anything.")


async def _resolve_assignee(db: Database, text: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    """Match a typed assignee ("Paul", "Paul Winckers", "paul@darios.ca") to ONE active user.
    Returns (user_id, display name), or (None, text) when there's no single match — e.g. a crew
    member without a portal login — so the task is still saved under the typed name."""
    t = (text or "").strip().lower()
    if not t:
        return None, text
    users = await db._q("SELECT id, name, email FROM users WHERE active = 1", [])
    for key in ("email", "name"):
        hits = [u for u in users if (u.get(key) or "").strip().lower() == t]
        if len(hits) == 1:
            return hits[0]["id"], hits[0].get("name") or hits[0].get("email")
    firsts = [u for u in users if (u.get("name") or "").strip().lower().split(" ")[0] == t]
    if len(firsts) == 1:
        return firsts[0]["id"], firsts[0].get("name")
    return None, text


@router.get("/assignees", dependencies=[Depends(require_access)])
async def list_assignees(db: Database = Depends(get_db)):
    """Active users for the assignee / 'due from' picker (any logged-in user can read)."""
    rows = await db._q("SELECT id, name, email FROM users WHERE active = 1 ORDER BY name", [])
    return {"assignees": rows or []}


async def _attach_media(db: Database, parent_type: str, rows: list[dict]) -> None:
    """Attach presigned R2 media to each row in place (reads the small table, filters in memory)."""
    if not rows:
        return
    ids = {r["id"] for r in rows}
    by_parent: dict = defaultdict(list)
    try:
        for a in await db._q("SELECT * FROM sales_attachments WHERE parent_type = ?", [parent_type]):
            if a.get("parent_id") in ids:
                url = await r2.get_presigned_url(a["r2_key"], expires_in=6 * 3600)
                by_parent[a["parent_id"]].append({
                    "id": a["id"], "kind": a.get("kind"), "caption": a.get("caption"),
                    "file_name": a.get("file_name"), "url": url,
                })
    except Exception as e:
        logger.warning(f"attach media failed: {e}")
    for r in rows:
        r["attachments"] = by_parent.get(r["id"], [])


@router.get("/status", dependencies=[Depends(require_access)])
async def sales_status(db: Database = Depends(get_db)):
    """Row counts per sales table — confirms the schema exists and is reachable."""
    tables = {}
    for t in _TABLES:
        try:
            r = await db._q(f"SELECT COUNT(*) AS n FROM {t}", [])
            tables[t] = (r[0].get("n") if r else 0) or 0
        except Exception as e:
            tables[t] = f"ERR: {e}"
    return {"ok": all(isinstance(v, int) for v in tables.values()), "tables": tables}


# ── Activities (notes / calls / meetings / emails / site visits) ─────────────────

class ActivityIn(BaseModel):
    customer_key:     Optional[str] = None
    opportunity_id:   Optional[int] = None
    property_id:      Optional[int] = None
    type:             str = "note"
    subject:          Optional[str] = None
    body:             Optional[str] = None
    direction:        Optional[str] = None   # email: 'in' | 'out'
    occurred_at:      Optional[str] = None
    next_action_date: Optional[str] = None
    next_action_note: Optional[str] = None
    created_by:       Optional[str] = None
    created_by_user_id: Optional[int] = None   # directory identity (whose followup this is)


class ActivityPatch(BaseModel):
    subject:          Optional[str] = None
    body:             Optional[str] = None
    next_action_date: Optional[str] = None
    next_action_note: Optional[str] = None
    next_action_done: Optional[bool] = None


@router.post("/activity")
async def create_activity(body: ActivityIn, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Log a sales activity (note/call/meeting/email/site_visit) against a customer."""
    atype = body.type if body.type in _ACTIVITY_TYPES else "note"
    owner_id = _actor_id(user, body.created_by_user_id)
    rows = await db._q(
        """INSERT INTO sales_activities
           (customer_key, opportunity_id, property_id, type, subject, body, direction, occurred_at,
            next_action_date, next_action_note, created_by, created_by_user_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) RETURNING *""",
        [body.customer_key, body.opportunity_id, body.property_id, atype, body.subject, body.body,
         body.direction, body.occurred_at or _now(), body.next_action_date, body.next_action_note,
         _actor(user, body.created_by), owner_id])
    return {"ok": True, "activity": rows[0] if rows else None}


class EmailIn(BaseModel):
    to:             list[str]
    subject:        str
    body:           str                       # plain text; wrapped to simple HTML on send
    cc:             Optional[list[str]] = None
    customer_key:   Optional[str] = None
    opportunity_id: Optional[int]  = None
    from_email:     Optional[str]  = None      # sender mailbox; defaults to the acting rep


@router.post("/email")
async def send_sales_email(body: EmailIn, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Send an email to a customer contact via MS Graph, then log it as an 'email' activity
    (direction out) on the customer so it shows in their timeline. Sends from the acting rep's
    address by default."""
    import html as _html
    from app.services.email_intake import GraphClient

    to_list = [a.strip() for a in (body.to or []) if a and a.strip()]
    if not to_list:
        raise HTTPException(status_code=422, detail="At least one recipient is required")
    if not body.subject.strip():
        raise HTTPException(status_code=422, detail="Subject is required")

    sender = (body.from_email or user.get("email") or "").strip()
    if not sender or sender == "service":
        sender = settings.ms_send_from
    cc_list = [c.strip() for c in (body.cc or []) if c and c.strip()] or None

    body_html = ('<div style="font-family:Arial,Helvetica,sans-serif;font-size:14px;color:#111">'
                 + _html.escape(body.body).replace("\n", "<br>") + "</div>")
    try:
        await GraphClient().send_email(mailbox=sender, to_addresses=to_list, subject=body.subject,
                                       body_html=body_html, cc_addresses=cc_list)
    except Exception as e:
        logger.error(f"sales email send failed (from {sender} to {to_list}): {e}")
        raise HTTPException(status_code=502, detail=f"Email send failed: {e}")

    summary = (f"To: {', '.join(to_list)}" + (f"  Cc: {', '.join(cc_list)}" if cc_list else "")
               + f"\nSubject: {body.subject}\n\n{body.body}")
    rows = await db._q(
        """INSERT INTO sales_activities
           (customer_key, opportunity_id, type, subject, body, direction, occurred_at,
            created_by, created_by_user_id, created_at)
           VALUES (?, ?, 'email', ?, ?, 'out', ?, ?, ?, datetime('now')) RETURNING *""",
        [body.customer_key, body.opportunity_id, body.subject, summary, _now(),
         _actor(user, None), _actor_id(user, None)])
    return {"ok": True, "sent_from": sender, "sent_to": to_list, "activity": rows[0] if rows else None}


@router.get("/activities", dependencies=[Depends(require_access)])
async def list_activities(customer_key: Optional[str] = None, opportunity_id: Optional[int] = None,
                          limit: int = 100, db: Database = Depends(get_db)):
    """A customer's (or job's) sales timeline, newest first, with attachments."""
    where, params = [], []
    if customer_key:
        where.append("customer_key = ?"); params.append(customer_key)
    if opportunity_id:
        where.append("opportunity_id = ?"); params.append(opportunity_id)
    sql = "SELECT * FROM sales_activities"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY COALESCE(occurred_at, created_at) DESC LIMIT ?"
    params.append(max(1, min(500, limit)))
    acts = await db._q(sql, params)
    await _attach_media(db, "activity", acts)
    return {"count": len(acts), "activities": acts}


@router.patch("/activity/{activity_id}", dependencies=[Depends(require_access)])
async def patch_activity(activity_id: int, body: ActivityPatch, db: Database = Depends(get_db)):
    """Edit an activity / mark its followup done."""
    sets, params = ["updated_at = datetime('now')"], []
    if body.subject is not None:          sets.append("subject = ?");          params.append(body.subject)
    if body.body is not None:             sets.append("body = ?");             params.append(body.body)
    if body.next_action_date is not None: sets.append("next_action_date = ?"); params.append(body.next_action_date or None)
    if body.next_action_note is not None: sets.append("next_action_note = ?"); params.append(body.next_action_note)
    if body.next_action_done is not None: sets.append("next_action_done = ?"); params.append(1 if body.next_action_done else 0)
    params.append(activity_id)
    rows = await db._q(f"UPDATE sales_activities SET {', '.join(sets)} WHERE id = ? RETURNING *", params)
    if not rows:
        raise HTTPException(status_code=404, detail="Activity not found")
    return {"ok": True, "activity": rows[0]}


# ── Tasks (living work items) ────────────────────────────────────────────────────

class TaskIn(BaseModel):
    customer_key:   Optional[str] = None
    opportunity_id: Optional[int] = None
    activity_id:    Optional[int] = None   # the visit/note that spawned it
    title:          str
    detail:         Optional[str] = None
    assignee:       Optional[str] = None
    assignee_user_id: Optional[int] = None   # directory identity (who it's due from)
    due_date:       Optional[str] = None
    priority:       Optional[str] = None
    created_by:     Optional[str] = None


class TaskPatch(BaseModel):
    title:    Optional[str] = None
    detail:   Optional[str] = None
    assignee: Optional[str] = None
    assignee_user_id: Optional[int] = None
    due_date: Optional[str] = None
    priority: Optional[str] = None
    status:   Optional[str] = None   # open | done | cancelled
    waiting_on:    Optional[str] = None   # someone outside the portal ('' clears)
    waiting_until: Optional[str] = None   # when to chase them ('' clears)


class WaitingOnIn(BaseModel):
    """'My task is waiting on someone.' A portal person gets a linked task of their own;
    anyone else (customer, supplier) is recorded as text with a date to chase them."""
    title:            Optional[str] = None   # what you need from them (task title on their side)
    assignee:         Optional[str] = None   # portal person (name/email) ...
    assignee_user_id: Optional[int] = None   # ... or their id
    due_date:         Optional[str] = None   # when you need it by
    external:         Optional[str] = None   # e.g. "Customer - Mandy Wong", "Brock White"
    followup_date:    Optional[str] = None   # when to chase the external party


class TaskUpdateIn(BaseModel):
    body:   str
    author: Optional[str] = None


@router.post("/task")
async def create_task(body: TaskIn, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Create a task (standalone or spawned from an activity)."""
    if not (body.title or "").strip():
        raise HTTPException(status_code=400, detail="title is required")
    # Resolve the assignee: if a real user id is given, stamp both the id and (for display) the name.
    assignee_name = body.assignee
    if body.assignee_user_id and not (assignee_name or "").strip():
        assignee_name = await _user_name(db, body.assignee_user_id)
    elif not body.assignee_user_id and (assignee_name or "").strip():
        # A typed name (e.g. from Claude) — link it to the real user so it lands on their list.
        body.assignee_user_id, assignee_name = await _resolve_assignee(db, assignee_name)
    rows = await db._q(
        """INSERT INTO sales_tasks
           (customer_key, opportunity_id, activity_id, title, detail, assignee, assignee_user_id,
            due_date, priority, status, created_by, created_by_user_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, datetime('now')) RETURNING *""",
        [body.customer_key, body.opportunity_id, body.activity_id, body.title.strip(), body.detail,
         assignee_name, body.assignee_user_id, body.due_date, body.priority,
         _actor(user, body.created_by), _actor_id(user, None)])
    task = rows[0] if rows else None
    if task and body.assignee_user_id:
        try:
            from app.api.push import push_to_user
            due = f" · due {body.due_date}" if body.due_date else ""
            await push_to_user(body.assignee_user_id, "New task", f"{body.title.strip()}{due}", "/my-work",
                               claude_prompt=task_claude_prompt(task))
        except Exception as e:
            logger.warning(f"task push failed: {e}")
    # Tell the caller when a typed assignee couldn't be linked to a portal user.
    unmatched = bool((assignee_name or "").strip()) and not body.assignee_user_id
    return {"ok": True, "task": task, "assignee_linked": not unmatched}


class CaptureItem(BaseModel):
    kind:             Optional[str] = None     # 'task' | 'note' (inferred if omitted)
    customer_key:     Optional[str] = None     # falls back to the request-level customer_key
    opportunity_id:   Optional[int] = None
    # task fields
    title:            Optional[str] = None
    detail:           Optional[str] = None
    assignee:         Optional[str] = None
    assignee_user_id: Optional[int] = None
    due_date:         Optional[str] = None
    priority:         Optional[str] = None
    # note fields
    type:             Optional[str] = None      # note/call/meeting/email/site_visit
    body:             Optional[str] = None
    next_action_date: Optional[str] = None
    next_action_note: Optional[str] = None


class CaptureIn(BaseModel):
    items:         list[CaptureItem]
    customer_key:  Optional[str] = None         # default for items that don't set their own
    email_receipt: bool          = True
    receipt_to:    Optional[str]  = None         # defaults to the acting user's email


@router.post("/capture")
async def capture(body: CaptureIn, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Record several notes/tasks in ONE call and return exactly what was written — plus (by default)
    an email receipt to the acting user listing each record. The receipt is built from the rows
    actually created, so if an item couldn't be recorded the gap is visible. Use this for multi-item
    field capture ('log these three things')."""
    if not body.items:
        raise HTTPException(status_code=400, detail="items is required")

    created: list[dict] = []
    skipped: list[dict] = []
    for it in body.items:
        ckey = it.customer_key or body.customer_key
        kind = (it.kind or ("task" if (it.title or "").strip() else "note")).lower()
        try:
            if kind == "task":
                if not (it.title or "").strip():
                    skipped.append({"kind": "task", "reason": "no title", "detail": it.detail or it.body})
                    continue
                aname = it.assignee
                if it.assignee_user_id and not (aname or "").strip():
                    aname = await _user_name(db, it.assignee_user_id)
                elif not it.assignee_user_id and (aname or "").strip():
                    it.assignee_user_id, aname = await _resolve_assignee(db, aname)
                rows = await db._q(
                    """INSERT INTO sales_tasks
                       (customer_key, opportunity_id, title, detail, assignee, assignee_user_id,
                        due_date, priority, status, created_by, created_by_user_id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, datetime('now')) RETURNING *""",
                    [ckey, it.opportunity_id, it.title.strip(), it.detail, aname, it.assignee_user_id,
                     it.due_date, it.priority, _actor(user, None), _actor_id(user, None)])
                t = rows[0] if rows else {}
                created.append({"kind": "task", "id": t.get("id"), "title": t.get("title"),
                                "customer_key": ckey, "assignee": aname,
                                "assignee_user_id": it.assignee_user_id, "due_date": it.due_date})
            else:
                atype = (it.type or (kind if kind in _ACTIVITY_TYPES else "note"))
                if atype not in _ACTIVITY_TYPES:
                    atype = "note"
                if not (it.body or "").strip():
                    skipped.append({"kind": "note", "reason": "no body"})
                    continue
                rows = await db._q(
                    """INSERT INTO sales_activities
                       (customer_key, opportunity_id, type, subject, body, next_action_date,
                        next_action_note, occurred_at, created_by, created_by_user_id, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) RETURNING *""",
                    [ckey, it.opportunity_id, atype, None, it.body.strip(), it.next_action_date,
                     it.next_action_note, _now(), _actor(user, None), _actor_id(user, None)])
                a = rows[0] if rows else {}
                created.append({"kind": "note", "id": a.get("id"), "type": atype,
                                "body": (it.body.strip()[:140]), "customer_key": ckey,
                                "next_action_date": it.next_action_date})
        except Exception as e:
            logger.error(f"capture item failed ({kind}): {e}")
            skipped.append({"kind": kind, "reason": f"error: {e}"})

    # ── Push each assignee once for the task(s) they picked up ───────────────────
    try:
        from app.api.push import push_to_user
        by_assignee: dict = defaultdict(list)
        for c in created:
            if c["kind"] == "task" and c.get("assignee_user_id"):
                by_assignee[c["assignee_user_id"]].append(c["title"])
        for uid, titles in by_assignee.items():
            n = len(titles)
            btxt = "; ".join(titles[:3]) + (f" +{n - 3} more" if n > 3 else "")
            await push_to_user(uid, f"{n} new task{'s' if n > 1 else ''}", btxt, "/my-work")
    except Exception as e:
        logger.warning(f"capture push failed: {e}")

    # ── Receipt email, built from what was actually written ──────────────────────
    recipient = (body.receipt_to or user.get("email") or "").strip()
    emailed = False
    if body.email_receipt and recipient and recipient != "service" and created:
        import html as _html
        from app.services.email_intake import GraphClient
        def _line(c):
            if c["kind"] == "task":
                extra = []
                if c.get("assignee"): extra.append(f"assigned to {c['assignee']}")
                if c.get("due_date"): extra.append(f"due {c['due_date']}")
                tail = (" — " + ", ".join(extra)) if extra else ""
                return f"✅ Task: {_html.escape(c.get('title') or '')}{_html.escape(tail)}"
            tail = f" (follow-up {c['next_action_date']})" if c.get("next_action_date") else ""
            return f"✅ {c.get('type','note').title()}: {_html.escape(c.get('body') or '')}{_html.escape(tail)}"
        lines = "".join(f"<li>{_line(c)}</li>" for c in created)
        skip_html = ""
        if skipped:
            skip_html = ("<p style='color:#b91c1c'><b>Not recorded (please re-check):</b></p><ul>"
                         + "".join(f"<li>{_html.escape(str(s.get('kind')))} — {_html.escape(str(s.get('reason')))}</li>" for s in skipped)
                         + "</ul>")
        html_body = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#111'>"
                     f"<p>Recorded <b>{len(created)}</b> item{'s' if len(created)!=1 else ''} in the Darios portal:</p>"
                     f"<ul>{lines}</ul>{skip_html}"
                     f"<p style='color:#6b7280;font-size:12px'>Automated receipt — reply if anything is missing.</p></div>")
        try:
            await GraphClient().send_email(
                mailbox=settings.ms_send_from, to_addresses=[recipient],
                subject=f"Recorded {len(created)} item{'s' if len(created)!=1 else ''}"
                        + (f" — {len(skipped)} needs a look" if skipped else ""),
                body_html=html_body)
            emailed = True
        except Exception as e:
            logger.error(f"capture receipt email failed to {recipient}: {e}")

    return {"ok": True, "count": len(created), "created": created,
            "skipped": skipped, "receipt_emailed": emailed, "recipient": recipient or None}


@router.post("/task/{task_id}/update")
async def add_task_update(task_id: int, body: TaskUpdateIn, user: dict = Depends(require_access),
                          db: Database = Depends(get_db)):
    """Append a message to a task's thread (the two-way office↔field conversation), then push the
    OTHER participant (creator ↔ assignee) so they see the reply."""
    if not (body.body or "").strip():
        raise HTTPException(status_code=400, detail="body is required")
    trows = await db._q("SELECT * FROM sales_tasks WHERE id = ?", [task_id])
    if not trows:
        raise HTTPException(status_code=404, detail="Task not found")
    task = trows[0]
    author_name = _actor(user, body.author)
    rows = await db._q(
        "INSERT INTO sales_task_updates (task_id, author, body, created_at) VALUES (?, ?, ?, datetime('now')) RETURNING *",
        [task_id, author_name, body.body.strip()])
    await db._x("UPDATE sales_tasks SET updated_at = datetime('now') WHERE id = ?", [task_id])

    # Notify the other party in the thread (creator ↔ assignee), never the author.
    try:
        from app.api.push import push_to_user
        author_uid = _actor_id(user, None)
        recipients = {task.get("assignee_user_id"), task.get("created_by_user_id")}
        recipients.discard(author_uid)
        recipients.discard(None)
        recipients.discard(0)
        snippet = body.body.strip()[:120]
        for uid in recipients:
            await push_to_user(uid, f"Reply · {task.get('title') or 'task'}",
                               f"{author_name}: {snippet}", "/my-work",
                               claude_prompt=f"{author_name} replied on Darios task #{task_id} "
                                             f"({task.get('title')}): \"{snippet}\". " + task_claude_prompt(task))
    except Exception as e:
        logger.warning(f"task update push failed: {e}")

    return {"ok": True, "update": rows[0] if rows else None}


@router.get("/task/{task_id}", dependencies=[Depends(require_access)])
async def get_task(task_id: int, db: Database = Depends(get_db)):
    """One task with its full message thread and attachments — powers the conversation view."""
    rows = await db._q("SELECT * FROM sales_tasks WHERE id = ?", [task_id])
    if not rows:
        raise HTTPException(status_code=404, detail="Task not found")
    task = dict(rows[0])
    task["updates"] = await db._q(
        "SELECT * FROM sales_task_updates WHERE task_id = ? ORDER BY created_at ASC, id ASC", [task_id])
    task["attachments"] = await db._q(
        "SELECT * FROM sales_attachments WHERE parent_type = 'task' AND parent_id = ?", [task_id])
    return {"task": task}


@router.patch("/task/{task_id}")
async def patch_task(task_id: int, body: TaskPatch, user: dict = Depends(require_access),
                     db: Database = Depends(get_db)):
    """Edit a task / reassign / mark done (sets done_at). A reassignment notifies the new person."""
    before = await db._q("SELECT assignee_user_id, status FROM sales_tasks WHERE id = ?", [task_id])
    prev_assignee = before[0].get("assignee_user_id") if before else None
    prev_status = before[0].get("status") if before else None
    sets, params = ["updated_at = datetime('now')"], []
    if body.title is not None:    sets.append("title = ?");    params.append(body.title)
    if body.detail is not None:   sets.append("detail = ?");   params.append(body.detail)
    if body.assignee_user_id is not None:
        # Reassign by directory identity — stamp the id and refresh the display name to match.
        sets.append("assignee_user_id = ?"); params.append(body.assignee_user_id or None)
        sets.append("assignee = ?");         params.append(await _user_name(db, body.assignee_user_id) or body.assignee)
    elif body.assignee is not None:
        uid, aname = await _resolve_assignee(db, body.assignee)
        sets.append("assignee_user_id = ?"); params.append(uid)
        sets.append("assignee = ?");         params.append(aname)
    if body.due_date is not None: sets.append("due_date = ?"); params.append(body.due_date or None)
    if body.priority is not None: sets.append("priority = ?"); params.append(body.priority)
    if body.waiting_on is not None:    sets.append("waiting_on = ?");    params.append(body.waiting_on.strip() or None)
    if body.waiting_until is not None: sets.append("waiting_until = ?"); params.append(body.waiting_until or None)
    if body.status is not None and body.status in ("open", "done", "cancelled"):
        sets.append("status = ?");  params.append(body.status)
        sets.append("done_at = ?"); params.append(_now() if body.status == "done" else None)
    params.append(task_id)
    rows = await db._q(f"UPDATE sales_tasks SET {', '.join(sets)} WHERE id = ? RETURNING *", params)
    if not rows:
        raise HTTPException(status_code=404, detail="Task not found")
    task = rows[0]
    new_assignee = task.get("assignee_user_id")
    if new_assignee and new_assignee != prev_assignee and new_assignee != user.get("id"):
        try:
            from app.api.push import push_to_user
            due = f" · due {task['due_date']}" if task.get("due_date") else ""
            await push_to_user(new_assignee, "Task assigned to you", f"{task.get('title')}{due}", "/my-work",
                               claude_prompt=task_claude_prompt(task))
        except Exception as e:
            logger.warning(f"task reassign push failed: {e}")
    if task.get("status") == "done" and prev_status != "done" and task.get("blocks_task_id"):
        await _notify_unblocked(db, task, user)
    return {"ok": True, "task": task}


async def _notify_unblocked(db: Database, child: dict, user: dict) -> None:
    """A task someone was waiting on is done: note it on their task's thread and push them."""
    prows = await db._q("SELECT * FROM sales_tasks WHERE id = ?", [child["blocks_task_id"]])
    if not prows:
        return
    parent = prows[0]
    who = _actor(user, None) or child.get("assignee") or "Someone"
    try:
        await db._x("INSERT INTO sales_task_updates (task_id, author, body, created_at) VALUES (?, ?, ?, datetime('now'))",
                    [parent["id"], who, f"\u2705 Done: {child.get('title')} \u2014 no longer waiting on {who}."])
        await db._x("UPDATE sales_tasks SET updated_at = datetime('now') WHERE id = ?", [parent["id"]])
    except Exception as e:
        logger.warning(f"unblock thread note failed: {e}")
    owner = parent.get("assignee_user_id")
    if owner and owner != user.get("id"):
        try:
            from app.api.push import push_to_user
            await push_to_user(owner, "Ready to go", f"{who} finished \u201c{child.get('title')}\u201d \u2014 "
                               f"{parent.get('title')} is unblocked", "/my-work",
                               claude_prompt=task_claude_prompt(parent))
        except Exception as e:
            logger.warning(f"unblock push failed: {e}")


@router.post("/task/{task_id}/waiting-on")
async def add_waiting_on(task_id: int, body: WaitingOnIn, user: dict = Depends(require_access),
                         db: Database = Depends(get_db)):
    """Mark a task as waiting on someone. A portal person gets a linked task ('X is waiting on
    this'); when they finish it this task un-blocks and its owner is notified. Someone outside
    the portal is stored as text + a chase date on this task."""
    prows = await db._q("SELECT * FROM sales_tasks WHERE id = ?", [task_id])
    if not prows:
        raise HTTPException(status_code=404, detail="Task not found")
    parent = prows[0]
    if (body.external or "").strip():
        rows = await db._q("UPDATE sales_tasks SET waiting_on = ?, waiting_until = ?, updated_at = datetime('now') "
                           "WHERE id = ? RETURNING *", [body.external.strip(), body.followup_date or None, task_id])
        return {"ok": True, "task": rows[0] if rows else None, "external": True}

    title = (body.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Say what you need from them (title).")
    uid, aname = body.assignee_user_id, body.assignee
    if uid and not (aname or "").strip():
        aname = await _user_name(db, uid)
    elif not uid:
        uid, aname = await _resolve_assignee(db, aname)
    if not uid:
        raise HTTPException(status_code=400, detail=f"Couldn't find a portal user called '{body.assignee}'. "
                            "For someone outside the portal, use 'external' instead.")
    me = _actor(user, None)
    rows = await db._q(
        """INSERT INTO sales_tasks
           (customer_key, opportunity_id, title, detail, assignee, assignee_user_id, due_date, status,
            created_by, created_by_user_id, blocks_task_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, ?, datetime('now')) RETURNING *""",
        [parent.get("customer_key"), parent.get("opportunity_id"), title,
         f"Needed for: {parent.get('title')} (task #{task_id})", aname, uid, body.due_date,
         me, _actor_id(user, None), task_id])
    child = rows[0] if rows else None
    if child and uid != user.get("id"):
        try:
            from app.api.push import push_to_user
            due = f" by {body.due_date}" if body.due_date else ""
            await push_to_user(uid, f"{me or 'Someone'} is waiting on you", f"{title}{due}", "/my-work",
                               claude_prompt=task_claude_prompt(child))
        except Exception as e:
            logger.warning(f"waiting-on push failed: {e}")
    return {"ok": True, "task": child, "external": False}


@router.post("/task/{task_id}/nudge")
async def nudge_task(task_id: int, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Remind the person on a task you're waiting on (push + a line on its thread)."""
    rows = await db._q("SELECT * FROM sales_tasks WHERE id = ?", [task_id])
    if not rows:
        raise HTTPException(status_code=404, detail="Task not found")
    t = rows[0]
    if t.get("status") != "open":
        return {"ok": False, "error": "That task is already closed."}
    me = _actor(user, None) or "Someone"
    await db._x("INSERT INTO sales_task_updates (task_id, author, body, created_at) VALUES (?, ?, ?, datetime('now'))",
                [task_id, me, "\U0001F44B Nudge \u2014 still waiting on this."])
    await db._x("UPDATE sales_tasks SET updated_at = datetime('now') WHERE id = ?", [task_id])
    sent = False
    if t.get("assignee_user_id") and t["assignee_user_id"] != user.get("id"):
        try:
            from app.api.push import push_to_user
            due = f" \u00b7 needed {t['due_date']}" if t.get("due_date") else ""
            res = await push_to_user(t["assignee_user_id"], f"{me} is still waiting", f"{t.get('title')}{due}",
                                     "/my-work", claude_prompt=task_claude_prompt(t))
            sent = bool((res or {}).get("sent"))
        except Exception as e:
            logger.warning(f"nudge push failed: {e}")
    return {"ok": True, "notified": sent}


@router.get("/tasks", dependencies=[Depends(require_access)])
async def list_tasks(customer_key: Optional[str] = None, assignee: Optional[str] = None,
                     status: Optional[str] = None, due_before: Optional[str] = None,
                     limit: int = 200, db: Database = Depends(get_db)):
    """List tasks with their update threads + attachments. Filter by customer/assignee/status,
    and due_before (YYYY-MM-DD) for the 'due' worklist. Reads whole small tables, filters in memory."""
    rows = await db._q("SELECT * FROM sales_tasks", [])

    def ok(t):
        if customer_key and t.get("customer_key") != customer_key:
            return False
        if assignee and (t.get("assignee") or "").lower() != assignee.lower():
            return False
        if status and t.get("status") != status:
            return False
        if due_before and (t.get("due_date") or "9999-99") > due_before:
            return False
        return True

    out = sorted([t for t in rows if ok(t)], key=lambda t: (t.get("due_date") or "9999-99", t.get("id")))
    out = out[:max(1, min(500, limit))]
    await _attach_media(db, "task", out)
    ids = {t["id"] for t in out}
    threads: dict = defaultdict(list)
    try:
        for u in await db._q("SELECT * FROM sales_task_updates ORDER BY id", []):
            if u["task_id"] in ids:
                threads[u["task_id"]].append(u)
    except Exception:
        pass
    for t in out:
        t["updates"] = threads.get(t["id"], [])
    return {"count": len(out), "tasks": out}


# ── Attachments (photos/videos on an activity or task → R2) ──────────────────────

@router.post("/{parent_type}/{parent_id}/attachment")
async def upload_attachment(parent_type: str, parent_id: int, file: UploadFile = File(...),
                            caption: Optional[str] = Form(None), user: dict = Depends(require_access),
                            db: Database = Depends(get_db)):
    """Attach a photo/video/file to an activity or task (stored in R2)."""
    if parent_type not in ("activity", "task"):
        raise HTTPException(status_code=400, detail="parent_type must be 'activity' or 'task'")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    res = await r2.upload_field_photo(data, file.filename or "upload", _actor(user, None) or "sales",
                                      f"sales-{parent_type}", str(parent_id))
    if not res:
        raise HTTPException(status_code=502, detail="Storage not configured / upload failed")
    key, url = res
    ct = file.content_type or ""
    kind = "photo" if ct.startswith("image") else "video" if ct.startswith("video") else "file"
    rows = await db._q(
        """INSERT INTO sales_attachments
           (parent_type, parent_id, r2_key, file_name, content_type, kind, caption, uploaded_by, uploaded_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) RETURNING *""",
        [parent_type, parent_id, key, file.filename, ct, kind, caption, _actor(user, None)])
    att = rows[0] if rows else {}
    att["url"] = url
    return {"ok": True, "attachment": att}


# ── Deletes (for corrections / cleanup) ──────────────────────────────────────────

@router.delete("/activity/{activity_id}", dependencies=[Depends(require_access)])
async def delete_activity(activity_id: int, db: Database = Depends(get_db)):
    await db._x("DELETE FROM sales_attachments WHERE parent_type = 'activity' AND parent_id = ?", [activity_id])
    await db._x("DELETE FROM sales_activities WHERE id = ?", [activity_id])
    return {"ok": True, "deleted": activity_id}


@router.delete("/task/{task_id}", dependencies=[Depends(require_access)])
async def delete_task(task_id: int, db: Database = Depends(get_db)):
    await db._x("DELETE FROM sales_task_updates WHERE task_id = ?", [task_id])
    await db._x("DELETE FROM sales_attachments WHERE parent_type = 'task' AND parent_id = ?", [task_id])
    await db._x("DELETE FROM sales_tasks WHERE id = ?", [task_id])
    return {"ok": True, "deleted": task_id}


# ── Unified "due" worklist (open tasks + pending followups) ──────────────────────

def _due_bucket(due_date: Optional[str], today: str) -> str:
    """Classify an item's due date relative to today (YYYY-MM-DD strings sort lexically)."""
    if not due_date:
        return "someday"
    d = due_date[:10]
    if d < today:
        return "overdue"
    if d == today:
        return "today"
    # within the next 7 days → 'week', else 'later'
    try:
        from datetime import date, timedelta
        t = date.fromisoformat(today)
        if date.fromisoformat(d) <= t + timedelta(days=7):
            return "week"
    except ValueError:
        pass
    return "later"


async def _collect_due(db: Database, *, assignee_user_id: Optional[int] = None,
                       name: Optional[str] = None, due_before: Optional[str] = None) -> list[dict]:
    """Build the merged worklist (open tasks + un-done followups). Matching:
      - by assignee_user_id (directory identity) when given, OR
      - by name (legacy rows where assignee / created_by is just a name), OR
      - everything when neither is given.
    When both an id and a name are given, a row matches if EITHER matches (so legacy
    name-only rows still surface for the right person)."""
    n_l = name.lower() if name else None
    today = datetime.now(timezone.utc).date().isoformat()

    def person_match(row_id, row_name) -> bool:
        if assignee_user_id is None and n_l is None:
            return True
        if assignee_user_id is not None and row_id == assignee_user_id:
            return True
        if n_l is not None and (row_name or "").lower() == n_l:
            return True
        return False

    items: list[dict] = []
    for t in await db._q("SELECT * FROM sales_tasks WHERE status = 'open'", []):
        if not person_match(t.get("assignee_user_id"), t.get("assignee")):
            continue
        if due_before and (t.get("due_date") or "9999-99-99") > due_before:
            continue
        items.append({"kind": "task", "id": t["id"], "title": t.get("title"),
                      "detail": t.get("detail"), "customer_key": t.get("customer_key"),
                      "who": t.get("assignee"), "who_user_id": t.get("assignee_user_id"),
                      "due_date": t.get("due_date"), "opportunity_id": t.get("opportunity_id"),
                      "created_by": t.get("created_by"), "blocks_task_id": t.get("blocks_task_id"),
                      "waiting_on": t.get("waiting_on"), "waiting_until": t.get("waiting_until"),
                      "bucket": _due_bucket(t.get("due_date"), today)})
    for a in await db._q(
            "SELECT * FROM sales_activities WHERE next_action_done = 0 AND next_action_date IS NOT NULL", []):
        if not person_match(a.get("created_by_user_id"), a.get("created_by")):
            continue
        if due_before and (a.get("next_action_date") or "9999-99-99") > due_before:
            continue
        items.append({"kind": "followup", "id": a["id"],
                      "title": a.get("next_action_note") or (a.get("body") or "")[:60],
                      "customer_key": a.get("customer_key"), "who": a.get("created_by"),
                      "who_user_id": a.get("created_by_user_id"),
                      "due_date": a.get("next_action_date"), "activity_type": a.get("type"),
                      "bucket": _due_bucket(a.get("next_action_date"), today)})
    items.sort(key=lambda x: (x.get("due_date") or "9999-99-99"))
    return items


@router.get("/due", dependencies=[Depends(require_access)])
async def due_items(assignee: Optional[str] = None, assignee_user_id: Optional[int] = None,
                    due_before: Optional[str] = None, db: Database = Depends(get_db)):
    """What needs doing: open tasks + activities with an un-done followup, merged and sorted
    by date. Filter by `assignee_user_id` (directory identity — preferred) or `assignee`
    (legacy name), and `due_before` (YYYY-MM-DD). This is what the agent prompts from and what
    pairs with the CX action-review for a single morning worklist (e.g. "what's due for Dave")."""
    items = await _collect_due(db, assignee_user_id=assignee_user_id, name=assignee, due_before=due_before)
    return {"count": len(items), "items": items}


@router.get("/due/mine")
async def my_due_items(user: dict = Depends(current_actor), db: Database = Depends(get_db)):
    """The logged-in user's personal worklist — their open tasks + pending followups, matched by
    their user id AND their name (so legacy name-only rows still appear). Items carry a `bucket`
    (overdue/today/week/later/someday) for grouping. This is the 'My Action Items' surface."""
    items = await _collect_due(db, assignee_user_id=user.get("id"),
                               name=user.get("name") or user.get("email"))
    for it in items:
        it["source"] = it["kind"] == "task" and "sales_task" or "sales_followup"
    counts: dict = {}
    for it in items:
        counts[it["bucket"]] = counts.get(it["bucket"], 0) + 1
    return {"user": {"id": user.get("id"), "name": user.get("name"), "email": user.get("email")},
            "count": len(items), "counts": counts, "items": items}


_SEV_BUCKET = {"overdue": "overdue", "due": "today", "soon": "week"}
_BUCKET_ORDER = {"overdue": 0, "today": 1, "week": 2, "later": 3, "someday": 4}


@router.get("/worklist/mine")
async def my_worklist(user: dict = Depends(current_actor), db: Database = Depends(get_db)):
    """ONE morning worklist for the logged-in user: their sales tasks + pending followups
    (source sales_task / sales_followup) PLUS the CX client-comms due that they OWN — scoped by
    the comms template's role→person map in CX settings (scheduler→Keeland, supervisor→Dustin,
    designer→Jenna, …). Comms for a role with no configured person, and non-comms actions, are
    'unassigned' and surface to admins so nothing falls through. Everything is bucketed
    (overdue/today/week/later/someday) and merged into a single sorted list."""
    me_email = (user.get("email") or "").strip().lower()
    me_name  = (user.get("name") or "").strip().lower()
    is_admin = (user.get("role") == "admin")

    # 1) Sales side (reuse the identity-linked collector)
    items = await _collect_due(db, assignee_user_id=user.get("id"),
                               name=user.get("name") or user.get("email"))
    for it in items:
        it["source"] = "sales_task" if it["kind"] == "task" else "sales_followup"

    # 2) CX comms side — only the actions this user owns (by role), admins also get unassigned
    try:
        from app.api.cx import enriched_due_actions
        from app.api.cx import _db as _cx_db
        cx_actions = await enriched_due_actions(await _cx_db())
    except Exception as e:
        logger.warning(f"worklist: CX actions unavailable: {e}")
        cx_actions = []

    for a in cx_actions:
        owner_email = (a.get("owner_email") or "").strip().lower()
        owner_name  = (a.get("owner_name") or "").strip().lower()
        mine = (me_email and owner_email == me_email) or (me_name and owner_name == me_name)
        unassigned = not owner_email and not owner_name
        if not (mine or (unassigned and is_admin)):
            continue
        items.append({
            "kind": "cx", "source": "cx_comms",
            "id": f"{a.get('opportunity_id')}:{a.get('action_key')}",
            "opportunity_id": a.get("opportunity_id"),
            "action_key": a.get("action_key"),
            "template_key": a.get("template_key"),
            "title": a.get("label"),
            "job": a.get("property_name") or a.get("opportunity_name"),
            "customer_key": None, "due_date": None,
            "severity": a.get("severity"),
            "bucket": _SEV_BUCKET.get(a.get("severity"), "week"),
            "who": a.get("owner_name"), "last_sent": a.get("last_sent"),
            "unassigned": unassigned,
        })

    # 3) Prep checklist items assigned to this user (open only) — individually assignable prep tasks
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        from app.api.construction_plan import PREP_ITEMS
        prep_label = {it["key"]: it["label"] for it in PREP_ITEMS}
        prep_rows = await db._q(
            "SELECT opportunity_id, item_key, checked, status, due_date, assignee_user_id, assignee "
            "FROM job_prep_checklist", [])
    except Exception as e:
        logger.warning(f"worklist: prep items unavailable: {e}")
        prep_rows, prep_label = [], {}

    mine_prep = []
    for r in prep_rows:
        status = (r.get("status") or "").lower()
        if not status and r.get("checked"):
            status = "complete"
        if status in ("complete", "uploaded", "na"):
            continue
        aid = r.get("assignee_user_id"); aname = (r.get("assignee") or "").strip().lower()
        if (aid and aid == user.get("id")) or (me_name and aname == me_name):
            mine_prep.append(r)

    # Resolve job names for the assigned items from the spine cache (small IN query, chunked).
    name_by_opp: dict = {}
    opp_ids = list({r["opportunity_id"] for r in mine_prep})
    for i in range(0, len(opp_ids), 90):
        chunk = opp_ids[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        try:
            for jr in await db._q(f"SELECT opportunity_id, payload FROM spine_jobs WHERE opportunity_id IN ({ph})", chunk):
                try:
                    p = json.loads(jr.get("payload") or "{}")
                    name_by_opp[jr["opportunity_id"]] = p.get("property_name") or p.get("opportunity_name")
                except Exception:
                    pass
        except Exception:
            pass

    for r in mine_prep:
        opp = r["opportunity_id"]
        items.append({
            "kind": "prep", "source": "prep",
            "id": f"{opp}:{r['item_key']}", "opportunity_id": opp, "item_key": r["item_key"],
            "title": prep_label.get(r["item_key"], r["item_key"]),
            "job": name_by_opp.get(opp) or f"Job #{opp}",
            "customer_key": None, "due_date": r.get("due_date"),
            "bucket": _due_bucket(r.get("due_date"), today),
            "who": r.get("assignee"),
        })

    # 4) Lanes + dependencies. Chats are no longer action items — they live in the Feed
    #    (GET /sales/feed/mine) as read/unread.
    await _annotate_lanes_and_waiting(db, items, user)

    items.sort(key=lambda x: (_BUCKET_ORDER.get(x.get("bucket"), 9), x.get("due_date") or "9999-99-99"))
    counts: dict = {}
    sources: dict = {}
    for it in items:
        counts[it["bucket"]] = counts.get(it["bucket"], 0) + 1
        sources[it["source"]] = sources.get(it["source"], 0) + 1
    lanes: dict = {}
    for it in items:
        lanes[it["lane"]] = lanes.get(it["lane"], 0) + 1
    waiting = await _my_waiting(db, user)
    try:
        feed_unread = (await _build_feed(db, user))["unread"]
    except Exception as e:
        logger.warning(f"worklist: feed unavailable: {e}")
        feed_unread = 0
    return {"user": {"id": user.get("id"), "name": user.get("name"), "email": user.get("email"),
                     "is_admin": is_admin},
            "count": len(items), "counts": counts, "sources": sources, "lanes": lanes,
            "waiting": waiting, "feed_unread": feed_unread, "items": items}


@router.get("/worklist/all", dependencies=[Depends(require_access)])
async def all_worklist(assignee_user_id: Optional[int] = None, source: Optional[str] = None,
                       bucket: Optional[str] = None, hot: Optional[bool] = None,
                       db: Database = Depends(get_db)):
    """GLOBAL oversight worklist — every open item across all four sources AND all people, NOT
    scoped to the caller (that's /worklist/mine). The management 'who owes what' board:
      sales_task / sales_followup  — all open sales tasks + pending follow-ups
      cx_comms                     — all due client-comms, with their role owner
      prep                         — all open prep-checklist items, with their assignee
    Each item carries who / who_user_id (owner) + a resolved customer_name / job label so the UI
    can group by person. Optional filters: assignee_user_id, source, bucket. Returns per-bucket,
    per-source and per-assignee summary counts for the dashboard header."""
    today = datetime.now(timezone.utc).date().isoformat()

    # 1) Sales tasks + pending followups — no person filter → everything
    items = await _collect_due(db)
    for it in items:
        it["source"] = "sales_task" if it["kind"] == "task" else "sales_followup"

    # 2) CX client-comms — every due action, tagged with its role owner
    try:
        from app.api.cx import enriched_due_actions
        from app.api.cx import _db as _cx_db
        cx_actions = await enriched_due_actions(await _cx_db())
    except Exception as e:
        logger.warning(f"worklist/all: CX actions unavailable: {e}")
        cx_actions = []
    for a in cx_actions:
        owner_name = a.get("owner_name")
        items.append({
            "kind": "cx", "source": "cx_comms",
            "id": f"{a.get('opportunity_id')}:{a.get('action_key')}",
            "opportunity_id": a.get("opportunity_id"), "action_key": a.get("action_key"),
            "template_key": a.get("template_key"), "title": a.get("label"),
            "job": a.get("property_name") or a.get("opportunity_name"),
            "customer_key": None, "due_date": None, "severity": a.get("severity"),
            "bucket": _SEV_BUCKET.get(a.get("severity"), "week"),
            "who": owner_name, "who_user_id": None, "owner_email": a.get("owner_email"),
            "last_sent": a.get("last_sent"),
            "unassigned": not (a.get("owner_email") or owner_name)})

    # 3) Prep checklist — every open item, with its assignee
    try:
        from app.api.construction_plan import PREP_ITEMS
        prep_label = {it["key"]: it["label"] for it in PREP_ITEMS}
        prep_rows = await db._q(
            "SELECT opportunity_id, item_key, checked, status, due_date, assignee_user_id, assignee "
            "FROM job_prep_checklist", [])
    except Exception as e:
        logger.warning(f"worklist/all: prep items unavailable: {e}")
        prep_rows, prep_label = [], {}
    open_prep = []
    for r in prep_rows:
        status = (r.get("status") or "").lower()
        if not status and r.get("checked"):
            status = "complete"
        if status in ("complete", "uploaded", "na"):
            continue
        open_prep.append(r)
    name_by_opp: dict = {}
    opp_ids = list({r["opportunity_id"] for r in open_prep})
    for i in range(0, len(opp_ids), 90):
        chunk = opp_ids[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        try:
            for jr in await db._q(f"SELECT opportunity_id, payload FROM spine_jobs WHERE opportunity_id IN ({ph})", chunk):
                try:
                    p = json.loads(jr.get("payload") or "{}")
                    name_by_opp[jr["opportunity_id"]] = p.get("property_name") or p.get("opportunity_name")
                except Exception:
                    pass
        except Exception:
            pass
    for r in open_prep:
        opp = r["opportunity_id"]
        items.append({
            "kind": "prep", "source": "prep",
            "id": f"{opp}:{r['item_key']}", "opportunity_id": opp, "item_key": r["item_key"],
            "title": prep_label.get(r["item_key"], r["item_key"]),
            "job": name_by_opp.get(opp) or f"Job #{opp}",
            "customer_key": None, "due_date": r.get("due_date"),
            "bucket": _due_bucket(r.get("due_date"), today),
            "who": r.get("assignee"), "who_user_id": r.get("assignee_user_id")})

    # Resolve customer names (tasks/followups carry customer_key) from the spine cache
    ckeys = list({it["customer_key"] for it in items if it.get("customer_key")})
    name_by_key: dict = {}
    for i in range(0, len(ckeys), 90):
        chunk = ckeys[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        try:
            for cr in await db._q(f"SELECT customer_key, name FROM spine_customers WHERE customer_key IN ({ph})", chunk):
                name_by_key[cr["customer_key"]] = cr.get("name")
        except Exception:
            pass
    for it in items:
        if it.get("customer_key"):
            it["customer_name"] = name_by_key.get(it["customer_key"])

    # Stable per-item key + "Hot List" flag (curated prioritization, across all sources)
    try:
        hot_keys = {r["item_key"] for r in await db._q("SELECT item_key FROM worklist_hot", [])}
    except Exception:
        hot_keys = set()
    for it in items:
        it["hot_key"] = f"{it['source']}:{it['id']}"
        it["hot"] = it["hot_key"] in hot_keys

    # Summary counts computed over the UNFILTERED set, so the chips always show the real totals
    by_bucket: dict = {}
    by_source: dict = {}
    by_assignee: dict = {}
    hot_total = 0
    for it in items:
        by_bucket[it["bucket"]] = by_bucket.get(it["bucket"], 0) + 1
        by_source[it["source"]] = by_source.get(it["source"], 0) + 1
        if it["hot"]:
            hot_total += 1
        who = it.get("who") or "Unassigned"
        akey = str(it.get("who_user_id")) if it.get("who_user_id") else f"name:{who}"
        by_assignee.setdefault(akey, {"name": who, "user_id": it.get("who_user_id"), "count": 0})
        by_assignee[akey]["count"] += 1

    # Filters
    if source:
        items = [it for it in items if it.get("source") == source]
    if bucket:
        items = [it for it in items if it.get("bucket") == bucket]
    if assignee_user_id is not None:
        items = [it for it in items if it.get("who_user_id") == assignee_user_id]
    if hot:
        items = [it for it in items if it.get("hot")]

    # Hot items float to the top, then by urgency bucket, then due date
    items.sort(key=lambda x: (0 if x.get("hot") else 1,
                              _BUCKET_ORDER.get(x.get("bucket"), 9),
                              x.get("due_date") or "9999-99-99"))

    return {"count": len(items), "counts": by_bucket, "sources": by_source, "hot": hot_total,
            "assignees": sorted(by_assignee.values(), key=lambda a: (-a["count"], a["name"] or "")),
            "items": items}


class HotIn(BaseModel):
    item_key: str
    hot: bool


@router.post("/worklist/hot", dependencies=[Depends(require_access)])
async def set_worklist_hot(body: HotIn, user: dict = Depends(current_actor), db: Database = Depends(get_db)):
    """Add or remove a worklist item from the curated 'Hot List' (prioritization). item_key is the
    '{source}:{id}' key from /worklist/all (e.g. 'sales_task:42', 'cx_comms:2999:welcome'). Works
    for any of the four sources; presence of a row = flagged hot."""
    key = (body.item_key or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="item_key required")
    if body.hot:
        await db._q(
            "INSERT OR IGNORE INTO worklist_hot (item_key, flagged_by) VALUES (?, ?)",
            [key, user.get("name") or user.get("email")])
    else:
        await db._q("DELETE FROM worklist_hot WHERE item_key = ?", [key])
    return {"ok": True, "item_key": key, "hot": body.hot}


@router.get("/worklist/completed", dependencies=[Depends(require_access)])
async def completed_worklist(days: int = 30, assignee_user_id: Optional[int] = None,
                             source: Optional[str] = None, db: Database = Depends(get_db)):
    """Recently COMPLETED worklist items — done/cancelled sales tasks + done follow-ups, newest
    first, so finished work can be reviewed and REOPENED. These are the items that drop off the
    All Tasks board when marked Done/N-A (cx_comms + prep live in their own surfaces). `days`
    windows by completion date. Reopen via PATCH /sales/task/{id} (status=open) or
    PATCH /sales/activity/{id} (next_action_done=false)."""
    from datetime import date, timedelta
    cutoff = (datetime.now(timezone.utc).date() - timedelta(days=max(1, days))).isoformat()
    items: list[dict] = []
    for t in await db._q("SELECT * FROM sales_tasks WHERE status IN ('done','cancelled')", []):
        when = (t.get("done_at") or t.get("updated_at") or t.get("created_at") or "")[:10]
        if when and when < cutoff:
            continue
        items.append({"kind": "task", "source": "sales_task", "id": t["id"], "title": t.get("title"),
                      "detail": t.get("detail"), "customer_key": t.get("customer_key"),
                      "who": t.get("assignee"), "who_user_id": t.get("assignee_user_id"),
                      "opportunity_id": t.get("opportunity_id"), "status": t.get("status"),
                      "completed_at": t.get("done_at") or t.get("updated_at")})
    for a in await db._q(
            "SELECT * FROM sales_activities WHERE next_action_done = 1 AND next_action_date IS NOT NULL", []):
        when = (a.get("updated_at") or a.get("created_at") or "")[:10]
        if when and when < cutoff:
            continue
        items.append({"kind": "followup", "source": "sales_followup", "id": a["id"],
                      "title": a.get("next_action_note") or (a.get("body") or "")[:60],
                      "customer_key": a.get("customer_key"), "who": a.get("created_by"),
                      "who_user_id": a.get("created_by_user_id"), "status": "done",
                      "activity_type": a.get("type"), "completed_at": a.get("updated_at")})

    # Resolve customer names from the spine cache
    ckeys = list({it["customer_key"] for it in items if it.get("customer_key")})
    name_by_key: dict = {}
    for i in range(0, len(ckeys), 90):
        chunk = ckeys[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        try:
            for cr in await db._q(f"SELECT customer_key, name FROM spine_customers WHERE customer_key IN ({ph})", chunk):
                name_by_key[cr["customer_key"]] = cr.get("name")
        except Exception:
            pass
    for it in items:
        if it.get("customer_key"):
            it["customer_name"] = name_by_key.get(it["customer_key"])

    by_assignee: dict = {}
    for it in items:
        who = it.get("who") or "Unassigned"
        akey = str(it.get("who_user_id")) if it.get("who_user_id") else f"name:{who}"
        by_assignee.setdefault(akey, {"name": who, "user_id": it.get("who_user_id"), "count": 0})
        by_assignee[akey]["count"] += 1

    if source:
        items = [it for it in items if it.get("source") == source]
    if assignee_user_id is not None:
        items = [it for it in items if it.get("who_user_id") == assignee_user_id]
    items.sort(key=lambda x: (x.get("completed_at") or ""), reverse=True)

    return {"count": len(items), "days": days, "items": items,
            "assignees": sorted(by_assignee.values(), key=lambda a: (-a["count"], a["name"] or ""))}


# ── Lanes (Day-to-day / Workflows / Projects) and "waiting on" ────────────────────

async def _project_opp_ids(db: Database) -> set:
    """Opportunities that are construction jobs on the plan — tasks tied to them go to Projects."""
    try:
        return {r["opportunity_id"] for r in await db._q("SELECT opportunity_id FROM job_planning", [])}
    except Exception:
        return set()


async def _annotate_lanes_and_waiting(db: Database, items: list[dict], user: dict) -> None:
    """Give every worklist item a `lane`:
         workflow  steps of a set process — today the construction client emails (cx_comms)
         project   upcoming construction jobs — prep items + tasks tied to a planned job
         daily     everything else (own tasks + follow-ups)
       and, on tasks, who they're waiting on (`waiting`) / who is waiting on them (`blocking`)."""
    project_opps = await _project_opp_ids(db)
    for it in items:
        if it["source"] == "cx_comms":
            it["lane"] = "workflow"
        elif it["source"] == "prep":
            it["lane"] = "project"
        elif it.get("opportunity_id") and it["opportunity_id"] in project_opps:
            it["lane"] = "project"
        else:
            it["lane"] = "daily"

    # Name the job on project tasks (prep / client emails already carry it).
    need = list({it["opportunity_id"] for it in items if it["lane"] == "project" and not it.get("job")})
    for i in range(0, len(need), 90):
        chunk = need[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        try:
            for jr in await db._q(f"SELECT opportunity_id, payload FROM spine_jobs WHERE opportunity_id IN ({ph})", chunk):
                pl = json.loads(jr.get("payload") or "{}")
                nm = pl.get("property_name") or pl.get("opportunity_name")
                for it in items:
                    if it.get("opportunity_id") == jr["opportunity_id"] and not it.get("job") and nm:
                        it["job"] = nm
        except Exception:
            pass

    task_items = [it for it in items if it["source"] == "sales_task"]
    if not task_items:
        return
    try:
        links = await db._q("SELECT id, title, assignee, assignee_user_id, due_date, status, blocks_task_id "
                            "FROM sales_tasks WHERE blocks_task_id IS NOT NULL", [])
    except Exception:
        links = []
    open_children: dict = defaultdict(list)
    for c in links:
        if c.get("status") == "open":
            open_children[c["blocks_task_id"]].append(c)
    parent_ids = {it["blocks_task_id"] for it in task_items if it.get("blocks_task_id")}
    parents: dict = {}
    if parent_ids:
        ph = ",".join("?" for _ in parent_ids)
        for r in await db._q(f"SELECT id, title, assignee FROM sales_tasks WHERE id IN ({ph})", list(parent_ids)):
            parents[r["id"]] = r
    today = datetime.now(timezone.utc).date().isoformat()
    for it in task_items:
        w = [{"task_id": c["id"], "title": c.get("title"), "who": c.get("assignee"),
              "due_date": c.get("due_date"), "late": bool(c.get("due_date") and c["due_date"][:10] < today)}
             for c in open_children.get(it["id"], [])]
        if it.get("waiting_on"):
            w.append({"task_id": None, "title": None, "who": it["waiting_on"], "external": True,
                      "due_date": it.get("waiting_until"),
                      "late": bool(it.get("waiting_until") and it["waiting_until"][:10] <= today)})
        it["waiting"] = w
        if it.get("blocks_task_id") and it["blocks_task_id"] in parents:
            p = parents[it["blocks_task_id"]]
            it["blocking"] = {"task_id": p["id"], "title": p.get("title"), "who": p.get("assignee")}


async def _my_waiting(db: Database, user: dict) -> list[dict]:
    """What I'm waiting on other people for: open tasks that block one of MY open tasks,
    plus my tasks that wait on someone outside the portal. Oldest first."""
    uid = user.get("id")
    name = (user.get("name") or "").strip().lower()
    mine = [t for t in await db._q("SELECT id, title, assignee, assignee_user_id, waiting_on, waiting_until, "
                                   "updated_at, created_at FROM sales_tasks WHERE status = 'open'", [])
            if (uid and t.get("assignee_user_id") == uid) or (name and (t.get("assignee") or "").strip().lower() == name)]
    if not mine:
        return []
    by_id = {t["id"]: t for t in mine}
    today = datetime.now(timezone.utc).date().isoformat()
    out = []
    ph = ",".join("?" for _ in by_id)
    for c in await db._q(f"SELECT id, title, assignee, due_date, created_at, blocks_task_id FROM sales_tasks "
                         f"WHERE status = 'open' AND blocks_task_id IN ({ph})", list(by_id)):
        p = by_id[c["blocks_task_id"]]
        out.append({"kind": "person", "task_id": c["id"], "for_task_id": p["id"], "for_title": p.get("title"),
                    "what": c.get("title"), "who": c.get("assignee"), "due_date": c.get("due_date"),
                    "since": (c.get("created_at") or "")[:10],
                    "late": bool(c.get("due_date") and c["due_date"][:10] < today)})
    for t in mine:
        if t.get("waiting_on"):
            out.append({"kind": "external", "task_id": None, "for_task_id": t["id"], "for_title": t.get("title"),
                        "what": None, "who": t["waiting_on"], "due_date": t.get("waiting_until"),
                        "since": (t.get("updated_at") or t.get("created_at") or "")[:10],
                        "late": bool(t.get("waiting_until") and t["waiting_until"][:10] <= today)})
    out.sort(key=lambda w: w.get("since") or "")
    return out


# ── Feed: every chat the person is part of, newest first, read / unread ───────────

def _ts(v: Optional[str]) -> str:
    """Normalise ISO ('2026-11-08T14:00:00+00:00') and SQLite ('2026-11-08 14:00:00') to one form."""
    return (v or "").replace("T", " ")[:19]


async def _build_feed(db: Database, user: dict, days: int = 30) -> dict:
    uid = user.get("id")
    me_name = (user.get("name") or "").strip().lower()
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
    reads = {r["item_key"]: _ts(r.get("read_at")) for r in
             await db._q("SELECT item_key, read_at FROM feed_reads WHERE user_id = ?", [uid])}
    entries: list[dict] = []

    # Field chats this person watches
    try:
        convs = await db._q(
            """SELECT c.id, c.opp_id, c.title, c.tag, c.status, c.property_name, c.context_type,
                      c.last_message, COALESCE(c.updated_at, c.created_at) AS last_at
               FROM field_conversations c JOIN conversation_watchers w ON w.conversation_id = c.id
               WHERE w.user_id = ? AND COALESCE(c.updated_at, c.created_at) >= ?""", [uid, since])
    except Exception as e:
        logger.warning(f"feed: field conversations unavailable: {e}")
        convs = []
    last_by_conv: dict = {}
    ids = [c["id"] for c in convs]
    for i in range(0, len(ids), 90):
        chunk = ids[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        for m in await db._q(f"SELECT conversation_id, role, crew_name, content FROM field_conversation_messages "
                             f"WHERE id IN (SELECT MAX(id) FROM field_conversation_messages "
                             f"WHERE conversation_id IN ({ph}) GROUP BY conversation_id)", chunk):
            last_by_conv[m["conversation_id"]] = m
    seen = set()
    for c in convs:
        if c["id"] in seen:
            continue
        seen.add(c["id"])
        seg = "project" if c.get("context_type") == "construction" else "maintenance"
        m = last_by_conv.get(c["id"]) or {}
        author = m.get("crew_name") or ("AI" if m.get("role") == "assistant" else None)
        key = f"conv:{c['id']}"
        last_at = _ts(c.get("last_at"))
        entries.append({
            "key": key, "kind": "field_chat", "title": c.get("title") or "Field chat",
            "context": c.get("property_name") or f"Job #{c.get('opp_id')}", "tag": c.get("tag"),
            "status": c.get("status") or "open", "last_author": author,
            "snippet": (_plain(m.get("content")) or c.get("last_message") or "")[:160],
            "last_at": last_at, "unread": last_at > reads.get(key, ""),
            "url": f"/field/{seg}/{c['opp_id']}?tab=conversations&conv={c['id']}",
        })

    # Task threads this person is on (assignee or creator)
    tasks = [t for t in await db._q("SELECT id, title, status, customer_key, assignee, assignee_user_id, "
                                    "created_by, created_by_user_id FROM sales_tasks", [])
             if uid in (t.get("assignee_user_id"), t.get("created_by_user_id"))
             or (me_name and me_name in ((t.get("assignee") or "").lower(), (t.get("created_by") or "").lower()))]
    tids = {t["id"]: t for t in tasks}
    if tids:
        latest: dict = {}
        for u in await db._q("SELECT task_id, author, body, created_at FROM sales_task_updates "
                             "WHERE created_at >= ? ORDER BY id", [since]):
            if u["task_id"] in tids:
                latest[u["task_id"]] = u
        for tid, u in latest.items():
            t = tids[tid]
            key = f"task:{tid}"
            last_at = _ts(u.get("created_at"))
            mine = (u.get("author") or "").strip().lower() == me_name and bool(me_name)
            entries.append({
                "key": key, "kind": "task_thread", "task_id": tid, "title": t.get("title") or f"Task #{tid}",
                "context": t.get("customer_key"), "tag": None, "status": t.get("status"),
                "last_author": u.get("author"), "snippet": (u.get("body") or "")[:160],
                "last_at": last_at, "unread": (not mine) and last_at > reads.get(key, ""),
                "url": None,
            })

    entries.sort(key=lambda e: e["last_at"], reverse=True)
    return {"count": len(entries), "unread": sum(1 for e in entries if e["unread"]), "items": entries}


def _plain(content) -> str:
    """Field messages may be stored as JSON content blocks — pull out the text."""
    if not content:
        return ""
    if isinstance(content, str) and content.lstrip().startswith("["):
        try:
            blocks = json.loads(content)
            return " ".join(b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text").strip()
        except Exception:
            return content
    return str(content)


@router.get("/feed/mine")
async def my_feed(days: int = 30, user: dict = Depends(current_actor), db: Database = Depends(get_db)):
    """The person's Feed: field chats they watch + task threads they're on, newest first,
    each flagged unread until they open it (POST /sales/feed/read)."""
    return await _build_feed(db, user, max(1, min(days, 120)))


class FeedReadIn(BaseModel):
    keys: list[str]


@router.post("/feed/read")
async def mark_feed_read(body: FeedReadIn, user: dict = Depends(current_actor), db: Database = Depends(get_db)):
    """Mark Feed items read ('conv:12', 'task:10'). Stamped with now, so newer messages show unread again."""
    uid = user.get("id")
    for k in body.keys[:200]:
        if not re.fullmatch(r"(conv|task):\d+", k or ""):
            continue
        await db._x("INSERT INTO feed_reads (user_id, item_key, read_at) VALUES (?, ?, datetime('now')) "
                    "ON CONFLICT(user_id, item_key) DO UPDATE SET read_at = datetime('now')", [uid, k])
    return {"ok": True}


# ── Fan-out: create an Aspire opportunity from a site visit (GATED — prod write) ──

class OppIn(BaseModel):
    opportunity_name: str
    opportunity_type: str               # Aspire-required (e.g. 'Project'); confirm valid values on first use
    property_id:   Optional[int] = None
    division_id:   Optional[int] = None
    sales_rep_id:  Optional[int] = None
    start_date:    Optional[str] = None
    activity_id:   Optional[int] = None  # link the created opp back to the site-visit activity
    confirmed:     bool = False
    extra:         Optional[dict] = None  # passthrough for other Aspire Opportunity fields


@router.post("/opportunity")
async def create_opportunity(body: OppIn, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Create a real Aspire Opportunity (header) from a site visit. IRREVERSIBLE — Aspire has
    no opportunity delete via API — so it only runs with confirmed=true (set after the user
    approves the details). Estimate lines stay read-only; the visit's notes/photos are the
    estimator's brief. Links the new opportunity_id back onto the activity."""
    if not body.confirmed:
        return {"ok": False, "error": "Not created. This makes a permanent Aspire opportunity — set confirmed=true only after the user approves name/type/property/division."}
    payload = {"OpportunityName": body.opportunity_name, "OpportunityType": body.opportunity_type}
    if body.property_id:  payload["PropertyID"] = body.property_id
    if body.division_id:  payload["DivisionID"] = body.division_id
    if body.sales_rep_id: payload["SalesRepID"] = body.sales_rep_id
    if body.start_date:   payload["StartDate"] = body.start_date
    if body.extra:        payload.update(body.extra)
    try:
        res = await _aspire.create_opportunity(payload)
    except Exception as e:
        logger.error(f"Aspire opportunity create failed: {e}")
        raise HTTPException(status_code=502, detail=f"Aspire opportunity create failed: {e}")
    opp_id = res.get("OpportunityID") if isinstance(res, dict) else None
    if body.activity_id and opp_id:
        await db._x("UPDATE sales_activities SET opportunity_id = ?, updated_at = datetime('now') WHERE id = ?",
                    [opp_id, body.activity_id])
    return {"ok": True, "opportunity_id": opp_id, "aspire_response": res}


# ── Email auto-capture (admin-gated) ─────────────────────────────────────────────
# Turns reps' real email into sales_activities. See app/services/sales_email_capture.py.
# OFF by default; sync the contact index, then dry-run, then enable.

class CaptureSettingsBody(BaseModel):
    enabled: Optional[bool] = None
    mailboxes: Optional[list[str]] = None
    poll_minutes: Optional[int] = None
    backfill_days: Optional[int] = None
    store_full_body: Optional[bool] = None


@router.get("/email-capture/settings")
async def email_capture_settings(_: dict = Depends(_require_admin), db: Database = Depends(get_db)):
    """Current capture config + last poll status + matcher index size."""
    from app.services.sales_email_capture import get_capture_config, sales_email_capture
    cfg = await get_capture_config(db)
    idx = await db._q("SELECT COUNT(*) AS n FROM sales_contact_emails", [])
    cur = await db._q("SELECT mailbox, last_seen, updated_at FROM sales_email_cursor", [])
    return {"config": cfg, "index_emails": (idx[0]["n"] if idx else 0), "cursors": cur,
            "last_run": sales_email_capture._last_run, "last_report": sales_email_capture._last_report}


@router.put("/email-capture/settings")
async def update_email_capture_settings(body: CaptureSettingsBody,
                                        _: dict = Depends(_require_admin), db: Database = Depends(get_db)):
    from app.services.sales_email_capture import set_capture_config
    patch = {k: v for k, v in body.model_dump().items() if v is not None}
    cfg = await set_capture_config(db, patch)
    return {"ok": True, "config": cfg}


@router.post("/email-capture/sync-contacts")
async def email_capture_sync_contacts(_: dict = Depends(_require_admin), db: Database = Depends(get_db)):
    """Rebuild the email→contact matcher index from Aspire's active contacts."""
    from app.services.sales_email_capture import refresh_contact_index
    try:
        res = await refresh_contact_index(db, _aspire)
    except Exception as e:
        logger.warning(f"email-capture sync-contacts failed: {e}")
        raise HTTPException(status_code=502, detail="Could not reach Aspire to load contacts")
    return {"ok": True, **res}


@router.post("/email-capture/run")
async def email_capture_run(dry_run: bool = True, backfill_days: Optional[int] = None,
                            _: dict = Depends(_require_admin), db: Database = Depends(get_db)):
    """Run one capture pass. dry_run=true (default) reports matches WITHOUT writing or advancing
    cursors — review it before enabling. dry_run=false writes activities and advances the cursor."""
    from app.services.sales_email_capture import capture_once
    return await capture_once(db, _aspire, dry_run=dry_run, backfill_days=backfill_days)
