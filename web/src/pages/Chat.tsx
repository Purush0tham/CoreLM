import { useEffect, useRef, useState } from "react";
import { Loader2, Mic, Send, Square, Trash2 } from "lucide-react";
import { streamPost, type Json } from "../lib/api";

type Msg = { role: "user" | "assistant"; content: string; meta?: Json; note?: string };

const KEY = "corelm.chat";

function loadChat(): Msg[] {
  try {
    return JSON.parse(localStorage.getItem(KEY) || "[]");
  } catch {
    return [];
  }
}

export default function Chat() {
  const [msgs, setMsgs] = useState<Msg[]>(loadChat);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const [status, setStatus] = useState("");
  const [rec, setRec] = useState<"idle" | "recording" | "transcribing">("idle");
  const abort = useRef<AbortController | null>(null);
  const recorder = useRef<MediaRecorder | null>(null);
  const bottom = useRef<HTMLDivElement>(null);

  useEffect(() => {
    try {
      localStorage.setItem(KEY, JSON.stringify(msgs.slice(-60)));
    } catch {
      /* storage unavailable */
    }
    bottom.current?.scrollIntoView({ block: "end" });
  }, [msgs]);

  async function send(text?: string) {
    const q = (text ?? draft).trim();
    if (!q || busy) return;
    const history: Msg[] = [...msgs, { role: "user", content: q }];
    setMsgs([...history, { role: "assistant", content: "" }]);
    setDraft("");
    setBusy(true);
    setStatus("waiting for a free slot…");
    abort.current = new AbortController();
    const patch = (fn: (m: Msg) => Msg) =>
      setMsgs((cur) => {
        const next = [...cur];
        next[next.length - 1] = fn(next[next.length - 1]);
        return next;
      });
    try {
      await streamPost(
        "/api/chat",
        { messages: history.map(({ role, content }) => ({ role, content })) },
        (ev) => {
          if (ev.kind === "queued") setStatus(`in line: #${ev.position}, about ${ev.eta_s}s`);
          else if (ev.kind === "start") setStatus(`${ev.node ? `${ev.node} is answering · ` : ""}${ev.model} · level ${ev.level}${ev.capped_at ? ` · short answers` : ""}`);
          else if (ev.kind === "moved") setStatus(`${ev.from} stepped out, ${ev.to} is taking over…`);
          else if (ev.kind === "delta") patch((m) => ({ ...m, content: m.content + ev.text }));
          else if (ev.kind === "end") patch((m) => ({ ...m, meta: ev }));
          else if (ev.kind === "refused") patch((m) => ({ ...m, content: ev.text, note: "blocked by the safety filter" }));
          else if (ev.kind === "error") patch((m) => ({ ...m, content: m.content || ev.text, note: ev.code }));
        },
        abort.current.signal,
      );
    } catch (e: any) {
      if (e.name !== "AbortError") patch((m) => ({ ...m, content: m.content || String(e.message || e), note: "error" }));
    } finally {
      setBusy(false);
      setStatus("");
    }
  }

  async function toggleMic() {
    if (rec === "recording") {
      recorder.current?.stop();
      return;
    }
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const chunks: BlobPart[] = [];
      const mr = new MediaRecorder(stream);
      mr.ondataavailable = (e) => chunks.push(e.data);
      mr.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        setRec("transcribing");
        const form = new FormData();
        form.append("audio", new Blob(chunks, { type: mr.mimeType }), "speech.webm");
        try {
          const r = await fetch("/api/voice", { method: "POST", body: form });
          const j = await r.json();
          if (!r.ok) throw new Error(j.detail);
          setDraft((d) => (d ? d + " " : "") + j.text);
        } catch (e: any) {
          setStatus(`voice: ${e.message}`);
        } finally {
          setRec("idle");
        }
      };
      recorder.current = mr;
      mr.start();
      setRec("recording");
    } catch {
      setStatus("microphone not available (needs localhost or https)");
    }
  }

  return (
    <div className="mx-auto flex h-full max-w-3xl flex-col px-4">
      <div className="flex-1 space-y-4 py-6">
        {msgs.length === 0 && (
          <div className="mt-16 text-center text-mute">
            <div className="text-lg font-medium text-ink">Ask anything. It runs on this CPU.</div>
            <div className="mt-1 text-sm">Type, or press the mic and speak.</div>
          </div>
        )}
        {msgs.map((m, i) => (
          <div key={i} className={m.role === "user" ? "flex justify-end" : ""}>
            <div
              className={
                m.role === "user"
                  ? "max-w-[85%] whitespace-pre-wrap rounded-2xl rounded-br-sm bg-accent px-4 py-2.5 text-white"
                  : "max-w-full whitespace-pre-wrap leading-relaxed"
              }
            >
              {m.content || (busy && i === msgs.length - 1 ? <Loader2 className="animate-spin text-mute" size={16} /> : "")}
              {m.note && <div className="mt-1 text-xs text-warn">{m.note}</div>}
              {m.meta && (
                <div className="num mt-2 text-xs text-mute">
                  {m.meta.path ? `${m.meta.path.join(" → ")} · ` : ""}
                  {m.meta.out_tokens} tokens · {m.meta.tps} tok/s · first token {m.meta.ttft}s · {m.meta.role} · {m.meta.level}
                </div>
              )}
            </div>
          </div>
        ))}
        <div ref={bottom} />
      </div>
      <div className="sticky bottom-0 bg-base pb-4">
        {status && <div className="num mb-1 text-xs text-mute">{status}</div>}
        <div className="card flex items-end gap-2 p-2">
          <textarea
            rows={1}
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey) {
                e.preventDefault();
                send();
              }
            }}
            placeholder={rec === "recording" ? "Listening… press the mic again to stop" : "Message CoreLM"}
            className="max-h-40 min-h-[40px] flex-1 resize-none bg-transparent px-2 py-2 outline-none"
          />
          <button
            className={`btn-ghost ${rec === "recording" ? "border-bad text-bad" : ""}`}
            onClick={toggleMic}
            disabled={rec === "transcribing"}
            aria-label="Voice input"
            title="Voice input"
          >
            {rec === "transcribing" ? <Loader2 size={16} className="animate-spin" /> : <Mic size={16} />}
          </button>
          {busy ? (
            <button className="btn-ghost" onClick={() => abort.current?.abort()} aria-label="Stop">
              <Square size={16} />
            </button>
          ) : (
            <button className="btn-primary" onClick={() => send()} disabled={!draft.trim()} aria-label="Send">
              <Send size={16} />
            </button>
          )}
          <button className="btn-ghost" onClick={() => setMsgs([])} disabled={busy} aria-label="Clear chat" title="Clear chat">
            <Trash2 size={16} />
          </button>
        </div>
      </div>
    </div>
  );
}
