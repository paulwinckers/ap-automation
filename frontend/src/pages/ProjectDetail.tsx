/**
 * ProjectDetail — drill-in view for one project: editable meta + an ordered task list.
 * Each task has a stage (todo/working/waiting/stuck/done) that drives its status, an
 * optional owner and due date, reorder, and delete. Phase 1 of the ops projects board.
 */
import React, { useEffect, useMemo, useState } from 'react';
import { Link, useNavigate, useParams } from 'react-router-dom';
import {
  getProject, patchProject, duplicateProject, deleteProject,
  addProjectTask, patchProjectTask, deleteProjectTask, reorderProjectTasks,
  searchCustomerEntities, listSalesAssignees,
  type Project, type ProjectTask, type ProjectStage, type CustomerEntity, type Assignee,
} from '../lib/api';

const STAGES: { key: ProjectStage; label: string; fg: string; bg: string }[] = [
  { key: 'todo', label: 'To do', fg: '#475569', bg: '#f1f5f9' },
  { key: 'working', label: 'Working', fg: '#1d4ed8', bg: '#eff6ff' },
  { key: 'waiting', label: 'Waiting', fg: '#b45309', bg: '#fffbeb' },
  { key: 'stuck', label: 'Stuck', fg: '#991b1b', bg: '#fef2f2' },
  { key: 'done', label: 'Done', fg: '#166534', bg: '#f0fdf4' },
];
const stageMeta = (s: ProjectStage | null) => STAGES.find(x => x.key === s) || STAGES[0];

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

