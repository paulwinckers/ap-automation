/**
 * Snow — a tasteful falling-snow overlay. Pure CSS (no deps), fixed full-screen,
 * click-through (pointer-events:none), and silenced for anyone who prefers reduced
 * motion. Decorative only (aria-hidden). Render it anywhere; it covers the viewport.
 *
 * Seasonal by default: isSnowSeason() is true Nov–Mar, so callers can show it only
 * in winter — fitting for a snow-removal crew.
 */
import { useMemo } from 'react';

export function isSnowSeason(d: Date = new Date()): boolean {
  const m = d.getMonth(); // 0=Jan … 11=Dec
  return m === 10 || m === 11 || m === 0 || m === 1 || m === 2; // Nov–Mar
}

const SNOW_CSS = `
@keyframes darios-snow-fall {
  0%   { transform: translate3d(0, -12vh, 0) rotate(0deg); }
  100% { transform: translate3d(var(--drift, 0px), 112vh, 0) rotate(360deg); }
}
.darios-snowflake {
  position: absolute; top: 0;
  background: #fff; border-radius: 50%;
  box-shadow: 0 0 6px rgba(255,255,255,0.55);
  animation-name: darios-snow-fall;
  animation-timing-function: linear;
  animation-iteration-count: infinite;
  will-change: transform;
}
@media (prefers-reduced-motion: reduce) { .darios-snowflake { display: none; } }
`;

export default function Snow({ count = 45 }: { count?: number }) {
  // Build the flakes once per mount (stable positions, varied size/speed/drift).
  const flakes = useMemo(() => Array.from({ length: count }, (_, i) => ({
    i,
    left: Math.random() * 100,                 // vw
    size: 4 + Math.random() * 9,               // px
    dur: 7 + Math.random() * 10,               // s to fall
    delay: -Math.random() * 18,                // s (negative → sky already full)
    drift: `${(Math.random() * 2 - 1) * 48}px`,// horizontal sway
    opacity: 0.35 + Math.random() * 0.5,
  })), [count]);

  return (
    <div aria-hidden="true" style={{
      position: 'fixed', inset: 0, overflow: 'hidden',
      pointerEvents: 'none', zIndex: 60,
    }}>
      <style>{SNOW_CSS}</style>
      {flakes.map(f => (
        <span key={f.i} className="darios-snowflake" style={{
          left: `${f.left}vw`,
          width: f.size, height: f.size,
          opacity: f.opacity,
          animationDuration: `${f.dur}s`,
          animationDelay: `${f.delay}s`,
          // custom property consumed by the keyframe
          ...( { '--drift': f.drift } as React.CSSProperties ),
        }} />
      ))}
    </div>
  );
}
