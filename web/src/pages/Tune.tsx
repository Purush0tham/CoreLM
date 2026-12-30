import { useEffect, useState } from "react";
import { Play, Rocket, Square, Zap } from "lucide-react";
import { call, fmt, subscribe, type Json } from "../lib/api";
import { Stat } from "../components/bits";

export default function Tune() {
  const [hw, setHw] = useState<Json | null>(null);
  const [models, setModels] = useState<Json[]>([]);
  const [prog, setProg] = useState<Json>({ state: "idle" });
  const [report, setReport] = useState<Json | null>(null);
  const [plan, setPlan] = useState<Json | null>(null);
  const [err, setErr] = useState("");
  const [depth, setDepth] = useState("quick");

  const refresh = () => {
    call("/api/tune/report").then(setReport).catch(() => setReport(null));
    call("/api/status").then((s) => {
      setProg(s.tuning);
      setPlan(s.plan);
    });
  };

  useEffect(() => {
    call("/api/hardware").then(setHw);
    call<Json[]>("/api/models").then(setModels);
    refresh();
    return subscribe((ch, d) => {
      if (ch === "tune") {
        setProg({ ...d });
        if (d.state === "done") refresh();
      }
    });
  }, []);

  const act = (fn: () => Promise<unknown>) => async () => {
    setErr("");
    try {
      await fn();
      refresh();
    } catch (e: any) {
      setErr(e.message);
    }
  };

  const running = prog.state === "running";
  const choice = report?.choice;
  const cap = report?.capacity;

  return (
    <div className="mx-auto max-w-6xl space-y-6 p-4 sm:p-6">
      <section className="grid gap-3 sm:grid-cols-4">
        <Stat label="Processor" value={hw ? `${hw.physical_cores}C / ${hw.logical_cores}T` : "…"} hint={hw?.cpu} />
        <Stat label="RAM for models" value={fmt(hw?.ram_budget_gb)} unit="GB" hint={`of ${fmt(hw?.ram_total_gb)} GB total`} />
        <Stat label="Vector units" value={hw?.simd?.slice(0, 2).join(", ") || "–"} hint={`tier: ${hw?.tier ?? "–"}`} />
        <Stat label="Models on disk" value={models.length} hint={[...new Set(models.map((m) => m.family))].join(", ")} />
      </section>

      <section className="card p-5">
        <div className="flex flex-wrap items-center gap-3">
          <div className="mr-auto">
            <h2 className="text-lg font-semibold">Auto-tune this machine</h2>
            <p className="text-sm text-mute">
              Benchmarks every model and quantisation, sweeps threads and batch size, checks accuracy against the 8-bit file,
              then measures how many concurrent users it can serve.
            </p>
          </div>
          <select className="btn-ghost" value={depth} onChange={(e) => setDepth(e.target.value)} disabled={running}>
            <option value="quick">Quick (~10–20 min)</option>
            <option value="full">Full (1–3 h)</option>
          </select>
          {running ? (
            <button className="btn-ghost" onClick={act(() => call("/api/tune/stop", { method: "POST" }))}>
              <Square size={15} /> Stop
            </button>
          ) : (
            <button className="btn-primary" onClick={act(() => call("/api/tune", { method: "POST", json: { depth } }))}>
              <Play size={15} /> Start tuning
            </button>
          )}
          <button className="btn-ghost" disabled={running} onClick={act(() => call("/api/plan/quickstart", { method: "POST" }))}>
            <Zap size={15} /> Quick start (untuned)
          </button>
        </div>
        {running && (
          <div className="mt-4">
            <div className="flex justify-between text-sm">
              <span>
                {prog.step}: <span className="text-mute">{prog.current}</span>
              </span>
              <span className="num">
                {prog.done}/{prog.total}
              </span>
            </div>
            <div className="mt-2 h-2 overflow-hidden rounded-full bg-line">
              <div className="h-full bg-accent transition-all" style={{ width: `${(100 * (prog.done || 0)) / Math.max(1, prog.total || 1)}%` }} />
            </div>
          </div>
        )}
        {prog.state === "failed" && <p className="mt-3 text-sm text-bad">Tuning failed: {prog.error}</p>}
        {err && <p className="mt-3 text-sm text-bad">{err}</p>}
      </section>

      {plan && (
        <section className="card p-5">
          <div className="label">Serving now</div>
          <div className="mt-1 font-medium">{plan.primary?.model_file}</div>
          <div className="text-sm text-mute">{plan.why}</div>
          {plan.lite && <div className="mt-1 text-sm">Lite engine for busy periods: {plan.lite.model_file}</div>}
        </section>
      )}

      {report && (
        <>
          <section className="grid gap-3 sm:grid-cols-3">
            <Stat
              label="Comfortable concurrency"
              value={cap?.capacity ?? "–"}
              unit="users"
              hint={`simulated, tested up to ${cap?.tested_up_to ?? "–"}`}
            />
            <Stat label="Winner speed" value={fmt(choice?.primary?.tps)} unit="tok/s" hint={choice?.primary?.file} />
            <Stat
              label="Tuned vs engine defaults"
              value={report.baseline?.gain_pct !== undefined && report.baseline?.gain_pct !== null ? `${report.baseline.gain_pct > 0 ? "+" : ""}${report.baseline.gain_pct}%` : "–"}
              hint={report.baseline ? `${report.baseline.engine_defaults.tps_median} → ${report.baseline.tuned.tps_median} tok/s` : ""}
            />
          </section>

          <section className="card p-5">
            <div className="flex flex-wrap items-center gap-3">
              <div className="mr-auto">
                <div className="label">Recommendation ({report.objective})</div>
                <p className="mt-1 text-sm">{choice?.why}</p>
                {choice?.lite && <p className="text-sm text-mute">Lite: {choice.lite.key}</p>}
              </div>
              {["speed", "balanced", "accuracy"].map((o) => (
                <button key={o} className="btn-ghost" onClick={act(() => call("/api/plan/apply", { method: "POST", json: { objective: o } }))}>
                  <Rocket size={15} /> Serve ({o})
                </button>
              ))}
            </div>
          </section>

          <section className="card overflow-x-auto">
            <table className="num w-full text-sm">
              <thead className="text-left text-mute">
                <tr className="border-b border-line">
                  {["Configuration", "tok/s", "1st token s", "prefill tok/s", "peak RAM", "accuracy", "verdict"].map((h) => (
                    <th key={h} className="px-4 py-2 font-medium">
                      {h}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {report.results.map((r: Json) => {
                  const out = choice?.eliminated?.find((e: Json) => e.key === r.key);
                  const win = choice?.primary?.key === r.key;
                  return (
                    <tr key={r.key} className={`border-b border-line/60 ${win ? "bg-accent/10" : ""}`}>
                      <td className="px-4 py-2">
                        {r.key}
                        <div className="text-xs text-mute">{r.why}{r.noisy ? " · noisy" : ""}</div>
                      </td>
                      <td className="px-4 py-2">{fmt(r.tps)}</td>
                      <td className="px-4 py-2">{fmt(r.ttft, 2)}</td>
                      <td className="px-4 py-2">{fmt(r.prefill_tps, 0)}</td>
                      <td className="px-4 py-2">{fmt(r.peak_ram_gb, 2)} GB</td>
                      <td className="px-4 py-2">{r.accuracy !== null ? `${r.accuracy}%` : "–"}</td>
                      <td className={`px-4 py-2 ${win ? "font-semibold text-accent" : out ? "text-mute" : ""}`}>
                        {win ? "winner" : out ? out.eliminated_why : choice?.frontier?.includes(r.key) ? "on frontier" : "dominated"}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </section>

          {cap?.steps && (
            <section className="card overflow-x-auto p-5">
              <div className="label mb-2">Capacity sweep</div>
              <table className="num w-full text-sm">
                <thead className="text-left text-mute">
                  <tr>
                    <th className="py-1 font-medium">users</th>
                    <th className="py-1 font-medium">answers</th>
                    <th className="py-1 font-medium">median tok/s each</th>
                    <th className="py-1 font-medium">p90 first token</th>
                  </tr>
                </thead>
                <tbody>
                  {cap.steps.map((s: Json) => (
                    <tr key={s.users}>
                      <td className="py-1">{s.users}</td>
                      <td className="py-1">{s.answers}</td>
                      <td className="py-1">{s.tps_median}</td>
                      <td className="py-1">{s.ttft_p90}s</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </section>
          )}
        </>
      )}
    </div>
  );
}
