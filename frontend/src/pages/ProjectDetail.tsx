/**
 * ProjectDetail — drill-in view for one Ops Task: editable meta + a Monday-style board of
 * Steps organised into GROUPS (categories). Steps carry a stage pill (drives status), owner
 * and due date. Drag a Step within a group or into another group to move it; drag a group
 * header to reorder groups. A Step with no group shows under "Ungrouped".
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  getProject, patchProject, duplicateProject, deleteProject,
  addProjectTask, patchProjectTask, deleteProjectTask, arrangeProjectBoard,
  addProjectGroup, patchProjectGroup, deleteProjectGroup, reorderProjectGroups,
  listProjectTaskComments, addProjectTaskComment, uploadProjectCommentAttachment,
  searchCustomerEntities, listSalesAssignees,
  type Project, type ProjectTask, type ProjectStage, type ProjectGroup,
  type ProjectComment, type CustomerEntity, type Assignee,
} from '../lib/api';

const STAGES: { key: ProjectStage; label: string; fg: string; bg: string }[] = [
  { key: 'todo', label: 'To do', fg: '#475569', bg: '#f1f5f9' },
  { key: 'working', label: 'Working', fg: '#1d4ed8', bg: '#eff6ff' },
  { key: 'waiting', label: 'Waiting', fg: '#b45309', bg: '#fffbeb' },
  { key: 'stuck', label: 'Stuck', fg: '#991b1b', bg: '#fef2f2' },
  { key: 'done', label: 'Done', fg: '#166534', bg: '#f0fdf4' },
];
const stageMeta = (s: ProjectStage | null) => STAGES.find(x => x.key === s) || STAGES[0];

const GROUP_COLORS = ['#2563eb', '#166534', '#b45309', '#991b1b', '#6b21a8', '#0e7490', '#be185d', '#475569'];
const DEFAULT_GROUP_COLOR = '#2563eb';

function pretty(date: string | null | undefined): string {
  if (!date) return '';
  const d = new Date(date.length <= 10 ? date + 'T00:00:00' : (date.replace(' ', 'T') + 'Z'));
  if (isNaN(d.getTime())) return String(date);
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

const btn: React.CSSProperties = {
  padding: '8px 14px', borderRadius: 8, border: '1px solid #d1d5db', background: '#fff',
  cursor: 'pointer', fontSize: 14, fontWeight: 600, color: '#111',
};
const btnPrimary: React.CSSProperties = { ...btn, background: '#111', color: '#fff', border: '1px solid #111' };
const input: React.CSSProperties = {
  padding: '8px 10px', borderRadius: 8, border: '1px solid #d1d5db', fontSize: 14, width: '100%', boxSizing: 'border-box',
};

function ProgressBar({ done, total }: { done: number; total: number }) {
  const pct = total ? Math.round((done / total) * 100) : 0;
  return (
    <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
      <div style={{ flex: 1, height: 10, background: '#e5e7eb', borderRadius: 999, overflow: 'hidden' }}>
        <div style={{ width: `${pct}%`, height: '100%', background: pct === 100 ? '#16a34a' : '#2563eb', transition: 'width .2s' }} />
      </div>
      <span style={{ fontSize: 13, color: '#6b7280', whiteSpace: 'nowrap' }}>{done}/{total} done</span>
    </div>
  );
}

function CustomerPicker({ value, label, onPick }: {
  value: string | null; label: string | null;
  onPick: (key: string | null, label: string | null) => void;
}) {
  const [q, setQ] = useState('');
  const [results, setResults] = useState<CustomerEntity[]>([]);
  const [open, setOpen] = useState(false);
  useEffect(() => {
    if (q.trim().length < 2) { setResults([]); return; }
    let live = true;
    const t = setTimeout(() => {
      searchCustomerEntities(q.trim()).then(r => { if (live) { setResults(r); setOpen(true); } }).catch(() => {});
    }, 250);
    return () => { live = false; clearTimeout(t); };
  }, [q]);
  if (value) {
    return (
      <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
        <Link to={`/dashboards/customer/360?key=${encodeURIComponent(value)}`}
              style={{ background: '#eef2ff', color: '#3730a3', padding: '4px 10px', borderRadius: 999, fontSize: 13, textDecoration: 'none' }}>
          🏢 {label || value}
        </Link>
        <button type="button" style={{ ...btn, padding: '4px 10px', fontSize: 12 }} onClick={() => onPick(null, null)}>Clear</button>
      </div>
    );
  }
  return (
    <div style={{ position: 'relative' }}>
      <input style={input} placeholder="Search customer…" value={q}
             onChange={e => setQ(e.target.value)} onFocus={() => results.length && setOpen(true)} />
      {open && results.length > 0 && (
        <div style={{ position: 'absolute', zIndex: 20, top: '100%', left: 0, right: 0, background: '#fff',
                      border: '1px solid #e5e7eb', borderRadius: 8, marginTop: 4, maxHeight: 220, overflow: 'auto',
                      boxShadow: '0 6px 20px rgba(0,0,0,0.12)' }}>
          {results.map(r => (
            <div key={`${r.kind}:${r.id}`} style={{ padding: '8px 10px', cursor: 'pointer', borderBottom: '1px solid #f3f4f6' }}
                 onClick={() => { onPick(`${r.kind}:${r.id}`, r.name); setOpen(false); setQ(''); }}>
              <div style={{ fontWeight: 600, fontSize: 14 }}>{r.kind === 'company' ? '🏢' : '👤'} {r.name}</div>
              {r.sub && <div style={{ fontSize: 12, color: '#6b7280' }}>{r.sub}</div>}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function StagePill({ stage, onChange }: { stage: ProjectStage | null; onChange: (s: ProjectStage) => void }) {
  const m = stageMeta(stage);
  return (
    <select value={m.key} onChange={e => onChange(e.target.value as ProjectStage)}
            style={{ appearance: 'none', WebkitAppearance: 'none', border: 'none', cursor: 'pointer',
                     background: m.bg, color: m.fg, fontWeight: 700, fontSize: 12, padding: '5px 10px',
                     borderRadius: 999, textAlign: 'center' }}>
      {STAGES.map(s => <option key={s.key} value={s.key}>{s.label}</option>)}
    </select>
  );
}

// A section = one group (or the null "Ungrouped" bucket) + its ordered tasks.
type Section = { group: ProjectGroup | null; tasks: ProjectTask[] };
const gkey = (g: ProjectGroup | null) => (g ? String(g.id) : 'null');

export default function ProjectDetail() {
  const { id } = useParams();
  const pid = Number(id);
  const nav = useNavigate();
  const [project, setProject] = useState<Project | null>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [assignees, setAssignees] = useState<Assignee[]>([]);
  const [editMeta, setEditMeta] = useState(false);
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set());
  const [openComments, setOpenComments] = useState<number | null>(null);
  const [hideDone, setHideDone] = useState(false);

  // drag state: what's being dragged + where it would drop (for the insertion line)
  const drag = useRef<{ kind: 'task' | 'group'; id: number } | null>(null);
  const [armedTask, setArmedTask] = useState<number | null>(null);
  const [armedGroup, setArmedGroup] = useState<number | null>(null);
  const [hint, setHint] = useState<string>('');  // 't:<id>:before|after' | 'g:<key>:empty' | 'grp:<id>:before|after'

  const load = async () => {
    setLoading(true); setErr('');
    try { const r = await getProject(pid); setProject(r.project); }
    catch (e) { setErr((e as Error).message); }
    finally { setLoading(false); }
  };
  useEffect(() => { if (pid) load(); /* eslint-disable-next-line */ }, [pid]);
  useEffect(() => { listSalesAssignees().then(r => setAssignees(r.assignees)).catch(() => {}); }, []);

  const tasks = useMemo(() => (project?.tasks || []), [project]);
  const groups = useMemo(
    () => (project?.groups || []).slice().sort((a, b) => (a.sort_order ?? 1e9) - (b.sort_order ?? 1e9) || a.id - b.id),
    [project]);

  // Bucket tasks by group, each sorted by sort_order. Ungrouped last (only shown if non-empty).
  const sections = useMemo<Section[]>(() => {
    const by = new Map<string, ProjectTask[]>();
    for (const t of tasks) {
      const k = t.group_id ? String(t.group_id) : 'null';
      (by.get(k) ?? by.set(k, []).get(k)!).push(t);
    }
    for (const arr of by.values())
      arr.sort((a, b) => (a.sort_order ?? 1e9) - (b.sort_order ?? 1e9) || a.id - b.id);
    const out: Section[] = groups.map(g => ({ group: g, tasks: by.get(String(g.id)) ?? [] }));
    const ung = by.get('null') ?? [];
    if (ung.length || groups.length) out.push({ group: null, tasks: ung });  // show Ungrouped when groups exist
    return out;
  }, [tasks, groups]);

  const total = project?.task_total ?? tasks.length;
  const done = project?.task_done ?? tasks.filter(t => t.stage === 'done').length;
  const doneTotal = useMemo(() => tasks.filter(t => t.stage === 'done').length, [tasks]);

  // ── task edits ────────────────────────────────────────────────────────────
  const setStage = async (t: ProjectTask, stage: ProjectStage) => {
    try { await patchProjectTask(pid, t.id, { stage }); await load(); } catch (e) { alert((e as Error).message); }
  };
  const setTaskAssignee = async (t: ProjectTask, userId: string) => {
    const who = assignees.find(a => a.id === Number(userId));
    try { await patchProjectTask(pid, t.id, { assignee: who ? who.name : null, assignee_user_id: who ? who.id : null }); await load(); }
    catch (e) { alert((e as Error).message); }
  };
  const setTaskDue = async (t: ProjectTask, due: string) => {
    try { await patchProjectTask(pid, t.id, { due_date: due || null }); await load(); } catch (e) { alert((e as Error).message); }
  };
  const removeTask = async (t: ProjectTask) => {
    if (!window.confirm(`Delete step "${t.title}"?`)) return;
    try { await deleteProjectTask(pid, t.id); await load(); } catch (e) { alert((e as Error).message); }
  };

  // ── arrange (drag persistence) ────────────────────────────────────────────
  const currentLayout = () => sections.map(s => ({ group: s.group, ids: s.tasks.map(t => t.id) }));

  const applyLayout = async (layout: { group: ProjectGroup | null; ids: number[] }[]) => {
    const byId = new Map(tasks.map(t => [t.id, t]));
    const next: ProjectTask[] = [];
    for (const sec of layout)
      sec.ids.forEach((tid, i) => {
        const t = byId.get(tid); if (t) next.push({ ...t, group_id: sec.group ? sec.group.id : null, sort_order: i });
      });
    setProject(p => p ? { ...p, tasks: next } : p);   // optimistic
    try { await arrangeProjectBoard(pid, layout.map(s => ({ group_id: s.group ? s.group.id : null, task_ids: s.ids }))); }
    catch (e) { alert((e as Error).message); load(); }
  };

  const dropTaskInto = (targetGroup: ProjectGroup | null, targetIndex: number) => {
    const d = drag.current;
    if (!d || d.kind !== 'task') return;
    const layout = currentLayout().map(s => ({ group: s.group, ids: s.ids.filter(tid => tid !== d.id) }));
    let sec = layout.find(s => gkey(s.group) === gkey(targetGroup));
    if (!sec) { sec = { group: targetGroup, ids: [] }; layout.push(sec); }
    const idx = Math.min(Math.max(targetIndex, 0), sec.ids.length);
    sec.ids.splice(idx, 0, d.id);
    applyLayout(layout);
  };

  // ── group ops ─────────────────────────────────────────────────────────────
  const addGroup = async () => {
    try { await addProjectGroup(pid, { name: 'New group', color: GROUP_COLORS[groups.length % GROUP_COLORS.length] }); await load(); }
    catch (e) { alert((e as Error).message); }
  };
  const renameGroup = async (g: ProjectGroup, name: string) => {
    if (name.trim() === g.name) return;
    try { await patchProjectGroup(pid, g.id, { name: name.trim() || 'New group' }); await load(); } catch (e) { alert((e as Error).message); }
  };
  const recolorGroup = async (g: ProjectGroup, color: string) => {
    try { await patchProjectGroup(pid, g.id, { color }); await load(); } catch (e) { alert((e as Error).message); }
  };
  const removeGroup = async (g: ProjectGroup) => {
    if (!window.confirm(`Delete group "${g.name}"? Its steps are kept and moved to Ungrouped.`)) return;
    try { await deleteProjectGroup(pid, g.id); await load(); } catch (e) { alert((e as Error).message); }
  };
  const dropGroupBefore = (targetGroupId: number, after: boolean) => {
    const d = drag.current;
    if (!d || d.kind !== 'group' || d.id === targetGroupId) return;
    const order = groups.map(g => g.id).filter(x => x !== d.id);
    let idx = order.indexOf(targetGroupId);
    if (after) idx += 1;
    order.splice(idx, 0, d.id);
    setProject(p => p ? { ...p, groups: order.map((gid, i) => ({ ...groups.find(g => g.id === gid)!, sort_order: i })) } : p);
    reorderProjectGroups(pid, order).catch(e => { alert((e as Error).message); load(); });
  };

  // ── meta ──────────────────────────────────────────────────────────────────
  const saveMeta = async (patch: Record<string, unknown>) => {
    try { const r = await patchProject(pid, patch); setProject(r.project ? { ...r.project, tasks: project?.tasks, groups: project?.groups } : project); }
    catch (e) { alert((e as Error).message); }
  };
  const doDuplicate = async () => {
    try { const r = await duplicateProject(pid); nav(`/ops-tasks/${r.project.id}`); } catch (e) { alert((e as Error).message); }
  };
  const doDelete = async () => {
    if (!project) return;
    if (!window.confirm(`Delete "${project.name}" and all its steps? This cannot be undone.`)) return;
    try { await deleteProject(pid); nav('/ops-tasks'); } catch (e) { alert((e as Error).message); }
  };

  if (loading) return <div style={{ padding: 40, color: '#6b7280' }}>Loading…</div>;
  if (err) return (
    <div style={{ maxWidth: 820, margin: '0 auto', padding: 20 }}>
      <Link to="/ops-tasks" style={{ color: '#2563eb', textDecoration: 'none' }}>← Ops Tasks</Link>
      <div style={{ color: '#991b1b', padding: 12, background: '#fef2f2', borderRadius: 8, marginTop: 12 }}>{err}</div>
    </div>
  );
  if (!project) return null;

  const endDrag = () => { drag.current = null; setArmedTask(null); setArmedGroup(null); setHint(''); };

  return (
    <div style={{ maxWidth: 960, margin: '0 auto', padding: '8px 4px 80px' }}>
      <Link to="/ops-tasks" style={{ color: '#2563eb', textDecoration: 'none', fontSize: 14 }}>← Ops Tasks</Link>

      {/* ---- Meta ---- */}
      <div style={{ border: '1px solid #e5e7eb', borderRadius: 12, padding: 20, marginTop: 12, background: '#fff' }}>
        {!editMeta ? (
          <>
            <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 12, flexWrap: 'wrap' }}>
              <div style={{ minWidth: 0 }}>
                <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <h1 style={{ margin: 0, fontSize: 24 }}>{project.name}</h1>
                  {!!project.is_template && <span style={{ background: '#f3e8ff', color: '#6b21a8', padding: '2px 8px', borderRadius: 999, fontSize: 11, fontWeight: 700 }}>TEMPLATE</span>}
                  {project.status === 'archived' && <span style={{ background: '#f3f4f6', color: '#6b7280', padding: '2px 8px', borderRadius: 999, fontSize: 11, fontWeight: 700 }}>ARCHIVED</span>}
                </div>
                {project.description && <p style={{ margin: '8px 0 0', color: '#374151', fontSize: 14, whiteSpace: 'pre-wrap' }}>{project.description}</p>}
                <div style={{ display: 'flex', alignItems: 'center', gap: 14, marginTop: 10, flexWrap: 'wrap', fontSize: 13, color: '#6b7280' }}>
                  {project.customer_key && (
                    <Link to={`/dashboards/customer/360?key=${encodeURIComponent(project.customer_key)}`}
                          style={{ background: '#eef2ff', color: '#3730a3', padding: '2px 10px', borderRadius: 999, textDecoration: 'none', fontSize: 12 }}>
                      🏢 {project.customer_label || project.customer_key}
                    </Link>
                  )}
                  <span>👤 {project.owner || 'Unassigned'}</span>
                  <span>Updated {pretty(project.updated_at || project.created_at)}</span>
                </div>
              </div>
              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                <button style={btn} onClick={() => setEditMeta(true)}>Edit</button>
                <button style={btn} onClick={doDuplicate}>Duplicate</button>
                <button style={btn} onClick={() => saveMeta({ status: project.status === 'archived' ? 'active' : 'archived' })}>
                  {project.status === 'archived' ? 'Unarchive' : 'Archive'}
                </button>
                <button style={{ ...btn, color: '#b91c1c' }} onClick={doDelete}>Delete</button>
              </div>
            </div>
            <div style={{ marginTop: 16 }}><ProgressBar done={done} total={total} /></div>
          </>
        ) : (
          <MetaEditor project={project} assignees={assignees}
                      onCancel={() => setEditMeta(false)}
                      onSave={async (patch) => { await saveMeta(patch); setEditMeta(false); }} />
        )}
      </div>

      {/* ---- Board ---- */}
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', margin: '24px 0 12px', gap: 8, flexWrap: 'wrap' }}>
        <h2 style={{ fontSize: 18, margin: 0 }}>Steps</h2>
        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          {doneTotal > 0 && (
            <button style={{ ...btn, padding: '6px 12px', fontSize: 13, color: hideDone ? '#15803d' : '#6b7280' }}
              onClick={() => setHideDone(v => !v)}
              title={hideDone ? 'Show completed steps' : 'Hide completed steps'}>
              {hideDone ? `✓ Show completed (${doneTotal})` : `Hide completed (${doneTotal})`}
            </button>
          )}
          <button style={btn} onClick={addGroup}>+ Add group</button>
        </div>
      </div>

      {tasks.length === 0 && groups.length === 0 && (
        <div style={{ textAlign: 'center', color: '#6b7280', padding: '36px 20px', border: '1px dashed #d1d5db', borderRadius: 12, marginBottom: 16 }}>
          No steps yet — add one below, or create a group to organise them.
        </div>
      )}

      <div style={{ display: 'grid', gap: 16 }}>
        {sections.map((sec) => {
          const g = sec.group;
          const key = gkey(g);
          const isUng = g === null;
          const color = g?.color || (isUng ? '#9ca3af' : DEFAULT_GROUP_COLOR);
          const isCollapsed = collapsed.has(key);
          const secDone = sec.tasks.filter(t => t.stage === 'done').length;

          return (
            <div key={key}
                 // group as a drop target for group-reordering (drop onto header handled below too)
                 onDragOver={e => { if (drag.current?.kind === 'group' && g) { e.preventDefault(); } }}
                 style={{ border: '1px solid #e5e7eb', borderRadius: 12, background: '#fff', overflow: 'visible' }}>
              {/* Group header */}
              <div
                draggable={!isUng && armedGroup === g!.id}
                onDragStart={() => { if (!isUng) { drag.current = { kind: 'group', id: g!.id }; } }}
                onDragEnd={endDrag}
                onDragOver={e => {
                  if (drag.current?.kind === 'group' && g) {
                    e.preventDefault();
                    const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
                    const after = e.clientY > r.top + r.height / 2;
                    setHint(`grp:${g.id}:${after ? 'after' : 'before'}`);
                  }
                }}
                onDrop={e => {
                  if (drag.current?.kind === 'group' && g) {
                    e.preventDefault();
                    const after = hint === `grp:${g.id}:after`;
                    dropGroupBefore(g.id, after);
                    endDrag();
                  }
                }}
                style={{
                  display: 'flex', alignItems: 'center', gap: 8, padding: '10px 12px',
                  borderTop: `3px solid ${color}`, borderRadius: '12px 12px 0 0',
                  background: hint.startsWith(`grp:${g?.id}:`) ? '#eff6ff' : '#fafafa',
                }}>
                <button onClick={() => setCollapsed(s => { const n = new Set(s); n.has(key) ? n.delete(key) : n.add(key); return n; })}
                        style={{ ...btn, padding: '2px 7px', fontSize: 12 }} title={isCollapsed ? 'Expand' : 'Collapse'}>
                  {isCollapsed ? '▸' : '▾'}
                </button>
                {!isUng && (
                  <span title="Drag to reorder group" style={{ cursor: 'grab', color: '#9ca3af', userSelect: 'none', fontSize: 16 }}
                        onMouseDown={() => setArmedGroup(g!.id)} onMouseUp={() => setArmedGroup(null)}>⠿</span>
                )}
                {isUng ? (
                  <span style={{ fontWeight: 700, fontSize: 15, color: '#6b7280' }}>Ungrouped</span>
                ) : (
                  <GroupNameEditor group={g!} onRename={renameGroup} />
                )}
                <span style={{ fontSize: 12, color: '#9ca3af' }}>{secDone}/{sec.tasks.length}</span>
                <div style={{ flex: 1 }} />
                {!isUng && (
                  <>
                    <ColorDot color={color} onPick={c => recolorGroup(g!, c)} />
                    <button style={{ ...btn, padding: '4px 9px', color: '#b91c1c', fontSize: 13 }} onClick={() => removeGroup(g!)} title="Delete group">✕</button>
                  </>
                )}
              </div>

              {/* Group body */}
              {!isCollapsed && (
                <div style={{ padding: 10 }}
                     // dropping on empty body appends to this group
                     onDragOver={e => { if (drag.current?.kind === 'task' && sec.tasks.length === 0) { e.preventDefault(); setHint(`g:${key}:empty`); } }}
                     onDrop={e => { if (drag.current?.kind === 'task' && sec.tasks.length === 0) { e.preventDefault(); dropTaskInto(g, 0); endDrag(); } }}>
                  {sec.tasks.length === 0 && (
                    <div style={{ padding: '10px 6px', textAlign: 'center', fontSize: 13, color: '#9ca3af',
                                  border: hint === `g:${key}:empty` ? '2px dashed #2563eb' : '1px dashed #e5e7eb', borderRadius: 8 }}>
                      {drag.current?.kind === 'task' ? 'Drop here' : 'No steps — add one below'}
                    </div>
                  )}
                  <div style={{ display: 'grid', gap: 6 }}>
                    {sec.tasks.map((t, idx) => {
                      if (hideDone && t.stage === 'done') return null;
                      const m = stageMeta(t.stage);
                      const before = hint === `t:${t.id}:before`;
                      const after = hint === `t:${t.id}:after`;
                      return (
                        <div key={t.id}>
                          {before && <div style={{ height: 2, background: '#2563eb', borderRadius: 2, margin: '2px 0' }} />}
                          <div
                            draggable={armedTask === t.id}
                            onDragStart={() => { drag.current = { kind: 'task', id: t.id }; }}
                            onDragEnd={endDrag}
                            onDragOver={e => {
                              if (drag.current?.kind !== 'task') return;
                              e.preventDefault();
                              const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
                              const isAfter = e.clientY > r.top + r.height / 2;
                              setHint(`t:${t.id}:${isAfter ? 'after' : 'before'}`);
                            }}
                            onDrop={e => {
                              if (drag.current?.kind !== 'task') return;
                              e.preventDefault();
                              // index of the hovered row within this group after removing the dragged one, then before/after
                              const removed = sec.tasks.filter(x => x.id !== drag.current!.id);
                              let target = removed.findIndex(x => x.id === t.id);
                              if (target < 0) target = removed.length;
                              if (after) target += 1;
                              dropTaskInto(g, target);
                              endDrag();
                            }}
                            style={{
                              border: '1px solid #e5e7eb', borderLeft: `4px solid ${m.fg}`, borderRadius: 10,
                              padding: '9px 10px', background: armedTask === t.id ? '#f9fafb' : '#fff',
                              display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
                            }}>
                            <span title="Drag to move" style={{ cursor: 'grab', color: '#cbd5e1', userSelect: 'none', fontSize: 15 }}
                                  onMouseDown={() => setArmedTask(t.id)} onMouseUp={() => setArmedTask(null)}>⠿</span>
                            <span style={{ flex: 1, minWidth: 150, fontSize: 15, fontWeight: 600,
                                           textDecoration: t.stage === 'done' ? 'line-through' : 'none',
                                           color: t.stage === 'done' ? '#9ca3af' : '#111' }}>{t.title}</span>
                            <StagePill stage={t.stage} onChange={(s) => setStage(t, s)} />
                            <select value={t.assignee_user_id ?? ''} onChange={e => setTaskAssignee(t, e.target.value)}
                                    style={{ ...input, width: 'auto', fontSize: 13, padding: '5px 8px' }}>
                              <option value="">Unassigned</option>
                              {assignees.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
                            </select>
                            <input type="date" value={t.due_date || ''} onChange={e => setTaskDue(t, e.target.value)}
                                   style={{ ...input, width: 'auto', fontSize: 13, padding: '5px 8px' }} />
                            <button style={{ ...btn, padding: '5px 9px', fontSize: 13,
                                             background: openComments === t.id ? '#eff6ff' : '#fff',
                                             color: (t.comment_count ?? 0) > 0 ? '#1d4ed8' : '#6b7280' }}
                                    onClick={() => setOpenComments(openComments === t.id ? null : t.id)}
                                    title="Comments">💬 {t.comment_count ?? 0}</button>
                            <button style={{ ...btn, padding: '5px 9px', color: '#b91c1c', fontSize: 13 }} onClick={() => removeTask(t)}>✕</button>
                          </div>
                          {openComments === t.id && (
                            <CommentsPanel pid={pid} task={t} onChanged={load} />
                          )}
                          {after && idx === sec.tasks.length - 1 && <div style={{ height: 2, background: '#2563eb', borderRadius: 2, margin: '2px 0' }} />}
                        </div>
                      );
                    })}
                  </div>
                  <QuickAdd onAdd={async (title) => {
                    try { await addProjectTask(pid, { title, group_id: g ? g.id : null }); await load(); }
                    catch (e) { alert((e as Error).message); }
                  }} />
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}

function prettyDateTime(s: string | null | undefined): string {
  if (!s) return '';
  const d = new Date(s.includes('T') ? (s.endsWith('Z') ? s : s + 'Z') : s.replace(' ', 'T') + 'Z');
  if (isNaN(d.getTime())) return String(s);
  return d.toLocaleString(undefined, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
}

function CommentsPanel({ pid, task, onChanged }: { pid: number; task: ProjectTask; onChanged: () => void }) {
  const [comments, setComments] = useState<ProjectComment[]>([]);
  const [loading, setLoading] = useState(true);
  const [text, setText] = useState('');
  const [files, setFiles] = useState<File[]>([]);
  const [busy, setBusy] = useState(false);
  const fileRef = useRef<HTMLInputElement>(null);

  const load = async () => {
    setLoading(true);
    try { setComments((await listProjectTaskComments(pid, task.id)).comments); }
    catch (e) { /* surfaced on post */ void e; }
    finally { setLoading(false); }
  };
  useEffect(() => { load(); /* eslint-disable-next-line */ }, [task.id]);

  const post = async () => {
    if (!text.trim() && files.length === 0) return;
    setBusy(true);
    try {
      const r = await addProjectTaskComment(pid, task.id, text.trim());
      for (const f of files) await uploadProjectCommentAttachment(pid, task.id, r.comment.id, f);
      setText(''); setFiles([]);
      await load(); onChanged();
    } catch (e) { alert((e as Error).message); }
    finally { setBusy(false); }
  };

  return (
    <div style={{ margin: '2px 0 6px 28px', border: '1px solid #e5e7eb', borderRadius: 10, background: '#fafafa', padding: 12 }}>
      {loading && <div style={{ color: '#9ca3af', fontSize: 13 }}>Loading comments…</div>}
      {!loading && comments.length === 0 && <div style={{ color: '#9ca3af', fontSize: 13, marginBottom: 8 }}>No comments yet.</div>}
      <div style={{ display: 'grid', gap: 10 }}>
        {comments.map(c => (
          <div key={c.id} style={{ display: 'flex', gap: 8 }}>
            <div style={{ width: 28, height: 28, borderRadius: 999, background: '#e0e7ff', color: '#3730a3',
                          display: 'flex', alignItems: 'center', justifyContent: 'center', fontWeight: 700, fontSize: 12, flexShrink: 0 }}>
              {(c.author || '?').slice(0, 1).toUpperCase()}
            </div>
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontSize: 12, color: '#6b7280' }}>
                <span style={{ fontWeight: 700, color: '#374151' }}>{c.author || 'Unknown'}</span> · {prettyDateTime(c.created_at)}
              </div>
              {c.body && <div style={{ fontSize: 14, color: '#111', whiteSpace: 'pre-wrap', marginTop: 2 }}>{c.body}</div>}
              {c.attachments.length > 0 && (
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginTop: 6 }}>
                  {c.attachments.map(a => a.kind === 'video' ? (
                    <video key={a.id} src={a.url || undefined} controls style={{ maxWidth: 220, maxHeight: 160, borderRadius: 8, border: '1px solid #e5e7eb' }} />
                  ) : a.kind === 'photo' ? (
                    <a key={a.id} href={a.url || '#'} target="_blank" rel="noreferrer">
                      <img src={a.url || undefined} alt={a.file_name || 'photo'}
                           style={{ width: 96, height: 96, objectFit: 'cover', borderRadius: 8, border: '1px solid #e5e7eb' }} />
                    </a>
                  ) : (
                    <a key={a.id} href={a.url || '#'} target="_blank" rel="noreferrer" style={{ fontSize: 13, color: '#2563eb' }}>
                      📎 {a.file_name || 'file'}
                    </a>
                  ))}
                </div>
              )}
            </div>
          </div>
        ))}
      </div>

      {/* composer */}
      <div style={{ marginTop: 10, borderTop: '1px solid #e5e7eb', paddingTop: 10 }}>
        <textarea value={text} onChange={e => setText(e.target.value)} placeholder="Write a comment…"
                  style={{ ...input, minHeight: 44, resize: 'vertical' }} />
        {files.length > 0 && (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginTop: 6 }}>
            {files.map((f, i) => (
              <span key={i} style={{ fontSize: 12, background: '#eef2ff', color: '#3730a3', padding: '3px 8px', borderRadius: 999 }}>
                {f.type.startsWith('video') ? '🎬' : '🖼️'} {f.name.length > 22 ? f.name.slice(0, 20) + '…' : f.name}
                <button onClick={() => setFiles(fs => fs.filter((_, j) => j !== i))}
                        style={{ border: 'none', background: 'none', cursor: 'pointer', color: '#6b7280', marginLeft: 4 }}>✕</button>
              </span>
            ))}
          </div>
        )}
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 8 }}>
          <input ref={fileRef} type="file" accept="image/*,video/*" multiple style={{ display: 'none' }}
                 onChange={e => { setFiles(f => [...f, ...Array.from(e.target.files || [])]); if (fileRef.current) fileRef.current.value = ''; }} />
          <button style={{ ...btn, padding: '6px 12px', fontSize: 13 }} onClick={() => fileRef.current?.click()} disabled={busy}>📷 Photo / video</button>
          <div style={{ flex: 1 }} />
          <button style={{ ...btnPrimary, padding: '6px 14px', fontSize: 13 }} onClick={post}
                  disabled={busy || (!text.trim() && files.length === 0)}>{busy ? 'Posting…' : 'Post'}</button>
        </div>
      </div>
    </div>
  );
}

