/**
 * Construction Weekly Schedule board — crew × day grid with multi-day job blocks.
 * Route: /dashboards/construction/board   (login required)
 *
 * Schedule a job → pick employees + hours; the block auto-spans working days
 * (hours ÷ [employees × hours/day], Mon–Thu, Fridays optional). Right-click a
 * block to edit (move start, toggle Fridays, add/remove employees) or delete.
 * Crew roster is portal-owned (no Aspire); left staff can be deactivated.
 * Horizon selector shows 1–12 weeks forward.
 */
import { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  getScheduleWeek, createBlock, updateBlock, deleteBlock, createLabel, deleteLabel,
  listCrew, addCrew, updateCrew, deleteCrew, getJobScope, archiveJob, unarchiveJob,
  getScheduledRevenue, getJobMargin,
  type ScheduleWeek, type ScheduleBlock, type ScheduleBacklogJob, type BlockInput, type CrewMember, type ScheduleStatus,
  type ScheduledRevenue, type JobMargin,
} from '../lib/api';

const NAVY = '#1A5376';
const MARGIN_GREEN = '#0f766e';  // estimated gross-margin accents on the revenue strip
const DOW = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
const HORIZONS = [1, 2, 4, 8, 12];

function addDays(iso: string, n: number): string {
  const d = new Date(iso + 'T00:00:00'); d.setDate(d.getDate() + n); return d.toISOString().slice(0, 10);
}
function fmtDay(iso: string): string {
  try { return new Date(iso + 'T00:00:00').toLocaleDateString('en-CA', { month: 'short', day: 'numeric' }); } catch { return iso; }
}
// Expand hold ranges ([start,end] inclusive) into the set of ISO dates a job skips.
function expandPauses(pauses: [string, string][] | undefined): Set<string> {
  const out = new Set<string>();
  for (const p of pauses || []) {
    if (!p || p.length < 2 || !p[0] || !p[1]) continue;
    let a = p[0], b = p[1];
    if (b < a) { const t = a; a = b; b = t; }
    const d = new Date(a + 'T00:00:00'); const end = new Date(b + 'T00:00:00'); let g = 0;
    while (d <= end && g < 400) { out.add(d.toISOString().slice(0, 10)); d.setDate(d.getDate() + 1); g++; }
  }
  return out;
}
function workingDates(startIso: string, count: number, includeFriday: boolean, skip?: Set<string>): string[] {
  const out: string[] = []; const d = new Date(startIso + 'T00:00:00'); let g = 0;
  while (out.length < count && g < 400) {
    const wd = (d.getDay() + 6) % 7;
    const iso = d.toISOString().slice(0, 10);
    if ((wd <= 3 || (wd === 4 && includeFriday)) && !(skip && skip.has(iso))) out.push(iso);
    d.setDate(d.getDate() + 1); g++;
  }
  return out;
}
function blockDates(startIso: string, hours: number | null | undefined, empCount: number, hpd: number, includeFriday: boolean, skip?: Set<string>): string[] {
  const h = Number(hours) || 0; const per = (Number(hpd) || 10) || 10; const emp = Math.max(1, empCount);
  const need = h > 0 ? Math.max(1, Math.ceil(h / (emp * per))) : 1;
  return workingDates(startIso, need, includeFriday, skip);
}
function nextWorkingDay(iso: string, includeFriday: boolean): string {
  return workingDates(iso, 1, includeFriday)[0] || iso;
}
function shiftWorkingDays(iso: string, n: number, includeFriday: boolean): string {
  if (n <= 0) return iso;
  const arr = workingDates(iso, n + 1, includeFriday);
  return arr[arr.length - 1] || iso;
}
function blockColor(id: number) {
  const hue = (id * 57) % 360;
  return { bg: `hsl(${hue},70%,93%)`, fg: `hsl(${hue},55%,28%)`, border: `hsl(${hue},55%,48%)` };
}
function chunk<T>(arr: T[], n: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < arr.length; i += n) out.push(arr.slice(i, i + n));
  return out;
}

type Draft = {
  mode: 'create' | 'edit'; id?: number;
  opportunity_id: number | null; job_label: string; start_date: string;
  hours: string; hours_per_day: string; include_friday: boolean; employees: Set<string>; note: string;
  status: ScheduleStatus; extra_days: number; exceptions: string[]; additions: string[]; pauses: [string, string][]; lead: string;
  actual_hours?: number | null; pct_complete?: number | null;
};

