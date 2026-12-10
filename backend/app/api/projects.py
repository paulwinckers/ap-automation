"""
Operational projects board (Monday-style) — Phase 1: core CRUD.

A *project* groups work items into a reusable checklist, optionally linked to a customer
(→ Customer 360) and optionally repeating yearly. Its tasks ARE `sales_tasks` rows tagged
with `project_id` (so they already flow into My Work, the agent tools, pushes, threads) plus
a board `stage` pill and a `sort_order`. Templates (is_template=1) and recurrence columns live
on the table now; the template/recurrence *flows* are Phase 2/3 — this file is Phase 1:
list → drill-in, create, edit meta, archive, duplicate, delete, and task add/edit/reorder.

See memory project-ops-task-board.
"""
import logging
from collections import defaultdict
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel

from app.core.database import Database
from app.api.auth import require_access
from app.api.construction_plan import get_db
from app.api.sales import _actor, _actor_id, _resolve_assignee, _user_name
from app.services import r2

router = APIRouter(prefix="/projects", tags=["projects"])
logger = logging.getLogger(__name__)

STAGES = ("todo", "working", "waiting", "stuck", "done")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Models ────────────────────────────────────────────────────────────────────────

class ProjectIn(BaseModel):
    name:            str
    description:     Optional[str] = None
    customer_key:    Optional[str] = None
    customer_label:  Optional[str] = None
    owner:           Optional[str] = None
    owner_user_id:   Optional[int] = None
    is_template:     bool = False
    start_date:      Optional[str] = None
    recurrence:      Optional[str] = None     # none | yearly
    recur_month:     Optional[int] = None
    recur_day:       Optional[int] = None


class ProjectPatch(BaseModel):
    name:           Optional[str] = None
    description:    Optional[str] = None
    customer_key:   Optional[str] = None
    customer_label: Optional[str] = None
    owner:          Optional[str] = None
    owner_user_id:  Optional[int] = None
    status:         Optional[str] = None      # active | archived
    start_date:     Optional[str] = None
    recurrence:     Optional[str] = None
    recur_month:    Optional[int] = None
    recur_day:      Optional[int] = None


class ProjectTaskIn(BaseModel):
    title:            str
    detail:           Optional[str] = None
    assignee:         Optional[str] = None
    assignee_user_id: Optional[int] = None
    due_date:         Optional[str] = None
    due_offset_days:  Optional[int] = None
    stage:            Optional[str] = None     # defaults to 'todo'
    priority:         Optional[str] = None
    group_id:         Optional[int] = None     # category (project_groups.id); null = Ungrouped


class GroupIn(BaseModel):
    name:  Optional[str] = None
    color: Optional[str] = None


class GroupPatch(BaseModel):
    name:  Optional[str] = None
    color: Optional[str] = None


class GroupReorderIn(BaseModel):
    group_ids: list[int]                       # new top-to-bottom order of groups


class ArrangeGroup(BaseModel):
    group_id: Optional[int] = None             # null = the Ungrouped bucket
    task_ids: list[int] = []                   # tasks in this group, top to bottom


class ArrangeIn(BaseModel):
    """Full board layout after a drag: every group with its ordered task_ids. Sets each
    task's group_id + sort_order in one shot (handles reorder and cross-group moves)."""
    groups: list[ArrangeGroup]


class CommentIn(BaseModel):
    body:   Optional[str] = ""     # may be empty for a photo/video-only comment
    author: Optional[str] = None


class ProjectTaskPatch(BaseModel):
    title:            Optional[str] = None
    detail:           Optional[str] = None
    assignee:         Optional[str] = None
    assignee_user_id: Optional[int] = None
    due_date:         Optional[str] = None
    due_offset_days:  Optional[int] = None
    stage:            Optional[str] = None
    status:           Optional[str] = None     # open | done | cancelled
    priority:         Optional[str] = None
    sort_order:       Optional[int] = None