function QuickAdd({ onAdd }: { onAdd: (title: string) => Promise<void> }) {
  const [title, setTitle] = useState('');
  const [busy, setBusy] = useState(false);
  const submit = async () => {
    if (!title.trim()) return;
    setBusy(true);
    await onAdd(title.trim());
    setTitle(''); setBusy(false);
  };
  return (
    <div style={{ display: 'flex', gap: 8, marginTop: 8 }}>
      <input style={{ ...input, flex: 1 }} placeholder="+ Add a step…" value={title}
             onChange={e => setTitle(e.target.value)} onKeyDown={e => { if (e.key === 'Enter') submit(); }} disabled={busy} />
      <button style={btn} onClick={submit} disabled={busy || !title.trim()}>Add</button>
    </div>
  );
}

function GroupNameEditor({ group, onRename }: { group: ProjectGroup; onRename: (g: ProjectGroup, name: string) => void }) {
  const [editing, setEditing] = useState(false);
  const [name, setName] = useState(group.name);
  useEffect(() => { setName(group.name); }, [group.name]);
  if (editing) {
    return (
      <input autoFocus value={name} onChange={e => setName(e.target.value)}
             onBlur={() => { setEditing(false); onRename(group, name); }}
             onKeyDown={e => { if (e.key === 'Enter') { setEditing(false); onRename(group, name); } if (e.key === 'Escape') { setEditing(false); setName(group.name); } }}
             style={{ ...input, width: 'auto', fontSize: 15, fontWeight: 700, padding: '3px 8px' }} />
    );
  }
  return (
    <span onClick={() => setEditing(true)} title="Click to rename"
          style={{ fontWeight: 700, fontSize: 15, cursor: 'text' }}>{group.name}</span>
  );
}