export default function ConstructionBoard() {
  const [week, setWeek] = useState<ScheduleWeek | null>(null);
  const [start, setStart] = useState<string | undefined>(undefined);
  const [weeks, setWeeks] = useState(12);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [busy, setBusy] = useState(false);
  const [q, setQ] = useState('');
  const [dragOver, setDragOver] = useState('');
  const drag = useRef<ScheduleBacklogJob | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const [ctx, setCtx] = useState<{ x: number; y: number; block: ScheduleBlock; row: string; day: string } | null>(null);
  // When true, the block context menu shows the "add crew to this day" picker.
  const [addDayPick, setAddDayPick] = useState(false);
  const [bctx, setBctx] = useState<{ x: number; y: number; job: ScheduleBacklogJob; archived: boolean } | null>(null);
  const [showCrew, setShowCrew] = useState(false);
  const [showArchived, setShowArchived] = useState(false);
  const [backlogOpen, setBacklogOpen] = useState(() => { try { return window.innerWidth >= 768; } catch { return true; } });
  const [cascade, setCascade] = useState<{ extended: ScheduleBlock; delta: number; affected: ScheduleBlock[] } | null>(null);
  const [conflict, setConflict] = useState<{ block: ScheduleBlock; conflicts: ScheduleBlock[] } | null>(null);
  // Multi-select: pick many (crew|day) cells, then bulk add-label or clear.
  const [selectMode, setSelectMode] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  // Bumped on every schedule reload so the revenue/capacity ribbon refetches when
  // blocks or labels change (labels reduce available hours), not just on month change.
  const [revKey, setRevKey] = useState(0);

  async function load(s?: string, w?: number) {
    setLoading(true); setErr('');
    try { const data = await getScheduleWeek(s, w ?? weeks); setWeek(data); setStart(data.week_start); setRevKey(k => k + 1); }
    catch (e) { setErr((e as Error).message); }
    finally { setLoading(false); }
  }
  useEffect(() => { load(start, weeks); /* eslint-disable-next-line */ }, []);
  useEffect(() => {
    const close = () => { setCtx(null); setBctx(null); setAddDayPick(false); };
    window.addEventListener('click', close);
    return () => window.removeEventListener('click', close);
  }, []);

  async function doArchive(job: ScheduleBacklogJob) { setBctx(null); setBusy(true); try { await archiveJob(job.opportunity_id); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); } }
  async function doUnarchive(job: ScheduleBacklogJob) { setBctx(null); setBusy(true); try { await unarchiveJob(job.opportunity_id); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); } }

  // The (person|day) cells a block actually occupies: core crew on its span days
  // (minus per-day exceptions) plus one-day additions.
  function occupiedCells(b: ScheduleBlock): Set<string> {
    const s = new Set<string>();
    const ex = new Set(b.exceptions || []);
    for (const e of b.employees) for (const d of b.dates) { const k = `${e}|${d}`; if (!ex.has(k)) s.add(k); }
    for (const k of (b.additions || [])) s.add(k);
    return s;
  }
  // Does a block put `row` on `day`? (core crew day, or a one-day addition)
  function cellHas(b: ScheduleBlock, row: string, day: string): boolean {
    const key = `${row}|${day}`;
    const core = b.employees.includes(row) && b.dates.includes(day) && !(b.exceptions || []).includes(key);
    return core || (b.additions || []).includes(key);
  }
  // Two blocks collide when they book the same person on the same day.
  function overlaps(a: ScheduleBlock, b: ScheduleBlock): boolean {
    const bc = occupiedCells(b);
    for (const k of occupiedCells(a)) if (bc.has(k)) return true;
    return false;
  }
  function conflictsFor(target: ScheduleBlock): ScheduleBlock[] {
    return blocks.filter(b => b.id !== target.id && overlaps(b, target));
  }

  async function reloadKeepBacklog() {
    // Endpoint is fast (~0.25s) — just refresh everything so backlog/archived
    // reflect scheduling and archive changes immediately.
    try { setWeek(await getScheduleWeek(start, weeks)); setRevKey(k => k + 1); } catch { /* ignore */ }
  }

  if (loading && !week) return <div style={{ padding: 40, color: '#9ca3af' }}>Loading the schedule…</div>;

  const crew = week?.crew ?? [];
  const blocks = week?.blocks ?? [];
  const labels = week?.labels ?? [];
  const days = week?.days ?? [];
  const activeCrewNames = crew.map(c => c.name);

  const rowNames: string[] = [];
  for (const c of crew) if (!rowNames.includes(c.name)) rowNames.push(c.name);
  for (const b of blocks) for (const e of b.employees) if (!rowNames.includes(e)) rowNames.push(e);
  // One-day helpers (additions) who aren't on the core crew still need a row.
  for (const b of blocks) for (const k of (b.additions || [])) { const n = k.split('|')[0]; if (n && !rowNames.includes(n)) rowNames.push(n); }
  for (const l of labels) if (l.lead_name && !rowNames.includes(l.lead_name)) rowNames.push(l.lead_name);
  const crewOptions = rowNames.length ? rowNames : activeCrewNames;

  const matchQ = (j: ScheduleBacklogJob) => !q.trim() || (j.label || '').toLowerCase().includes(q.toLowerCase()) || String(j.opp_number ?? '').includes(q);
  const backlog = (week?.backlog ?? []).filter(matchQ);
  const archived = (week?.archived ?? []).filter(matchQ);

  // Modal employee options = active crew ∪ whoever's already on the block being edited.
  const modalCrew = Array.from(new Set([...activeCrewNames, ...(draft ? Array.from(draft.employees) : [])]));

  function openCreate(job: ScheduleBacklogJob, startDate: string, row?: string) {
    setDraft({ mode: 'create', opportunity_id: job.opportunity_id, job_label: job.label, start_date: startDate,
      hours: job.hours_est != null ? String(job.hours_est) : '', hours_per_day: '10', include_friday: false,
      employees: new Set(row ? [row] : []), note: '', status: 'tentative', extra_days: 0, exceptions: [], additions: [], pauses: [], lead: row || '' });
  }
  function openEdit(b: ScheduleBlock) {
    setCtx(null);
    setDraft({ mode: 'edit', id: b.id, opportunity_id: b.opportunity_id, job_label: b.job_label, start_date: b.start_date,
      hours: b.hours != null ? String(b.hours) : '', hours_per_day: String(b.hours_per_day || 10),
      include_friday: b.include_friday, employees: new Set(b.employees), note: b.note || '', status: b.status,
      extra_days: b.extra_days || 0, exceptions: b.exceptions || [], additions: b.additions || [], pauses: b.pauses || [], lead: b.lead_name || '',
      actual_hours: b.actual_hours ?? null, pct_complete: b.pct_complete ?? null });
  }

  // `override` lets the modal pass a draft that already has any pending range
  // picks flushed in, so a user who skips the intermediate "Add" button still
  // gets their extra staff saved.
  async function saveDraft(override?: Draft) {
    const d = override ?? draft;
    if (!d) return;
    if (d.employees.size === 0) { setErr('Pick at least one employee'); return; }
    setBusy(true); setErr('');
    const payload: BlockInput = {
      opportunity_id: d.opportunity_id, job_label: d.job_label, start_date: d.start_date,
      hours: d.hours ? Number(d.hours) : null, hours_per_day: Number(d.hours_per_day) || 10,
      include_friday: d.include_friday, employees: Array.from(d.employees), note: d.note, status: d.status,
      extra_days: d.extra_days, exceptions: d.exceptions, additions: d.additions, pauses: d.pauses,
      lead_name: d.employees.has(d.lead) ? d.lead : (Array.from(d.employees)[0] || '') };
    try {
      const saved = d.mode === 'create' ? await createBlock(payload) : await updateBlock(d.id!, payload);
      const hits = (saved && saved.employees) ? conflictsFor(saved) : [];
      setDraft(null); await reloadKeepBacklog();
      if (hits.length) setConflict({ block: saved, conflicts: hits });
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function toggleFridays(b: ScheduleBlock) { setCtx(null); setBusy(true); try { await updateBlock(b.id, { include_friday: !b.include_friday }); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); } }
  async function removeBlock(b: ScheduleBlock) {
    setCtx(null);
    if (!window.confirm(`Delete "${b.job_label}" from the schedule?\n\nThis removes the whole job block and returns it to Unscheduled.`)) return;
    setBusy(true); try { await deleteBlock(b.id); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function moveStart(b: ScheduleBlock, delta: number) {
    setCtx(null);
    if (b.status === 'confirmed' && !window.confirm('This job is confirmed (locked). Move it anyway?')) return;
    setBusy(true);
    try {
      const updated = await updateBlock(b.id, { start_date: addDays(b.start_date, delta) });
      const hits = (updated && updated.employees) ? conflictsFor(updated) : [];
      await reloadKeepBacklog();
      if (hits.length) setConflict({ block: updated, conflicts: hits });
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function applyConflict(mode: 'push' | 'leave') {
    const c = conflict; setConflict(null);
    if (!c || mode === 'leave') return;
    setBusy(true);
    try {
      // Push each conflicting job to start after this one ends (chained so they
      // don't collide with each other either).
      const ordered = [...c.conflicts].sort((a, b) => a.start_date.localeCompare(b.start_date));
      let cursorEnd = c.block.end_date;
      for (const b of ordered) {
        const ns = nextWorkingDay(addDays(cursorEnd, 1), b.include_friday);
        await updateBlock(b.id, { start_date: ns });
        const span = workingDates(ns, b.days_needed, b.include_friday);
        cursorEnd = span[span.length - 1] || ns;
      }
    } catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); await reloadKeepBacklog(); }
  }
  async function setStatus(b: ScheduleBlock, status: ScheduleStatus) { setCtx(null); setBusy(true); try { await updateBlock(b.id, { status }); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); } }
  async function extendDays(b: ScheduleBlock, delta: number) {
    setCtx(null); setBusy(true);
    try {
      const updated = await updateBlock(b.id, { extra_days: Math.max(0, (b.extra_days || 0) + delta) });
      if (delta > 0) {
        // Subsequent jobs on the same crew that this extension could push into.
        const affected = blocks.filter(x => x.id !== b.id && x.start_date >= b.start_date
          && x.employees.some(e => b.employees.includes(e)));
        if (affected.length) { setCascade({ extended: updated, delta, affected }); setBusy(false); return; }
      }
      await reloadKeepBacklog();
    } catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); }
  }

  async function applyCascade(mode: 'push' | 'reflow' | 'leave') {
    const c = cascade; setCascade(null);
    if (!c) return;
    setBusy(true);
    try {
      if (mode === 'push') {
        for (const b of c.affected) {
          await updateBlock(b.id, { start_date: shiftWorkingDays(b.start_date, c.delta, b.include_friday) });
        }
      } else if (mode === 'reflow') {
        const ordered = [...c.affected].sort((a, b) => a.start_date.localeCompare(b.start_date));
        let cursorEnd = c.extended.end_date;
        for (const b of ordered) {
          const ns = nextWorkingDay(addDays(cursorEnd, 1), b.include_friday);
          await updateBlock(b.id, { start_date: ns });
          const span = workingDates(ns, b.days_needed, b.include_friday);
          cursorEnd = span[span.length - 1] || ns;
        }
      }
      // 'leave' → nothing
    } catch (e) { setErr((e as Error).message); }
    finally { setBusy(false); await reloadKeepBacklog(); }
  }
  // Add a crew member to this block for a SINGLE day.
  //  • Core crew member marked off that day → just clear their exception (bring back).
  //  • Anyone else → add a one-day *addition* (extra body, extra capacity) for that
  //    day only. They do NOT join the job's crew, so the job's length is unchanged.
  async function addToDay(b: ScheduleBlock, day: string, name: string) {
    setCtx(null); setAddDayPick(false); setBusy(true);
    try {
      const cell = `${name}|${day}`;
      if (b.employees.includes(name)) {
        const ex = (b.exceptions || []).filter(k => k !== cell);
        await updateBlock(b.id, { exceptions: ex });
      } else {
        const additions = Array.from(new Set([...(b.additions || []), cell]));
        await updateBlock(b.id, { additions });
      }
      await reloadKeepBacklog();
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function removeFromDay(b: ScheduleBlock, row: string, day: string) {
    setCtx(null);
    const cell = `${row}|${day}`;
    // A one-day helper on that day → just drop the addition.
    if ((b.additions || []).includes(cell)) {
      setBusy(true);
      try { await updateBlock(b.id, { additions: (b.additions || []).filter(k => k !== cell) }); await reloadKeepBacklog(); }
      catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
      return;
    }
    const ex = Array.from(new Set([...(b.exceptions || []), cell]));
    // How many person-days remain after removing this one (core minus exceptions,
    // plus one-day additions)? If none, the block schedules no work — unschedule
    // the job rather than leave an invisible shell.
    const cells = new Set<string>();
    for (const e of (b.employees || [])) for (const d of (b.dates || [])) cells.add(`${e}|${d}`);
    const coreRemaining = [...cells].filter(c => !ex.includes(c)).length;
    const remaining = coreRemaining + (b.additions || []).length;
    if (remaining <= 0) {
      if (!window.confirm('That removes the last scheduled day for this job. Remove it from the schedule and return it to Unscheduled?')) return;
      setBusy(true);
      try { await deleteBlock(b.id); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
      return;
    }
    setBusy(true);
    try { await updateBlock(b.id, { exceptions: ex }); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function removeFromJob(b: ScheduleBlock, row: string) {
    setCtx(null);
    if (!window.confirm(`Remove ${row} from "${b.job_label}" for the whole job?`)) return;
    // Pure one-day helper (not on the core crew) → just strip their addition days.
    if (!b.employees.includes(row)) {
      setBusy(true);
      const additions = (b.additions || []).filter(k => !k.startsWith(`${row}|`));
      try { await updateBlock(b.id, { additions }); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
      return;
    }
    if (b.employees.length <= 1) { setErr('A job needs at least one employee — delete it instead.'); return; }
    setBusy(true);
    const employees = b.employees.filter(e => e !== row);
    const ex = (b.exceptions || []).filter(k => !k.startsWith(`${row}|`));
    const additions = (b.additions || []).filter(k => !k.startsWith(`${row}|`));
    try { await updateBlock(b.id, { employees, exceptions: ex, additions }); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function addLabel(row: string, day: string) {
    const label = window.prompt('Label for this cell (e.g. Away, Shop, Vacation):'); if (!label || !label.trim()) return;
    setBusy(true); try { await createLabel({ work_date: day, lead_name: row, job_label: label.trim() }); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }
  async function removeLabel(id: number) { setBusy(true); try { await deleteLabel(id); await reloadKeepBacklog(); } catch (e) { setErr((e as Error).message); } finally { setBusy(false); } }

  // ── Multi-select (bulk) ─────────────────────────────────────────────────────
  const splitKey = (k: string): [string, string] => { const i = k.indexOf('|'); return [k.slice(0, i), k.slice(i + 1)]; };
  function toggleCells(keys: string[]) {
    setSelected(prev => {
      const n = new Set(prev);
      const allOn = keys.length > 0 && keys.every(k => n.has(k));
      for (const k of keys) { if (allOn) n.delete(k); else n.add(k); }
      return n;
    });
  }
  function exitSelect() { setSelectMode(false); setSelected(new Set()); }

  async function bulkAddLabel() {
    if (!selected.size) return;
    const text = window.prompt(`Label for ${selected.size} selected cell(s) (e.g. Away, Shop, Vacation):`);
    if (!text || !text.trim()) return;
    const lab = text.trim();
    setBusy(true);
    try {
      for (const key of selected) {
        const [row, day] = splitKey(key);
        // Skip a cell that already has this exact label, so re-applying doesn't duplicate.
        if (labels.some(l => l.lead_name === row && l.work_date === day && (l.job_label || '') === lab)) continue;
        await createLabel({ work_date: day, lead_name: row, job_label: lab });
      }
      await reloadKeepBacklog();
      setSelected(new Set());
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }

  async function bulkRemove() {
    if (!selected.size) return;
    if (!window.confirm(`Clear ${selected.size} selected cell(s)? This removes crew from jobs on those days and deletes any labels there. A job left with no scheduled days returns to Unscheduled.`)) return;
    setBusy(true);
    try {
      // Labels in the selected cells.
      const labelIds: number[] = [];
      for (const key of selected) { const [row, day] = splitKey(key); for (const l of labels) if (l.lead_name === row && l.work_date === day) labelIds.push(l.id); }
      // Job occupancy: batch per block (one update per affected block; delete if emptied).
      for (const b of blocks) {
        const sel = [...occupiedCells(b)].filter(k => selected.has(k));
        if (!sel.length) continue;
        const addSet = new Set(b.additions || []);
        const newAdditions = (b.additions || []).filter(k => !selected.has(k));
        const coreSelected = sel.filter(k => !addSet.has(k));
        const ex = Array.from(new Set([...(b.exceptions || []), ...coreSelected]));
        const cells = new Set<string>();
        for (const e of (b.employees || [])) for (const d of (b.dates || [])) cells.add(`${e}|${d}`);
        const coreRemaining = [...cells].filter(c => !ex.includes(c)).length;
        if (coreRemaining + newAdditions.length <= 0) await deleteBlock(b.id);
        else await updateBlock(b.id, { exceptions: ex, additions: newAdditions });
      }
      for (const id of labelIds) await deleteLabel(id);
      await reloadKeepBacklog();
      exitSelect();
    } catch (e) { setErr((e as Error).message); } finally { setBusy(false); }
  }

  const renderGrid = (slice: string[], widx: number) => (
    <div key={widx} style={{ marginBottom: 10, background: '#fff', border: '1px solid #e5e7eb', borderRadius: 12, overflow: 'hidden' }}>
      <div style={{ padding: '4px 12px', background: '#f1f5f9', fontSize: 11.5, fontWeight: 800, color: NAVY }}>
        Week of {fmtDay(slice[0])}
      </div>
      <div style={{ overflowX: 'auto' }}>
        <div style={{ display: 'grid', gridTemplateColumns: `130px repeat(6, minmax(120px, 1fr))`, minWidth: 900 }}>
          <div style={{ ...hcell, borderLeft: 'none' }} />
          {slice.map((d, i) => (
            <div key={d}
              onClick={selectMode ? () => toggleCells(crewOptions.map(r => `${r}|${d}`)) : undefined}
              title={selectMode ? 'Select / clear this whole day (all crew)' : undefined}
              style={{ ...hcell, background: i === 4 ? '#f1f5f9' : '#f8fafc', cursor: selectMode ? 'pointer' : undefined }}>
              <div style={{ fontWeight: 800 }}>{DOW[i]}{i === 4 ? ' *' : ''}</div>
              <div style={{ fontSize: 11, color: '#6b7280' }}>{fmtDay(d)}</div>
            </div>
          ))}
          {crewOptions.length === 0 && <div style={{ gridColumn: '1 / -1', padding: 16, color: '#9ca3af', fontSize: 13 }}>No crew — add some with 👷 Crew.</div>}
          {crewOptions.map(row => (
            <div key={row} style={{ display: 'contents' }}>
              <div
                onClick={selectMode ? () => toggleCells(slice.map(d => `${row}|${d}`)) : undefined}
                title={selectMode ? `Select / clear ${row} for this week` : undefined}
                style={{ ...lcell, cursor: selectMode ? 'pointer' : undefined }}>{row}</div>
              {slice.map(day => {
                const key = `${row}|${day}`;
                const here = blocks.filter(b => cellHas(b, row, day));
                const labelsHere = labels.filter(l => l.lead_name === row && l.work_date === day);
                return (
                  <div key={key}
                    onDragOver={e => { if (selectMode) return; e.preventDefault(); if (dragOver !== key) setDragOver(key); }}
                    onDragLeave={() => { if (selectMode) return; setDragOver(o => o === key ? '' : o); }}
                    onDrop={() => { if (selectMode) return; const j = drag.current; drag.current = null; setDragOver(''); if (j) openCreate(j, day, row); }}
                    onClick={selectMode ? () => toggleCells([key]) : undefined}
                    style={{ ...dcell, cursor: selectMode ? 'pointer' : undefined,
                             background: selected.has(key) ? '#dbeafe' : dragOver === key ? '#eff6ff' : '#fff',
                             outline: selected.has(key) ? `2px solid ${NAVY}` : dragOver === key ? `2px dashed ${NAVY}` : 'none',
                             outlineOffset: -2 }}>
                    <div style={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0, pointerEvents: selectMode ? 'none' : undefined }}>
                    {here.map(b => {
                      const c = blockColor(b.id);
                      const isStart = b.dates[0] === day;
                      const confirmed = b.status === 'confirmed';
                      return (
                        <div key={b.id}
                          onContextMenu={e => { e.preventDefault(); setAddDayPick(false); setCtx({ x: e.clientX, y: e.clientY, block: b, row, day }); }}
                          onClick={() => openEdit(b)}
                          title={`${b.job_label} · ${b.days_needed} day(s)`
                            + ` · scheduled ${b.scheduled_hours}h${b.budget_hours ? ` of ${b.budget_hours}h budget` : ''}`
                            + (b.actual_hours != null ? ` · actual ${b.actual_hours}h${b.pct_complete != null ? ` (${Math.round(b.pct_complete * 100)}%)` : ''}` : '')
                            + (b.over_budget ? ' · ⚠ OVER BUDGET' : b.catch_up ? ' · ⏱ catch-up (within budget)' : '')
                            + (b.pauses && b.pauses.length ? ` · ⏸ ${b.pauses.length} hold(s)` : '')
                            + ` · ${confirmed ? 'CONFIRMED (locked)' : 'tentative'} · right-click for options`}
                          style={{ background: c.bg, color: c.fg, border: confirmed ? `1.5px solid ${c.border}` : `1px dashed ${c.border}`, borderLeft: `3px solid ${c.border}`, borderRadius: 4, padding: '1px 5px', marginBottom: 2, fontSize: 11.5, lineHeight: 1.35, fontWeight: 700, cursor: 'pointer', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                          {confirmed && '🔒 '}{b.over_budget ? '⚠ ' : b.catch_up ? '⏱ ' : ''}{b.lead_name === row && <span title="Job lead" style={{ color: '#f59e0b' }}>★ </span>}{isStart ? b.job_label : <span style={{ opacity: 0.75 }}>↳ {b.job_label}</span>}
                        </div>
                      );
                    })}
                    {labelsHere.map(l => (
                      <div key={'L' + l.id} style={{ display: 'flex', alignItems: 'center', gap: 4, background: '#f1f5f9', color: '#475569', borderRadius: 4, padding: '1px 5px', marginBottom: 2, fontSize: 11.5, fontWeight: 600 }}>
                        <span style={{ flex: 1, minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{l.job_label}</span>
                        <button onClick={() => removeLabel(l.id)} style={{ background: 'none', border: 'none', color: '#9ca3af', cursor: 'pointer', fontSize: 12, padding: 0, lineHeight: 1 }}>×</button>
                      </div>
                    ))}
                    <button onClick={() => addLabel(row, day)} title="Add a label" style={{ background: 'none', border: 'none', color: '#cbd5e1', cursor: 'pointer', fontSize: 12, lineHeight: 1, padding: 0, alignSelf: 'flex-start' }}>+</button>
                    </div>
                  </div>
                );
              })}
            </div>
          ))}
        </div>
      </div>
    </div>
  );

  return (
    <div style={{ height: '100vh', display: 'flex', flexDirection: 'column', background: '#f8fafc', fontFamily: '"Carlito", Calibri, system-ui, -apple-system, "Segoe UI", sans-serif', overflow: 'hidden' }}>
      {/* Pinned top pane — header controls + revenue strip stay in view while the schedule scrolls below */}
      <div style={{ flexShrink: 0, padding: '20px 20px 12px', borderBottom: '1px solid #e5e7eb', boxShadow: '0 2px 6px rgba(15,23,42,0.04)', zIndex: 5 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, flexWrap: 'wrap', marginBottom: 16 }}>
        <div style={{ flex: 1, minWidth: 200 }}>
          <h1 style={{ margin: 0, fontSize: 22, fontWeight: 800, color: '#0f172a' }}>📅 Construction Weekly Schedule</h1>
          <p style={{ margin: '3px 0 0', color: '#6b7280', fontSize: 13 }}>Drag a job onto a crew/day to schedule it. Right-click a block to edit.</p>
        </div>
        <button onClick={() => setBacklogOpen(o => !o)} style={{ ...navBtn, background: backlogOpen ? '#eff6ff' : '#fff', borderColor: backlogOpen ? '#bfdbfe' : '#e5e7eb' }}>
          📥 Unscheduled ({backlog.length})
        </button>
        <button onClick={() => setShowCrew(true)} style={navBtn}>👷 Crew</button>
        <button onClick={() => selectMode ? exitSelect() : setSelectMode(true)}
          title="Multi-select cells to bulk-label or clear"
          style={{ ...navBtn, background: selectMode ? '#dbeafe' : '#fff', borderColor: selectMode ? NAVY : '#e5e7eb', color: selectMode ? NAVY : '#374151' }}>
          {selectMode ? '✓ Selecting' : '☑ Select cells'}
        </button>
        <Link to="/dashboards/construction/plan" style={{ textDecoration: 'none', padding: '8px 16px', borderRadius: 8, border: '1px solid #d1d5db', background: '#fff', color: '#374151', fontWeight: 700, fontSize: 13 }}>📋 Monthly Plan</Link>
        <select value={weeks} onChange={e => { const w = Number(e.target.value); setWeeks(w); load(start, w); }}
          style={{ padding: '7px 10px', borderRadius: 8, border: '1px solid #d1d5db', fontSize: 13, fontWeight: 700, background: '#fff' }}>
          {HORIZONS.map(w => <option key={w} value={w}>{w === 1 ? '1 week' : `${w} weeks`}</option>)}
        </select>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
          <button onClick={() => start && load(addDays(start, -7))} style={navBtn}>‹</button>
          <input type="date" value={start || ''} onChange={e => e.target.value && load(e.target.value)}
            style={{ padding: '6px 10px', border: '1px solid #e5e7eb', borderRadius: 8, fontSize: 13, color: '#1f2937' }} />
          <button onClick={() => start && load(addDays(start, 7))} style={navBtn}>›</button>
          <button onClick={() => load(undefined)} style={{ ...navBtn, fontSize: 11, padding: '6px 12px' }}>Today</button>
        </div>
      </div>

      {selectMode && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap', marginBottom: 14, padding: '10px 14px', background: '#eff6ff', border: '1px solid #bfdbfe', borderRadius: 10 }}>
          <span style={{ fontWeight: 800, color: NAVY, fontSize: 13 }}>{selected.size} cell{selected.size === 1 ? '' : 's'} selected</span>
          <span style={{ fontSize: 12, color: '#6b7280' }}>Click cells, a crew name (whole week), or a day header (whole column).</span>
          <div style={{ flex: 1 }} />
          <button onClick={bulkAddLabel} disabled={!selected.size || busy} style={{ ...navBtn, opacity: (!selected.size || busy) ? 0.5 : 1 }}>🏷 Add label to {selected.size}…</button>
          <button onClick={bulkRemove} disabled={!selected.size || busy} style={{ ...navBtn, color: '#b91c1c', borderColor: '#fecaca', opacity: (!selected.size || busy) ? 0.5 : 1 }}>🗑 Remove {selected.size} from schedule</button>
          <button onClick={() => setSelected(new Set())} disabled={!selected.size} style={{ ...navBtn, opacity: !selected.size ? 0.5 : 1 }}>Clear</button>
          <button onClick={exitSelect} style={navBtn}>Done</button>
        </div>
      )}

      <RevenueStrip refreshKey={revKey} />

      {err && <div style={{ background: '#fef2f2', border: '1px solid #fecaca', borderRadius: 10, padding: '10px 14px', color: '#991b1b', marginBottom: 0 }}>{err}</div>}
      </div>{/* end pinned top pane */}

      {/* Scrolling schedule pane */}
      <div style={{ flex: 1, minHeight: 0, overflowY: 'auto', padding: '14px 20px 20px' }}>
      {week && (
        <div style={{ display: 'flex', gap: 16, alignItems: 'flex-start' }}>
          {backlogOpen && (
          <div style={{ width: 240, flexShrink: 0, background: '#fff', border: '1px solid #e5e7eb', borderRadius: 12, padding: 12, maxHeight: '82vh', overflowY: 'auto', position: 'sticky', top: 12 }}>
            <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 8 }}>
              <div style={{ fontWeight: 800, fontSize: 13, color: '#0f172a' }}>📥 Unscheduled <span style={{ color: '#9ca3af', fontWeight: 500 }}>({backlog.length})</span></div>
              <button onClick={() => setBacklogOpen(false)} title="Hide list" style={{ background: 'none', border: 'none', color: '#9ca3af', cursor: 'pointer', fontSize: 16, lineHeight: 1, padding: 2 }}>‹</button>
            </div>
            <input value={q} onChange={e => setQ(e.target.value)} placeholder="Search jobs…" style={{ width: '100%', boxSizing: 'border-box', padding: '7px 9px', borderRadius: 7, border: '1px solid #d1d5db', fontSize: 13, marginBottom: 10 }} />
            {backlog.map(j => (
              <div key={j.opportunity_id} draggable onDragStart={() => { drag.current = j; }} onClick={() => openCreate(j, days[0])}
                onContextMenu={e => { e.preventDefault(); setBctx({ x: e.clientX, y: e.clientY, job: j, archived: false }); }}
                title="Drag onto a crew/day, click to schedule, or right-click to archive"
                style={{ border: '1px solid #e5e7eb', borderRadius: 8, padding: '8px 10px', marginBottom: 7, cursor: 'grab', background: '#f9fafb' }}>
                <div style={{ fontSize: 13, fontWeight: 700, color: '#111827' }}>{j.label}</div>
                <div style={{ fontSize: 11, color: '#6b7280', marginTop: 2 }}>{j.opp_number ? `#${j.opp_number}` : ''}{j.hours_est ? ` · ${j.hours_est}h` : ''}{j.start_date ? ` · ${fmtDay(j.start_date)}` : ''}</div>
              </div>
            ))}
            {backlog.length === 0 && <div style={{ color: '#9ca3af', fontSize: 13 }}>No matching jobs.</div>}

            {(archived.length > 0 || showArchived) && (
              <div style={{ marginTop: 12, borderTop: '1px solid #f1f5f9', paddingTop: 10 }}>
                <button onClick={() => setShowArchived(s => !s)}
                  style={{ background: 'none', border: 'none', color: '#6b7280', cursor: 'pointer', fontSize: 12, fontWeight: 700, padding: 0 }}>
                  {showArchived ? '▾' : '▸'} 🗄 Archived ({archived.length})
                </button>
                {showArchived && archived.map(j => (
                  <div key={j.opportunity_id}
                    onContextMenu={e => { e.preventDefault(); setBctx({ x: e.clientX, y: e.clientY, job: j, archived: true }); }}
                    title="Right-click to unarchive"
                    style={{ border: '1px dashed #e5e7eb', borderRadius: 8, padding: '7px 10px', marginTop: 7, background: '#fafafa', opacity: 0.75 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                      <span style={{ flex: 1, fontSize: 12.5, fontWeight: 700, color: '#6b7280', textDecoration: 'line-through' }}>{j.label}</span>
                      <button onClick={() => doUnarchive(j)} title="Unarchive" style={{ background: 'none', border: 'none', color: '#2563eb', cursor: 'pointer', fontSize: 13 }}>↩</button>
                    </div>
                    <div style={{ fontSize: 11, color: '#9ca3af', marginTop: 1 }}>{j.opp_number ? `#${j.opp_number}` : ''}{j.hours_est ? ` · ${j.hours_est}h` : ''}</div>
                  </div>
                ))}
              </div>
            )}
          </div>
          )}

          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', marginBottom: 10, fontSize: 12, color: '#6b7280', alignItems: 'center' }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}><span style={{ width: 20, height: 12, borderRadius: 4, border: '1px dashed #64748b', background: '#e2e8f0' }} /> Tentative (movable)</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}><span style={{ width: 20, height: 12, borderRadius: 4, border: '1.5px solid #64748b', background: '#e2e8f0' }} /> 🔒 Confirmed (locked)</span>
              <span>· Unscheduled jobs sit in the list on the left.</span>
            </div>
            {chunk(days, 6).map((slice, i) => renderGrid(slice, i))}
            <div style={{ fontSize: 11, color: '#9ca3af' }}>* Fridays are off by default — enable per job when scheduling or via right-click.</div>
          </div>
        </div>
      )}
      </div>{/* end scrolling schedule pane */}

      {ctx && (
        <FloatingMenu x={ctx.x} y={ctx.y} minWidth={210} contentKey={addDayPick ? 'add' : 'main'}>
          {addDayPick ? (() => {
            const b = ctx.block;
            const working = (n: string) => b.employees.includes(n) && !(b.exceptions || []).includes(`${n}|${ctx.day}`);
            const eligible = crewOptions.filter(n => !working(n));
            return (
              <>
                <div style={{ padding: '9px 14px', fontSize: 12, fontWeight: 800, color: '#6b7280', background: '#f8fafc', borderBottom: '1px solid #f1f5f9' }}>Add crew to {fmtDay(ctx.day)}</div>
                {eligible.map((n, i) => (
                  <button key={n} onClick={() => addToDay(b, ctx.day, n)}
                    style={{ display: 'block', width: '100%', textAlign: 'left', padding: '9px 14px', border: 'none', background: 'none', cursor: 'pointer', fontSize: 13, color: '#111827', borderTop: i ? '1px solid #f1f5f9' : 'none' }}>➕ {n}</button>
                ))}
                {eligible.length === 0 && <div style={{ padding: '9px 14px', fontSize: 13, color: '#9ca3af' }}>Everyone is already on this day.</div>}
                <button onClick={() => setAddDayPick(false)}
                  style={{ display: 'block', width: '100%', textAlign: 'left', padding: '9px 14px', border: 'none', background: 'none', cursor: 'pointer', fontSize: 13, color: '#6b7280', borderTop: '1px solid #f1f5f9' }}>‹ Back</button>
              </>
            );
          })() : [
            { label: '✏️ Edit job…', fn: () => openEdit(ctx.block) },
            ctx.block.status === 'confirmed'
              ? { label: '🔓 Unlock (set tentative)', fn: () => setStatus(ctx.block, 'tentative') }
              : { label: '✅ Confirm (lock)', fn: () => setStatus(ctx.block, 'confirmed') },
            { label: `➕ Add crew to ${fmtDay(ctx.day)}…`, fn: () => setAddDayPick(true) },
            { label: `➖ Remove ${ctx.row} from ${fmtDay(ctx.day)}`, fn: () => removeFromDay(ctx.block, ctx.row, ctx.day) },
            { label: `👤 Remove ${ctx.row} from whole job`, fn: () => removeFromJob(ctx.block, ctx.row) },
            { label: '✚ Extend 1 day (past budget)', fn: () => extendDays(ctx.block, 1) },
            ...(ctx.block.extra_days > 0 ? [{ label: '✂️ Shorten 1 day', fn: () => extendDays(ctx.block, -1) }] : []),
            { label: ctx.block.include_friday ? '📅 Fridays: on → turn off' : '📅 Add Fridays', fn: () => toggleFridays(ctx.block) },
            { label: (ctx.block.pauses && ctx.block.pauses.length) ? `⏸ Holds (${ctx.block.pauses.length}) — edit…` : '⏸ Put on hold (waiting)…', fn: () => openEdit(ctx.block) },
            { label: '◀ Move start earlier (1 day)', fn: () => moveStart(ctx.block, -1) },
            { label: '▶ Move start later (1 day)', fn: () => moveStart(ctx.block, 1) },
            { label: '🗑 Delete', fn: () => removeBlock(ctx.block), danger: true },
          ].map((it, i) => (
            <button key={i} onClick={it.fn} style={{ display: 'block', width: '100%', textAlign: 'left', padding: '9px 14px', border: 'none', background: 'none', cursor: 'pointer', fontSize: 13, color: it.danger ? '#dc2626' : '#111827', borderTop: i ? '1px solid #f1f5f9' : 'none' }}>{it.label}</button>
          ))}
        </FloatingMenu>
      )}

      {bctx && (
        <FloatingMenu x={bctx.x} y={bctx.y} minWidth={170}>
          <button onClick={() => bctx.archived ? doUnarchive(bctx.job) : doArchive(bctx.job)}
            style={{ display: 'block', width: '100%', textAlign: 'left', padding: '9px 14px', border: 'none', background: 'none', cursor: 'pointer', fontSize: 13, color: '#111827' }}>
            {bctx.archived ? '↩ Unarchive' : '🗄 Archive (hide from queue)'}
          </button>
        </FloatingMenu>
      )}

      {cascade && (
        <div onClick={() => applyCascade('leave')} style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,0.5)', zIndex: 1260, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '28px 12px' }}>
          <div onClick={e => e.stopPropagation()} style={{ background: '#fff', borderRadius: 14, width: '100%', maxWidth: 460, boxShadow: '0 20px 60px rgba(0,0,0,0.3)' }}>
            <div style={{ padding: '14px 20px', borderBottom: '1px solid #e5e7eb', fontWeight: 800, fontSize: 15, color: '#0f172a' }}>
              ⚠ “{cascade.extended.job_label}” now runs {cascade.delta} day{cascade.delta === 1 ? '' : 's'} longer
            </div>
            <div style={{ padding: 20 }}>
              <div style={{ fontSize: 13, color: '#374151', marginBottom: 12 }}>
                {cascade.affected.length} later job{cascade.affected.length === 1 ? '' : 's'} on the same crew could be affected:
                <div style={{ marginTop: 6, color: '#6b7280' }}>{cascade.affected.map(a => a.job_label).join(', ')}</div>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <button onClick={() => applyCascade('push')} style={cascBtn(NAVY, true)}>
                  ⏭ Push the following jobs back {cascade.delta} day{cascade.delta === 1 ? '' : 's'}
                  <div style={cascSub}>Shift every later job on this crew by the same amount.</div>
                </button>
                <button onClick={() => applyCascade('reflow')} style={cascBtn(NAVY, false)}>
                  🔗 Reflow — chain them after this job
                  <div style={cascSub}>Each following job starts right after the one before (by its hours).</div>
                </button>
                <button onClick={() => applyCascade('leave')} style={cascBtn('#6b7280', false)}>
                  ✋ Leave them as-is
                  <div style={cascSub}>Just extend this job; move nothing (may overlap).</div>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {conflict && (
        <div onClick={() => applyConflict('leave')} style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,0.5)', zIndex: 1260, display: 'flex', alignItems: 'center', justifyContent: 'center', padding: '28px 12px' }}>
          <div onClick={e => e.stopPropagation()} style={{ background: '#fff', borderRadius: 14, width: '100%', maxWidth: 460, boxShadow: '0 20px 60px rgba(0,0,0,0.3)' }}>
            <div style={{ padding: '14px 20px', borderBottom: '1px solid #e5e7eb', fontWeight: 800, fontSize: 15, color: '#b45309' }}>
              ⚠ Double-booked crew
            </div>
            <div style={{ padding: 20 }}>
              <div style={{ fontSize: 13, color: '#374151', marginBottom: 12 }}>
                “{conflict.block.job_label}” overlaps {conflict.conflicts.length} job{conflict.conflicts.length === 1 ? '' : 's'} already on the schedule for the same crew:
                <div style={{ marginTop: 6, color: '#6b7280' }}>{conflict.conflicts.map(a => a.job_label).join(', ')}</div>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                <button onClick={() => applyConflict('push')} style={cascBtn(NAVY, true)}>
                  ⏭ Push the other job(s) to after this one
                  <div style={cascSub}>Clears the overlap — they restart when this job finishes.</div>
                </button>
                <button onClick={() => applyConflict('leave')} style={cascBtn('#6b7280', false)}>
                  ✋ Leave as double-booked
                  <div style={cascSub}>Keep both on the same days (you'll sort it out).</div>
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {draft && <BlockModal draft={draft} setDraft={setDraft} crew={modalCrew} onSave={saveDraft} busy={busy} />}
      {showCrew && <CrewModal onClose={() => { setShowCrew(false); reloadKeepBacklog(); }} />}

      {busy && <div style={{ position: 'fixed', bottom: 16, right: 16, background: '#0f172a', color: '#fff', padding: '8px 14px', borderRadius: 8, fontSize: 13, zIndex: 1300 }}>Saving…</div>}
    </div>
  );
}

function BlockModal({ draft, setDraft, crew, onSave, busy }: {
  draft: Draft; setDraft: (d: Draft | null) => void; crew: string[]; onSave: (d?: Draft) => void; busy: boolean;
}) {
  const empCount = draft.employees.size;
  const hpd = Number(draft.hours_per_day) || 10;
  const skip = expandPauses(draft.pauses);
  const budgetDates = blockDates(draft.start_date, draft.hours ? Number(draft.hours) : 0, empCount, hpd, draft.include_friday, skip);
  const dates = workingDates(draft.start_date, budgetDates.length + Math.max(0, draft.extra_days), draft.include_friday, skip);
  const cells = Math.max(0, empCount * dates.length - draft.exceptions.length) + draft.additions.length;
  const scheduledHours = cells * hpd;
  const budgetHours = Number(draft.hours) || 0;
  const [holdFrom, setHoldFrom] = useState('');
  const [holdTo, setHoldTo] = useState('');
  const addHold = () => {
    if (!holdFrom || !holdTo) return;
    let a = holdFrom, b = holdTo; if (b < a) { const t = a; a = b; b = t; }
    setDraft({ ...draft, pauses: [...draft.pauses, [a, b]] });
    setHoldFrom(''); setHoldTo('');
  };
  const toggleEmp = (name: string) => { const s = new Set(draft.employees); s.has(name) ? s.delete(name) : s.add(name); setDraft({ ...draft, employees: s }); };

  // Extra staff booked across a stretch of days (one-day additions, fanned out
  // over a date range) so the user doesn't have to add them day by day.
  const extraCrew = crew.filter(n => !draft.employees.has(n));
  const addByPerson = new Map<string, string[]>();
  for (const k of draft.additions) { const i = k.indexOf('|'); const n = k.slice(0, i), d = k.slice(i + 1); if (!addByPerson.has(n)) addByPerson.set(n, []); addByPerson.get(n)!.push(d); }
  const [rangeStaff, setRangeStaff] = useState<Set<string>>(new Set());
  const [rangeFrom, setRangeFrom] = useState('');
  const [rangeTo, setRangeTo] = useState('');
  const [rangeNote, setRangeNote] = useState('');
  const toggleRangeStaff = (name: string) => { const s = new Set(rangeStaff); s.has(name) ? s.delete(name) : s.add(name); setRangeStaff(s); };
  // Fold the current people × date-range pick into a new additions array. Returns
  // the same draft (unchanged) when there's nothing pending or the range hits no
  // working day, so callers can tell whether anything was added.
  const flushRange = (): Draft => {
    if (rangeStaff.size === 0) return draft;
    const from = rangeFrom || dates[0];
    const to = rangeTo || dates[dates.length - 1];
    if (!from || !to) return draft;
    const lo = from <= to ? from : to, hi = from <= to ? to : from;
    const days = dates.filter(d => d >= lo && d <= hi); // only days the job actually works
    if (days.length === 0) return draft;
    const next = new Set(draft.additions);
    for (const name of rangeStaff) for (const d of days) next.add(`${name}|${d}`);
    return { ...draft, additions: Array.from(next) };
  };
  const addRange = () => {
    const d = flushRange();
    if (d === draft) {
      setRangeNote(rangeStaff.size === 0 ? 'Pick at least one person first.' : 'That range has no working days for this job — try “Rest of job”.');
      return;
    }
    setDraft(d);
    setRangeStaff(new Set()); setRangeFrom(''); setRangeTo(''); setRangeNote('');
  };
  const removeRangeStaff = (name: string) => setDraft({ ...draft, additions: draft.additions.filter(k => !k.startsWith(`${name}|`)) });
  // Main Save: commit any pending range pick first, then save that draft directly
  // (don't rely on setDraft having flushed to state yet).
  const handleSave = () => { const d = flushRange(); if (d !== draft) setDraft(d); onSave(d); };
  const inp: React.CSSProperties = { padding: '8px 10px', borderRadius: 8, border: '1px solid #d1d5db', fontSize: 14, fontFamily: 'inherit' };
  return (
    <div onClick={() => setDraft(null)} style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,0.5)', zIndex: 1250, display: 'flex', alignItems: 'flex-start', justifyContent: 'center', padding: '28px 12px', overflowY: 'auto' }}>
      <div onClick={e => e.stopPropagation()} style={{ background: '#fff', borderRadius: 14, width: '100%', maxWidth: 520, boxShadow: '0 20px 60px rgba(0,0,0,0.3)' }}>
        <div style={{ padding: '14px 20px', borderBottom: '1px solid #e5e7eb', fontWeight: 800, fontSize: 15, color: '#0f172a' }}>{draft.mode === 'create' ? 'Schedule job' : 'Edit scheduled job'}</div>
        <div style={{ padding: 20, display: 'flex', flexDirection: 'column', gap: 14 }}>
          {draft.opportunity_id != null && <JobScopePanel oppId={draft.opportunity_id} />}
          <div><label style={mlbl}>Job</label><input style={{ ...inp, width: '100%', boxSizing: 'border-box' }} value={draft.job_label} onChange={e => setDraft({ ...draft, job_label: e.target.value })} /></div>
          <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
            <div style={{ flex: 1, minWidth: 110 }}><label style={mlbl}>Total hours</label><input style={{ ...inp, width: '100%', boxSizing: 'border-box' }} type="number" value={draft.hours} onChange={e => setDraft({ ...draft, hours: e.target.value })} /></div>
            <div style={{ width: 110 }}><label style={mlbl}>Hours/day</label><input style={{ ...inp, width: '100%', boxSizing: 'border-box' }} type="number" value={draft.hours_per_day} onChange={e => setDraft({ ...draft, hours_per_day: e.target.value })} /></div>
            <div style={{ width: 150 }}><label style={mlbl}>Start date</label><input style={{ ...inp, width: '100%', boxSizing: 'border-box' }} type="date" value={draft.start_date} onChange={e => setDraft({ ...draft, start_date: e.target.value })} /></div>
          </div>
          <div>
            <label style={mlbl}>Employees ({empCount}) — ★ marks the job lead</label>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: 4, maxHeight: 180, overflowY: 'auto', border: '1px solid #f1f5f9', borderRadius: 8, padding: 8 }}>
              {crew.map(name => {
                const on = draft.employees.has(name);
                const isLead = on && (draft.lead === name || (!draft.employees.has(draft.lead) && Array.from(draft.employees)[0] === name));
                return (
                  <div key={name} style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 13, color: '#374151', padding: '2px 0' }}>
                    <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: 'pointer', flex: 1, minWidth: 0 }}>
                      <input type="checkbox" checked={on} onChange={() => toggleEmp(name)} />
                      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{name}</span>
                    </label>
                    {on && (
                      <button type="button" title={isLead ? 'Job lead' : 'Make lead'} onClick={() => setDraft({ ...draft, lead: name })}
                        style={{ background: 'none', border: 'none', cursor: 'pointer', fontSize: 14, color: isLead ? '#f59e0b' : '#d1d5db', padding: 0, lineHeight: 1 }}>★</button>
                    )}
                  </div>
                );
              })}
              {crew.length === 0 && <div style={{ color: '#9ca3af', fontSize: 13 }}>No crew in the roster.</div>}
            </div>
          </div>
          <div style={{ display: 'flex', gap: 20, flexWrap: 'wrap' }}>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 14, color: '#374151' }}>
              <input type="checkbox" checked={draft.include_friday} onChange={e => setDraft({ ...draft, include_friday: e.target.checked })} />Work Fridays on this job
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: 8, fontSize: 14, color: '#374151' }}>
              <input type="checkbox" checked={draft.status === 'confirmed'} onChange={e => setDraft({ ...draft, status: e.target.checked ? 'confirmed' : 'tentative' })} />🔒 Confirmed (locked — don't move)
            </label>
          </div>
          {/* Duration / extend */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <label style={{ ...mlbl, marginBottom: 0 }}>Duration</label>
            <button type="button" onClick={() => setDraft({ ...draft, extra_days: Math.max(0, draft.extra_days - 1) })} disabled={draft.extra_days <= 0}
              style={{ width: 28, height: 28, borderRadius: 7, border: '1px solid #d1d5db', background: '#fff', cursor: draft.extra_days > 0 ? 'pointer' : 'default', fontSize: 15, fontWeight: 800 }}>−</button>
            <span style={{ fontSize: 13, color: '#374151' }}>{budgetDates.length} budget{draft.extra_days > 0 ? ` + ${draft.extra_days} extra` : ''} = <b>{dates.length} days</b></span>
            <button type="button" onClick={() => setDraft({ ...draft, extra_days: draft.extra_days + 1 })}
              style={{ width: 28, height: 28, borderRadius: 7, border: '1px solid #d1d5db', background: '#fff', cursor: 'pointer', fontSize: 15, fontWeight: 800 }}>+</button>
          </div>
          {/* Add extra staff across a stretch of days at once (no per-day clicking) */}
          <div>
            <label style={mlbl}>Add staff for a stretch of days (extra hands, not the core crew)</label>
            {addByPerson.size > 0 && (
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 8 }}>
                {[...addByPerson.entries()].map(([name, ds]) => {
                  const sorted = [...ds].sort();
                  return (
                    <span key={name} style={{ display: 'inline-flex', alignItems: 'center', gap: 5, background: '#dcfce7', color: '#166534', borderRadius: 8, padding: '3px 8px', fontSize: 12, fontWeight: 700 }}>
                      {name} · {sorted.length}d ({fmtDay(sorted[0])}{sorted.length > 1 ? ` → ${fmtDay(sorted[sorted.length - 1])}` : ''})
                      <button type="button" title={`Remove ${name} from these days`} onClick={() => removeRangeStaff(name)} style={{ background: 'none', border: 'none', color: '#166534', cursor: 'pointer', fontSize: 12, padding: 0 }}>×</button>
                    </span>
                  );
                })}
              </div>
            )}
            {extraCrew.length > 0 ? (
              <>
                <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 8 }}>
                  {extraCrew.map(name => {
                    const on = rangeStaff.has(name);
                    return (
                      <button type="button" key={name} onClick={() => { toggleRangeStaff(name); setRangeNote(''); }}
                        style={{ padding: '4px 10px', borderRadius: 999, border: `1px solid ${on ? NAVY : '#d1d5db'}`, background: on ? NAVY : '#fff', color: on ? '#fff' : '#374151', fontSize: 12, fontWeight: 700, cursor: 'pointer' }}>{name}</button>
                    );
                  })}
                </div>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                  <input type="date" value={rangeFrom} onChange={e => { setRangeFrom(e.target.value); setRangeNote(''); }} style={{ ...inp, padding: '6px 8px' }} />
                  <span style={{ color: '#9ca3af', fontSize: 13 }}>→</span>
                  <input type="date" value={rangeTo} onChange={e => { setRangeTo(e.target.value); setRangeNote(''); }} style={{ ...inp, padding: '6px 8px' }} />
                  <button type="button" onClick={() => { setRangeFrom(dates[0] || draft.start_date); setRangeTo(dates[dates.length - 1] || ''); setRangeNote(''); }}
                    style={{ padding: '6px 10px', borderRadius: 8, border: '1px solid #d1d5db', background: '#fff', color: '#374151', fontWeight: 700, fontSize: 12, cursor: 'pointer' }}>Rest of job</button>
                  <button type="button" onClick={addRange} disabled={rangeStaff.size === 0}
                    style={{ padding: '6px 12px', borderRadius: 8, border: '1px solid #d1d5db', background: rangeStaff.size === 0 ? '#f1f5f9' : '#fff', color: '#374151', fontWeight: 700, fontSize: 13, cursor: rangeStaff.size === 0 ? 'default' : 'pointer' }}>Add to schedule</button>
                </div>
                {rangeNote
                  ? <div style={{ fontSize: 11, color: '#b45309', marginTop: 4, fontWeight: 700 }}>{rangeNote}</div>
                  : rangeStaff.size > 0
                    ? <div style={{ fontSize: 11, color: '#166534', marginTop: 4, fontWeight: 700 }}>{rangeStaff.size} selected — “Add to schedule” or just Save to book them for {(rangeFrom || dates[0]) && (rangeTo || dates[dates.length - 1]) ? `${fmtDay(rangeFrom || dates[0])} → ${fmtDay(rangeTo || dates[dates.length - 1])}` : 'the whole job'}.</div>
                    : <div style={{ fontSize: 11, color: '#9ca3af', marginTop: 4 }}>Pick people, then a date range (or “Rest of job”) — they’re booked on every working day in the range at once. Leave a date blank to use the job’s start or end.</div>}
              </>
            ) : (
              <div style={{ fontSize: 12, color: '#9ca3af' }}>Everyone in the roster is already on the core crew above.</div>
            )}
          </div>
          {/* Holds — job paused (e.g. waiting on concrete); crew comes off, resumes after */}
          <div>
            <label style={mlbl}>Holds (job paused — crew comes off, resumes after)</label>
            {draft.pauses.length > 0 && (
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, marginBottom: 8 }}>
                {draft.pauses.map((p, i) => (
                  <span key={i} style={{ display: 'inline-flex', alignItems: 'center', gap: 5, background: '#e0e7ff', color: '#3730a3', borderRadius: 8, padding: '3px 8px', fontSize: 12, fontWeight: 700 }}>
                    ⏸ {fmtDay(p[0])} → {fmtDay(p[1])}
                    <button type="button" onClick={() => setDraft({ ...draft, pauses: draft.pauses.filter((_, j) => j !== i) })} style={{ background: 'none', border: 'none', color: '#3730a3', cursor: 'pointer', fontSize: 12, padding: 0 }}>×</button>
                  </span>
                ))}
              </div>
            )}
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
              <input type="date" value={holdFrom} onChange={e => setHoldFrom(e.target.value)} style={{ ...inp, padding: '6px 8px' }} />
              <span style={{ color: '#9ca3af', fontSize: 13 }}>→</span>
              <input type="date" value={holdTo} onChange={e => setHoldTo(e.target.value)} style={{ ...inp, padding: '6px 8px' }} />
              <button type="button" onClick={addHold} disabled={!holdFrom || !holdTo}
                style={{ padding: '6px 12px', borderRadius: 8, border: '1px solid #d1d5db', background: (!holdFrom || !holdTo) ? '#f1f5f9' : '#fff', color: '#374151', fontWeight: 700, fontSize: 13, cursor: (!holdFrom || !holdTo) ? 'default' : 'pointer' }}>Add hold</button>
            </div>
            <div style={{ fontSize: 11, color: '#9ca3af', marginTop: 4 }}>The crew is free for other work on hold days; the job resumes after and its end date moves out.</div>
          </div>
          <div style={{ background: '#f8fafc', border: '1px solid #e5e7eb', borderRadius: 8, padding: '10px 12px', fontSize: 13, color: '#374151' }}>
            {empCount === 0 ? 'Pick at least one employee to see the span.'
              : <>
                  <div><b>{dates.length} working day{dates.length === 1 ? '' : 's'}</b> · {fmtDay(dates[0])} → {fmtDay(dates[dates.length - 1])}</div>
                  <div style={{ color: '#9ca3af', marginTop: 2 }}>
                    Scheduled {scheduledHours}h vs budget {budgetHours || '0'}h
                    {draft.actual_hours != null ? ` · actual ${draft.actual_hours}h${draft.pct_complete != null ? ` (${Math.round(draft.pct_complete * 100)}%)` : ''}` : ''}
                    {draft.additions.length ? ` · ${addByPerson.size} extra hand(s), ${draft.additions.length} day(s)` : ''}
                    {draft.exceptions.length ? ` · ${draft.exceptions.length} day exception(s)` : ''}
                    {draft.pauses.length ? ` · ${draft.pauses.length} hold(s)` : ''}
                  </div>
                  {budgetHours > 0 && draft.actual_hours != null && draft.actual_hours > budgetHours + 0.5
                    ? <div style={{ color: '#b45309', fontWeight: 700, marginTop: 4 }}>⚠ Over budget — actual {draft.actual_hours}h exceeds the {budgetHours}h estimate.</div>
                    : draft.extra_days > 0
                      ? <div style={{ color: '#2563eb', fontWeight: 700, marginTop: 4 }}>⏱ Catch-up — {draft.extra_days} extra day{draft.extra_days === 1 ? '' : 's'} to recover time lost to exceptions; actual hours still within the {budgetHours || 0}h budget.</div>
                      : null}
                </>}
          </div>
        </div>
        <div style={{ padding: '12px 20px', borderTop: '1px solid #e5e7eb', display: 'flex', gap: 10, justifyContent: 'flex-end' }}>
          <button onClick={() => setDraft(null)} style={{ padding: '9px 18px', borderRadius: 8, border: '1px solid #d1d5db', background: '#fff', color: '#374151', fontWeight: 700, fontSize: 14, cursor: 'pointer' }}>Cancel</button>
          <button onClick={handleSave} disabled={busy || empCount === 0} style={{ padding: '9px 20px', borderRadius: 8, border: 'none', background: (busy || empCount === 0) ? '#94a3b8' : NAVY, color: '#fff', fontWeight: 800, fontSize: 14, cursor: busy || empCount === 0 ? 'default' : 'pointer' }}>{draft.mode === 'create' ? 'Schedule' : 'Save'}</button>
        </div>
      </div>
    </div>
  );
}

