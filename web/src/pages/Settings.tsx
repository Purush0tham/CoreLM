import { useEffect, useState } from "react";
import { Save } from "lucide-react";
import { call, type Json } from "../lib/api";

const FIELDS: { key: string; label: string; help: string; type: "number" | "select" | "bool" | "list"; options?: string[] }[] = [
  { key: "objective", label: "Tuning objective", help: "What the recommendation favours.", type: "select", options: ["speed", "balanced", "accuracy"] },
  { key: "target_ttft_s", label: "Max first-token wait (s)", help: "p90 latency limit for capacity and the governor.", type: "number" },
  { key: "target_tps", label: "Min tokens/s per user", help: "Per-stream writing speed that still feels fluent.", type: "number" },
  { key: "accuracy_margin", label: "Allowed accuracy loss (pts)", help: "Versus the 8-bit file of the same model.", type: "number" },
  { key: "accuracy_floor", label: "Accuracy floor (%)", help: "Configurations below this are never chosen.", type: "number" },
  { key: "kv_quant", label: "KV cache precision", help: "q8_0 halves attention memory; f16 is llama.cpp's default.", type: "select", options: ["q8_0", "f16"] },
  { key: "cpu_mode", label: "CPU use", help: "gentle: half the cores. balanced: three quarters. full: everything. The first two give way to other apps.", type: "select", options: ["gentle", "balanced", "full"] },
  { key: "idle_sleep_s", label: "Unload when idle (s)", help: "Frees the model's memory after this long without a question; 0 = never.", type: "number" },
  { key: "prompt_cache_mb", label: "Conversation cache (MB)", help: "Memory used to resume earlier chats faster.", type: "number" },
  { key: "max_answer_tokens", label: "Max answer tokens", help: "Upper bound per reply at full service level.", type: "number" },
  { key: "autostart", label: "Restart last plan on boot", help: "Bring the engines back automatically.", type: "bool" },
  { key: "blocklist_extra", label: "Extra blocked words", help: "Comma-separated; added to the basic safety filter.", type: "list" },
];

export default function Settings() {
  const [s, setS] = useState<Json | null>(null);
  const [saved, setSaved] = useState("");
  const [pin, setPin] = useState<string>("");

  useEffect(() => {
    call("/api/settings").then(setS);
  }, []);

  if (!s) return null;

  const save = async () => {
    const body = Object.fromEntries(FIELDS.map((f) => [f.key, s[f.key]]));
    setS(await call("/api/settings", { method: "PUT", json: body }));
    setSaved("Saved. Engine changes (CPU, memory, KV cache) apply the next time a plan is served.");
  };

  return (
    <div className="mx-auto max-w-2xl space-y-4 p-4 sm:p-6">
      <div className="card divide-y divide-line">
        {FIELDS.map((f) => (
          <label key={f.key} className="flex flex-wrap items-center gap-3 p-4">
            <div className="mr-auto">
              <div className="font-medium">{f.label}</div>
              <div className="text-sm text-mute">{f.help}</div>
            </div>
            {f.type === "select" && (
              <select className="btn-ghost" value={s[f.key]} onChange={(e) => setS({ ...s, [f.key]: e.target.value })}>
                {f.options!.map((o) => (
                  <option key={o}>{o}</option>
                ))}
              </select>
            )}
            {f.type === "number" && (
              <input
                type="number"
                step="any"
                className="btn-ghost num w-28"
                value={s[f.key]}
                onChange={(e) => setS({ ...s, [f.key]: Number(e.target.value) })}
              />
            )}
            {f.type === "bool" && (
              <input type="checkbox" className="h-5 w-5 accent-[rgb(var(--accent))]" checked={!!s[f.key]} onChange={(e) => setS({ ...s, [f.key]: e.target.checked })} />
            )}
            {f.type === "list" && (
              <input
                className="btn-ghost w-56"
                value={(s[f.key] || []).join(", ")}
                onChange={(e) => setS({ ...s, [f.key]: e.target.value.split(",").map((w) => w.trim()).filter(Boolean) })}
              />
            )}
          </label>
        ))}
      </div>
      <div className="card flex flex-wrap items-center gap-3 p-4">
        <div className="mr-auto">
          <div className="font-medium">Pin service level</div>
          <div className="text-sm text-mute">Override the governor (for demos or debugging).</div>
        </div>
        <select className="btn-ghost" value={pin} onChange={async (e) => {
          setPin(e.target.value);
          await call("/api/level", { method: "PUT", json: { level: e.target.value || null } });
        }}>
          <option value="">automatic</option>
          <option value="full">full</option>
          <option value="lite">lite</option>
          <option value="shed">shed</option>
        </select>
      </div>
      <div className="flex items-center gap-3">
        <button className="btn-primary" onClick={save}>
          <Save size={15} /> Save settings
        </button>
        <span className="text-sm text-mute">{saved}</span>
      </div>
    </div>
  );
}
