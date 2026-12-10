/**
 * AllWork — "All Tasks": the GLOBAL oversight board (not scoped to me, unlike MyWork).
 * Every open item across all four worklist sources and all people:
 *   sales_task / sales_followup  — open sales tasks + pending follow-ups
 *   cx_comms                     — due client-comms, by role owner
 *   prep                         — open prep-checklist items, by assignee
 * A single flat list sorted hot-first then by urgency, with filters: assignee, source, due
 * bucket, and the curated "Hot List". 🔥 toggles an item onto the Hot List. Mark sales/prep
 * items done inline. Backed by GET /sales/worklist/all (+ POST /sales/worklist/hot).
 */
import React, { useEffect, useMemo, useState } from 'react';
import {
  listAllWorklist, listCompletedWorklist, setWorklistHot, patchSalesTask, patchSalesActivity,
  skipCxAction, setChecklistStatus, currentUser, AllWorklistItem, AssigneeTally, CompletedItem,
} from '../lib/api';
import { Link } from 'react-router-dom';

function pretty(date: string | null | undefined): string {
  if (!date) return '';
  const d = new Date(date.length <= 10 ? date + 'T00:00:00' : date);
  if (isNaN(d.getTime())) return date;
  return d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' });
}
function customerLabel(it: AllWorklistItem): string {
  if (it.customer_name) return it.customer_name;
  const key = it.customer_key;
  if (!key) return '';
  const [kind, id] = key.split(':');
  return kind === 'company' ? `Company #${id}` : kind === 'contact' ? `Contact #${id}` : key;
}
const keyOf = (it: AllWorklistItem) => it.hot_key || `${it.source}-${it.id}`;

const BUCKETS: { key: AllWorklistItem['bucket']; label: string; color: string; bg: string }[] = [
  { key: 'overdue', label: 'Overdue',   color: '#991b1b', bg: '#fef2f2' },
  { key: 'today',   label: 'Today',     color: '#9a3412', bg: '#fff7ed' },
  { key: 'week',    label: 'This week', color: '#075985', bg: '#f0f9ff' },
  { key: 'later',   label: 'Later',     color: '#3730a3', bg: '#eef2ff' },
  { key: 'someday', label: 'No date',   color: '#475569', bg: '#f8fafc' },
];
const BUCKET_RANK: Record<string, number> = { overdue: 0, today: 1, week: 2, later: 3, someday: 4 };
const SOURCE_META: Record<string, { icon: string; tag: string; tagBg: string; tagColor: string }> = {
  sales_task:     { icon: '✅', tag: 'Task',         tagBg: '#ecfccb', tagColor: '#3f6212' },
  sales_followup: { icon: '🔔', tag: 'Follow-up',    tagBg: '#fef9c3', tagColor: '#854d0e' },
  cx_comms:       { icon: '✉️', tag: 'Client email', tagBg: '#e0e7ff', tagColor: '#3730a3' },
  prep:           { icon: '🧰', tag: 'Job prep',     tagBg: '#fef3c7', tagColor: '#92400e' },
};
const SOURCE_FILTERS: { key: string; label: string }[] = [
  { key: 'sales_task', label: 'Tasks' },
  { key: 'sales_followup', label: 'Follow-ups' },
  { key: 'cx_comms', label: 'Client emails' },
  { key: 'prep', label: 'Job prep' },
];

