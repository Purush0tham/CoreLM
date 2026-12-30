import type { ReactNode } from "react";

export function Stat({ label, value, unit, hint }: { label: string; value: ReactNode; unit?: string; hint?: string }) {
  return (
    <div className="card p-4">
      <div className="label">{label}</div>
      <div className="num mt-1 text-2xl font-semibold">
        {value}
        {unit && <span className="ml-1 text-sm font-normal text-mute">{unit}</span>}
      </div>
      {hint && <div className="mt-1 text-xs text-mute">{hint}</div>}
    </div>
  );
}

const LEVEL_STYLE: Record<string, string> = {
  full: "bg-ok/15 text-ok",
  lite: "bg-warn/15 text-warn",
  shed: "bg-bad/15 text-bad",
};

export function LevelBadge({ level }: { level: string }) {
  return (
    <span className={`rounded-full px-2.5 py-0.5 text-xs font-semibold ${LEVEL_STYLE[level] ?? "bg-line text-mute"}`}>
      {level}
    </span>
  );
}

export function Dot({ state }: { state: string }) {
  const c = state === "up" ? "bg-ok" : state === "booting" ? "bg-warn animate-pulse" : state === "dead" ? "bg-bad" : "bg-line";
  return <span className={`inline-block h-2 w-2 rounded-full ${c}`} />;
}

/** Minimal SVG line chart; nulls break the line. */
export function Spark({ values, height = 56, max }: { values: (number | null)[]; height?: number; max?: number }) {
  const w = 300;
  const nums = values.filter((v): v is number => v !== null);
  const top = max ?? Math.max(1, ...nums) * 1.15;
  const step = values.length > 1 ? w / (values.length - 1) : w;
  let d = "";
  values.forEach((v, i) => {
    if (v === null) return;
    const x = i * step;
    const y = height - (v / top) * height;
    d += `${d && values[i - 1] !== null ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)} `;
  });
  return (
    <svg viewBox={`0 0 ${w} ${height}`} preserveAspectRatio="none" className="h-14 w-full">
      <path d={d} fill="none" stroke="rgb(var(--accent))" strokeWidth="2" vectorEffect="non-scaling-stroke" />
    </svg>
  );
}
