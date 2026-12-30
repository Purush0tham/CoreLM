import { useEffect, useState } from "react";
import { Copy, LogOut, Pause, Play, Plus } from "lucide-react";
import { call, fmt, subscribe, type Json } from "../lib/api";
import { Dot, Stat } from "../components/bits";

const PRESENCE: Record<string, string> = {
  away: "free, nobody using it",
  using: "in use, helping lightly",
  busy: "busy, stepped back",
};

function describe(n: Json): string {
  if (n.gone) return "offline";
  if (n.paused) return "lending paused";
  if (!n.ready) return "no model running";
  return PRESENCE[n.presence] ?? n.presence;
}

export default function Office() {
  const [o, setO] = useState<Json | null>(null);
  const [events, setEvents] = useState<Json[]>([]);
  const [name, setName] = useState("");
  const [code, setCode] = useState("");
  const [address, setAddress] = useState("");
  const [note, setNote] = useState("");
  const [leaving, setLeaving] = useState(false);

  const refresh = () => call("/api/office").then(setO).catch((e) => setNote(e.message));

  useEffect(() => {
    refresh();
    return subscribe((ch, d) => {
      if (ch === "office") setO((cur) => (cur ? { ...cur, ...d } : cur));
      if (ch === "journal" && d.kind === "office") setEvents((cur) => [d, ...cur].slice(0, 30));
    });
  }, []);

  const act = async (path: string, method: string, json: Json = {}) => {
    setNote("");
    try {
      await call(path, { method, json });
      setLeaving(false);
      await refresh();
    } catch (e: any) {
      setNote(e.message);
    }
  };

  if (!o) return <p className="p-6 text-sm text-mute">{note || "Loading…"}</p>;

  if (!o.joined) {
    return (
      <div className="mx-auto max-w-3xl space-y-4 p-4 sm:p-6">
        <div>
          <h1 className="text-lg font-semibold">Join your PCs into one private AI</h1>
          <p className="text-sm text-mute">
            Install CoreLM on each PC. They share the work, and nothing leaves your network.
          </p>
        </div>
        {!o.owner && <p className="text-sm text-warn">Open CoreLM on the PC itself to set up an office.</p>}
        {o.owner && (
          <div className="grid gap-4 sm:grid-cols-2">
            <form className="card space-y-3 p-5" onSubmit={(e) => { e.preventDefault(); act("/api/office/create", "POST", { name }); }}>
              <h2 className="font-medium">First PC</h2>
              <label className="block text-sm">
                Office name
                <input className="btn-ghost mt-1 w-full" value={name} onChange={(e) => setName(e.target.value)} maxLength={40} required />
              </label>
              <button className="btn-primary"><Plus size={15} /> Create office</button>
            </form>
            <form className="card space-y-3 p-5" onSubmit={(e) => { e.preventDefault(); act("/api/office/join", "POST", { code, address }); }}>
              <h2 className="font-medium">Every other PC</h2>
              <label className="block text-sm">
                Join code
                <input className="btn-ghost num mt-1 w-full uppercase" value={code} onChange={(e) => setCode(e.target.value)} placeholder="XXXXX-XXXXX-XXXXX-XXXXX" required />
              </label>
              <label className="block text-sm">
                Address of another PC <span className="text-mute">(only if it is not found by itself)</span>
                <input className="btn-ghost num mt-1 w-full" value={address} onChange={(e) => setAddress(e.target.value)} placeholder="192.168.1.20" />
              </label>
              <button className="btn-primary">Join office</button>
            </form>
          </div>
        )}
        {note && <p role="alert" className="text-sm text-bad">{note}</p>}
      </div>
    );
  }

  const nodes: Json[] = o.nodes ?? [];
  const live = nodes.filter((n) => !n.gone);
  const helping = live.filter((n) => n.ready && !n.paused && n.presence !== "busy");

  return (
    <div className="mx-auto max-w-5xl space-y-5 p-4 sm:p-6">
      <div className="flex flex-wrap items-center gap-3">
        <h1 className="mr-auto text-lg font-semibold">{o.name}</h1>
        {o.owner && (
          <>
            <button className="btn-ghost" onClick={() => act("/api/office/paused", "PUT", { paused: !o.paused })}>
              {o.paused ? <Play size={15} /> : <Pause size={15} />} {o.paused ? "Lend this PC again" : "Pause lending this PC"}
            </button>
            <button className="btn-ghost" onClick={() => (leaving ? act("/api/office/leave", "POST") : setLeaving(true))} onBlur={() => setLeaving(false)}>
              <LogOut size={15} /> {leaving ? "Click again to leave" : "Leave"}
            </button>
          </>
        )}
      </div>

      <section className="grid gap-3 sm:grid-cols-3">
        <Stat label="PCs online" value={live.length} hint={`${helping.length} able to answer`} />
        <Stat label="Answers running" value={live.reduce((s, n) => s + n.busy, 0)} hint="across the office" />
        <Stat label="Answers rescued" value={o.moves ?? 0} hint="moved to another PC by this one" />
      </section>

      {o.code && (
        <section className="card flex flex-wrap items-center gap-3 p-4">
          <div className="mr-auto">
            <div className="label">Join code</div>
            <div className="num mt-1 text-lg font-semibold tracking-wider">{o.code}</div>
            <div className="text-sm text-mute">Enter it on each new PC. Anyone who has it can join, so keep it inside the office.</div>
          </div>
          <button className="btn-ghost" onClick={() => navigator.clipboard.writeText(o.code).then(() => setNote("Join code copied."), () => setNote("Could not copy; select the code instead."))}>
            <Copy size={15} /> Copy
          </button>
        </section>
      )}
      {note && <p role="status" className="text-sm text-mute">{note}</p>}

      <section className="card divide-y divide-line">
        {nodes.map((n) => (
          <div key={n.id} className={`flex flex-wrap items-center gap-x-6 gap-y-1 p-4 ${n.gone ? "opacity-60" : ""}`}>
            <div className="mr-auto min-w-0">
              <div className="flex items-center gap-2 font-medium">
                <Dot state={n.gone ? "dead" : !n.ready ? "off" : n.paused || n.presence === "busy" ? "booting" : "up"} />
                <span className="truncate">{n.name}</span>
                {n.mine && <span className="text-xs font-normal text-mute">this PC</span>}
              </div>
              <div className="text-sm text-mute">{describe(n)}</div>
            </div>
            <div className="num text-sm">{n.model ? n.model.replace(".gguf", "") : "–"}</div>
            <div className="num w-24 text-right text-sm">{fmt(n.tps)} tok/s</div>
            <div className="num w-24 text-right text-sm">{n.gone ? 0 : n.busy} running</div>
          </div>
        ))}
      </section>

      {events.length > 0 && (
        <section className="card p-4">
          <div className="label mb-2">What happened</div>
          <ul className="space-y-1 text-sm">
            {events.map((e, i) => (
              <li key={`${e.at}-${i}`} className="flex gap-3">
                <span className="num shrink-0 text-mute">{new Date(e.at * 1000).toLocaleTimeString()}</span>
                <span>{e.text}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