class ReorderIn(BaseModel):
    task_ids: list[int]                        # new order, top to bottom


# ── Helpers ─────────────────────────────────────────────────────────────────────

async def _resolve_owner(db: Database, owner: Optional[str], owner_user_id: Optional[int]):
    """Return (owner_user_id, owner_name). An explicit id wins; else match a typed name."""
    if owner_user_id:
        return owner_user_id, (owner or await _user_name(db, owner_user_id))
    if (owner or "").strip():
        uid, name = await _resolve_assignee(db, owner)
        return uid, name
    return None, None


async def _task_counts(db: Database) -> dict:
    """Per-project task tallies (read the whole small table, aggregate in memory — D1 pattern)."""
    counts: dict = {}
    for t in await db._q("SELECT project_id, status, stage FROM sales_tasks WHERE project_id IS NOT NULL", []):
        pid = t.get("project_id")
        if pid is None:
            continue
        c = counts.setdefault(pid, {"total": 0, "done": 0, "open": 0})
        if (t.get("status") or "open") == "cancelled":
            continue
        c["total"] += 1
        if (t.get("status") or "open") == "done" or (t.get("stage") or "") == "done":
            c["done"] += 1
        else:
            c["open"] += 1
    return counts


async def _get_project(db: Database, project_id: int) -> dict:
    rows = await db._q("SELECT * FROM projects WHERE id = ?", [project_id])
    if not rows:
        raise HTTPException(status_code=404, detail="Project not found")
    return dict(rows[0])


async def _project_groups(db: Database, project_id: int) -> list[dict]:
    """Ordered groups (categories) for a project."""
    rows = await db._q("SELECT * FROM project_groups WHERE project_id = ?", [project_id])
    return sorted(rows, key=lambda g: (g.get("sort_order") if g.get("sort_order") is not None else 1e9, g.get("id")))


async def _get_group(db: Database, project_id: int, group_id: int) -> dict:
    rows = await db._q("SELECT * FROM project_groups WHERE id = ? AND project_id = ?", [group_id, project_id])
    if not rows:
        raise HTTPException(status_code=404, detail="Group not found on this project")
    return dict(rows[0])


async def _task_in_project(db: Database, project_id: int, task_id: int) -> None:
    owned = await db._q("SELECT id FROM sales_tasks WHERE id = ? AND project_id = ?", [task_id, project_id])
    if not owned:
        raise HTTPException(status_code=404, detail="Task not found on this project")


async def _comment_counts(db: Database, task_ids: list[int]) -> dict:
    """Map task_id → number of comments. Chunked IN to respect D1's 100-param cap."""
    counts: dict = {}
    ids = [t for t in task_ids if t is not None]
    for i in range(0, len(ids), 90):
        chunk = ids[i:i + 90]
        ph = ",".join("?" for _ in chunk)
        for r in await db._q(
            f"SELECT task_id, COUNT(*) AS c FROM sales_task_updates WHERE task_id IN ({ph}) GROUP BY task_id", chunk):
            counts[r["task_id"]] = r["c"]
    return counts


async def _comment_media(db: Database, comment_ids: list[int]) -> dict:
    """Map comment_id → its presigned R2 attachments (parent_type='task_update')."""
    by: dict = defaultdict(list)
    ids = set(comment_ids)
    if not ids:
        return by
    try:
        for a in await db._q("SELECT * FROM sales_attachments WHERE parent_type = 'task_update'", []):
            if a.get("parent_id") in ids:
                url = await r2.get_presigned_url(a["r2_key"], expires_in=6 * 3600)
                by[a["parent_id"]].append({
                    "id": a["id"], "kind": a.get("kind"), "caption": a.get("caption"),
                    "file_name": a.get("file_name"), "url": url,
                })
    except Exception as e:
        logger.warning(f"comment media load failed: {e}")
    return by


# ── Projects ──────────────────────────────────────────────────────────────────────