function JobScopePanel({ oppId }: { oppId: number }) {
  const [scope, setScope] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    let cancelled = false;
    setLoading(true);
    getJobScope(oppId).then(r => { if (!cancelled) setScope(r.scope || ''); })
      .catch(() => { if (!cancelled) setScope(''); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [oppId]);
  return (
    <div style={{ background: '#f8fafc', border: '1px solid #e5e7eb', borderRadius: 10, padding: '12px 14px' }}>
      <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10, marginBottom: 6 }}>
        <span style={{ fontSize: 11, fontWeight: 800, color: '#6b7280', textTransform: 'uppercase', letterSpacing: '0.05em' }}>📋 Scope</span>
        <a href={`/field/project/${oppId}?tab=scope`} target="_blank" rel="noopener noreferrer"
          style={{ fontSize: 12, fontWeight: 700, color: NAVY, textDecoration: 'none', whiteSpace: 'nowrap' }}>
          Open Construction Job ↗
        </a>
      </div>
      {loading ? <div style={{ fontSize: 13, color: '#9ca3af' }}>Loading scope…</div>
        : scope ? <div style={{ fontSize: 13, color: '#374151', whiteSpace: 'pre-wrap', lineHeight: 1.5, maxHeight: 180, overflowY: 'auto' }}>{scope}</div>
        : <div style={{ fontSize: 13, color: '#9ca3af' }}>No scope notes in Aspire — open the job for full detail.</div>}
    </div>
  );
}