export default function AllWork() {
  const me = currentUser();
  const [items, setItems] = useState<AllWorklistItem[]>([]);
  const [assignees, setAssignees] = useState<AssigneeTally[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [hotTotal, setHotTotal] = useState(0);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  // Filters
  const [srcFilter, setSrcFilter] = useState<Set<string>>(new Set());
  const [bucketFilter, setBucketFilter] = useState<string>('all');
  const [assigneeFilter, setAssigneeFilter] = useState<string>('all');  // matches `who` name, or 'all'
  const [hotOnly, setHotOnly] = useState(false);
  const [query, setQuery] = useState('');
  // Completed (done/cancelled) view
  const [mode, setMode] = useState<'open' | 'completed'>('open');
  const [completed, setCompleted] = useState<CompletedItem[]>([]);
  const [completedLoaded, setCompletedLoaded] = useState(false);

  async function load() {
    setLoading(true); setErr('');
    try {
      const r = await listAllWorklist();
      setItems(r.items || []);
      setAssignees(r.assignees || []);
      setCounts(r.counts || {});
      setHotTotal(r.hot || 0);
    } catch (e: any) {
      setErr(e?.message || 'Could not load the task board.');
    } finally {
      setLoading(false);
    }
  }
  useEffect(() => { load(); }, []);

  async function loadCompleted() {
    setLoading(true); setErr('');
    try {
      const r = await listCompletedWorklist({ days: 30 });
      setCompleted(r.items || []);
      setCompletedLoaded(true);
    } catch (e: any) {
      setErr(e?.message || 'Could not load completed items.');
    } finally {
      setLoading(false);
    }
  }
  // Background refresh — never blanks the list (no setLoading); keeps filters intact.
  async function refreshQuiet() {
    try {
      if (mode === 'completed') {
        const r = await listCompletedWorklist({ days: 30 });
        setCompleted(r.items || []);
      } else {
        const r = await listAllWorklist();
        setItems(r.items || []);
        setAssignees(r.assignees || []);
        setCounts(r.counts || {});
        setHotTotal(r.hot || 0);
      }
    } catch { /* keep showing current data if a background refresh fails */ }
  }

  // Refetch when the tab regains focus, and poll every 90s while it's open.
  useEffect(() => {
    const onVis = () => { if (document.visibilityState === 'visible') refreshQuiet(); };
    document.addEventListener('visibilitychange', onVis);
    const t = setInterval(refreshQuiet, 90_000);
    return () => { document.removeEventListener('visibilitychange', onVis); clearInterval(t); };
  }, [mode]);

  function switchMode(m: 'open' | 'completed') {
    setMode(m);
    if (m === 'completed' && !completedLoaded) loadCompleted();
  }
  async function reopen(it: CompletedItem) {
    setBusy(true); setErr('');
    try {
      if (it.source === 'sales_task') await patchSalesTask(it.id, { status: 'open' });
      else await patchSalesActivity(it.id, { next_action_done: false });
      setCompleted(prev => prev.filter(x => !(x.source === it.source && x.id === it.id)));
      load();   // it's back on the open board
    } catch (e: any) {
      setErr(e?.message || 'Could not reopen that item.');
    } finally { setBusy(false); }
  }

  async function toggleHot(it: AllWorklistItem) {
    const key = it.hot_key;
    if (!key) return;
    const next = !it.hot;
    // optimistic
    setItems(prev => prev.map(x => x.hot_key === key ? { ...x, hot: next } : x));
    setHotTotal(n => n + (next ? 1 : -1));
    try {
      await setWorklistHot(key, next);
    } catch (e: any) {
      setItems(prev => prev.map(x => x.hot_key === key ? { ...x, hot: !next } : x));
      setHotTotal(n => n - (next ? 1 : -1));
      setErr(e?.message || 'Could not update the Hot List.');
    }
  }

  async function markDone(it: AllWorklistItem) {
    setBusy(true); setErr('');
    try {
      if (it.source === 'sales_task') await patchSalesTask(Number(it.id), { status: 'done' });
      else if (it.source === 'sales_followup') await patchSalesActivity(Number(it.id), { next_action_done: true });
      else if (it.source === 'prep' && it.opportunity_id && it.item_key)
        await setChecklistStatus(it.opportunity_id, String(it.item_key), 'complete', null, me?.name || undefined);
      removeItem(it);
    } catch (e: any) {
      setErr(e?.message || 'Could not update that item.');
    } finally { setBusy(false); }
  }
  async function markNA(it: AllWorklistItem) {
    setBusy(true); setErr('');
    try {
      if (it.source === 'sales_task') await patchSalesTask(Number(it.id), { status: 'cancelled' });
      else if (it.source === 'sales_followup') await patchSalesActivity(Number(it.id), { next_action_done: true });
      else if (it.source === 'cx_comms' && it.opportunity_id && it.action_key)
        await skipCxAction(it.opportunity_id, it.action_key, me?.name || undefined);
      else if (it.source === 'prep' && it.opportunity_id && it.item_key)
        await setChecklistStatus(it.opportunity_id, String(it.item_key), 'na', null, me?.name || undefined);
      removeItem(it);
    } catch (e: any) {
      setErr(e?.message || 'Could not update that item.');
    } finally { setBusy(false); }
  }
  function removeItem(it: AllWorklistItem) {
    setItems(prev => prev.filter(x => keyOf(x) !== keyOf(it)));
    setCounts(prev => ({ ...prev, [it.bucket]: Math.max(0, (prev[it.bucket] || 1) - 1) }));
    if (it.hot) setHotTotal(n => Math.max(0, n - 1));
  }

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    const out = items.filter(it => {
      if (hotOnly && !it.hot) return false;
      if (srcFilter.size && !srcFilter.has(it.source)) return false;
      if (bucketFilter !== 'all' && it.bucket !== bucketFilter) return false;
      if (assigneeFilter !== 'all' && (it.who || 'Unassigned') !== assigneeFilter) return false;
      if (!q) return true;
      return [it.title, it.job, customerLabel(it), it.who]
        .filter(Boolean).join(' ').toLowerCase().includes(q);
    });
    out.sort((a, b) =>
      (a.hot ? 0 : 1) - (b.hot ? 0 : 1) ||
      BUCKET_RANK[a.bucket] - BUCKET_RANK[b.bucket] ||
      (a.due_date || '9999').localeCompare(b.due_date || '9999'));
    return out;
  }, [items, hotOnly, srcFilter, bucketFilter, assigneeFilter, query]);

  const filteredCompleted = useMemo(() => {
    const q = query.trim().toLowerCase();
    return completed.filter(it => {
      if (srcFilter.size && !srcFilter.has(it.source)) return false;
      if (assigneeFilter !== 'all' && (it.who || 'Unassigned') !== assigneeFilter) return false;
      if (!q) return true;
      return [it.title, it.customer_name, it.who].filter(Boolean).join(' ').toLowerCase().includes(q);
    });
  }, [completed, srcFilter, assigneeFilter, query]);

  const btn: React.CSSProperties = { border: '1px solid #cbd5e1', background: '#fff', borderRadius: 7,
    padding: '3px 9px', fontSize: 12, fontWeight: 600, cursor: 'pointer', whiteSpace: 'nowrap' };
  const chip = (on: boolean, onBg: string, onColor: string): React.CSSProperties => ({
    ...btn, borderRadius: 999, padding: '4px 11px',
    background: on ? onBg : '#fff', color: on ? onColor : '#64748b', borderColor: on ? onColor + '55' : '#e2e8f0' });

  function row(it: AllWorklistItem, idx: number) {
    const meta = SOURCE_META[it.source] || { icon: '•', tag: it.source, tagBg: '#f1f5f9', tagColor: '#475569' };
    const b = BUCKETS.find(x => x.key === it.bucket)!;
    const context = [
      it.who || 'Unassigned',
      it.source === 'cx_comms' ? (it.job || '') : it.source === 'prep' ? (it.job || '') : customerLabel(it),
      it.due_date ? `due ${pretty(it.due_date)}` : (it.source === 'cx_comms' ? (it.last_sent ? `last sent ${pretty(it.last_sent)}` : 'not sent yet') : ''),
    ].filter(Boolean).join(' · ');
    return (
      <div key={keyOf(it)} style={{ display: 'flex', alignItems: 'center', gap: 9, padding: '6px 10px',
        flexWrap: 'wrap', borderTop: idx === 0 ? 'none' : '1px solid #f1f5f9',
        background: it.hot ? '#fff7ed' : '#fff' }}>
        <button onClick={() => toggleHot(it)} title={it.hot ? 'Remove from Hot List' : 'Add to Hot List'}
          style={{ background: 'none', border: 'none', cursor: 'pointer', fontSize: 15, lineHeight: 1,
            padding: 0, flexShrink: 0, filter: it.hot ? 'none' : 'grayscale(1)', opacity: it.hot ? 1 : 0.35 }}>🔥</button>
        <span title={meta.tag} style={{ fontSize: 14 }}>{meta.icon}</span>
        <div style={{ flex: '1 1 240px', minWidth: 0 }}>
          <div style={{ fontSize: 13.5, fontWeight: 600, color: '#0f172a', display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
            <span style={{ background: meta.tagBg, color: meta.tagColor, fontSize: 10, fontWeight: 700,
              padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>{meta.tag}</span>
            <span style={{ background: b.bg, color: b.color, fontSize: 10, fontWeight: 700,
              padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>{b.label}</span>
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{it.title}</span>
            {it.unassigned && <span title="No role owner set" style={{ fontSize: 11, color: '#b45309' }}>⚑</span>}
          </div>
          {context && <div style={{ fontSize: 11.5, color: '#94a3b8', marginTop: 1 }}>{context}</div>}
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
          {(it.customer_key || it.opportunity_id) && (
            <Link
              to={it.customer_key
                ? `/dashboards/customer/360?key=${encodeURIComponent(it.customer_key)}`
                : `/field/project/${it.opportunity_id}`}
              title={it.customer_key ? 'Open Customer 360' : 'Open the job'}
              style={{ ...btn, color: '#1e3a5f', textDecoration: 'none', flexShrink: 0 }}>
              {it.customer_key ? '👤 360' : '🏗️ Job'}
            </Link>
          )}
          {it.source === 'cx_comms' ? (
            <Link to="/my-work?tab=workflow" title="Client emails are sent from My Action Items"
              style={{ ...btn, color: '#3730a3', textDecoration: 'none' }}>Open</Link>
          ) : (
            <button onClick={() => markDone(it)} disabled={busy} style={{ ...btn, color: '#15803d' }}>Done</button>
          )}
          {it.source !== 'cx_comms' && (
            <button onClick={() => markNA(it)} disabled={busy} title="Not needed" style={{ ...btn, color: '#b45309' }}>N/A</button>
          )}
        </div>
      </div>
    );
  }

  function completedRow(it: CompletedItem, idx: number) {
    const meta = SOURCE_META[it.source] || { icon: '•', tag: it.source, tagBg: '#f1f5f9', tagColor: '#475569' };
    const cancelled = it.status === 'cancelled';
    const context = [it.who || 'Unassigned', it.customer_name || '',
      it.completed_at ? `${cancelled ? 'cancelled' : 'done'} ${pretty(it.completed_at)}` : ''].filter(Boolean).join(' · ');
    return (
      <div key={`${it.source}-${it.id}`} style={{ display: 'flex', alignItems: 'center', gap: 9, padding: '6px 10px',
        flexWrap: 'wrap', borderTop: idx === 0 ? 'none' : '1px solid #f1f5f9', background: '#fff' }}>
        <span title={meta.tag} style={{ fontSize: 14, opacity: 0.55 }}>{meta.icon}</span>
        <div style={{ flex: '1 1 240px', minWidth: 0 }}>
          <div style={{ fontSize: 13.5, fontWeight: 600, color: '#64748b', display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
            <span style={{ background: meta.tagBg, color: meta.tagColor, fontSize: 10, fontWeight: 700, padding: '1px 6px', borderRadius: 4 }}>{meta.tag}</span>
            <span style={{ background: cancelled ? '#f3f4f6' : '#ecfdf5', color: cancelled ? '#6b7280' : '#15803d',
              fontSize: 10, fontWeight: 700, padding: '1px 6px', borderRadius: 4 }}>{cancelled ? 'Cancelled' : 'Done'}</span>
            <span style={{ textDecoration: 'line-through', overflow: 'hidden', textOverflow: 'ellipsis' }}>{it.title}</span>
          </div>
          {context && <div style={{ fontSize: 11.5, color: '#94a3b8', marginTop: 1 }}>{context}</div>}
        </div>
        <div style={{ display: 'flex', gap: 6 }}>
          {it.customer_key && (
            <Link to={`/dashboards/customer/360?key=${encodeURIComponent(it.customer_key)}`}
              style={{ ...btn, color: '#1e3a5f', textDecoration: 'none' }}>👤 360</Link>
          )}
          <button onClick={() => reopen(it)} disabled={busy} style={{ ...btn, color: '#2563eb' }}>↩ Reopen</button>
        </div>
      </div>
    );
  }

  const anyFilter = srcFilter.size > 0 || bucketFilter !== 'all' || assigneeFilter !== 'all' || hotOnly || query.trim() !== '';

  return (
    <div style={{ maxWidth: 900, margin: '0 auto', padding: '24px 16px' }}>
      <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', marginBottom: 4, gap: 8, flexWrap: 'wrap' }}>
        <h1 style={{ fontSize: 22, fontWeight: 800, color: '#0f172a', margin: 0 }}>All Tasks</h1>
        <button onClick={load} style={{ ...btn, color: '#475569' }}>↻ Refresh</button>
      </div>
      <div style={{ color: '#64748b', fontSize: 13, marginBottom: 12 }}>
        Everyone's open tasks, follow-ups, client emails and job-prep — one list, filter any way you like. 🔥 adds to the Hot List.
      </div>

      {/* Open / Completed mode */}
      <div style={{ display: 'flex', gap: 6, marginBottom: 14 }}>
        <button onClick={() => switchMode('open')} style={{ ...btn, borderRadius: 999, padding: '5px 14px',
          background: mode === 'open' ? '#1e3a5f' : '#fff', color: mode === 'open' ? '#fff' : '#334155',
          borderColor: mode === 'open' ? '#1e3a5f' : '#cbd5e1' }}>Open</button>
        <button onClick={() => switchMode('completed')} style={{ ...btn, borderRadius: 999, padding: '5px 14px',
          background: mode === 'completed' ? '#1e3a5f' : '#fff', color: mode === 'completed' ? '#fff' : '#334155',
          borderColor: mode === 'completed' ? '#1e3a5f' : '#cbd5e1' }}>✓ Completed</button>
      </div>

      {/* Summary chips (whole-board totals) — open mode only */}
      {mode === 'open' && (
        <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 14 }}>
          {hotTotal > 0 && <span style={{ background: '#ffedd5', color: '#9a3412', fontWeight: 700, fontSize: 12,
            padding: '4px 10px', borderRadius: 999 }}>🔥 Hot: {hotTotal}</span>}
          {BUCKETS.filter(b => counts[b.key]).map(b => (
            <span key={b.key} style={{ background: b.bg, color: b.color, fontWeight: 700, fontSize: 12,
              padding: '4px 10px', borderRadius: 999 }}>{b.label}: {counts[b.key]}</span>
          ))}
        </div>
      )}

      {/* Filters: Hot + Assignee + Source + Due bucket + Search */}
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginBottom: 10 }}>
        {mode === 'open' && (
          <button onClick={() => setHotOnly(v => !v)} style={chip(hotOnly, '#ffedd5', '#9a3412')}>🔥 Hot List</button>
        )}
        <select value={assigneeFilter} onChange={e => setAssigneeFilter(e.target.value)}
          style={{ ...btn, padding: '5px 9px', color: assigneeFilter === 'all' ? '#64748b' : '#0f172a', cursor: 'pointer' }}>
          <option value="all">Everyone</option>
          {assignees.map(a => <option key={a.name} value={a.name}>{a.name} ({a.count})</option>)}
        </select>
        {mode === 'open' && (
          <select value={bucketFilter} onChange={e => setBucketFilter(e.target.value)}
            style={{ ...btn, padding: '5px 9px', color: bucketFilter === 'all' ? '#64748b' : '#0f172a', cursor: 'pointer' }}>
            <option value="all">Any due date</option>
            {BUCKETS.map(b => <option key={b.key} value={b.key}>{b.label}</option>)}
          </select>
        )}
        {anyFilter && (
          <button onClick={() => { setSrcFilter(new Set()); setBucketFilter('all'); setAssigneeFilter('all'); setHotOnly(false); setQuery(''); }}
            style={{ ...btn, color: '#64748b' }}>Clear filters</button>
        )}
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginBottom: 14 }}>
        {SOURCE_FILTERS.map(s => (
          <button key={s.key} onClick={() => setSrcFilter(prev => {
            const n = new Set(prev); n.has(s.key) ? n.delete(s.key) : n.add(s.key); return n;
          })} style={chip(srcFilter.has(s.key), '#e0e7ff', '#3730a3')}>
            {SOURCE_META[s.key]?.icon} {s.label}
          </button>
        ))}
        <input value={query} onChange={e => setQuery(e.target.value)}
          placeholder="Search person, job, customer, text…"
          style={{ flex: '1 1 220px', padding: '8px 12px', borderRadius: 10, border: '1px solid #d1d5db', fontSize: 14 }} />
      </div>

      {err && <div style={{ background: '#fef2f2', color: '#991b1b', padding: '10px 12px',
        borderRadius: 8, fontSize: 13, marginBottom: 14 }}>{err}</div>}

      {loading ? (
        <div style={{ color: '#94a3b8', fontSize: 14, padding: '40px 0', textAlign: 'center' }}>Loading…</div>
      ) : mode === 'completed' ? (
        filteredCompleted.length === 0 ? (
          <div style={{ color: '#64748b', fontSize: 15, padding: '48px 16px', textAlign: 'center' }}>
            {completed.length === 0 ? 'No tasks or follow-ups completed in the last 30 days.' : 'No completed items match your filters.'}
          </div>
        ) : (
          <>
            <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 6 }}>
              {filteredCompleted.length} completed in the last 30 days · tap ↩ Reopen to put one back on the board
            </div>
            <div style={{ border: '1px solid #e2e8f0', borderRadius: 12, overflow: 'hidden', background: '#fff' }}>
              {filteredCompleted.map((it, idx) => completedRow(it, idx))}
            </div>
          </>
        )
      ) : filtered.length === 0 ? (
        <div style={{ color: '#64748b', fontSize: 15, padding: '48px 16px', textAlign: 'center' }}>
          {items.length === 0 ? '🎉 Nothing open across the team.'
            : anyFilter ? 'No items match your filters.' : 'Nothing to show.'}
        </div>
      ) : (
        <>
          <div style={{ fontSize: 12, color: '#94a3b8', marginBottom: 6 }}>{filtered.length} item{filtered.length === 1 ? '' : 's'}</div>
          <div style={{ border: '1px solid #e2e8f0', borderRadius: 12, overflow: 'hidden', background: '#fff' }}>
            {filtered.map((it, idx) => row(it, idx))}
          </div>
        </>
      )}
    </div>
  );
}
