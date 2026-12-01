/**
 * FieldSafetyTalk.tsx — Mobile safety / toolbox talk submission for field crew.
 * Route: /field/safety (public, no login required)
 *
 * Flow:
 *   1. Pick attendees (Aspire employee chips + search + manual entry)
 *   2. Topic, date, notes & optional group photo
 *   3. Review & submit
 *   4. Success
 */

import { useState, useRef, useEffect, useCallback } from 'react';
import {
  createSafetyTalk, getAspireEmployees, searchFieldProperties, getSafetyTopicTips,
  getPropertyHazards, reportPropertyHazard, dismissPropertyHazard,
  type AspireEmployee, type PropertyHazard,
} from '../lib/api';

type Step = 1 | 2 | 3 | 4;

// ── Shared styles ─────────────────────────────────────────────────────────────

const DARK   = '#0f172a';
const GREEN  = '#16a34a';
const BORDER = '#1e293b';

function todayStr() { return new Date().toISOString().slice(0, 10); }
function fmtDate(s: string) {
  if (!s) return '';
  try { return new Date(s + 'T12:00:00').toLocaleDateString('en-CA', { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' }); }
  catch { return s; }
}

function StepHeader({ step, label, total = 3 }: { step: number; label: string; total?: number }) {
  return (
    <div style={{ padding: '20px 20px 0' }}>
      <div style={{ fontSize: 11, color: '#64748b', fontWeight: 600, textTransform: 'uppercase', letterSpacing: 1, marginBottom: 4 }}>
        Step {step} of {total}
      </div>
      <h2 style={{ margin: 0, fontSize: 20, fontWeight: 800, color: '#fff' }}>{label}</h2>
    </div>
  );
}

function NextBtn({ onClick, disabled, label = 'Next →' }: { onClick: () => void; disabled?: boolean; label?: string }) {
  return (
    <button
      onClick={onClick}
      disabled={disabled}
      style={{
        width: '100%', padding: '15px', borderRadius: 12, border: 'none',
        background: disabled ? '#374151' : GREEN,
        color: disabled ? '#6b7280' : '#fff',
        fontSize: 16, fontWeight: 700, cursor: disabled ? 'not-allowed' : 'pointer',
        marginTop: 8,
      }}
    >{label}</button>
  );
}

function BackBtn({ onClick }: { onClick: () => void }) {
  return (
    <button onClick={onClick} style={{
      background: 'none', border: 'none', color: '#64748b',
      fontSize: 13, cursor: 'pointer', padding: '12px 0', display: 'block',
    }}>← Back</button>
  );
}

// ── Preset topics ─────────────────────────────────────────────────────────────

const PRESET_TOPICS = [
  'Heat illness prevention',
  'WHMIS / Hazard communication',
  'PPE requirements',
  'Slips, trips & falls',
  'Equipment & machinery safety',
  'Chemical safety (pesticides)',
  'Hand & power tool safety',
  'Back safety & lifting',
  'Traffic control & roadside safety',
  'Electrical safety',
  'Emergency procedures',
  'Wildlife & bee safety',
  'Distracted work prevention',
  'First aid & incident reporting',
];

// ── Step 1: Attendees ─────────────────────────────────────────────────────────

function StepAttendees({
  attendees, setAttendees,
  presenterName, setPresenterName,
  jobSite, setJobSite, propertyId, setPropertyId,
  onNext,
}: {
  attendees: string[];
  setAttendees: (a: string[]) => void;
  presenterName: string;
  setPresenterName: (v: string) => void;
  jobSite: string;
  setJobSite: (v: string) => void;
  propertyId: number | null;
  setPropertyId: (id: number | null) => void;
  onNext: () => void;
}) {
  const [employees,   setEmployees]   = useState<AspireEmployee[]>([]);
  const [empLoading,  setEmpLoading]  = useState(true);
  const [search,      setSearch]      = useState('');
  const [manualName,  setManualName]  = useState('');
  const manualRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    getAspireEmployees()
      .then(setEmployees)
      .catch(() => setEmployees([]))
      .finally(() => setEmpLoading(false));
  }, []);

  const attendeeSet = new Set(attendees.map(n => n.toLowerCase()));

  function toggle(name: string) {
    const lower = name.toLowerCase();
    if (attendeeSet.has(lower)) {
      setAttendees(attendees.filter(n => n.toLowerCase() !== lower));
    } else {
      setAttendees([...attendees, name]);
    }
  }

  function addManual() {
    const name = manualName.trim();
    if (!name) return;
    if (!attendeeSet.has(name.toLowerCase())) setAttendees([...attendees, name]);
    setManualName('');
    manualRef.current?.focus();
  }

  function removeAttendee(idx: number) {
    setAttendees(attendees.filter((_, i) => i !== idx));
  }

  const filtered = search.trim()
    ? employees.filter(e => e.FullName.toLowerCase().includes(search.toLowerCase()))
    : employees;

  return (
    <div>
      <StepHeader step={1} label="Who attended?" />
      <div style={{ padding: '16px 20px' }}>

        {/* Presenter field */}
        <div style={{ marginBottom: 20 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 6 }}>
            Your name (presenter)<span style={{ color: '#ef4444', marginLeft: 3 }}>*</span>
          </label>
          <input
            type="text"
            value={presenterName}
            onChange={e => setPresenterName(e.target.value)}
            placeholder="Who is leading this talk?"
            style={{
              width: '100%', boxSizing: 'border-box', padding: '12px 14px',
              borderRadius: 10, border: `1.5px solid ${BORDER}`,
              background: '#1e293b', color: '#f8fafc', fontSize: 16, outline: 'none',
            }}
            onFocus={e => (e.currentTarget.style.borderColor = GREEN)}
            onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
          />
        </div>

        {/* Job site / property */}
        <div style={{ marginBottom: 20 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 6 }}>
            Job site / property <span style={{ color: '#475569', fontWeight: 400 }}>(optional)</span>
          </label>
          <PropertySearch
            value={jobSite}
            onChange={(name, id) => { setJobSite(name); setPropertyId(id); }}
          />
          {/* Hazard intelligence — only shown once a property is resolved */}
          {propertyId && (
            <PropertyHazardBanner
              propertyId={propertyId}
              propertyName={jobSite}
              presenterName={presenterName}
            />
          )}
        </div>

        {/* Search employees */}
        <div style={{ marginBottom: 12 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 6 }}>
            Select crew members
          </label>
          <input
            type="search"
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder="🔍 Search employees…"
            style={{
              width: '100%', boxSizing: 'border-box', padding: '11px 14px',
              borderRadius: 10, border: `1.5px solid ${BORDER}`,
              background: '#1e293b', color: '#f8fafc', fontSize: 15, outline: 'none',
            }}
            onFocus={e => (e.currentTarget.style.borderColor = GREEN)}
            onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
          />
        </div>

        {/* Employee chips */}
        {empLoading ? (
          <div style={{ color: '#64748b', fontSize: 13, marginBottom: 16, padding: '8px 0' }}>Loading employees…</div>
        ) : (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 20, maxHeight: 260, overflowY: 'auto' }}>
            {filtered.length === 0 && (
              <span style={{ color: '#475569', fontSize: 13 }}>No employees match "{search}"</span>
            )}
            {filtered.map(emp => {
              const added = attendeeSet.has(emp.FullName.toLowerCase());
              return (
                <button
                  key={emp.ContactID}
                  onClick={() => toggle(emp.FullName)}
                  style={{
                    padding: '8px 14px', borderRadius: 20, fontSize: 13, fontWeight: 600,
                    cursor: 'pointer', border: `1.5px solid ${added ? GREEN : '#334155'}`,
                    background: added ? '#14532d' : '#1e293b',
                    color: added ? '#fff' : '#94a3b8',
                    transition: 'all 0.1s',
                  }}
                >{added ? '✓ ' : ''}{emp.FullName}</button>
              );
            })}
          </div>
        )}

        {/* Manual entry */}
        <div style={{ fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 8, textTransform: 'uppercase', letterSpacing: 1 }}>
          Add someone not in the list
        </div>
        <div style={{ display: 'flex', gap: 8, marginBottom: 20 }}>
          <input
            ref={manualRef}
            type="text"
            value={manualName}
            onChange={e => setManualName(e.target.value)}
            onKeyDown={e => { if (e.key === 'Enter') { e.preventDefault(); addManual(); } }}
            placeholder="Type a name…"
            style={{
              flex: 1, padding: '12px 14px', borderRadius: 10,
              border: `1.5px solid ${BORDER}`, background: '#1e293b',
              color: '#f8fafc', fontSize: 15, outline: 'none',
            }}
            onFocus={e => (e.currentTarget.style.borderColor = GREEN)}
            onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
          />
          <button
            onClick={addManual}
            disabled={!manualName.trim()}
            style={{
              padding: '12px 20px', borderRadius: 10, border: 'none',
              background: manualName.trim() ? GREEN : '#374151',
              color: manualName.trim() ? '#fff' : '#6b7280',
              fontWeight: 700, fontSize: 15, cursor: manualName.trim() ? 'pointer' : 'not-allowed',
              flexShrink: 0,
            }}
          >Add</button>
        </div>

        {/* Selected attendees */}
        {attendees.length > 0 && (
          <div style={{ marginBottom: 16 }}>
            <div style={{ fontSize: 12, fontWeight: 600, color: '#64748b', marginBottom: 8 }}>
              ✅ {attendees.length} attendee{attendees.length !== 1 ? 's' : ''} selected
            </div>
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              {attendees.map((name, i) => (
                <div key={i} style={{
                  display: 'flex', alignItems: 'center', justifyContent: 'space-between',
                  background: '#1e293b', borderRadius: 10, padding: '11px 16px',
                }}>
                  <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                    <span style={{ fontSize: 16 }}>👤</span>
                    <span style={{ color: '#f8fafc', fontWeight: 600, fontSize: 14 }}>{name}</span>
                    {name.toLowerCase() === presenterName.trim().toLowerCase() && presenterName.trim() && (
                      <span style={{ fontSize: 11, color: '#16a34a', fontWeight: 700, background: '#14532d', padding: '2px 7px', borderRadius: 10 }}>
                        You
                      </span>
                    )}
                  </div>
                  <button
                    onClick={() => removeAttendee(i)}
                    style={{ background: 'none', border: 'none', color: '#475569', fontSize: 18, cursor: 'pointer', padding: '0 4px' }}
                  >✕</button>
                </div>
              ))}
            </div>
          </div>
        )}

        <NextBtn
          onClick={onNext}
          disabled={attendees.length === 0 || !presenterName.trim()}
          label={attendees.length > 0
            ? `Next → (${attendees.length} attendee${attendees.length !== 1 ? 's' : ''})`
            : 'Next →'}
        />
      </div>
    </div>
  );
}