@router.get("", dependencies=[Depends(require_access)])
async def list_projects(status: str = "active", is_template: Optional[bool] = None,
                        customer_key: Optional[str] = None, q: Optional[str] = None,
                        db: Database = Depends(get_db)):
    """Projects list for the board. Defaults to active, non-template projects. `status=all`
    returns every status. Each row carries task progress (done/total)."""
    rows = await db._q("SELECT * FROM projects ORDER BY COALESCE(updated_at, created_at) DESC", [])
    counts = await _task_counts(db)
    ql = (q or "").strip().lower()

    def ok(p: dict) -> bool:
        if status and status != "all" and (p.get("status") or "active") != status:
            return False
        want_tmpl = is_template
        if want_tmpl is not None and bool(p.get("is_template")) != bool(want_tmpl):
            return False
        # Templates now appear in the default board too (with a TEMPLATE badge). Pass
        # is_template=true to see ONLY templates (the 🧩 Templates filter).
        if customer_key and p.get("customer_key") != customer_key:
            return False
        if ql and ql not in (p.get("name") or "").lower() and ql not in (p.get("customer_label") or "").lower():
            return False
        return True

    out = []
    for p in rows:
        if not ok(p):
            continue
        c = counts.get(p["id"], {"total": 0, "done": 0, "open": 0})
        p = dict(p)
        p["task_total"], p["task_done"], p["task_open"] = c["total"], c["done"], c["open"]
        out.append(p)
    return {"count": len(out), "projects": out}