function ColorDot({ color, onPick }: { color: string; onPick: (c: string) => void }) {
  const [open, setOpen] = useState(false);
  return (
    <div style={{ position: 'relative' }}>
      <button onClick={() => setOpen(o => !o)} title="Group colour"
              style={{ width: 20, height: 20, borderRadius: 999, background: color, border: '2px solid #fff', boxShadow: '0 0 0 1px #d1d5db', cursor: 'pointer' }} />
      {open && (
        <div style={{ position: 'absolute', right: 0, top: '110%', zIndex: 30, background: '#fff', border: '1px solid #e5e7eb',
                      borderRadius: 8, padding: 8, boxShadow: '0 6px 20px rgba(0,0,0,0.12)', display: 'grid', gridTemplateColumns: 'repeat(4, 1fr)', gap: 6 }}>
          {GROUP_COLORS.map(c => (
            <button key={c} onClick={() => { onPick(c); setOpen(false); }}
                    style={{ width: 22, height: 22, borderRadius: 999, background: c, border: c === color ? '2px solid #111' : '2px solid #fff', boxShadow: '0 0 0 1px #d1d5db', cursor: 'pointer' }} />
          ))}
        </div>
      )}
    </div>
  );
}

function MetaEditor({ project, assignees, onCancel, onSave }: {
  project: Project; assignees: Assignee[];
  onCancel: () => void; onSave: (patch: Record<string, unknown>) => void | Promise<void>;
}) {
  const [name, setName] = useState(project.name);
  const [description, setDescription] = useState(project.description || '');
  const [ownerId, setOwnerId] = useState<number | ''>(project.owner_user_id ?? '');
  const [custKey, setCustKey] = useState<string | null>(project.customer_key);
  const [custLabel, setCustLabel] = useState<string | null>(project.customer_label);
  const [busy, setBusy] = useState(false);

  const save = async () => {
    if (!name.trim()) return;
    setBusy(true);
    const owner = assignees.find(a => a.id === ownerId);
    await onSave({
      name: name.trim(), description: description.trim() || null,
      owner_user_id: owner ? owner.id : null, owner: owner ? owner.name : null,
      customer_key: custKey, customer_label: custLabel,
    });
    setBusy(false);
  };

  return (
    <div style={{ display: 'grid', gap: 14 }}>
      <label style={{ display: 'grid', gap: 4 }}>
        <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Name</span>
        <input style={input} value={name} onChange={e => setName(e.target.value)} />
      </label>
      <label style={{ display: 'grid', gap: 4 }}>
        <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Description</span>
        <textarea style={{ ...input, minHeight: 60, resize: 'vertical' }} value={description} onChange={e => setDescription(e.target.value)} />
      </label>
      <label style={{ display: 'grid', gap: 4 }}>
        <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Owner</span>
        <select style={input} value={ownerId} onChange={e => setOwnerId(e.target.value ? Number(e.target.value) : '')}>
          <option value="">— Unassigned —</option>
          {assignees.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
        </select>
      </label>
      <div style={{ display: 'grid', gap: 4 }}>
        <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Customer</span>
        <CustomerPicker value={custKey} label={custLabel} onPick={(k, l) => { setCustKey(k); setCustLabel(l); }} />
      </div>
      <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8 }}>
        <button style={btn} onClick={onCancel} disabled={busy}>Cancel</button>
        <button style={btnPrimary} onClick={save} disabled={busy || !name.trim()}>{busy ? 'Saving…' : 'Save'}</button>
      </div>
    </div>
  );
}
