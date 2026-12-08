/**
 * AllWork — "All Tasks": the GLOBAL oversight board (not scoped to me, unlike MyWork).
 * Every open item across all four worklist sources and all people:
 *   sales_task / sales_followup  — open sales tasks + pending follow-ups
 *   cx_comms                     — due client-comms, by role owner
 *   prep                         — open prep-checklist items, by assignee
 * Group by Person (default), Due date, or Source; filter by source + search; mark sales/prep
 * items done inline. Backed by GET /sales/worklist/all. A management "who owes what" view.
 */
import React, { useEffect, useMemo, useState } from 'react';
import {
  listAllWorklist, patchSalesTask, patchSalesActivity, skipCxAction, setChecklistStatus,
  currentUser, AllWorklistItem, AssigneeTally,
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
const keyOf = (it: AllWorklistItem) => `${it.source}-${it.id}`;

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
type GroupBy = 'person' | 'due' | 'source';

export default function AllWork() {
  const me = currentUser();
  const [items, setItems] = useState<AllWorklistItem[]>([]);
  const [assignees, setAssignees] = useState<AssigneeTally[]>([]);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [err, setErr] = useState('');
  const [groupBy, setGroupBy] = useState<GroupBy>('person');
  const [srcFilter, setSrcFilter] = useState<Set<string>>(new Set());
  const [query, setQuery] = useState('');

  async function load() {
    setLoading(true); setErr('');
    try {
      const r = await listAllWorklist();
      setItems(r.items || []);
      setAssignees(r.assignees || []);
      setCounts(r.counts || {});
    } catch (e: any) {
      setErr(e?.message || 'Could not load the task board.');
    } finally {
      setLoading(false);
    }
  }
  useEffect(() => { load(); }, []);

  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return items.filter(it => {
      if (srcFilter.size && !srcFilter.has(it.source)) return false;
      if (!q) return true;
      return [it.title, it.job, customerLabel(it), it.who]
        .filter(Boolean).join(' ').toLowerCase().includes(q);
    });
  }, [items, srcFilter, query]);

  // Grouping
  const groups = useMemo(() => {
    const by = new Map<string, AllWorklistItem[]>();
    for (const it of filtered) {
      let k: string;
      if (groupBy === 'person') k = it.who || 'Unassigned';
      else if (groupBy === 'source') k = SOURCE_META[it.source]?.tag || it.source;
      else k = BUCKETS.find(b => b.key === it.bucket)?.label || 'No date';
      by.set(k, [...(by.get(k) || []), it]);
    }
    const arr = [...by.entries()].map(([label, rows]) => {
      rows.sort((a, b) => BUCKET_RANK[a.bucket] - BUCKET_RANK[b.bucket] || (a.due_date || '9999').localeCompare(b.due_date || '9999'));
      const worst = rows[0]?.bucket || 'someday';
      return { label, rows, rank: BUCKET_RANK[worst], overdue: rows.filter(r => r.bucket === 'overdue').length };
    });
    if (groupBy === 'due') {
      return arr.sort((a, b) => (BUCKETS.findIndex(x => x.label === a.label)) - (BUCKETS.findIndex(x => x.label === b.label)));
    }
    // person / source: most urgent first, then biggest
    return arr.sort((a, b) => a.rank - b.rank || b.rows.length - a.rows.length || a.label.localeCompare(b.label));
  }, [filtered, groupBy]);

  async function markDone(it: AllWorklistItem) {
    setBusy(true); setErr('');
    try {
      if (it.source === 'sales_task') await patchSalesTask(Number(it.id), { status: 'done' });
      else if (it.source === 'sales_followup') await patchSalesActivity(Number(it.id), { next_action_done: true });
      else if (it.source === 'prep' && it.opportunity_id && it.item_key)
        await setChecklistStatus(it.opportunity_id, it.item_key, 'complete', null, me?.name || undefined);
      setItems(prev => prev.filter(x => keyOf(x) !== keyOf(it)));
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
        await setChecklistStatus(it.opportunity_id, it.item_key, 'na', null, me?.name || undefined);
      setItems(prev => prev.filter(x => keyOf(x) !== keyOf(it)));
    } catch (e: any) {
      setErr(e?.message || 'Could not update that item.');
    } finally { setBusy(false); }
  }

  const btn: React.CSSProperties = { border: '1px solid #cbd5e1', background: '#fff', borderRadius: 8,
    padding: '5px 11px', fontSize: 13, fontWeight: 600, cursor: 'pointer', whiteSpace: 'nowrap' };

  function row(it: AllWorklistItem, idx: number) {
    const meta = SOURCE_META[it.source] || { icon: '•', tag: it.source, tagBg: '#f1f5f9', tagColor: '#475569' };
    const b = BUCKETS.find(x => x.key === it.bucket)!;
    const context = [
      groupBy !== 'person' ? (it.who || 'Unassigned') : '',
      it.source === 'cx_comms' ? (it.job || '') : it.source === 'prep' ? (it.job || '') : customerLabel(it),
      it.due_date ? `due ${pretty(it.due_date)}` : (it.source === 'cx_comms' ? (it.last_sent ? `last sent ${pretty(it.last_sent)}` : 'not sent yet') : ''),
    ].filter(Boolean).join(' · ');
    return (
      <div key={keyOf(it)} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '11px 14px',
        flexWrap: 'wrap', borderTop: idx === 0 ? 'none' : '1px solid #f1f5f9' }}>
        <span title={meta.tag} style={{ fontSize: 16 }}>{meta.icon}</span>
        <div style={{ flex: '1 1 240px', minWidth: 0 }}>
          <div style={{ fontSize: 14, fontWeight: 600, color: '#0f172a', display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span style={{ background: meta.tagBg, color: meta.tagColor, fontSize: 10, fontWeight: 700,
              padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>{meta.tag}</span>
            {groupBy !== 'due' && (
              <span style={{ background: b.bg, color: b.color, fontSize: 10, fontWeight: 700,
                padding: '1px 6px', borderRadius: 4, whiteSpace: 'nowrap' }}>{b.label}</span>
            )}
            <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{it.title}</span>
            {it.unassigned && <span title="No role owner set" style={{ fontSize: 11, color: '#b45309' }}>⚑</span>}
          </div>
          {context && <div style={{ fontSize: 12, color: '#94a3b8', marginTop: 2 }}>{context}</div>}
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

  const total = filtered.length;

  return (
    <div style={{ maxWidth: 900, margin: '0 auto', padding: '24px 16px' }}>
      <div style={{ display: 'flex', alignItems: 'baseline', justifyContent: 'space-between', marginBottom: 4, gap: 8, flexWrap: 'wrap' }}>
        <h1 style={{ fontSize: 22, fontWeight: 800, color: '#0f172a', margin: 0 }}>All Tasks</h1>
        <button onClick={load} style={{ ...btn, color: '#475569' }}>↻ Refresh</button>
      </div>
      <div style={{ color: '#64748b', fontSize: 13, marginBottom: 14 }}>
        Everyone's open tasks, follow-ups, client emails and job-prep — the whole team's load in one place.
      </div>

      {/* Bucket summary */}
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 14 }}>
        {BUCKETS.filter(b => counts[b.key]).map(b => (
          <span key={b.key} style={{ background: b.bg, color: b.color, fontWeight: 700, fontSize: 12,
            padding: '4px 10px', borderRadius: 999 }}>{b.label}: {counts[b.key]}</span>
        ))}
        {total > 0 && <span style={{ background: '#0f172a', color: '#fff', fontWeight: 700, fontSize: 12,
          padding: '4px 10px', borderRadius: 999 }}>Total: {total}</span>}
      </div>

      {/* Controls: group-by + source filter + search */}
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginBottom: 10 }}>
        <span style={{ fontSize: 12, color: '#64748b', fontWeight: 600 }}>Group by:</span>
        {(['person', 'due', 'source'] as GroupBy[]).map(g => (
          <button key={g} onClick={() => setGroupBy(g)} style={{
            ...btn, borderRadius: 999, padding: '5px 12px', textTransform: 'capitalize',
            background: groupBy === g ? '#1e3a5f' : '#fff', color: groupBy === g ? '#fff' : '#334155',
            borderColor: groupBy === g ? '#1e3a5f' : '#cbd5e1',
          }}>{g === 'due' ? 'Due date' : g}</button>
        ))}
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', marginBottom: 14 }}>
        {SOURCE_FILTERS.map(s => {
          const on = srcFilter.has(s.key);
          return (
            <button key={s.key} onClick={() => setSrcFilter(prev => {
              const n = new Set(prev); n.has(s.key) ? n.delete(s.key) : n.add(s.key); return n;
            })} style={{ ...btn, borderRadius: 999, padding: '4px 11px', fontSize: 12,
              background: on ? '#e0e7ff' : '#fff', color: on ? '#3730a3' : '#64748b',
              borderColor: on ? '#c7d2fe' : '#e2e8f0' }}>
              {SOURCE_META[s.key]?.icon} {s.label}
            </button>
          );
        })}
        <input value={query} onChange={e => setQuery(e.target.value)}
          placeholder="Search person, job, customer, text…"
          style={{ flex: '1 1 220px', padding: '8px 12px', borderRadius: 10, border: '1px solid #d1d5db', fontSize: 14 }} />
      </div>

      {err && <div style={{ background: '#fef2f2', color: '#991b1b', padding: '10px 12px',
        borderRadius: 8, fontSize: 13, marginBottom: 14 }}>{err}</div>}

      {loading ? (
        <div style={{ color: '#94a3b8', fontSize: 14, padding: '40px 0', textAlign: 'center' }}>Loading…</div>
      ) : total === 0 ? (
        <div style={{ color: '#64748b', fontSize: 15, padding: '48px 16px', textAlign: 'center' }}>
          {items.length === 0 ? '🎉 Nothing open across the team.' : 'No items match your filters.'}
        </div>
      ) : groups.map(g => (
        <div key={g.label} style={{ marginBottom: 20 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 8 }}>
            <span style={{ display: 'inline-block', background: '#f1f5f9', color: '#1e3a5f', fontWeight: 700,
              fontSize: 13, padding: '3px 12px', borderRadius: 999 }}>
              {groupBy === 'person' ? '👤 ' : groupBy === 'source' ? '' : ''}{g.label} · {g.rows.length}
            </span>
            {g.overdue > 0 && <span style={{ background: '#fef2f2', color: '#991b1b', fontWeight: 700,
              fontSize: 11, padding: '2px 8px', borderRadius: 999 }}>{g.overdue} overdue</span>}
          </div>
          <div style={{ border: '1px solid #e2e8f0', borderRadius: 12, overflow: 'hidden', background: '#fff' }}>
            {g.rows.map((it, idx) => row(it, idx))}
          </div>
        </div>
      ))}
    </div>
  );
}