// ── Topic video links ─────────────────────────────────────────────────────────
// YouTube search URLs — always return fresh, relevant results

const TOPIC_VIDEOS: Record<string, string> = {
  'Heat illness prevention':          'https://www.youtube.com/results?search_query=heat+illness+prevention+landscaping+toolbox+talk',
  'WHMIS / Hazard communication':     'https://www.youtube.com/results?search_query=WHMIS+hazard+communication+toolbox+talk',
  'PPE requirements':                  'https://www.youtube.com/results?search_query=PPE+personal+protective+equipment+landscaping+safety',
  'Slips, trips & falls':             'https://www.youtube.com/results?search_query=slips+trips+falls+prevention+outdoor+workers',
  'Equipment & machinery safety':     'https://www.youtube.com/results?search_query=landscaping+equipment+machinery+safety+toolbox+talk',
  'Chemical safety (pesticides)':     'https://www.youtube.com/results?search_query=pesticide+chemical+safety+landscaping+toolbox+talk',
  'Hand & power tool safety':         'https://www.youtube.com/results?search_query=hand+power+tool+safety+toolbox+talk',
  'Back safety & lifting':            'https://www.youtube.com/results?search_query=back+safety+safe+lifting+techniques+toolbox+talk',
  'Traffic control & roadside safety':'https://www.youtube.com/results?search_query=traffic+control+roadside+work+zone+safety+toolbox+talk',
  'Electrical safety':                'https://www.youtube.com/results?search_query=electrical+safety+outdoor+workers+toolbox+talk',
  'Emergency procedures':             'https://www.youtube.com/results?search_query=emergency+procedures+workplace+safety+toolbox+talk',
  'Wildlife & bee safety':            'https://www.youtube.com/results?search_query=bee+wasp+wildlife+safety+outdoor+workers',
  'Distracted work prevention':       'https://www.youtube.com/results?search_query=distracted+work+prevention+safety+toolbox+talk',
  'First aid & incident reporting':   'https://www.youtube.com/results?search_query=first+aid+workplace+incident+reporting+toolbox+talk',
};

// ── AI talking points card ────────────────────────────────────────────────────