export default function ProjectDetail() {
  const { id } = useParams();
  const pid = Number(id);
  const nav = useNavigate();
  const [project, setProject] = useState<Project | null>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [assignees, setAssignees] = useState<Assignee[]>([]);
  const [editMeta, setEditMeta] = useState(false);

  // new-task row
  const [newTitle, setNewTitle] = useState('');
  const [newAssignee, setNewAssignee] = useState('');
  const [newDue, setNewDue] = useState('');
  const [adding, setAdding] = useState(false);

  const load = async () => {
    setLoading(true); setErr('');
    try { const r = await getProject(pid); setProject(r.project); }
    catch (e) { setErr((e as Error).message); }
    finally { setLoading(false); }
  };
  useEffect(() => { if (pid) load(); /* eslint-disable-next-line */ }, [pid]);
  useEffect(() => { listSalesAssignees().then(r => setAssignees(r.assignees)).catch(() => {}); }, []);

  const tasks = useMemo(() => (project?.tasks || []).slice(), [project]);

  const addTask = async () => {
    if (!newTitle.trim()) return;
    setAdding(true);
    try {
      const who = assignees.find(a => a.id === Number(newAssignee));
      await addProjectTask(pid, {
        title: newTitle.trim(),
        assignee: who ? who.name : undefined, assignee_user_id: who ? who.id : undefined,
        due_date: newDue || undefined,
      });
      setNewTitle(''); setNewAssignee(''); setNewDue('');
      await load();
    } catch (e) { alert((e as Error).message); }
    finally { setAdding(false); }
  };

  const setStage = async (t: ProjectTask, stage: ProjectStage) => {
    try { await patchProjectTask(pid, t.id, { stage }); await load(); }
    catch (e) { alert((e as Error).message); }
  };
  const setTaskAssignee = async (t: ProjectTask, userId: string) => {
    const who = assignees.find(a => a.id === Number(userId));
    try { await patchProjectTask(pid, t.id, { assignee: who ? who.name : null, assignee_user_id: who ? who.id : null }); await load(); }
    catch (e) { alert((e as Error).message); }
  };
  const setTaskDue = async (t: ProjectTask, due: string) => {
    try { await patchProjectTask(pid, t.id, { due_date: due || null }); await load(); }
    catch (e) { alert((e as Error).message); }
  };
  const removeTask = async (t: ProjectTask) => {
    if (!window.confirm(`Delete step "${t.title}"?`)) return;
    try { await deleteProjectTask(pid, t.id); await load(); }
    catch (e) { alert((e as Error).message); }
  };
  const move = async (idx: number, dir: -1 | 1) => {
    const next = idx + dir;
    if (next < 0 || next >= tasks.length) return;
    const ids = tasks.map(t => t.id);
    [ids[idx], ids[next]] = [ids[next], ids[idx]];
    // optimistic reorder
    const reordered = ids.map(i => tasks.find(t => t.id === i)!).filter(Boolean);
    setProject(p => p ? { ...p, tasks: reordered } : p);
    try { await reorderProjectTasks(pid, ids); }
    catch (e) { alert((e as Error).message); load(); }
  };

  const saveMeta = async (patch: Record<string, unknown>) => {
    try { const r = await patchProject(pid, patch); setProject(r.project ? { ...r.project, tasks: project?.tasks } : project); }
    catch (e) { alert((e as Error).message); }
  };
  const doDuplicate = async () => {
    try { const r = await duplicateProject(pid); nav(`/ops-tasks/${r.project.id}`); }
    catch (e) { alert((e as Error).message); }
  };
  const doDelete = async () => {
    if (!project) return;
    if (!window.confirm(`Delete "${project.name}" and all its steps? This cannot be undone.`)) return;
    try { await deleteProject(pid); nav('/ops-tasks'); }
    catch (e) { alert((e as Error).message); }
  };

  if (loading) return <div style={{ padding: 40, color: '#6b7280' }}>Loading…</div>;
  if (err) return (
    <div style={{ maxWidth: 820, margin: '0 auto', padding: 20 }}>
      <Link to="/ops-tasks" style={{ color: '#2563eb', textDecoration: 'none' }}>← Ops Tasks</Link>
      <div style={{ color: '#991b1b', padding: 12, background: '#fef2f2', borderRadius: 8, marginTop: 12 }}>{err}</div>
    </div>
  );
  if (!project) return null;

  const total = project.task_total ?? tasks.length;
  const done = project.task_done ?? tasks.filter(t => t.stage === 'done').length;

  return (
    <div style={{ maxWidth: 900, margin: '0 auto', padding: '8px 4px 80px' }}>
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

      {/* ---- Steps ---- */}
      <h2 style={{ fontSize: 18, margin: '24px 0 12px' }}>Steps</h2>

      <div style={{ display: 'flex', gap: 8, marginBottom: 14, flexWrap: 'wrap', alignItems: 'center' }}>
        <input style={{ ...input, flex: 2, minWidth: 200 }} placeholder="Add a step…" value={newTitle}
               onChange={e => setNewTitle(e.target.value)} onKeyDown={e => { if (e.key === 'Enter') addTask(); }} />
        <select style={{ ...input, flex: 1, minWidth: 130, width: 'auto' }} value={newAssignee} onChange={e => setNewAssignee(e.target.value)}>
          <option value="">Owner…</option>
          {assignees.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
        </select>
        <input type="date" style={{ ...input, width: 'auto' }} value={newDue} onChange={e => setNewDue(e.target.value)} />
        <button style={btnPrimary} onClick={addTask} disabled={adding || !newTitle.trim()}>{adding ? 'Adding…' : '+ Add'}</button>
      </div>

      {tasks.length === 0 ? (
        <div style={{ textAlign: 'center', color: '#6b7280', padding: '36px 20px', border: '1px dashed #d1d5db', borderRadius: 12 }}>
          No steps yet — add the first one above.
        </div>
      ) : (
        <div style={{ display: 'grid', gap: 8 }}>
          {tasks.map((t, idx) => {
            const m = stageMeta(t.stage);
            return (
              <div key={t.id} style={{ border: '1px solid #e5e7eb', borderLeft: `4px solid ${m.fg}`, borderRadius: 10,
                                       padding: '10px 12px', background: '#fff', display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                  <button style={{ ...btn, padding: '0 6px', fontSize: 11, lineHeight: '16px', opacity: idx === 0 ? 0.3 : 1 }}
                          onClick={() => move(idx, -1)} disabled={idx === 0} title="Move up">▲</button>
                  <button style={{ ...btn, padding: '0 6px', fontSize: 11, lineHeight: '16px', opacity: idx === tasks.length - 1 ? 0.3 : 1 }}
                          onClick={() => move(idx, 1)} disabled={idx === tasks.length - 1} title="Move down">▼</button>
                </div>
                <span style={{ flex: 1, minWidth: 160, fontSize: 15, fontWeight: 600,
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
                <button style={{ ...btn, padding: '5px 10px', color: '#b91c1c', fontSize: 13 }} onClick={() => removeTask(t)}>✕</button>
              </div>
            );
          })}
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