function CrewModal({ onClose }: { onClose: () => void }) {
  const [crew, setCrew] = useState<CrewMember[]>([]);
  const [loading, setLoading] = useState(true);
  const [name, setName] = useState('');
  const [busy, setBusy] = useState(false);

  async function load() { setLoading(true); try { setCrew(await listCrew(true)); } finally { setLoading(false); } }
  useEffect(() => { load(); }, []);

  async function add() { if (!name.trim()) return; setBusy(true); try { await addCrew(name.trim()); setName(''); await load(); } finally { setBusy(false); } }
  async function toggle(c: CrewMember) { setBusy(true); try { await updateCrew(c.id, { active: !c.active }); await load(); } finally { setBusy(false); } }
  async function rename(c: CrewMember) { const n = window.prompt('Rename crew member:', c.name); if (!n || !n.trim() || n === c.name) return; setBusy(true); try { await updateCrew(c.id, { name: n.trim() }); await load(); } finally { setBusy(false); } }
  async function remove(c: CrewMember) { if (!confirm(`Delete "${c.name}" from the roster? (Use Deactivate for staff who left — this is for typos.)`)) return; setBusy(true); try { await deleteCrew(c.id); await load(); } finally { setBusy(false); } }

  return (
    <div onClick={onClose} style={{ position: 'fixed', inset: 0, background: 'rgba(15,23,42,0.5)', zIndex: 1250, display: 'flex', alignItems: 'flex-start', justifyContent: 'center', padding: '28px 12px', overflowY: 'auto' }}>
      <div onClick={e => e.stopPropagation()} style={{ background: '#fff', borderRadius: 14, width: '100%', maxWidth: 440, boxShadow: '0 20px 60px rgba(0,0,0,0.3)' }}>
        <div style={{ padding: '14px 20px', borderBottom: '1px solid #e5e7eb', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
          <span style={{ fontWeight: 800, fontSize: 15, color: '#0f172a' }}>👷 Crew roster</span>
          <button onClick={onClose} style={{ background: 'none', border: 'none', fontSize: 20, color: '#6b7280', cursor: 'pointer' }}>×</button>
        </div>
        <div style={{ padding: 20 }}>
          <div style={{ display: 'flex', gap: 8, marginBottom: 14 }}>
            <input value={name} onChange={e => setName(e.target.value)} onKeyDown={e => { if (e.key === 'Enter') add(); }} placeholder="Add crew member…"
              style={{ flex: 1, padding: '9px 11px', borderRadius: 8, border: '1px solid #d1d5db', fontSize: 14 }} />
            <button onClick={add} disabled={busy || !name.trim()} style={{ padding: '9px 16px', borderRadius: 8, border: 'none', background: NAVY, color: '#fff', fontWeight: 800, fontSize: 14, cursor: 'pointer' }}>Add</button>
          </div>
          {loading ? <div style={{ color: '#9ca3af' }}>Loading…</div> : (
            <div style={{ border: '1px solid #f1f5f9', borderRadius: 8 }}>
              {crew.map((c, i) => (
                <div key={c.id} style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '9px 12px', borderTop: i ? '1px solid #f1f5f9' : 'none', opacity: c.active ? 1 : 0.55 }}>
                  <span style={{ flex: 1, fontSize: 14, color: '#111827', textDecoration: c.active ? 'none' : 'line-through' }}>{c.name}</span>
                  {!c.active && <span style={{ fontSize: 10, fontWeight: 700, color: '#92400e', background: '#fef3c7', padding: '1px 7px', borderRadius: 10 }}>INACTIVE</span>}
                  <button onClick={() => rename(c)} title="Rename" style={{ background: 'none', border: 'none', color: '#6b7280', cursor: 'pointer', fontSize: 13 }}>✏️</button>
                  <button onClick={() => toggle(c)} style={{ background: 'none', border: '1px solid #d1d5db', borderRadius: 6, padding: '3px 10px', cursor: 'pointer', fontSize: 12, fontWeight: 700, color: c.active ? '#b91c1c' : '#15803d' }}>
                    {c.active ? 'Deactivate' : 'Reactivate'}
                  </button>
                  <button onClick={() => remove(c)} title="Delete (typos only)" style={{ background: 'none', border: 'none', color: '#cbd5e1', cursor: 'pointer', fontSize: 13 }}>🗑</button>
                </div>
              ))}
              {crew.length === 0 && <div style={{ padding: 12, color: '#9ca3af', fontSize: 13 }}>No crew yet.</div>}
            </div>
          )}
          <div style={{ marginTop: 12, fontSize: 11, color: '#9ca3af', lineHeight: 1.5 }}>
            Deactivating removes someone from new scheduling going forward. Jobs they're already on stay unchanged.
          </div>
        </div>
      </div>
    </div>
  );
}