function TopicTips({ topic }: { topic: string }) {
  const [tips,    setTips]    = useState<string[]>([]);
  const [loading, setLoading] = useState(false);
  const [error,   setError]   = useState<string | null>(null);
  const lastTopicRef = useRef('');

  const load = useCallback(async (t: string) => {
    setLoading(true); setError(null); setTips([]);
    try {
      const res = await getSafetyTopicTips(t);
      setTips(res.tips);
    } catch {
      setError('Could not load tips — check your connection.');
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const t = topic.trim();
    // Debounce so a typed custom topic (e.g. "Ladders") doesn't fire an AI call per keystroke.
    if (!t || t.length < 3 || t === lastTopicRef.current) return;
    const id = setTimeout(() => {
      lastTopicRef.current = t;
      load(t);
    }, 600);
    return () => clearTimeout(id);
  }, [topic, load]);

  const videoUrl = TOPIC_VIDEOS[topic];

  if (!topic) return null;

  return (
    <div style={{
      marginTop: 16, borderRadius: 12,
      border: `1px solid #1e3a5f`,
      background: 'linear-gradient(135deg, #0f2744 0%, #0f172a 100%)',
      overflow: 'hidden',
    }}>
      {/* Header */}
      <div style={{
        padding: '12px 16px',
        borderBottom: '1px solid #1e3a5f',
        display: 'flex', alignItems: 'center', justifyContent: 'space-between', gap: 10,
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <span style={{ fontSize: 16 }}>🤖</span>
          <span style={{ color: '#93c5fd', fontWeight: 700, fontSize: 13 }}>AI Talking Points</span>
          <span style={{ color: '#334155', fontSize: 12 }}>for {topic}</span>
        </div>
        <button
          onClick={() => load(topic)}
          disabled={loading}
          style={{
            background: 'none', border: 'none', color: loading ? '#334155' : '#3b82f6',
            fontSize: 12, fontWeight: 600, cursor: loading ? 'default' : 'pointer', padding: '2px 6px',
          }}
        >{loading ? '…' : '↺ Refresh'}</button>
      </div>

      {/* Tips */}
      <div style={{ padding: '12px 16px' }}>
        {loading && (
          <div style={{ color: '#64748b', fontSize: 13, padding: '8px 0' }}>Generating talking points…</div>
        )}
        {error && (
          <div style={{ color: '#f87171', fontSize: 13 }}>{error}</div>
        )}
        {!loading && !error && tips.length > 0 && (
          <ol style={{ margin: 0, paddingLeft: 20, display: 'flex', flexDirection: 'column', gap: 10 }}>
            {tips.map((tip, i) => (
              <li key={i} style={{ color: '#cbd5e1', fontSize: 14, lineHeight: 1.55 }}>{tip}</li>
            ))}
          </ol>
        )}
      </div>

      {/* Video link */}
      {videoUrl && (
        <div style={{ padding: '10px 16px', borderTop: '1px solid #1e3a5f' }}>
          <a
            href={videoUrl}
            target="_blank"
            rel="noopener noreferrer"
            style={{
              display: 'inline-flex', alignItems: 'center', gap: 7,
              color: '#f87171', fontWeight: 600, fontSize: 13, textDecoration: 'none',
            }}
          >
            <span style={{ fontSize: 16 }}>▶️</span>
            Watch training videos on YouTube
          </a>
        </div>
      )}
    </div>
  );
}

// ── Property search (Aspire) ──────────────────────────────────────────────────

interface PropertyHit { property_id: number; property_name: string; address: string; }

function PropertySearch({
  value, onChange,
}: {
  value: string;
  onChange: (name: string, id: number | null) => void;
}) {
  const [query,   setQuery]   = useState(value);
  const [results, setResults] = useState<PropertyHit[]>([]);
  const [open,    setOpen]    = useState(false);
  const [loading, setLoading] = useState(false);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const wrapRef  = useRef<HTMLDivElement>(null);

  // Close dropdown on outside click
  useEffect(() => {
    function handleClick(e: MouseEvent) {
      if (wrapRef.current && !wrapRef.current.contains(e.target as Node)) setOpen(false);
    }
    document.addEventListener('mousedown', handleClick);
    return () => document.removeEventListener('mousedown', handleClick);
  }, []);

  function handleInput(q: string) {
    setQuery(q);
    onChange(q, null);           // propagate raw text while typing
    setOpen(true);
    if (timerRef.current) clearTimeout(timerRef.current);
    if (q.trim().length < 2) { setResults([]); return; }
    timerRef.current = setTimeout(async () => {
      setLoading(true);
      try {
        const res = await searchFieldProperties(q.trim());
        const hits: PropertyHit[] = res.properties
          .filter(p => p.PropertyName && p.PropertyID)
          .map(p => ({
            property_id:   p.PropertyID!,
            property_name: p.PropertyName!,
            address:       '',
          }))
          // deduplicate by property_id
          .filter((p, i, arr) => arr.findIndex(x => x.property_id === p.property_id) === i)
          .slice(0, 8);
        setResults(hits);
      } catch { setResults([]); }
      finally { setLoading(false); }
    }, 320);
  }

  function pick(hit: PropertyHit) {
    setQuery(hit.property_name);
    onChange(hit.property_name, hit.property_id);
    setResults([]);
    setOpen(false);
  }

  return (
    <div ref={wrapRef} style={{ position: 'relative' }}>
      <input
        type="search"
        value={query}
        onChange={e => handleInput(e.target.value)}
        onFocus={e => { if (results.length) setOpen(true); e.currentTarget.style.borderColor = GREEN; }}
        onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
        placeholder="Search Aspire properties…"
        style={{
          width: '100%', boxSizing: 'border-box', padding: '12px 14px',
          borderRadius: 10, border: `1.5px solid ${BORDER}`,
          background: '#1e293b', color: '#f8fafc', fontSize: 16, outline: 'none',
        }}
      />
      {loading && (
        <div style={{
          position: 'absolute', right: 14, top: '50%', transform: 'translateY(-50%)',
          color: '#64748b', fontSize: 12, pointerEvents: 'none',
        }}>Searching…</div>
      )}
      {open && results.length > 0 && (
        <div style={{
          position: 'absolute', zIndex: 50, left: 0, right: 0, top: '100%', marginTop: 4,
          background: '#1e293b', borderRadius: 10, border: `1px solid ${BORDER}`,
          boxShadow: '0 8px 24px rgba(0,0,0,0.4)', overflow: 'hidden',
        }}>
          {results.map(hit => (
            <button
              key={hit.property_id}
              onMouseDown={() => pick(hit)}  // mousedown fires before blur
              style={{
                display: 'block', width: '100%', textAlign: 'left',
                padding: '11px 14px', background: 'none', border: 'none',
                cursor: 'pointer', borderBottom: `1px solid ${BORDER}`,
              }}
              onMouseEnter={e => (e.currentTarget.style.background = '#0f172a')}
              onMouseLeave={e => (e.currentTarget.style.background = 'none')}
            >
              <div style={{ color: '#f8fafc', fontWeight: 600, fontSize: 14 }}>{hit.property_name}</div>
              {hit.address && (
                <div style={{ color: '#64748b', fontSize: 12, marginTop: 2 }}>{hit.address}</div>
              )}
            </button>
          ))}
        </div>
      )}
    </div>
  );
}

// ── Property Hazard Intelligence ──────────────────────────────────────────────

const SEVERITY_COLOR: Record<string, { bg: string; text: string; label: string }> = {
  high:   { bg: '#7f1d1d', text: '#fca5a5', label: 'HIGH' },
  medium: { bg: '#78350f', text: '#fcd34d', label: 'MEDIUM' },
  low:    { bg: '#1e3a1e', text: '#86efac', label: 'LOW' },
};

function SeverityBadge({ severity }: { severity: string }) {
  const c = SEVERITY_COLOR[severity] ?? SEVERITY_COLOR.medium;
  return (
    <span style={{
      background: c.bg, color: c.text,
      fontSize: 10, fontWeight: 800, letterSpacing: '0.08em',
      padding: '2px 7px', borderRadius: 10,
    }}>{c.label}</span>
  );
}

function HazardReportForm({
  propertyId,
  propertyName,
  reportedBy,
  onDone,
  onCancel,
}: {
  propertyId:  number;
  propertyName: string;
  reportedBy:  string;
  onDone:      (h: PropertyHazard) => void;
  onCancel:    () => void;
}) {
  const [photo,        setPhoto]        = useState<File | null>(null);
  const [preview,      setPreview]      = useState<string | null>(null);
  const [description,  setDescription]  = useState('');
  const [analyzing,    setAnalyzing]    = useState(false);
  const [saving,       setSaving]       = useState(false);
  const [error,        setError]        = useState<string | null>(null);
  const [aiResult,     setAiResult]     = useState<{ severity: string; mitigation: string } | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  function handlePhoto(e: React.ChangeEvent<HTMLInputElement>) {
    const f = e.target.files?.[0] ?? null;
    setPhoto(f);
    setAiResult(null);
    if (f) {
      setPreview(URL.createObjectURL(f));
    } else {
      setPreview(null);
    }
  }

  async function analyzePhoto() {
    if (!photo || !propertyId) return;
    setAnalyzing(true);
    setError(null);
    try {
      const res = await reportPropertyHazard(propertyId, {
        property_name: propertyName,
        reported_by:   reportedBy || undefined,
        photo,
      });
      onDone(res.hazard);
    } catch (e) {
      setError((e as Error).message || 'Failed to analyze photo');
      setAnalyzing(false);
    }
  }

  async function saveManual() {
    if (!description.trim()) return;
    setSaving(true);
    setError(null);
    try {
      const res = await reportPropertyHazard(propertyId, {
        property_name: propertyName,
        reported_by:   reportedBy || undefined,
        description:   description.trim(),
        photo:         photo ?? undefined,
      });
      onDone(res.hazard);
    } catch (e) {
      setError((e as Error).message || 'Failed to save hazard');
      setSaving(false);
    }
  }

  const busy = analyzing || saving;

  return (
    <div style={{ marginTop: 12, background: '#1e293b', borderRadius: 12, padding: 16, border: '1px solid #334155' }}>
      <div style={{ color: '#f8fafc', fontWeight: 700, fontSize: 14, marginBottom: 12 }}>
        📸 Report a Hazard at {propertyName}
      </div>

      {/* Photo */}
      {preview ? (
        <div style={{ position: 'relative', marginBottom: 12 }}>
          <img src={preview} alt="Hazard" style={{ width: '100%', maxHeight: 200, objectFit: 'cover', borderRadius: 8, display: 'block' }} />
          <button
            onClick={() => { setPhoto(null); setPreview(null); setAiResult(null); }}
            style={{ position: 'absolute', top: 6, right: 6, background: 'rgba(0,0,0,0.7)', border: 'none', color: '#fff', borderRadius: '50%', width: 28, height: 28, fontSize: 14, cursor: 'pointer' }}
          >✕</button>
        </div>
      ) : (
        <button
          onClick={() => fileRef.current?.click()}
          style={{
            width: '100%', padding: '16px', borderRadius: 10,
            border: `2px dashed #334155`, background: '#0f172a',
            color: '#64748b', fontSize: 14, cursor: 'pointer',
            display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8,
            marginBottom: 12,
          }}
        >
          <span style={{ fontSize: 20 }}>📷</span>
          <span>Photo the hazard (AI will analyze)</span>
        </button>
      )}
      <input ref={fileRef} type="file" accept="image/*" capture="environment" onChange={handlePhoto} style={{ display: 'none' }} />

      {/* Manual description (shown if no photo or as supplement) */}
      <textarea
        value={description}
        onChange={e => setDescription(e.target.value)}
        placeholder="Describe the hazard… (required if no photo)"
        rows={3}
        style={{
          width: '100%', boxSizing: 'border-box', padding: '11px 14px',
          borderRadius: 10, border: `1.5px solid ${BORDER}`,
          background: '#0f172a', color: '#f8fafc', fontSize: 14,
          outline: 'none', resize: 'vertical', fontFamily: 'inherit', marginBottom: 12,
        }}
        onFocus={e => (e.currentTarget.style.borderColor = '#f59e0b')}
        onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
      />

      {error && <div style={{ color: '#fca5a5', fontSize: 13, marginBottom: 10 }}>⚠️ {error}</div>}

      <div style={{ display: 'flex', gap: 8 }}>
        {photo ? (
          <button
            onClick={analyzePhoto}
            disabled={busy}
            style={{
              flex: 1, padding: '12px', borderRadius: 10, border: 'none',
              background: busy ? '#374151' : '#f59e0b',
              color: busy ? '#6b7280' : '#000',
              fontWeight: 700, fontSize: 14, cursor: busy ? 'not-allowed' : 'pointer',
            }}
          >{analyzing ? '🤖 Analyzing…' : '🤖 Analyze Photo & Save'}</button>
        ) : (
          <button
            onClick={saveManual}
            disabled={!description.trim() || busy}
            style={{
              flex: 1, padding: '12px', borderRadius: 10, border: 'none',
              background: (!description.trim() || busy) ? '#374151' : '#f59e0b',
              color: (!description.trim() || busy) ? '#6b7280' : '#000',
              fontWeight: 700, fontSize: 14, cursor: (!description.trim() || busy) ? 'not-allowed' : 'pointer',
            }}
          >{saving ? 'Saving…' : 'Save Hazard'}</button>
        )}
        <button
          onClick={onCancel}
          disabled={busy}
          style={{
            padding: '12px 20px', borderRadius: 10, border: `1px solid #334155`,
            background: 'none', color: '#64748b', fontSize: 14, cursor: 'pointer',
          }}
        >Cancel</button>
      </div>
    </div>
  );
}

function PropertyHazardBanner({
  propertyId,
  propertyName,
  presenterName,
}: {
  propertyId:   number;
  propertyName: string;
  presenterName: string;
}) {
  const [hazards,     setHazards]     = useState<PropertyHazard[]>([]);
  const [loading,     setLoading]     = useState(true);
  const [showReport,  setShowReport]  = useState(false);
  const [dismissing,  setDismissing]  = useState<number | null>(null);

  useEffect(() => {
    setLoading(true);
    getPropertyHazards(propertyId)
      .then(setHazards)
      .catch(() => setHazards([]))
      .finally(() => setLoading(false));
  }, [propertyId]);

  async function dismiss(hazardId: number) {
    setDismissing(hazardId);
    try {
      await dismissPropertyHazard(propertyId, hazardId);
      setHazards(prev => prev.filter(h => h.id !== hazardId));
    } catch { /* ignore */ }
    setDismissing(null);
  }

  function onHazardReported(h: PropertyHazard) {
    setHazards(prev => [h, ...prev]);
    setShowReport(false);
  }

  if (loading) {
    return (
      <div style={{ marginTop: 10, color: '#475569', fontSize: 12, padding: '8px 0' }}>
        Checking property hazards…
      </div>
    );
  }

  return (
    <div style={{ marginTop: 12 }}>
      {/* Existing hazards */}
      {hazards.length > 0 && (
        <div style={{
          borderRadius: 12, border: '1px solid #7f1d1d',
          background: 'rgba(127,29,29,0.15)', overflow: 'hidden', marginBottom: 10,
        }}>
          <div style={{
            padding: '10px 14px', background: 'rgba(127,29,29,0.4)',
            display: 'flex', alignItems: 'center', gap: 8,
          }}>
            <span style={{ fontSize: 16 }}>⚠️</span>
            <span style={{ color: '#fca5a5', fontWeight: 700, fontSize: 13 }}>
              {hazards.length} Known Hazard{hazards.length !== 1 ? 's' : ''} — {propertyName}
            </span>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 0 }}>
            {hazards.map((h, i) => (
              <div key={h.id} style={{
                padding: '10px 14px',
                borderTop: i > 0 ? '1px solid rgba(127,29,29,0.3)' : undefined,
              }}>
                <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: 8 }}>
                  <div style={{ flex: 1 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 5 }}>
                      <SeverityBadge severity={h.severity} />
                      {h.ai_generated && (
                        <span style={{ fontSize: 10, color: '#93c5fd' }}>🤖 AI</span>
                      )}
                    </div>
                    <div style={{ color: '#f1f5f9', fontSize: 13, lineHeight: 1.5 }}>{h.hazard_description}</div>
                    {h.mitigation && (
                      <div style={{ color: '#94a3b8', fontSize: 12, marginTop: 5, lineHeight: 1.4 }}>
                        <span style={{ fontWeight: 600 }}>Mitigation: </span>{h.mitigation}
                      </div>
                    )}
                    <div style={{ color: '#475569', fontSize: 11, marginTop: 4 }}>
                      {h.reported_by ? `Reported by ${h.reported_by} · ` : ''}{h.reported_date}
                    </div>
                  </div>
                  <button
                    onClick={() => dismiss(h.id)}
                    disabled={dismissing === h.id}
                    title="Dismiss hazard"
                    style={{
                      background: 'none', border: 'none', color: '#475569',
                      fontSize: 14, cursor: 'pointer', padding: '2px 6px', flexShrink: 0,
                    }}
                  >{dismissing === h.id ? '…' : '✕'}</button>
                </div>
                {h.photo_url && (
                  <img
                    src={h.photo_url}
                    alt="Hazard"
                    style={{ marginTop: 8, width: '100%', maxHeight: 140, objectFit: 'cover', borderRadius: 6, display: 'block' }}
                  />
                )}
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Report hazard button / form */}
      {showReport ? (
        <HazardReportForm
          propertyId={propertyId}
          propertyName={propertyName}
          reportedBy={presenterName}
          onDone={onHazardReported}
          onCancel={() => setShowReport(false)}
        />
      ) : (
        <button
          onClick={() => setShowReport(true)}
          style={{
            width: '100%', padding: '11px 16px', borderRadius: 10,
            border: '1px dashed #334155', background: 'none',
            color: '#64748b', fontSize: 13, cursor: 'pointer',
            display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 8,
          }}
        >
          <span>📸</span>
          <span>Report a Hazard at this Property</span>
        </button>
      )}
    </div>
  );
}

// ── Step 2: Topic, Date, Notes & Photo ────────────────────────────────────────

function StepTalkInfo({
  talkDate, setTalkDate,
  topic, setTopic,
  notes, setNotes,
  siteNotes, setSiteNotes,
  photo, setPhoto,
  onBack, onNext,
}: {
  talkDate: string;   setTalkDate:   (v: string) => void;
  topic: string;      setTopic:      (v: string) => void;
  notes: string;      setNotes:      (v: string) => void;
  siteNotes: string;  setSiteNotes:  (v: string) => void;
  photo: File | null; setPhoto:      (f: File | null) => void;
  onBack: () => void; onNext: () => void;
}) {
  const [customTopic,  setCustomTopic]  = useState(!PRESET_TOPICS.includes(topic) && topic !== '');
  const [photoPreview, setPhotoPreview] = useState<string | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  function pickTopic(t: string) { setTopic(t); setCustomTopic(false); }
  function switchToCustom() { setTopic(''); setCustomTopic(true); }

  const handlePhotoChange = useCallback((e: React.ChangeEvent<HTMLInputElement>) => {
    const f = e.target.files?.[0] ?? null;
    setPhoto(f);
    if (f) {
      const url = URL.createObjectURL(f);
      setPhotoPreview(url);
    } else {
      setPhotoPreview(null);
    }
  }, [setPhoto]);

  function removePhoto() {
    setPhoto(null);
    setPhotoPreview(null);
    if (fileRef.current) fileRef.current.value = '';
  }

  const canProceed = talkDate && topic.trim();

  return (
    <div>
      <StepHeader step={2} label="Talk Details" />
      <div style={{ padding: '16px 20px' }}>

        {/* Date */}
        <div style={{ marginBottom: 20 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 6 }}>
            Date<span style={{ color: '#ef4444', marginLeft: 3 }}>*</span>
          </label>
          <input
            type="date"
            value={talkDate}
            max={todayStr()}
            onChange={e => setTalkDate(e.target.value)}
            style={{
              width: '100%', boxSizing: 'border-box', padding: '12px 14px',
              borderRadius: 10, border: `1.5px solid ${BORDER}`,
              background: '#1e293b', color: '#f8fafc', fontSize: 16, outline: 'none',
              colorScheme: 'dark',
            }}
            onFocus={e => (e.currentTarget.style.borderColor = GREEN)}
            onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
          />
          {talkDate && (
            <div style={{ marginTop: 5, fontSize: 12, color: '#22c55e', fontWeight: 600 }}>
              📅 {fmtDate(talkDate)}
            </div>
          )}
        </div>

        {/* Topic chips */}
        <div style={{ marginBottom: 20 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 8 }}>
            Topic<span style={{ color: '#ef4444', marginLeft: 3 }}>*</span>
          </label>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, marginBottom: 10 }}>
            {PRESET_TOPICS.map(t => {
              const active = topic === t && !customTopic;
              return (
                <button
                  key={t}
                  onClick={() => pickTopic(t)}
                  style={{
                    padding: '8px 14px', borderRadius: 20, fontSize: 13, fontWeight: 600,
                    cursor: 'pointer', border: `1.5px solid ${active ? GREEN : BORDER}`,
                    background: active ? '#14532d' : '#1e293b',
                    color: active ? '#fff' : '#94a3b8',
                  }}
                >{t}</button>
              );
            })}
            <button
              onClick={switchToCustom}
              style={{
                padding: '8px 14px', borderRadius: 20, fontSize: 13, fontWeight: 600,
                cursor: 'pointer', border: `1.5px solid ${customTopic ? '#f59e0b' : BORDER}`,
                background: customTopic ? '#78350f' : '#1e293b',
                color: customTopic ? '#fff' : '#94a3b8',
              }}
            >✏️ Other…</button>
          </div>
          {customTopic && (
            <input
              type="text"
              value={topic}
              onChange={e => setTopic(e.target.value)}
              placeholder="Describe the safety topic…"
              autoFocus
              style={{
                width: '100%', boxSizing: 'border-box', padding: '12px 14px',
                borderRadius: 10, border: `1.5px solid ${GREEN}`,
                background: '#1e293b', color: '#f8fafc', fontSize: 16, outline: 'none',
              }}
            />
          )}

          {/* AI talking points — shown for preset topics AND custom "Other" topics */}
          {topic.trim() && <TopicTips topic={topic} />}
        </div>

        {/* Notes */}
        <div style={{ marginBottom: 20 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 6 }}>
            Key points / notes <span style={{ color: '#475569', fontWeight: 400 }}>(optional)</span>
          </label>
          <textarea
            value={notes}
            onChange={e => setNotes(e.target.value)}
            placeholder="e.g. Reviewed PPE checklist, discussed hydration schedule…"
            rows={4}
            style={{
              width: '100%', boxSizing: 'border-box', padding: '12px 14px',
              borderRadius: 10, border: `1.5px solid ${BORDER}`,
              background: '#1e293b', color: '#f8fafc', fontSize: 15,
              outline: 'none', resize: 'vertical', fontFamily: 'inherit',
            }}
            onFocus={e => (e.currentTarget.style.borderColor = GREEN)}
            onBlur={e  => (e.currentTarget.style.borderColor = BORDER)}
          />
        </div>

        {/* Site Specific Notes */}
        <div style={{ marginBottom: 20 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 6 }}>
            Site specific notes <span style={{ color: '#475569', fontWeight: 400 }}>(optional)</span>
          </label>
          <div style={{ fontSize: 11, color: '#475569', marginBottom: 8, lineHeight: 1.5 }}>
            Hazards, access instructions, environmental conditions, or anything unique to this site.
          </div>
          <textarea
            value={siteNotes}
            onChange={e => setSiteNotes(e.target.value)}
            placeholder="e.g. Steep slope on north side — fall arrest required. Gate code 1234. Bees nest near back fence."
            rows={4}
            style={{
              width: '100%', boxSizing: 'border-box', padding: '12px 14px',
              borderRadius: 10, border: `1.5px solid #334155`,
              background: '#0f2233', color: '#f8fafc', fontSize: 15,
              outline: 'none', resize: 'vertical', fontFamily: 'inherit',
            }}
            onFocus={e => (e.currentTarget.style.borderColor = '#3b82f6')}
            onBlur={e  => (e.currentTarget.style.borderColor = '#334155')}
          />
        </div>

        {/* Group photo */}
        <div style={{ marginBottom: 24 }}>
          <label style={{ display: 'block', fontSize: 12, fontWeight: 600, color: '#94a3b8', marginBottom: 8 }}>
            Group photo <span style={{ color: '#475569', fontWeight: 400 }}>(optional)</span>
          </label>

          {photoPreview ? (
            <div style={{ position: 'relative', borderRadius: 12, overflow: 'hidden', marginBottom: 8 }}>
              <img
                src={photoPreview}
                alt="Group photo preview"
                style={{ width: '100%', maxHeight: 260, objectFit: 'cover', display: 'block', borderRadius: 12 }}
              />
              <button
                onClick={removePhoto}
                style={{
                  position: 'absolute', top: 8, right: 8,
                  background: 'rgba(0,0,0,0.7)', border: 'none', color: '#fff',
                  borderRadius: '50%', width: 32, height: 32, fontSize: 16,
                  cursor: 'pointer', display: 'flex', alignItems: 'center', justifyContent: 'center',
                }}
              >✕</button>
            </div>
          ) : (
            <button
              onClick={() => fileRef.current?.click()}
              style={{
                width: '100%', padding: '20px', borderRadius: 12,
                border: `2px dashed ${BORDER}`, background: '#1e293b',
                color: '#64748b', fontSize: 15, cursor: 'pointer',
                display: 'flex', alignItems: 'center', justifyContent: 'center', gap: 10,
              }}
            >
              <span style={{ fontSize: 24 }}>📷</span>
              <span>Take or choose a photo</span>
            </button>
          )}

          <input
            ref={fileRef}
            type="file"
            accept="image/*"
            capture="environment"
            onChange={handlePhotoChange}
            style={{ display: 'none' }}
          />
        </div>

        <BackBtn onClick={onBack} />
        <NextBtn onClick={onNext} disabled={!canProceed} label="Review →" />
      </div>
    </div>
  );
}

// ── Step 3: Review & Submit ───────────────────────────────────────────────────

function StepReview({
  talkDate, topic, presenterName, jobSite, notes, siteNotes, attendees, photo,
  onBack, onSubmit, submitting,
}: {
  talkDate: string; topic: string; presenterName: string;
  jobSite: string; notes: string; siteNotes: string; attendees: string[];
  photo: File | null;
  onBack: () => void; onSubmit: () => void; submitting: boolean;
}) {
  const photoPreview = photo ? URL.createObjectURL(photo) : null;

  function Row({ label, value }: { label: string; value: string }) {
    if (!value) return null;
    return (
      <div style={{ display: 'flex', gap: 12, padding: '10px 0', borderBottom: '1px solid #1e293b' }}>
        <span style={{ width: 110, fontSize: 12, color: '#64748b', flexShrink: 0, paddingTop: 1 }}>{label}</span>
        <span style={{ fontSize: 14, color: '#f1f5f9', flex: 1 }}>{value}</span>
      </div>
    );
  }

  return (
    <div>
      <StepHeader step={3} label="Review & Submit" />
      <div style={{ padding: '16px 20px' }}>

        <div style={{ background: '#1e293b', borderRadius: 12, padding: '4px 16px', marginBottom: 20 }}>
          <Row label="Date"       value={fmtDate(talkDate)} />
          <Row label="Topic"      value={topic} />
          <Row label="Presenter"  value={presenterName} />
          <Row label="Crew/Site"  value={jobSite} />
          <Row label="Key Points"  value={notes} />
          <Row label="Site Notes"  value={siteNotes} />
          <div style={{ padding: '12px 0', borderBottom: '1px solid #1e293b' }}>
            <div style={{ fontSize: 12, color: '#64748b', marginBottom: 8 }}>
              Attendees ({attendees.length})
            </div>
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
              {attendees.map((name, i) => (
                <span key={i} style={{
                  background: '#0f172a', color: '#94a3b8', fontSize: 13,
                  padding: '4px 10px', borderRadius: 20, border: '1px solid #334155',
                }}>
                  👤 {name}
                </span>
              ))}
            </div>
          </div>
          {photo && (
            <div style={{ padding: '12px 0' }}>
              <div style={{ fontSize: 12, color: '#64748b', marginBottom: 6 }}>Group photo</div>
              <img
                src={photoPreview!}
                alt="Group photo"
                style={{ width: '100%', maxHeight: 200, objectFit: 'cover', borderRadius: 8, display: 'block' }}
              />
            </div>
          )}
        </div>

        <BackBtn onClick={onBack} />
        <NextBtn
          onClick={onSubmit}
          disabled={submitting}
          label={submitting ? 'Submitting…' : '✓ Submit Safety Talk'}
        />
      </div>
    </div>
  );
}

// ── Step 4: Success ───────────────────────────────────────────────────────────

const CELEBRATIONS = [
  {
    emoji: '🤜💥',
    heading: 'FIST PUMP!',
    sub: 'Safety squad showing up!',
    animation: 'fistpump',
    bg: 'linear-gradient(135deg,#1e293b,#0f172a)',
    accent: '#f59e0b',
  },
  {
    emoji: '🦺⭐',
    heading: 'SAFETY STAR!',
    sub: 'The crew is protected. Legend.',
    animation: 'spin',
    bg: 'linear-gradient(135deg,#1e3a1e,#0f172a)',
    accent: '#22c55e',
  },
  {
    emoji: '🎉🏆',
    heading: 'SAFETY CHAMP!',
    sub: 'Trophy-worthy talk right there.',
    animation: 'bounce',
    bg: 'linear-gradient(135deg,#1e1e3a,#0f172a)',
    accent: '#818cf8',
  },
  {
    emoji: '🦅🔥',
    heading: 'EAGLE SCOUT MODE',
    sub: 'Keeping it sharp out there.',
    animation: 'shake',
    bg: 'linear-gradient(135deg,#2d1e0f,#0f172a)',
    accent: '#f97316',
  },
  {
    emoji: '🪖💪',
    heading: 'HARD HAT HERO!',
    sub: 'Geared up and ready to go.',
    animation: 'fistpump',
    bg: 'linear-gradient(135deg,#1e2a2a,#0f172a)',
    accent: '#06b6d4',
  },
  {
    emoji: '🚨🎊',
    heading: 'SAFETY ALARM!',
    sub: '(The good kind.) Team is locked in.',
    animation: 'bounce',
    bg: 'linear-gradient(135deg,#2d0f0f,#0f172a)',
    accent: '#ef4444',
  },
];

const celebrationCss = `
@keyframes fistpump {
  0%   { transform: translateY(0) rotate(0deg); }
  20%  { transform: translateY(-30px) rotate(-10deg); }
  40%  { transform: translateY(-50px) rotate(10deg); }
  60%  { transform: translateY(-30px) rotate(-10deg); }
  80%  { transform: translateY(-10px) rotate(5deg); }
  100% { transform: translateY(0) rotate(0deg); }
}
@keyframes bounce {
  0%,100% { transform: translateY(0) scale(1); }
  30%     { transform: translateY(-40px) scale(1.2); }
  60%     { transform: translateY(-20px) scale(1.05); }
}
@keyframes spin {
  0%   { transform: rotate(0deg) scale(0.5); opacity:0; }
  50%  { transform: rotate(360deg) scale(1.3); opacity:1; }
  100% { transform: rotate(720deg) scale(1); opacity:1; }
}
@keyframes shake {
  0%,100% { transform: translateX(0) rotate(0deg); }
  15%     { transform: translateX(-12px) rotate(-8deg); }
  30%     { transform: translateX(12px) rotate(8deg); }
  45%     { transform: translateX(-8px) rotate(-5deg); }
  60%     { transform: translateX(8px) rotate(5deg); }
  75%     { transform: translateX(-4px) rotate(-2deg); }
}
@keyframes confetti {
  0%   { transform: translateY(-20px) rotate(0deg); opacity:1; }
  100% { transform: translateY(120px) rotate(720deg); opacity:0; }
}
@keyframes fadeSlideUp {
  from { opacity:0; transform:translateY(20px); }
  to   { opacity:1; transform:translateY(0); }
}
`;

function Confetti({ accent }: { accent: string }) {
  const pieces = Array.from({ length: 18 }, (_, i) => i);
  const colours = [accent, '#fff', '#f59e0b', '#22c55e', '#818cf8', '#f97316'];
  return (
    <div style={{ position: 'absolute', top: 0, left: 0, right: 0, height: 140, overflow: 'hidden', pointerEvents: 'none' }}>
      {pieces.map(i => (
        <div key={i} style={{
          position: 'absolute',
          left: `${(i / pieces.length) * 100}%`,
          top: -10,
          width: i % 3 === 0 ? 10 : 6,
          height: i % 3 === 0 ? 10 : 14,
          borderRadius: i % 2 === 0 ? '50%' : 2,
          background: colours[i % colours.length],
          animation: `confetti ${0.8 + (i % 5) * 0.2}s ease-in ${(i % 7) * 0.1}s both`,
        }} />
      ))}
    </div>
  );
}

function StepSuccess({ topic, attendeeCount, onAnother }: {
  topic: string; attendeeCount: number; onAnother: () => void;
}) {
  const cel = useRef(CELEBRATIONS[Math.floor(Math.random() * CELEBRATIONS.length)]).current;
  return (
    <div style={{ textAlign: 'center', padding: '52px 28px 40px', position: 'relative', background: cel.bg, minHeight: 340, borderRadius: 16 }}>
      <style>{celebrationCss}</style>
      <Confetti accent={cel.accent} />

      <div style={{
        fontSize: 72, marginBottom: 12,
        display: 'inline-block',
        animation: `${cel.animation} 0.8s ease-out both`,
      }}>
        {cel.emoji}
      </div>

      <h2 style={{
        color: cel.accent, margin: '0 0 6px', fontSize: 26, fontWeight: 900,
        letterSpacing: 1, animation: 'fadeSlideUp 0.5s 0.3s both',
      }}>
        {cel.heading}
      </h2>

      <p style={{ color: '#cbd5e1', margin: '0 0 4px', fontSize: 15, animation: 'fadeSlideUp 0.5s 0.45s both' }}>
        {cel.sub}
      </p>
      <p style={{ color: '#94a3b8', margin: '0 0 6px', fontSize: 14, animation: 'fadeSlideUp 0.5s 0.5s both' }}>
        {topic}
      </p>
      <p style={{ color: '#64748b', margin: '0 0 36px', fontSize: 13, animation: 'fadeSlideUp 0.5s 0.55s both' }}>
        👥 {attendeeCount} attendee{attendeeCount !== 1 ? 's' : ''} logged
      </p>

      <button
        onClick={onAnother}
        style={{
          padding: '14px 32px', borderRadius: 12, border: 'none',
          background: cel.accent, color: '#fff', fontSize: 15, fontWeight: 700, cursor: 'pointer',
          animation: 'fadeSlideUp 0.5s 0.65s both',
        }}
      >+ New Safety Talk</button>
    </div>
  );
}

// ── Main page ─────────────────────────────────────────────────────────────────

export default function FieldSafetyTalk() {
  const [step, setStep] = useState<Step>(1);

  const [presenterName, setPresenterName] = useState(() => {
    try { return JSON.parse(localStorage.getItem('ap_user') || '{}').name || ''; } catch { return ''; }
  });
  const [attendees,  setAttendees]  = useState<string[]>([]);
  const [talkDate,    setTalkDate]    = useState(todayStr());
  const [topic,       setTopic]       = useState('');
  const [jobSite,     setJobSite]     = useState('');
  const [propertyId,  setPropertyId]  = useState<number | null>(null);
  const [notes,       setNotes]       = useState('');
  const [siteNotes,   setSiteNotes]   = useState('');
  const [photo,       setPhoto]       = useState<File | null>(null);

  const [submitting,   setSubmitting]   = useState(false);
  const [submitError,  setSubmitError]  = useState<string | null>(null);
  const [lastTalkInfo, setLastTalkInfo] = useState<{ topic: string; count: number } | null>(null);

  function reset() {
    setStep(1); setAttendees([]); setTalkDate(todayStr()); setTopic('');
    setJobSite(''); setPropertyId(null); setNotes(''); setSiteNotes(''); setPhoto(null);
    setSubmitError(null); setLastTalkInfo(null);
  }

  async function handleSubmit() {
    setSubmitting(true);
    setSubmitError(null);
    try {
      // Combine key points and site-specific notes into a single notes field
      const noteParts = [
        notes.trim(),
        siteNotes.trim() ? `Site Specific Notes:\n${siteNotes.trim()}` : '',
      ].filter(Boolean);
      const combinedNotes = noteParts.join('\n\n') || undefined;

      await createSafetyTalk({
        talk_date:      talkDate,
        topic:          topic.trim(),
        presenter_name: presenterName.trim(),
        job_site:       jobSite.trim() || undefined,
        notes:          combinedNotes,
        attendees,
        photo:          photo ?? undefined,
      });
      setLastTalkInfo({ topic: topic.trim(), count: attendees.length });
      setStep(4);
    } catch (e) {
      setSubmitError((e as Error).message || 'Submission failed');
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div style={{
      minHeight: '100vh',
      background: DARK,
      fontFamily: '"Carlito", Calibri, system-ui, -apple-system, "Segoe UI", sans-serif',
      maxWidth: 480, margin: '0 auto',
    }}>
      {/* Header */}
      <div style={{
        background: '#0a0f1c', padding: '16px 20px',
        borderBottom: '1px solid #1e293b',
        display: 'flex', alignItems: 'center', gap: 12,
      }}>
        <a href="/crew" style={{ display: 'flex', alignItems: 'center', textDecoration: 'none', flexShrink: 0 }} title="Home">
          <img src="/darios-logo.png" alt="Darios" style={{ height: 28, objectFit: 'contain', filter: 'brightness(0) invert(1)' }} />
        </a>
        <div>
          <div style={{ color: '#fff', fontWeight: 800, fontSize: 16 }}>Safety Talk</div>
          <div style={{ color: '#64748b', fontSize: 11 }}>Darios Landscaping</div>
        </div>
        {step < 4 && (
          <div style={{ marginLeft: 'auto', display: 'flex', gap: 4 }}>
            {[1, 2, 3].map(s => (
              <div key={s} style={{
                width: s === step ? 20 : 6, height: 6, borderRadius: 3,
                background: s <= step ? GREEN : '#1e293b',
                transition: 'all 0.2s',
              }} />
            ))}
          </div>
        )}
      </div>

      {/* Error banner */}
      {submitError && (
        <div style={{ background: '#7f1d1d', padding: '12px 20px', fontSize: 13, color: '#fca5a5' }}>
          ⚠️ {submitError}
        </div>
      )}

      {step === 1 && (
        <StepAttendees
          attendees={attendees}         setAttendees={setAttendees}
          presenterName={presenterName} setPresenterName={setPresenterName}
          jobSite={jobSite}             setJobSite={setJobSite}
          propertyId={propertyId}       setPropertyId={setPropertyId}
          onNext={() => setStep(2)}
        />
      )}

      {step === 2 && (
        <StepTalkInfo
          talkDate={talkDate}     setTalkDate={setTalkDate}
          topic={topic}           setTopic={setTopic}
          notes={notes}           setNotes={setNotes}
          siteNotes={siteNotes}   setSiteNotes={setSiteNotes}
          photo={photo}           setPhoto={setPhoto}
          onBack={() => setStep(1)}
          onNext={() => setStep(3)}
        />
      )}

      {step === 3 && (
        <StepReview
          talkDate={talkDate} topic={topic}
          presenterName={presenterName} jobSite={jobSite}
          notes={notes} siteNotes={siteNotes} attendees={attendees} photo={photo}
          onBack={() => setStep(2)}
          onSubmit={handleSubmit}
          submitting={submitting}
        />
      )}

      {step === 4 && lastTalkInfo && (
        <StepSuccess
          topic={lastTalkInfo.topic}
          attendeeCount={lastTalkInfo.count}
          onAnother={reset}
        />
      )}
    </div>
  );
}
