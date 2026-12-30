import { useEffect, useState } from "react";
import { Users } from "lucide-react";
import { call, fmt, subscribe, type Json } from "../lib/api";
import { Dot, LevelBadge, Spark, Stat } from "../components/bits";

export default function Monitor() {
  const [series, setSeries] = useState<Json[]>([]);
  const [journal, setJournal] = useState<Json[]>([]);
  const [load, setLoad] = useState<Json>({ running: false });
  const [users, setUsers] = useState(8);
  const last = series[series.length - 1];

  useEffect(() => {
    call<Json[]>("/api/journal?limit=80").then(setJournal);
    call("/api/load").then(setLoad);
    const t = setInterval(() => call("/api/load").then(setLoad).catch(() => {}), 3000);
    const off = subscribe((ch, d) => {
      if (ch === "hello") setSeries(d.history || []);
      if (ch === "tick") setSeries((s) => [...s.slice(-179), d]);
      if (ch === "journal") setJournal((j) => [d, ...j].slice(0, 120));
    });
    return () => {
      off();
      clearInterval(t);
    };
  }, []);

  const pick = (k: string) => series.map((p) => (p[k] ?? null) as number | null);

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-4 sm:p-6">
      <section className="flex flex-wrap items-center gap-3">
        <h2 className="mr-auto text-lg font-semibold">
          Live {last && <LevelBadge level={last.level} />}
          {last && <span className="num ml-2 text-sm font-normal text-mute">pressure {fmt(last.pressure, 2)}</span>}
        </h2>
        <input
          type="number"
          min={1}
          max={32}
          value={users}
          onChange={(e) => setUsers(+e.target.value)}
          className="btn-ghost w-20"
          aria-label="Synthetic users"
        />
        {load.running ? (
          <button className="btn-ghost" onClick={() => call("/api/load", { method: "DELETE" }).then(setLoad)}>
            Stop load ({load.seconds_left}s, {load.answers} answers)
          </button>
        ) : (
          <button className="btn-primary" onClick={() => call("/api/load", { method: "POST", json: { users, seconds: 120 } }).then(setLoad)}>
            <Users size={15} /> Simulate users
          </button>
        )}
      </section>

      <section className="grid gap-3 sm:grid-cols-4">
        <Stat label="Active streams" value={last?.streams ?? "–"} hint={`${last?.waiting ?? 0} waiting`} />
        <Stat label="p90 first token" value={fmt(last?.ttft_p90, 2)} unit="s" />
        <Stat label="Median speed / stream" value={fmt(last?.tps_median)} unit="tok/s" />
        <Stat label="CPU / RAM" value={`${fmt(last?.cpu, 0)}%`} hint={`${fmt(last?.ram_used_gb)} of ${fmt(last?.ram_total_gb)} GB`} />
      </section>

      <section className="grid gap-3 md:grid-cols-3">
        {[
          ["CPU %", "cpu", 100],
          ["Median tok/s per stream", "tps_median", undefined],
          ["p90 first token (s)", "ttft_p90", undefined],
        ].map(([label, key, max]) => (
          <div key={key as string} className="card p-4">
            <div className="label mb-2">{label}</div>
            <Spark values={pick(key as string)} max={max as number | undefined} />
          </div>
        ))}
      </section>

      <section className="grid gap-3 md:grid-cols-2">
        <div className="card p-4">
          <div className="label mb-3">Engines</div>
          {last &&
            Object.entries(last.engines as Json).map(([role, e]: [string, any]) => (
              <div key={role} className="flex items-center gap-2 py-1 text-sm">
                <Dot state={e.state} /> <span className="w-16 font-medium">{role}</span>
                <span className="flex-1 truncate text-mute">{e.label || "off"}</span>
                <span className="num text-mute">{e.rss_gb ? `${e.rss_gb} GB` : ""}</span>
              </div>
            ))}
        </div>
        <div className="card max-h-80 overflow-y-auto p-4">
          <div className="label mb-3">Decisions and events</div>
          {journal.map((j, i) => (
            <div key={i} className="border-b border-line/50 py-1.5 text-sm">
              <span className="num mr-2 text-xs text-mute">{new Date(j.at * 1000).toLocaleTimeString()}</span>
              <span className="mr-2 text-xs font-medium text-accent">{j.kind}</span>
              {j.text}
            </div>
          ))}
        </div>
      </section>
    </div>
  );
}
