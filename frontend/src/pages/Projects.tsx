/**
 * Projects — the operational projects board (Monday-style), list view.
 * A project groups tasks into a checklist, optionally linked to a customer and repeating.
 * Click a row to drill into it. Phase 1: create, list (with progress), customer link,
 * archive, duplicate, delete. Templates/recurrence flows come in Phase 2/3.
 */
import React, { useEffect, useMemo, useRef, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  listProjects, createProject, duplicateProject, deleteProject, patchProject,
  searchCustomerEntities, listSalesAssignees,
  type Project, type CustomerEntity, type Assignee,
} from '../lib/api';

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
    <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 140 }}>
      <div style={{ flex: 1, height: 8, background: '#e5e7eb', borderRadius: 999, overflow: 'hidden' }}>
        <div style={{ width: `${pct}%`, height: '100%', background: pct === 100 ? '#16a34a' : '#2563eb' }} />
      </div>
      <span style={{ fontSize: 12, color: '#6b7280', whiteSpace: 'nowrap' }}>{done}/{total}</span>
    </div>
  );
}

/** Minimal customer-entity search picker — returns a customer_key (company:/contact:) + label. */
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
        <span style={{ background: '#eef2ff', color: '#3730a3', padding: '4px 10px', borderRadius: 999, fontSize: 13 }}>
          🏢 {label || value}
        </span>
        <button type="button" style={{ ...btn, padding: '4px 10px', fontSize: 12 }} onClick={() => onPick(null, null)}>Clear</button>
      </div>
    );
  }
  return (
    <div style={{ position: 'relative' }}>
      <input style={input} placeholder="Search customer (optional)…" value={q}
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

function NewProjectModal({ assignees, onClose, onCreated }: {
  assignees: Assignee[]; onClose: () => void; onCreated: (p: Project) => void;
}) {
  const [name, setName] = useState('');
  const [description, setDescription] = useState('');
  const [ownerId, setOwnerId] = useState<number | ''>('');
  const [custKey, setCustKey] = useState<string | null>(null);
  const [custLabel, setCustLabel] = useState<string | null>(null);
  const [isTemplate, setIsTemplate] = useState(false);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');

  const save = async () => {
    if (!name.trim()) { setErr('Name is required'); return; }
    setBusy(true); setErr('');
    try {
      const owner = assignees.find(a => a.id === ownerId);
      const r = await createProject({
        name: name.trim(), description: description.trim() || undefined,
        customer_key: custKey, customer_label: custLabel,
        owner_user_id: owner ? owner.id : undefined, owner: owner ? owner.name : undefined,
        is_template: isTemplate,
      });
      onCreated(r.project);
    } catch (e) { setErr((e as Error).message); setBusy(false); }
  };

  return (
    <div style={{ position: 'fixed', inset: 0, background: 'rgba(0,0,0,0.4)', display: 'flex',
                  alignItems: 'flex-start', justifyContent: 'center', zIndex: 100, padding: 20, overflow: 'auto' }}
         onClick={onClose}>
      <div style={{ background: '#fff', borderRadius: 12, padding: 24, width: 'min(560px, 100%)', marginTop: 40 }}
           onClick={e => e.stopPropagation()}>
        <h2 style={{ margin: '0 0 16px', fontSize: 20 }}>New Ops Task</h2>
        <div style={{ display: 'grid', gap: 14 }}>
          <label style={{ display: 'grid', gap: 4 }}>
            <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Name</span>
            <input style={input} value={name} autoFocus onChange={e => setName(e.target.value)}
                   placeholder="e.g. New Staff Onboarding — Jane Doe" />
          </label>
          <label style={{ display: 'grid', gap: 4 }}>
            <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Description (optional)</span>
            <textarea style={{ ...input, minHeight: 60, resize: 'vertical' }} value={description}
                      onChange={e => setDescription(e.target.value)} />
          </label>
          <label style={{ display: 'grid', gap: 4 }}>
            <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Owner</span>
            <select style={input} value={ownerId} onChange={e => setOwnerId(e.target.value ? Number(e.target.value) : '')}>
              <option value="">— Unassigned —</option>
              {assignees.map(a => <option key={a.id} value={a.id}>{a.name}</option>)}
            </select>
          </label>
          <div style={{ display: 'grid', gap: 4 }}>
            <span style={{ fontSize: 13, fontWeight: 600, color: '#374151' }}>Customer (optional)</span>
            <CustomerPicker value={custKey} label={custLabel} onPick={(k, l) => { setCustKey(k); setCustLabel(l); }} />
          </div>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 14 }}>
            <input type="checkbox" checked={isTemplate} onChange={e => setIsTemplate(e.target.checked)} />
            Save as a reusable template
          </label>
          {err && <div style={{ color: '#991b1b', fontSize: 13 }}>{err}</div>}
          <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 4 }}>
            <button style={btn} onClick={onClose} disabled={busy}>Cancel</button>
            <button style={btnPrimary} onClick={save} disabled={busy}>{busy ? 'Creating…' : 'Create Ops Task'}</button>
          </div>
        </div>
      </div>
    </div>
  );
}

