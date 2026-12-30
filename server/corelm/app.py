"""HTTP API and static web app. One process; llama-server children sit behind it on loopback."""
from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

from fastapi import Body, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import catalog, footprint, guard, probe, store, tuner as tuning, voice
from .config import DEFAULTS, WEB_DIST
from .dispatch import dispatcher, load_driver
from .hub import hub, log
from .llama import fleet
from .office import is_loopback, office
from .sealed import Rejected

HISTORY_BUDGET_CHARS = 9000   # roughly 2.5k tokens of earlier conversation


@asynccontextmanager
async def lifespan(_: FastAPI):
    store.db()
    tuning.mark_interrupted()
    hub.loop = asyncio.get_running_loop()
    fleet.start_supervisor()
    loops = [asyncio.create_task(dispatcher.govern_forever()), asyncio.create_task(dispatcher.telemetry_forever()),
             asyncio.create_task(office.run_forever())]
    if store.setting("autostart") and store.setting("active_plan"):
        loops.append(asyncio.create_task(tuning.restore_plan()))
    if store.setting("cpu_mode") == "full":      # otherwise the voice model loads on first use, saving RAM
        loops.append(asyncio.create_task(asyncio.to_thread(voice.warm)))
    log("boot", "CoreLM started.")
    yield
    for t in loops:
        t.cancel()
    await fleet.halt_all()


app = FastAPI(title="CoreLM", version="0.2.0", lifespan=lifespan)

# Everyone on the network may chat; only someone sitting at this PC may change it.
OPEN_TO_NETWORK = {("GET", "/api/status"), ("GET", "/api/live"), ("GET", "/api/office"), ("POST", "/api/chat"),
                   ("POST", "/api/voice"), ("POST", "/api/office/hello"), ("POST", "/api/office/run")}


class OwnerOnly:
    def __init__(self, inner) -> None:
        self.inner = inner

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "http" and scope["path"].startswith("/api/") and not is_owner(scope.get("client")) \
                and (scope["method"], scope["path"]) not in OPEN_TO_NETWORK:
            await JSONResponse({"detail": "This can only be changed on the PC itself."}, 403)(scope, receive, send)
            return
        await self.inner(scope, receive, send)


def is_owner(client) -> bool:
    return bool(client) and is_loopback(client[0])


app.add_middleware(OwnerOnly)