// ── Monthly scheduled-revenue widget (top-left of the board) ──────────────────
// Its own month state, independent of the board's week navigation. Revenue is
// each job's $ × (its scheduled days in the month ÷ its total scheduled days);
// hours are the crew labour-hours booked on the month's days. Both come from the
// backend /revenue endpoint so the Aspire $ stay server-side.
function monthKeyToday(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}
function shiftMonthKey(key: string, delta: number): string {
  const [y, m] = key.split('-').map(Number);
  const d = new Date(y, (m - 1) + delta, 1);
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`;
}
function monthLabel(key: string): string {
  const [y, m] = key.split('-').map(Number);
  try { return new Date(y, m - 1, 1).toLocaleDateString('en-CA', { month: 'long', year: 'numeric' }); }
  catch { return key; }
}
function money0(n: number): string {
  try { return n.toLocaleString('en-CA', { style: 'currency', currency: 'CAD', maximumFractionDigits: 0 }); }
  catch { return `$${Math.round(n)}`; }
}

// A right-click menu that always stays fully on-screen: it clamps/flips its position
// so it never runs off the bottom or right edge of the viewport (the old fixed-at-
// click menu got cut off near the bottom and the extra options were unreachable).
// `contentKey` changes when the menu's contents change height (e.g. a submenu opens),
// which re-runs the clamp. Measured before paint (useLayoutEffect) so there's no flash.
function FloatingMenu({ x, y, minWidth = 210, contentKey, children }: {
  x: number; y: number; minWidth?: number; contentKey?: string | number; children: React.ReactNode;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [pos, setPos] = useState<{ top: number; left: number; maxHeight: number }>(
    () => ({ top: y, left: x, maxHeight: Math.round((typeof window !== 'undefined' ? window.innerHeight : 800) * 0.9) })
  );
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const m = 8;
    const vw = window.innerWidth, vh = window.innerHeight;
    const r = el.getBoundingClientRect();
    let left = x, top = y;
    if (left + r.width + m > vw) left = vw - r.width - m;   // keep off the right edge
    if (top + r.height + m > vh) top = vh - r.height - m;    // flip up off the bottom edge
    left = Math.max(m, left);
    top = Math.max(m, top);
    const maxHeight = vh - top - m;                          // never taller than the screen
    setPos(prev => (prev.top === top && prev.left === left && prev.maxHeight === maxHeight)
      ? prev : { top, left, maxHeight });
  }, [x, y, contentKey]);
  return (
    <div ref={ref} onClick={e => e.stopPropagation()}
      style={{ position: 'fixed', top: pos.top, left: pos.left, background: '#fff', border: '1px solid #e5e7eb', borderRadius: 8, boxShadow: '0 8px 24px rgba(0,0,0,0.15)', zIndex: 1200, minWidth, maxHeight: pos.maxHeight, overflowY: 'auto' }}>
      {children}
    </div>
  );
}

const revArrow: React.CSSProperties = { width: 26, height: 26, borderRadius: 7, border: '1px solid #e5e7eb', background: '#fff', cursor: 'pointer', fontSize: 15, color: '#374151', lineHeight: 1, display: 'flex', alignItems: 'center', justifyContent: 'center', flexShrink: 0 };
const revCapLbl: React.CSSProperties = { fontSize: 10, fontWeight: 700, color: '#9ca3af', textTransform: 'uppercase', letterSpacing: '.04em' };

// Top-of-board revenue strip: a primary card for the selected month (toggleable,
// with a per-job breakdown) plus two compact look-ahead cards for the following
// two months. Toggling the primary month shifts all three together.
function RevenueStrip({ refreshKey }: { refreshKey: number }) {
  const [base, setBase] = useState<string>(monthKeyToday());
  const isThisMonth = base === monthKeyToday();
  const controls = (
    <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 8 }}>
      <button onClick={() => setBase(m => shiftMonthKey(m, -1))} style={revArrow} title="Previous month">‹</button>
      <div style={{ flex: 1, textAlign: 'center', fontWeight: 800, fontSize: 13, color: '#0f172a' }}>{monthLabel(base)}</div>
      <button onClick={() => setBase(m => shiftMonthKey(m, 1))} style={revArrow} title="Next month">›</button>
      {!isThisMonth && <button onClick={() => setBase(monthKeyToday())} style={{ ...revArrow, width: 'auto', padding: '0 8px', fontSize: 11, fontWeight: 700 }} title="Jump to current month">Today</button>}
    </div>
  );
  return (
    <div style={{ display: 'flex', gap: 12, flexWrap: 'wrap', alignItems: 'stretch', marginBottom: 16 }}>
      <MonthRevenueCard month={base} header={controls} refreshKey={refreshKey} />
      <MonthRevenueCard month={shiftMonthKey(base, 1)} compact refreshKey={refreshKey} />
      <MonthRevenueCard month={shiftMonthKey(base, 2)} compact refreshKey={refreshKey} />
    </div>
  );
}

function MonthRevenueCard({ month, header, compact, refreshKey }: { month: string; header?: React.ReactNode; compact?: boolean; refreshKey?: number }) {
  const [data, setData] = useState<ScheduledRevenue | null>(null);
  const [loading, setLoading] = useState(false);
  const [err, setErr] = useState('');
  const [open, setOpen] = useState(false);
  const [expandedOpp, setExpandedOpp] = useState<number | null>(null);

  useEffect(() => {
    let cancelled = false;
    setLoading(true); setErr('');
    getScheduledRevenue(month)
      .then(d => { if (!cancelled) setData(d); })
      .catch(e => { if (!cancelled) setErr((e as Error).message); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [month, refreshKey]);

  const jobs = data?.jobs || [];
  const fmtH = (x?: number) => Math.round(x || 0).toLocaleString('en-CA');
  // Utilisation = scheduled ÷ available crew-hours. >100% = over the Mon–Thu baseline
  // (dipping into Fridays); high = well-booked; low = open capacity.
  const utilColor = (p: number) => p > 100 ? '#dc2626' : p >= 75 ? '#16a34a' : p >= 40 ? '#d97706' : '#6b7280';

  if (compact) {
    return (
      <div style={{ background: '#fff', border: '1px solid #e5e7eb', borderRadius: 12, padding: '12px 16px', minWidth: 158, display: 'flex', flexDirection: 'column', justifyContent: 'center' }}>
        <div style={{ fontWeight: 800, fontSize: 12, color: '#64748b', marginBottom: 6 }}>{monthLabel(month)}</div>
        <div style={{ fontSize: 19, fontWeight: 800, color: NAVY, lineHeight: 1.1 }}>{loading ? '…' : money0(data?.total_revenue || 0)}</div>
        <div style={revCapLbl}>Scheduled revenue</div>
        {!loading && data?.total_est_margin != null && (
          <div style={{ marginTop: 4, fontSize: 13, fontWeight: 800, color: MARGIN_GREEN, lineHeight: 1.1 }}>
            {money0(data.total_est_margin)}
            {data.total_est_margin_pct != null && <span style={{ fontWeight: 600, color: '#64748b', fontSize: 10.5 }}> · {data.total_est_margin_pct}%</span>}
            <div style={revCapLbl}>Est. margin</div>
          </div>
        )}
        <div style={{ marginTop: 6, fontSize: 13, fontWeight: 800, color: '#0f172a' }}>
          {loading ? '' : `${fmtH(data?.total_hours)}h`}
          {!loading && data && data.available_hours > 0 && (
            <span style={{ fontWeight: 500, color: '#9ca3af', fontSize: 11 }}> of {fmtH(data.available_hours)}h</span>
          )}
        </div>
        {!loading && data?.utilization_pct != null && (
          <div style={{ fontSize: 11, fontWeight: 800, color: utilColor(data.utilization_pct) }}>{data.utilization_pct}% booked</div>
        )}
        {err && <div style={{ marginTop: 4, fontSize: 10, color: '#b91c1c' }}>load error</div>}
      </div>
    );
  }

  return (
    <div style={{ background: '#fff', border: '1px solid #e5e7eb', borderRadius: 12, padding: '12px 16px', minWidth: 268, boxShadow: '0 1px 2px rgba(0,0,0,0.04)' }}>
      {header}

      {/* Totals */}
      <div style={{ display: 'flex', gap: 20, alignItems: 'baseline' }}>
        <div>
          <div style={{ fontSize: 22, fontWeight: 800, color: NAVY, lineHeight: 1.1 }}>{loading ? '…' : money0(data?.total_revenue || 0)}</div>
          <div style={revCapLbl}>Scheduled revenue</div>
        </div>
        <div>
          <div style={{ fontSize: 18, fontWeight: 800, color: MARGIN_GREEN, lineHeight: 1.1 }}>
            {loading ? '…' : money0(data?.total_est_margin || 0)}
            {!loading && data?.total_est_margin_pct != null && (
              <span style={{ fontSize: 13, fontWeight: 700, color: '#64748b' }}> · {data.total_est_margin_pct}%</span>
            )}
          </div>
          <div style={revCapLbl} title="Estimated gross margin on the jobs scheduled this month, allocated by labour hours like revenue. Overhead is below gross margin.">Est. gross margin</div>
        </div>
        <div>
          <div style={{ fontSize: 18, fontWeight: 800, color: '#0f172a', lineHeight: 1.1 }}>
            {loading ? '…' : `${fmtH(data?.total_hours)}h`}
            {!loading && data && data.available_hours > 0 && (
              <span style={{ fontSize: 13, fontWeight: 600, color: '#6b7280' }}> / {fmtH(data.available_hours)}h</span>
            )}
          </div>
          <div style={revCapLbl}
            title={data ? `Available = ${data.capacity_crew} crew (excl. Dustin) × ${data.working_days} Mon–Thu days × ${data.hours_per_day}h − ${data.off_crew_days} day(s) off (labels). Utilisation = scheduled ÷ available; >100% = into Fridays.` : undefined}>
            Crew hrs sched / avail
            {!loading && data?.utilization_pct != null && (
              <span style={{ marginLeft: 5, fontWeight: 800, color: utilColor(data.utilization_pct) }}>· {data.utilization_pct}%</span>
            )}
          </div>
        </div>
      </div>

      {/* Meta + expand */}
      <div style={{ marginTop: 8, display: 'flex', alignItems: 'center', gap: 8, fontSize: 11, color: '#6b7280' }}>
        <span>{data?.job_count || 0} job{(data?.job_count || 0) === 1 ? '' : 's'}</span>
        {data && data.missing_value > 0 && (
          <span title="These jobs have no contract $ or no estimate hours on their Aspire opportunity, so they add crew hours but $0 revenue" style={{ color: '#b45309', fontWeight: 600 }}>· {data.missing_value} without a value</span>
        )}
        {jobs.length > 0 && (
          <button onClick={() => setOpen(o => !o)} style={{ marginLeft: 'auto', background: 'none', border: 'none', color: NAVY, cursor: 'pointer', fontSize: 11, fontWeight: 700 }}>
            {open ? 'Hide breakdown ▲' : 'Breakdown ▾'}
          </button>
        )}
      </div>

      {err && <div style={{ marginTop: 6, fontSize: 11, color: '#b91c1c' }}>{err}</div>}

      {/* Per-job breakdown */}
      {open && jobs.length > 0 && (
        <div style={{ marginTop: 10, borderTop: '1px solid #f1f5f9', paddingTop: 8, maxHeight: 220, overflowY: 'auto' }}>
          {jobs.map((j, i) => {
            const oid = j.opportunity_id;
            const isOpen = oid != null && expandedOpp === oid;
            return (
              <div key={(oid ?? 'x') + '-' + i}>
                <div
                  onClick={oid != null ? () => setExpandedOpp(p => p === oid ? null : oid) : undefined}
                  title={oid != null ? 'Click for the margin cockpit' : (j.job_label || '')}
                  style={{ display: 'flex', alignItems: 'baseline', gap: 8, padding: '3px 2px', fontSize: 12,
                    cursor: oid != null ? 'pointer' : 'default', borderRadius: 5,
                    background: isOpen ? '#f0fdfa' : 'transparent' }}>
                  <span style={{ width: 10, flexShrink: 0, color: '#94a3b8', fontSize: 9 }}>{oid != null ? (isOpen ? '▾' : '▸') : ''}</span>
                  <span style={{ flex: 1, color: '#111827', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={j.job_label || ''}>{j.job_label || '(unnamed)'}</span>
                  <span style={{ color: '#9ca3af', fontSize: 10, flexShrink: 0 }}>{Math.round(j.hours)}h{j.estimate_hours ? ` of ${Math.round(j.estimate_hours)}h` : ''}</span>
                  <span style={{ flexShrink: 0, minWidth: 74, textAlign: 'right', fontSize: 10.5, fontWeight: 700 }}
                    title="Estimated gross margin % → actual gross margin % to-date">
                    {j.est_margin_pct != null
                      ? <span style={{ color: MARGIN_GREEN }}>{Math.round(j.est_margin_pct)}%</span>
                      : <span style={{ color: '#cbd5e1' }}>—</span>}
                    {j.act_margin_pct != null && j.act_margin_pct !== 0 && (
                      <>
                        <span style={{ color: '#9ca3af', fontWeight: 500 }}> → </span>
                        <span style={{ color: (j.est_margin_pct != null && j.act_margin_pct < j.est_margin_pct) ? '#dc2626' : '#16a34a' }}>
                          {Math.round(j.act_margin_pct)}%
                        </span>
                      </>
                    )}
                  </span>
                  <span style={{ fontWeight: 700, color: j.total_value == null ? '#b45309' : NAVY, flexShrink: 0, minWidth: 58, textAlign: 'right' }}>
                    {j.total_value == null ? 'no $' : money0(j.revenue)}
                  </span>
                </div>
                {isOpen && oid != null && <JobMarginInlinePanel oppId={oid} jobLabel={j.job_label} />}
              </div>
            );
          })}
        </div>
      )}
    </div>
  );
}

// Inline margin cockpit — a quick in-portal glance (budget → committed → projected
// GM%, committed POs, labour variance) that drills into the row. The deep what-if and
// lock-in live with the agent: the "Ask Claude" button copies a ready-to-paste prompt.
function JobMarginInlinePanel({ oppId, jobLabel }: { oppId: number; jobLabel: string | null }) {
  const [m, setM] = useState<JobMargin | null>(null);
  const [loading, setLoading] = useState(true);
  const [err, setErr] = useState('');
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setLoading(true); setErr('');
    getJobMargin(oppId)
      .then(d => { if (!cancelled) setM(d); })
      .catch(e => { if (!cancelled) setErr((e as Error).message); })
      .finally(() => { if (!cancelled) setLoading(false); });
    return () => { cancelled = true; };
  }, [oppId]);

  const pct = (x?: number | null) => x == null ? '—' : `${Math.round(x)}%`;
  const matRow = m?.budget.direct_categories.find(c => c.category === 'Materials');
  const matBudget = matRow?.budget_cost ?? null;
  const matCommitted = m?.committed?.materials ?? null;
  const matRemaining = (matBudget != null && matCommitted != null) ? Math.round(matBudget - matCommitted) : null;

  const budgetPct = m?.budget.gross_margin_pct ?? null;
  const projPct = m?.projection.committed_adjusted_pct ?? null;
  const actPct = m?.actual.gross_margin_pct ?? null;
  const projColor = (projPct != null && budgetPct != null && projPct < budgetPct) ? '#dc2626' : MARGIN_GREEN;

  function askClaude() {
    const prompt = `Open the margin cockpit for "${jobLabel || ''}" (opportunity ${oppId}). `
      + `Walk budget → committed → projected gross margin, then help me plan the remaining POs `
      + `(pick vendors, set costs) and lock them in.`;
    navigator.clipboard?.writeText(prompt).then(() => { setCopied(true); setTimeout(() => setCopied(false), 2000); }).catch(() => {});
  }

  const lbl: React.CSSProperties = { fontSize: 9.5, fontWeight: 700, color: '#94a3b8', textTransform: 'uppercase', letterSpacing: '.04em' };

  return (
    <div style={{ margin: '2px 0 8px 10px', padding: '9px 11px', background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, fontSize: 12 }}>
      {loading ? <div style={{ color: '#9ca3af', fontSize: 11 }}>Loading margin…</div>
      : err ? <div style={{ color: '#b91c1c', fontSize: 11 }}>{err}</div>
      : m ? (
        <>
          {/* GM% trail: budget → projected → actual */}
          <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <div><div style={lbl}>Budget GM</div><div style={{ fontWeight: 800, color: MARGIN_GREEN }}>{pct(budgetPct)}</div></div>
            <span style={{ color: '#cbd5e1' }}>→</span>
            <div title="Committed-adjusted: labour at the scheduled cost + each non-labour category at the higher of committed-so-far or budget">
              <div style={lbl}>Projected</div><div style={{ fontWeight: 800, color: projColor }}>{pct(projPct)}</div>
            </div>
            {actPct != null && actPct !== 0 && (
              <>
                <span style={{ color: '#cbd5e1' }}>→</span>
                <div><div style={lbl}>Actual</div><div style={{ fontWeight: 800, color: (budgetPct != null && actPct < budgetPct) ? '#dc2626' : '#16a34a' }}>{pct(actPct)}</div></div>
              </>
            )}
            <div style={{ marginLeft: 'auto', textAlign: 'right' }}>
              <div style={lbl}>Contract</div><div style={{ fontWeight: 800, color: NAVY }}>{money0(m.revenue.contract || 0)}</div>
            </div>
          </div>

          {/* Committed + labour */}
          <div style={{ marginTop: 8, display: 'flex', gap: 14, flexWrap: 'wrap', borderTop: '1px dashed #e2e8f0', paddingTop: 7 }}>
            <div>
              <div style={lbl}>Committed POs</div>
              <div style={{ fontWeight: 700, color: '#0f172a' }}>
                {m.committed ? `${money0(m.committed.direct_total)} · ${m.committed.receipt_count} PO${m.committed.receipt_count === 1 ? '' : 's'}` : '—'}
              </div>
            </div>
            {matRemaining != null && (
              <div>
                <div style={lbl}>Material budget left</div>
                <div style={{ fontWeight: 700, color: matRemaining < 0 ? '#dc2626' : '#0f172a' }}>{money0(matRemaining)}</div>
              </div>
            )}
            <div>
              <div style={lbl}>Labour sched / est</div>
              <div style={{ fontWeight: 700, color: (m.labor.cost_variance != null && m.labor.cost_variance > 0) ? '#dc2626' : '#0f172a' }}>
                {Math.round(m.labor.scheduled_hours || 0)}h / {Math.round(m.labor.estimated_hours || 0)}h
                {m.labor.cost_variance != null && m.labor.cost_variance !== 0 && (
                  <span style={{ fontWeight: 600, fontSize: 11 }}> ({m.labor.cost_variance > 0 ? '+' : ''}{money0(m.labor.cost_variance)})</span>
                )}
              </div>
            </div>
          </div>

          {/* Hand-off */}
          <div style={{ marginTop: 8, display: 'flex', gap: 8, alignItems: 'center' }}>
            <button onClick={askClaude} style={{ background: NAVY, color: '#fff', border: 'none', borderRadius: 6, padding: '5px 10px', fontSize: 11, fontWeight: 700, cursor: 'pointer' }}>
              {copied ? 'Prompt copied ✓' : 'Ask Claude: what-if + lock in'}
            </button>
            {m.aspire_url && (
              <a href={m.aspire_url} target="_blank" rel="noopener noreferrer" style={{ fontSize: 11, fontWeight: 700, color: NAVY, textDecoration: 'none' }}>Aspire ↗</a>
            )}
            <span style={{ marginLeft: 'auto', fontSize: 10, color: '#94a3b8' }}>Projected = committed + schedule</span>
          </div>
        </>
      ) : null}
    </div>
  );
}

const navBtn: React.CSSProperties = { padding: '7px 14px', borderRadius: 8, border: '1px solid #e5e7eb', background: '#fff', cursor: 'pointer', fontSize: 14, color: '#374151', fontWeight: 700 };
const hcell: React.CSSProperties = { padding: '5px 6px', textAlign: 'center', borderBottom: '2px solid #e5e7eb', borderLeft: '1px solid #f1f5f9', fontSize: 12, color: '#111827' };
const lcell: React.CSSProperties = { padding: '4px 8px', fontWeight: 700, fontSize: 12.5, color: '#0f172a', borderBottom: '1px solid #f1f5f9', background: '#fafafa', display: 'flex', alignItems: 'center' };
const dcell: React.CSSProperties = { padding: 3, borderBottom: '1px solid #f1f5f9', borderLeft: '1px solid #f1f5f9', minHeight: 32, display: 'flex', flexDirection: 'column' };
const mlbl: React.CSSProperties = { display: 'block', fontSize: 11, fontWeight: 700, color: '#6b7280', textTransform: 'uppercase', letterSpacing: '0.04em', marginBottom: 5 };
const cascSub: React.CSSProperties = { fontSize: 11, fontWeight: 500, color: '#9ca3af', marginTop: 3 };
function cascBtn(color: string, primary: boolean): React.CSSProperties {
  return {
    textAlign: 'left', padding: '11px 14px', borderRadius: 10, cursor: 'pointer',
    border: `1.5px solid ${primary ? color : '#e5e7eb'}`, background: primary ? color : '#fff',
    color: primary ? '#fff' : '#111827', fontWeight: 800, fontSize: 14,
  };
}