type StatusFilter = 'active' | 'archived' | 'all';

export default function Projects() {
  const nav = useNavigate();
  const [projects, setProjects] = useState<Project[]>([]);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [status, setStatus] = useState<StatusFilter>('active');
  const [templates, setTemplates] = useState(false);
  const [q, setQ] = useState('');
  const [showNew, setShowNew] = useState(false);
  const [assignees, setAssignees] = useState<Assignee[]>([]);
  const [menuFor, setMenuFor] = useState<number | null>(null);

  const load = async () => {
    setLoading(true); setErr('');
    try {
      const r = await listProjects({ status, is_template: templates || undefined });
      setProjects(r.projects);
    } catch (e) { setErr((e as Error).message); }
    finally { setLoading(false); }
  };
  useEffect(() => { load(); /* eslint-disable-next-line */ }, [status, templates]);
  useEffect(() => { listSalesAssignees().then(r => setAssignees(r.assignees)).catch(() => {}); }, []);

  const filtered = useMemo(() => {
    const ql = q.trim().toLowerCase();
    return projects.filter(p => !ql || p.name.toLowerCase().includes(ql) || (p.customer_label || '').toLowerCase().includes(ql));
  }, [projects, q]);

  const doDuplicate = async (p: Project) => {
    setMenuFor(null);
    try { const r = await duplicateProject(p.id); nav(`/ops-tasks/${r.project.id}`); }
    catch (e) { alert((e as Error).message); }
  };
  const doArchive = async (p: Project) => {
    setMenuFor(null);
    try { await patchProject(p.id, { status: p.status === 'archived' ? 'active' : 'archived' }); load(); }
    catch (e) { alert((e as Error).message); }
  };
  const doDelete = async (p: Project) => {
    setMenuFor(null);
    if (!window.confirm(`Delete "${p.name}" and all its steps? This cannot be undone.`)) return;
    try { await deleteProject(p.id); load(); }
    catch (e) { alert((e as Error).message); }
  };

  const chip = (active: boolean): React.CSSProperties => ({
    ...btn, padding: '6px 12px', fontSize: 13,
    background: active ? '#111' : '#fff', color: active ? '#fff' : '#374151',
    border: active ? '1px solid #111' : '1px solid #d1d5db',
  });

  return (
    <div style={{ maxWidth: 1000, margin: '0 auto', padding: '8px 4px 60px' }} onClick={() => setMenuFor(null)}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 12, marginBottom: 6 }}>
        <div>
          <h1 style={{ margin: 0, fontSize: 24 }}>🗃️ Ops Tasks</h1>
          <p style={{ margin: '4px 0 0', color: '#6b7280', fontSize: 14 }}>
            Reusable checklists & onboarding — grouped steps that flow into everyone’s My Work.
          </p>
        </div>
        <button style={btnPrimary} onClick={() => setShowNew(true)}>+ New Ops Task</button>
      </div>

      <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', margin: '16px 0' }}>
        {(['active', 'archived', 'all'] as StatusFilter[]).map(s => (
          <button key={s} style={chip(status === s && !templates)} onClick={() => { setTemplates(false); setStatus(s); }}>
            {s === 'active' ? 'Active' : s === 'archived' ? 'Archived' : 'All'}
          </button>
        ))}
        <button style={chip(templates)} onClick={() => setTemplates(t => !t)} title="Reusable templates">🧩 Templates</button>
        <div style={{ flex: 1, minWidth: 180 }}>
          <input style={input} placeholder="Search Ops Tasks…" value={q} onChange={e => setQ(e.target.value)} />
        </div>
      </div>

      {loading && <div style={{ color: '#6b7280', padding: 20 }}>Loading…</div>}
      {err && <div style={{ color: '#991b1b', padding: 12, background: '#fef2f2', borderRadius: 8 }}>{err}</div>}
      {!loading && !err && filtered.length === 0 && (
        <div style={{ textAlign: 'center', color: '#6b7280', padding: '48px 20px', border: '1px dashed #d1d5db', borderRadius: 12 }}>
          <div style={{ fontSize: 15, marginBottom: 8 }}>
            {templates ? 'No templates yet.' : q ? 'No Ops Tasks match your search.' : 'No Ops Tasks yet.'}
          </div>
          {!templates && <button style={btnPrimary} onClick={() => setShowNew(true)}>+ Create your first Ops Task</button>}
        </div>
      )}

      <div style={{ display: 'grid', gap: 10 }}>
        {filtered.map(p => (
          <div key={p.id} style={{ border: '1px solid #e5e7eb', borderRadius: 12, padding: 14, background: '#fff',
                                    display: 'flex', alignItems: 'center', gap: 14, position: 'relative' }}>
            <div style={{ flex: 1, minWidth: 0, cursor: 'pointer' }} onClick={() => nav(`/ops-tasks/${p.id}`)}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span style={{ fontWeight: 700, fontSize: 16 }}>{p.name}</span>
                {!!p.is_template && <span style={{ background: '#f3e8ff', color: '#6b21a8', padding: '2px 8px', borderRadius: 999, fontSize: 11, fontWeight: 700 }}>TEMPLATE</span>}
                {p.status === 'archived' && <span style={{ background: '#f3f4f6', color: '#6b7280', padding: '2px 8px', borderRadius: 999, fontSize: 11, fontWeight: 700 }}>ARCHIVED</span>}
                {p.recurrence === 'yearly' && <span title="Repeats yearly" style={{ fontSize: 12 }}>🔁</span>}
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginTop: 6, flexWrap: 'wrap', fontSize: 13, color: '#6b7280' }}>
                {p.customer_key && (
                  <Link to={`/dashboards/customer/360?key=${encodeURIComponent(p.customer_key)}`} onClick={e => e.stopPropagation()}
                        style={{ background: '#eef2ff', color: '#3730a3', padding: '2px 10px', borderRadius: 999, textDecoration: 'none', fontSize: 12 }}>
                    🏢 {p.customer_label || p.customer_key}
                  </Link>
                )}
                {p.owner && <span>👤 {p.owner}</span>}
                <span>Updated {pretty(p.updated_at || p.created_at)}</span>
              </div>
            </div>
            <ProgressBar done={p.task_done ?? 0} total={p.task_total ?? 0} />
            <div style={{ position: 'relative' }}>
              <button style={{ ...btn, padding: '6px 10px' }} onClick={e => { e.stopPropagation(); setMenuFor(menuFor === p.id ? null : p.id); }}>⋯</button>
              {menuFor === p.id && (
                <div style={{ position: 'absolute', right: 0, top: '100%', marginTop: 4, background: '#fff', border: '1px solid #e5e7eb',
                              borderRadius: 8, boxShadow: '0 6px 20px rgba(0,0,0,0.12)', zIndex: 30, minWidth: 160 }}
                     onClick={e => e.stopPropagation()}>
                  {[
                    { label: 'Open', fn: () => nav(`/ops-tasks/${p.id}`) },
                    { label: 'Duplicate', fn: () => doDuplicate(p) },
                    { label: p.status === 'archived' ? 'Unarchive' : 'Archive', fn: () => doArchive(p) },
                    { label: 'Delete', fn: () => doDelete(p), danger: true },
                  ].map(it => (
                    <div key={it.label} onClick={it.fn}
                         style={{ padding: '9px 12px', cursor: 'pointer', fontSize: 14, color: it.danger ? '#b91c1c' : '#111', borderBottom: '1px solid #f3f4f6' }}>
                      {it.label}
                    </div>
                  ))}
                </div>
              )}
            </div>
          </div>
        ))}
      </div>

      {showNew && (
        <NewProjectModal assignees={assignees} onClose={() => setShowNew(false)}
                         onCreated={(p) => { setShowNew(false); nav(`/ops-tasks/${p.id}`); }} />
      )}
    </div>
  );
}