def sse(events):
    async def body():
        async for ev in events:
            yield f"data: {json.dumps(ev, ensure_ascii=False, default=str)}\n\n"
    return StreamingResponse(body(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


# ------------------------------------------------------------------ status
@app.get("/api/status")
def status():
    plan = store.setting("active_plan")
    return {"engines": fleet.describe(), "level": dispatcher.gov.level, "pressure": round(dispatcher.gov.pressure, 2),
            "plan": plan, "tuning": tuning.tuner.progress, "voice_ready": voice.ready(),
            "has_report": tuning.latest_report() is not None}


@app.get("/api/hardware")
def hardware(refresh: bool = False):
    hw = probe.snapshot(refresh)
    return {**hw, "summary": probe.plain_summary(hw)}


@app.get("/api/models")
def models():
    return catalog.available()


@app.get("/api/settings")
def get_settings():
    return store.all_settings()


@app.put("/api/settings")
def put_settings(changes: dict = Body(...)):
    for k, v in changes.items():
        if k not in DEFAULTS:
            raise HTTPException(400, f"Unknown setting: {k}")
        if k == "cpu_mode" and v not in footprint.MODES:
            raise HTTPException(400, f"cpu_mode must be one of {', '.join(footprint.MODES)}")
        if k in ("idle_sleep_s", "prompt_cache_mb") and (isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0):
            raise HTTPException(400, f"{k} must be zero or more")
    for k, v in changes.items():
        store.set_setting(k, v)
    log("settings", "Settings changed: " + ", ".join(changes))
    return store.all_settings()


@app.get("/api/journal")
def journal(limit: int = 200):
    return store.journal(limit)


@app.get("/api/live")
async def live():
    q = hub.subscribe()

    async def gen():
        try:
            yield {"channel": "hello", "data": {"level": dispatcher.gov.level, "history": list(dispatcher.series)[-120:]}}
            while True:
                try:
                    yield json.loads(await asyncio.wait_for(q.get(), timeout=20))
                except asyncio.TimeoutError:
                    yield {"channel": "ping", "data": time.time()}
        finally:
            hub.unsubscribe(q)
    return sse(gen())


# ------------------------------------------------------------------ tuning and plans
@app.post("/api/tune")
async def tune_start(body: dict = Body(default={})):
    try:
        return tuning.tuner.start(body.get("depth", "full"), body.get("objective"))
    except RuntimeError as ex:
        raise HTTPException(409, str(ex))


@app.post("/api/tune/stop")
def tune_stop():
    tuning.tuner.stop()
    return {"ok": True}


@app.get("/api/tune/report")
def tune_report():
    r = tuning.latest_report()
    if not r:
        raise HTTPException(404, "No finished tuning run yet.")
    return r


@app.post("/api/plan/apply")
async def plan_apply(body: dict = Body(default={})):
    report = tuning.latest_report()
    if not report:
        raise HTTPException(404, "Run Tune first, or use /api/plan/quickstart.")
    try:
        plan = tuning.plan_from_report(report, body.get("objective"))
        await tuning.apply_plan(plan)
    except RuntimeError as ex:
        raise HTTPException(400, str(ex))
    return plan


@app.post("/api/plan/quickstart")
async def plan_quickstart():
    try:
        return await tuning.quickstart()
    except RuntimeError as ex:
        raise HTTPException(400, str(ex))


@app.post("/api/plan/stop")
async def plan_stop():
    await fleet["primary"].halt()
    await fleet["lite"].halt()
    return {"ok": True}


@app.put("/api/level")
def pin_level(body: dict = Body(...)):
    lvl = body.get("level")
    if lvl not in (None, "full", "lite", "shed"):
        raise HTTPException(400, "level must be full, lite, shed or null")
    store.set_setting("pinned_level", lvl)
    return {"pinned": lvl}


@app.post("/api/load")
async def load_start(body: dict = Body(...)):
    return load_driver.start(int(body.get("users", 8)), int(body.get("seconds", 90)))


@app.delete("/api/load")
async def load_stop():
    return load_driver.stop()


@app.get("/api/load")
def load_status():
    return load_driver.status()


# ------------------------------------------------------------------ office
@app.get("/api/office")
def office_view(request: Request):
    owner = is_owner(request.client)
    return {**office.snapshot(private=owner), "owner": owner, "paused": bool(store.setting("office_paused"))}


@app.post("/api/office/create")
async def office_create(body: dict = Body(...)):
    try:
        return office.create(str(body.get("name", "")))
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.post("/api/office/join")
async def office_join(body: dict = Body(...)):
    try:
        return office.join(str(body.get("code", "")), body.get("address") or None)
    except ValueError as ex:
        raise HTTPException(400, str(ex))


@app.post("/api/office/leave")
async def office_leave():
    office.leave()
    return {"joined": False}


@app.put("/api/office/paused")
async def office_pause(body: dict = Body(...)):
    store.set_setting("office_paused", bool(body.get("paused")))
    log("office", "Lending this PC is paused." if body.get("paused") else "This PC is lending again.")
    return {"paused": bool(body.get("paused"))}


@app.post("/api/office/hello")
async def office_hello(request: Request):
    try:
        return PlainTextResponse(office.answer_hello((await small_body(request, 64_000)).decode("ascii"), request.client.host))
    except (Rejected, UnicodeDecodeError, KeyError):
        raise HTTPException(403, "Not in the same office.")


@app.post("/api/office/run")
async def office_run(request: Request):
    try:
        lines = await office.serve_guest((await small_body(request, 400_000)).decode("ascii"))
    except (Rejected, UnicodeDecodeError):
        raise HTTPException(403, "Not in the same office.")
    return StreamingResponse(lines, media_type="text/plain")


async def small_body(request: Request, limit: int) -> bytes:
    data = b""
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, "Too large.")
    return data


# ------------------------------------------------------------------ chat and voice
def trim(messages: list[dict]) -> list[dict]:
    clean = [{"role": m["role"], "content": str(m.get("content", ""))[:6000]}
             for m in messages if m.get("role") in ("user", "assistant") and str(m.get("content", "")).strip()]
    kept, used = [], 0
    for m in reversed(clean):                       # newest first, stop when the budget is spent
        used += len(m["content"])
        if kept and used > HISTORY_BUDGET_CHARS:
            break
        kept.append(m)
    kept.reverse()
    while kept and kept[0]["role"] != "user":
        kept.pop(0)
    return kept


@app.post("/api/chat")
async def chat(request: Request, body: dict = Body(...)):
    convo = trim(body.get("messages", []))
    if not convo or convo[-1]["role"] != "user":
        raise HTTPException(400, "The last message must be from the user.")
    client = request.headers.get("x-client-id") or (request.client.host if request.client else "anon")
    max_tokens = min(int(body.get("max_tokens") or store.setting("max_answer_tokens")), 2048)

    async def gen():
        flagged = guard.screen(convo[-1]["content"])
        if flagged:
            yield {"kind": "refused", "category": flagged, "text": guard.refusal(flagged)}
            return
        system = {"role": "system", "content": body.get("system") or guard.BASE_INSTRUCTION}
        stop = asyncio.Event()
        try:
            async for ev in office.generate([system] + convo, client, max_tokens, float(body.get("temperature", 0.6)), stop):
                if await request.is_disconnected():
                    stop.set()
                    break
                yield ev
        finally:
            stop.set()
    return sse(gen())


@app.post("/api/voice")
async def transcribe(audio: UploadFile = File(...)):
    data = await audio.read()
    if len(data) > 25 * 2**20:
        raise HTTPException(413, "Recording too long.")
    try:
        return await asyncio.to_thread(voice.transcribe, data)
    except RuntimeError as ex:
        raise HTTPException(503, str(ex))
    except Exception as ex:
        raise HTTPException(400, f"Could not read that audio: {ex}")


# ------------------------------------------------------------------ web app
if WEB_DIST.exists():
    app.mount("/assets", StaticFiles(directory=WEB_DIST / "assets"), name="web-assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str):
        f = WEB_DIST / path
        return FileResponse(f if path and f.is_file() else WEB_DIST / "index.html")