@router.post("", dependencies=[Depends(require_access)])
async def create_project(body: ProjectIn, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    if not (body.name or "").strip():
        raise HTTPException(status_code=400, detail="name is required")
    owner_id, owner_name = await _resolve_owner(db, body.owner, body.owner_user_id)
    recurrence = body.recurrence if body.recurrence in ("none", "yearly") else "none"
    rows = await db._q(
        """INSERT INTO projects
           (name, description, customer_key, customer_label, owner_user_id, owner, status,
            is_template, recurrence, recur_month, recur_day, start_date, created_by,
            created_by_user_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?, ?, ?, ?, datetime('now')) RETURNING *""",
        [body.name.strip(), body.description, body.customer_key, body.customer_label, owner_id,
         owner_name, 1 if body.is_template else 0, recurrence, body.recur_month, body.recur_day,
         body.start_date, _actor(user, None), _actor_id(user, None)])
    return {"ok": True, "project": rows[0] if rows else None}


@router.get("/{project_id}", dependencies=[Depends(require_access)])
async def get_project(project_id: int, db: Database = Depends(get_db)):
    """One project with its tasks, ordered by sort_order then id."""
    project = await _get_project(db, project_id)
    tasks = await db._q("SELECT * FROM sales_tasks WHERE project_id = ?", [project_id])
    tasks = sorted(tasks, key=lambda t: (t.get("sort_order") if t.get("sort_order") is not None else 1e9, t.get("id")))
    counts = await _comment_counts(db, [t.get("id") for t in tasks])
    for t in tasks:
        t["comment_count"] = counts.get(t.get("id"), 0)
    project["tasks"] = tasks
    project["groups"] = await _project_groups(db, project_id)
    done = sum(1 for t in tasks if (t.get("status") == "done" or t.get("stage") == "done") and t.get("status") != "cancelled")
    total = sum(1 for t in tasks if t.get("status") != "cancelled")
    project["task_total"], project["task_done"] = total, done
    return {"project": project}


@router.patch("/{project_id}", dependencies=[Depends(require_access)])
async def patch_project(project_id: int, body: ProjectPatch, db: Database = Depends(get_db)):
    await _get_project(db, project_id)
    sets, params = ["updated_at = datetime('now')"], []
    if body.name is not None:           sets.append("name = ?");           params.append(body.name.strip())
    if body.description is not None:    sets.append("description = ?");    params.append(body.description)
    if body.customer_key is not None:   sets.append("customer_key = ?");   params.append(body.customer_key or None)
    if body.customer_label is not None: sets.append("customer_label = ?"); params.append(body.customer_label or None)
    if body.start_date is not None:     sets.append("start_date = ?");     params.append(body.start_date or None)
    if body.owner_user_id is not None or body.owner is not None:
        owner_id, owner_name = await _resolve_owner(db, body.owner, body.owner_user_id)
        sets.append("owner_user_id = ?"); params.append(owner_id)
        sets.append("owner = ?");         params.append(owner_name)
    if body.status is not None and body.status in ("active", "archived"):
        sets.append("status = ?"); params.append(body.status)
    if body.recurrence is not None and body.recurrence in ("none", "yearly"):
        sets.append("recurrence = ?"); params.append(body.recurrence)
    if body.recur_month is not None: sets.append("recur_month = ?"); params.append(body.recur_month or None)
    if body.recur_day is not None:   sets.append("recur_day = ?");   params.append(body.recur_day or None)
    params.append(project_id)
    rows = await db._q(f"UPDATE projects SET {', '.join(sets)} WHERE id = ? RETURNING *", params)
    return {"ok": True, "project": rows[0] if rows else None}


@router.post("/{project_id}/duplicate", dependencies=[Depends(require_access)])
async def duplicate_project(project_id: int, user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Copy a project and all its tasks into a new active project (tasks reset to stage=todo/open)."""
    src = await _get_project(db, project_id)
    rows = await db._q(
        """INSERT INTO projects
           (name, description, customer_key, customer_label, owner_user_id, owner, status,
            is_template, template_source_id, recurrence, recur_month, recur_day, start_date,
            created_by, created_by_user_id, created_at)
           VALUES (?, ?, ?, ?, ?, ?, 'active', 0, ?, ?, ?, ?, ?, ?, ?, datetime('now')) RETURNING *""",
        [f"{src['name']} (copy)", src.get("description"), src.get("customer_key"),
         src.get("customer_label"), src.get("owner_user_id"), src.get("owner"),
         src.get("id"), src.get("recurrence") or "none", src.get("recur_month"),
         src.get("recur_day"), src.get("start_date"), _actor(user, None), _actor_id(user, None)])
    new = rows[0] if rows else None
    if not new:
        raise HTTPException(status_code=500, detail="Duplicate failed")
    # Copy groups first, keeping old→new id mapping so tasks land in the right category.
    gmap: dict = {}
    for g in await _project_groups(db, project_id):
        grows = await db._q(
            """INSERT INTO project_groups (project_id, name, color, sort_order, created_at)
               VALUES (?, ?, ?, ?, datetime('now')) RETURNING *""",
            [new["id"], g.get("name") or "New group", g.get("color"), g.get("sort_order")])
        if grows:
            gmap[g["id"]] = grows[0]["id"]
    tasks = await db._q("SELECT * FROM sales_tasks WHERE project_id = ?", [project_id])
    tasks = sorted(tasks, key=lambda t: (t.get("sort_order") if t.get("sort_order") is not None else 1e9, t.get("id")))
    for i, t in enumerate(tasks):
        await db._x(
            """INSERT INTO sales_tasks
               (project_id, group_id, title, detail, assignee, assignee_user_id, due_offset_days, priority,
                stage, status, sort_order, customer_key, created_by, created_by_user_id, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'todo', 'open', ?, ?, ?, ?, datetime('now'))""",
            [new["id"], gmap.get(t.get("group_id")), t.get("title"), t.get("detail"), t.get("assignee"),
             t.get("assignee_user_id"), t.get("due_offset_days"), t.get("priority"), i, new.get("customer_key"),
             _actor(user, None), _actor_id(user, None)])
    return {"ok": True, "project": new, "copied_tasks": len(tasks)}


@router.delete("/{project_id}", dependencies=[Depends(require_access)])
async def delete_project(project_id: int, db: Database = Depends(get_db)):
    """Hard-delete a project and its tasks (+ their threads). Confirmed in the UI."""
    await _get_project(db, project_id)
    task_ids = [r["id"] for r in await db._q("SELECT id FROM sales_tasks WHERE project_id = ?", [project_id])]
    for tid in task_ids:
        for cid in [r["id"] for r in await db._q("SELECT id FROM sales_task_updates WHERE task_id = ?", [tid])]:
            await db._x("DELETE FROM sales_attachments WHERE parent_type = 'task_update' AND parent_id = ?", [cid])
        await db._x("DELETE FROM sales_task_updates WHERE task_id = ?", [tid])
        await db._x("DELETE FROM sales_attachments WHERE parent_type = 'task' AND parent_id = ?", [tid])
    await db._x("DELETE FROM sales_tasks WHERE project_id = ?", [project_id])
    await db._x("DELETE FROM project_groups WHERE project_id = ?", [project_id])
    await db._x("DELETE FROM projects WHERE id = ?", [project_id])
    return {"ok": True, "deleted": project_id, "deleted_tasks": len(task_ids)}


# ── Project tasks ───────────────────────────────────────────────────────────────

@router.post("/{project_id}/tasks", dependencies=[Depends(require_access)])
async def add_project_task(project_id: int, body: ProjectTaskIn, user: dict = Depends(require_access),
                           db: Database = Depends(get_db)):
    """Add a task (board row) to a project. Inherits the project's customer_key."""
    project = await _get_project(db, project_id)
    if not (body.title or "").strip():
        raise HTTPException(status_code=400, detail="title is required")
    stage = body.stage if body.stage in STAGES else "todo"
    status = "done" if stage == "done" else "open"
    aname, aid = body.assignee, body.assignee_user_id
    if aid and not (aname or "").strip():
        aname = await _user_name(db, aid)
    elif not aid and (aname or "").strip():
        aid, aname = await _resolve_assignee(db, aname)
    # Group to drop into (validate it belongs to this project); null = Ungrouped.
    gid = body.group_id
    if gid is not None:
        await _get_group(db, project_id, gid)
    # Order at the bottom of its group. Read-all-and-filter (D1-safe), handle sort_order=0.
    group_tasks = [t for t in await db._q(
        "SELECT sort_order, group_id FROM sales_tasks WHERE project_id = ?", [project_id])
        if t.get("group_id") == gid]
    orders = [t.get("sort_order") for t in group_tasks if t.get("sort_order") is not None]
    order = (max(orders) + 1) if orders else 0
    rows = await db._q(
        """INSERT INTO sales_tasks
           (project_id, group_id, customer_key, title, detail, assignee, assignee_user_id, due_date,
            due_offset_days, priority, stage, status, sort_order, created_by, created_by_user_id,
            created_at, done_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'), ?) RETURNING *""",
        [project_id, gid, project.get("customer_key"), body.title.strip(), body.detail, aname, aid,
         body.due_date, body.due_offset_days, body.priority, stage, status, order,
         _actor(user, None), _actor_id(user, None), _now() if status == "done" else None])
    task = rows[0] if rows else None
    # Notify a newly-assigned portal user (same pattern as sales tasks).
    if task and aid and aid != user.get("id"):
        try:
            from app.api.push import push_to_user
            await push_to_user(aid, "New task", f"{body.title.strip()} · {project.get('name')}", "/my-work")
        except Exception as e:
            logger.warning(f"project task push failed: {e}")
    return {"ok": True, "task": task}


@router.patch("/{project_id}/tasks/{task_id}", dependencies=[Depends(require_access)])
async def patch_project_task(project_id: int, task_id: int, body: ProjectTaskPatch,
                             db: Database = Depends(get_db)):
    """Update a board task — stage pill drives status (stage=done ⇒ status done)."""
    owned = await db._q("SELECT id FROM sales_tasks WHERE id = ? AND project_id = ?", [task_id, project_id])
    if not owned:
        raise HTTPException(status_code=404, detail="Task not found on this project")
    sets, params = ["updated_at = datetime('now')"], []
    if body.title is not None:           sets.append("title = ?");           params.append(body.title.strip())
    if body.detail is not None:          sets.append("detail = ?");          params.append(body.detail)
    if body.due_date is not None:        sets.append("due_date = ?");        params.append(body.due_date or None)
    if body.due_offset_days is not None: sets.append("due_offset_days = ?"); params.append(body.due_offset_days)
    if body.priority is not None:        sets.append("priority = ?");        params.append(body.priority)
    if body.sort_order is not None:      sets.append("sort_order = ?");      params.append(body.sort_order)
    if body.assignee_user_id is not None:
        sets.append("assignee_user_id = ?"); params.append(body.assignee_user_id or None)
        sets.append("assignee = ?");         params.append(await _user_name(db, body.assignee_user_id) or body.assignee)
    elif body.assignee is not None:
        uid, aname = await _resolve_assignee(db, body.assignee)
        sets.append("assignee_user_id = ?"); params.append(uid)
        sets.append("assignee = ?");         params.append(aname)
    # Stage is the board driver; keep status in sync. Explicit status (e.g. cancelled) also honored.
    if body.stage is not None and body.stage in STAGES:
        sets.append("stage = ?"); params.append(body.stage)
        if body.status is None:
            if body.stage == "done":
                sets.append("status = ?");  params.append("done")
                sets.append("done_at = ?"); params.append(_now())
            else:
                sets.append("status = ?");  params.append("open")
                sets.append("done_at = ?"); params.append(None)
    if body.status is not None and body.status in ("open", "done", "cancelled"):
        sets.append("status = ?");  params.append(body.status)
        sets.append("done_at = ?"); params.append(_now() if body.status == "done" else None)
        if body.status == "done" and body.stage is None:
            sets.append("stage = ?"); params.append("done")
    params.append(task_id)
    rows = await db._q(f"UPDATE sales_tasks SET {', '.join(sets)} WHERE id = ? RETURNING *", params)
    return {"ok": True, "task": rows[0] if rows else None}


@router.delete("/{project_id}/tasks/{task_id}", dependencies=[Depends(require_access)])
async def delete_project_task(project_id: int, task_id: int, db: Database = Depends(get_db)):
    owned = await db._q("SELECT id FROM sales_tasks WHERE id = ? AND project_id = ?", [task_id, project_id])
    if not owned:
        raise HTTPException(status_code=404, detail="Task not found on this project")
    for cid in [r["id"] for r in await db._q("SELECT id FROM sales_task_updates WHERE task_id = ?", [task_id])]:
        await db._x("DELETE FROM sales_attachments WHERE parent_type = 'task_update' AND parent_id = ?", [cid])
    await db._x("DELETE FROM sales_task_updates WHERE task_id = ?", [task_id])
    await db._x("DELETE FROM sales_attachments WHERE parent_type = 'task' AND parent_id = ?", [task_id])
    await db._x("DELETE FROM sales_tasks WHERE id = ?", [task_id])
    return {"ok": True, "deleted": task_id}


@router.post("/{project_id}/reorder", dependencies=[Depends(require_access)])
async def reorder_tasks(project_id: int, body: ReorderIn, db: Database = Depends(get_db)):
    """Persist a new top-to-bottom order of the project's tasks (group-agnostic; kept for
    back-compat). For grouped boards use /arrange, which also moves tasks between groups."""
    await _get_project(db, project_id)
    valid = {r["id"] for r in await db._q("SELECT id FROM sales_tasks WHERE project_id = ?", [project_id])}
    for i, tid in enumerate(body.task_ids):
        if tid in valid:
            await db._x("UPDATE sales_tasks SET sort_order = ?, updated_at = datetime('now') WHERE id = ?", [i, tid])
    return {"ok": True, "ordered": len([t for t in body.task_ids if t in valid])}


# ── Groups (Monday-style categories) ──────────────────────────────────────────────

@router.post("/{project_id}/groups", dependencies=[Depends(require_access)])
async def add_group(project_id: int, body: GroupIn, db: Database = Depends(get_db)):
    """Add a category to a project; it lands at the bottom of the group list."""
    await _get_project(db, project_id)
    existing = await _project_groups(db, project_id)
    orders = [g.get("sort_order") for g in existing if g.get("sort_order") is not None]
    order = (max(orders) + 1) if orders else 0
    name = (body.name or "").strip() or "New group"
    rows = await db._q(
        """INSERT INTO project_groups (project_id, name, color, sort_order, created_at)
           VALUES (?, ?, ?, ?, datetime('now')) RETURNING *""",
        [project_id, name, body.color, order])
    return {"ok": True, "group": rows[0] if rows else None}


@router.patch("/{project_id}/groups/{group_id}", dependencies=[Depends(require_access)])
async def patch_group(project_id: int, group_id: int, body: GroupPatch, db: Database = Depends(get_db)):
    """Rename or recolor a group."""
    await _get_group(db, project_id, group_id)
    sets, params = ["updated_at = datetime('now')"], []
    if body.name is not None:  sets.append("name = ?");  params.append((body.name or "").strip() or "New group")
    if body.color is not None: sets.append("color = ?"); params.append(body.color or None)
    params.append(group_id)
    rows = await db._q(f"UPDATE project_groups SET {', '.join(sets)} WHERE id = ? RETURNING *", params)
    return {"ok": True, "group": rows[0] if rows else None}


@router.delete("/{project_id}/groups/{group_id}", dependencies=[Depends(require_access)])
async def delete_group(project_id: int, group_id: int, db: Database = Depends(get_db)):
    """Delete a group. Its tasks are NOT deleted — they move to Ungrouped (group_id = NULL)."""
    await _get_group(db, project_id, group_id)
    await db._x("UPDATE sales_tasks SET group_id = NULL, updated_at = datetime('now') WHERE project_id = ? AND group_id = ?",
                [project_id, group_id])
    await db._x("DELETE FROM project_groups WHERE id = ?", [group_id])
    return {"ok": True, "deleted": group_id}


@router.post("/{project_id}/groups/reorder", dependencies=[Depends(require_access)])
async def reorder_groups(project_id: int, body: GroupReorderIn, db: Database = Depends(get_db)):
    """Persist a new top-to-bottom order of the project's groups."""
    await _get_project(db, project_id)
    valid = {g["id"] for g in await db._q("SELECT id FROM project_groups WHERE project_id = ?", [project_id])}
    for i, gid in enumerate(body.group_ids):
        if gid in valid:
            await db._x("UPDATE project_groups SET sort_order = ?, updated_at = datetime('now') WHERE id = ?", [i, gid])
    return {"ok": True, "ordered": len([g for g in body.group_ids if g in valid])}


@router.post("/{project_id}/arrange", dependencies=[Depends(require_access)])
async def arrange_board(project_id: int, body: ArrangeIn, db: Database = Depends(get_db)):
    """Apply a full board layout after a drag: set each task's group_id + sort_order from the
    given per-group ordering. Unknown tasks/groups are ignored; tasks left out are untouched."""
    await _get_project(db, project_id)
    valid_tasks = {r["id"] for r in await db._q("SELECT id FROM sales_tasks WHERE project_id = ?", [project_id])}
    valid_groups = {g["id"] for g in await db._q("SELECT id FROM project_groups WHERE project_id = ?", [project_id])}
    moved = 0
    for grp in body.groups:
        gid = grp.group_id if grp.group_id in valid_groups else None
        for i, tid in enumerate(grp.task_ids):
            if tid in valid_tasks:
                await db._x(
                    "UPDATE sales_tasks SET group_id = ?, sort_order = ?, updated_at = datetime('now') WHERE id = ?",
                    [gid, i, tid])
                moved += 1
    return {"ok": True, "arranged": moved}


# ── Comments on a Step (thread + photo/video attachments, stored in R2) ────────────

@router.get("/{project_id}/tasks/{task_id}/comments", dependencies=[Depends(require_access)])
async def list_task_comments(project_id: int, task_id: int, db: Database = Depends(get_db)):
    """A Step's comment thread, oldest first, each with its presigned photo/video attachments."""
    await _task_in_project(db, project_id, task_id)
    comments = await db._q(
        "SELECT * FROM sales_task_updates WHERE task_id = ? ORDER BY created_at ASC, id ASC", [task_id])
    media = await _comment_media(db, [c["id"] for c in comments])
    for c in comments:
        c["attachments"] = media.get(c["id"], [])
    return {"comments": comments}


@router.post("/{project_id}/tasks/{task_id}/comments", dependencies=[Depends(require_access)])
async def add_task_comment(project_id: int, task_id: int, body: CommentIn,
                           user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Post a comment on a Step. Body may be empty (a photo/video-only comment — attach after).
    Notifies the Step's assignee, if someone else."""
    await _task_in_project(db, project_id, task_id)
    author = _actor(user, body.author)
    rows = await db._q(
        "INSERT INTO sales_task_updates (task_id, author, body, created_at) VALUES (?, ?, ?, datetime('now')) RETURNING *",
        [task_id, author, (body.body or "").strip()])
    await db._x("UPDATE sales_tasks SET updated_at = datetime('now') WHERE id = ?", [task_id])
    comment = rows[0] if rows else None
    if comment:
        comment["attachments"] = []
        # Notify the Step's assignee (never the author).
        try:
            trows = await db._q("SELECT * FROM sales_tasks WHERE id = ?", [task_id])
            task = trows[0] if trows else {}
            aid = task.get("assignee_user_id")
            if aid and aid != _actor_id(user, None):
                from app.api.push import push_to_user
                await push_to_user(aid, "New comment", f"{author}: {(body.body or 'added a photo').strip()[:80]}", "/my-work")
        except Exception as e:
            logger.warning(f"comment push failed: {e}")
    return {"ok": True, "comment": comment}


@router.post("/{project_id}/tasks/{task_id}/comments/{comment_id}/attachment", dependencies=[Depends(require_access)])
async def add_comment_attachment(project_id: int, task_id: int, comment_id: int,
                                 file: UploadFile = File(...), caption: Optional[str] = Form(None),
                                 user: dict = Depends(require_access), db: Database = Depends(get_db)):
    """Attach a photo or video to a Step comment (stored in R2)."""
    await _task_in_project(db, project_id, task_id)
    owned = await db._q("SELECT id FROM sales_task_updates WHERE id = ? AND task_id = ?", [comment_id, task_id])
    if not owned:
        raise HTTPException(status_code=404, detail="Comment not found on this task")
    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty file")
    res = await r2.upload_field_photo(data, file.filename or "upload", _actor(user, None) or "ops",
                                      "ops-comment", str(comment_id))
    if not res:
        raise HTTPException(status_code=502, detail="Storage not configured / upload failed")
    key, url = res
    ct = file.content_type or ""
    kind = "photo" if ct.startswith("image") else "video" if ct.startswith("video") else "file"
    rows = await db._q(
        """INSERT INTO sales_attachments
           (parent_type, parent_id, r2_key, file_name, content_type, kind, caption, uploaded_by, uploaded_at)
           VALUES ('task_update', ?, ?, ?, ?, ?, ?, ?, datetime('now')) RETURNING *""",
        [comment_id, key, file.filename, ct, kind, caption, _actor(user, None)])
    att = rows[0] if rows else {}
    att["url"] = url
    return {"ok": True, "attachment": att}
