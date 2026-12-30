"""Front door for every generation request: admission, routing by service level, slot queueing, telemetry."""
from __future__ import annotations

import asyncio
import collections
import itertools
import statistics
import time
from typing import AsyncIterator

import httpx
import psutil

from . import governor, store
from .hub import hub, log
from .llama import fleet, stream

WINDOW_S = 30
PER_CLIENT_PER_MIN = 10
LEVEL_CAPS = {"full": None, "lite": 256, "shed": 120}   # max answer tokens per level


def pct(values: list[float], q: float) -> float | None:
    if not values:
        return None
    v = sorted(values)
    k = (len(v) - 1) * q / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


class Gate:
    """A first-come-first-served slot gate for one engine role, with visible queue positions."""

    def __init__(self, slots: int) -> None:
        self.slots = slots
        self.busy = 0
        self.line: collections.deque[int] = collections.deque()
        self.cond = asyncio.Condition()

    async def enter(self, ticket: int) -> None:
        async with self.cond:
            self.line.append(ticket)
            try:
                await self.cond.wait_for(lambda: self.line[0] == ticket and self.busy < self.slots)
            except BaseException:
                self.line.remove(ticket)
                self.cond.notify_all()
                raise
            self.line.popleft()
            self.busy += 1
            self.cond.notify_all()

    async def leave(self) -> None:
        async with self.cond:
            self.busy -= 1
            self.cond.notify_all()

    def position(self, ticket: int) -> int:
        try:
            return self.line.index(ticket) + 1
        except ValueError:
            return 0


class Dispatcher:
    def __init__(self) -> None:
        self.gates: dict[str, Gate] = {}
        self.tickets = itertools.count(1)
        self.done: collections.deque = collections.deque(maxlen=4000)   # (at, role, ttft, tps, out, queued_s)
        self.live: dict[int, dict] = {}
        self.client_hits: dict[str, collections.deque] = collections.defaultdict(lambda: collections.deque(maxlen=64))
        self.client_busy: collections.Counter = collections.Counter()
        self.gov = governor.GovernorState()
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=5), limits=httpx.Limits(max_connections=128))
        self.series: collections.deque = collections.deque(maxlen=600)
        self.tokens_out = 0

    # ------------------------------------------------------------ routing
    def gate(self, role: str) -> Gate:
        slots = fleet[role].recipe.slots if fleet[role].recipe else 1
        g = self.gates.get(role)
        if g is None or g.slots != slots:
            g = Gate(slots)
            self.gates[role] = g
        return g

    def route(self) -> tuple[str | None, int | None]:
        level = self.gov.level
        has_p, has_l = fleet.up("primary"), fleet.up("lite")
        if level == "full":
            return ("primary" if has_p else "lite" if has_l else None), None
        role = "lite" if has_l else "primary" if has_p else None
        return role, LEVEL_CAPS[level]

    def over_limit(self, client: str) -> bool:
        if self.client_busy[client] > 0:
            return True
        hits, now = self.client_hits[client], time.time()
        while hits and now - hits[0] > 60:
            hits.popleft()
        if len(hits) >= PER_CLIENT_PER_MIN:
            return True
        hits.append(now)
        return False

    # ------------------------------------------------------------ generate
    async def generate(self, messages: list[dict], client: str, max_tokens: int,
                       temperature: float = 0.6, stop: asyncio.Event | None = None,
                       exempt: bool = False) -> AsyncIterator[dict]:
        if not exempt and self.over_limit(client):
            yield {"kind": "error", "code": "busy_client", "text": "One answer at a time, please: wait for the current one to finish."}
            return
        role, cap = self.route()
        if role is None:
            yield {"kind": "error", "code": "no_engine", "text": "No model is running yet. Open Tune and apply a configuration."}
            return
        if cap:
            max_tokens = min(max_tokens, cap)
        ticket = next(self.tickets)
        gate = self.gate(role)
        rec = {"since": time.time(), "first": None, "tokens": 0, "role": role}
        self.live[ticket] = rec
        self.client_busy[client] += 1
        t_arrive = time.perf_counter()
        try:
            waiter = asyncio.create_task(gate.enter(ticket))
            try:
                while True:
                    done, _ = await asyncio.wait({waiter}, timeout=1.5)
                    if done:
                        waiter.result()
                        break
                    pos = gate.position(ticket)
                    yield {"kind": "queued", "position": pos, "eta_s": self.eta(pos, gate.slots)}
                    if stop is not None and stop.is_set():
                        waiter.cancel()
                        return
            except BaseException:
                waiter.cancel()
                raise
            queued_s = time.perf_counter() - t_arrive
            try:
                yield {"kind": "start", "role": role, "level": self.gov.level, "model": fleet[role].recipe.model_file,
                       "capped_at": cap}
                async for ev in stream(fleet[role], messages, max_tokens, temperature, self.http, stop):
                    if ev["kind"] == "delta":
                        rec["first"] = rec["first"] or time.time()
                        rec["tokens"] += 1
                    else:
                        ev = {**ev, "ttft": round(ev["ttft"] + queued_s, 3), "queued_s": round(queued_s, 3),
                              "role": role, "level": self.gov.level}
                        self.done.append((time.time(), role, ev["ttft"], ev["tps"], ev["out_tokens"], queued_s))
                        self.tokens_out += ev["out_tokens"]
                        store.run("INSERT INTO request_stats(at,role,level,ttft,tps,out_tokens,in_tokens,queued_s) "
                                  "VALUES(?,?,?,?,?,?,?,?)", (time.time(), role, self.gov.level, ev["ttft"], ev["tps"],
                                                              ev["out_tokens"], ev["in_tokens"], queued_s))
                    yield ev
            except httpx.HTTPError as ex:
                yield {"kind": "error", "code": "engine", "text": "The model stopped responding; it is being restarted.",
                       "detail": str(ex)[:160]}
            finally:
                await gate.leave()
        finally:
            self.client_busy[client] -= 1
            self.live.pop(ticket, None)

    def eta(self, position: int, slots: int) -> int:
        recent = [d for d in self.done if time.time() - d[0] < 300]
        typical = statistics.median([d[4] / d[3] for d in recent if d[3] > 0]) if recent else 15.0
        return max(2, round(position * typical / max(1, slots)))

    # ------------------------------------------------------------ telemetry
    def sample(self) -> governor.Sample:
        now = time.time()
        recent = [d for d in self.done if now - d[0] <= WINDOW_S]
        ttfts = [d[2] for d in recent]
        tpss = [d[3] for d in recent if d[3] > 0]
        for r in self.live.values():               # answers still in progress count too
            if r["first"] is None:
                ttfts.append(now - r["since"])
            elif now - r["first"] > 2 and r["tokens"] > 4:
                tpss.append(r["tokens"] / (now - r["first"]))
        waiting = sum(len(g.line) for g in self.gates.values())
        slots = sum(g.slots for g in self.gates.values()) or 1
        return governor.Sample(at=now, ttft_p90=pct(ttfts, 90), tps_median=statistics.median(tpss) if tpss else None,
                               waiting=waiting, slots=slots, ram_free_gb=psutil.virtual_memory().available / 2**30)

    async def govern_forever(self) -> None:
        while True:
            await asyncio.sleep(2)
            try:
                self.gov.pinned = store.setting("pinned_level")
                s = self.sample()
                why = governor.step(self.gov, s, float(store.setting("target_ttft_s")), float(store.setting("target_tps")))
                if why:
                    log("level", why, level=self.gov.level)
                    hub.emit("level", {"level": self.gov.level})
            except Exception as ex:   # never let the loop die
                log("error", f"Governor error: {ex}")

    async def telemetry_forever(self) -> None:
        psutil.cpu_percent(None)
        while True:
            await asyncio.sleep(1)
            s = self.sample()
            vm = psutil.virtual_memory()
            point = {
                "at": s.at, "cpu": psutil.cpu_percent(None),
                "ram_used_gb": round((vm.total - vm.available) / 2**30, 2), "ram_total_gb": round(vm.total / 2**30, 1),
                "streams": len(self.live), "waiting": s.waiting,
                "ttft_p90": None if s.ttft_p90 is None else round(s.ttft_p90, 2),
                "tps_median": None if s.tps_median is None else round(s.tps_median, 1),
                "level": self.gov.level, "pressure": round(self.gov.pressure, 2), "tokens_out": self.tokens_out,
                "engines": {i["role"]: {"state": i["state"], "rss_gb": i["rss_gb"], "label": i["label"]} for i in fleet.describe()},
            }
            self.series.append(point)
            hub.emit("tick", point)


dispatcher = Dispatcher()


class LoadDriver:
    """Synthetic users sent through the real dispatcher, to watch the governor react."""
    PROMPTS = [
        "Explain how a CPU cache works in three sentences.", "Write a haiku about the monsoon.",
        "What is the difference between TCP and UDP?", "Give me five tips for writing clean Python.",
        "Summarise the causes of the French Revolution briefly.", "How does public-key cryptography work?",
        "Suggest a weekly workout plan for a beginner.", "What is quantization in machine learning?",
    ]

    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.users = 0
        self.ends = 0.0
        self.answers = 0

    def status(self) -> dict:
        return {"running": bool(self.task and not self.task.done()), "users": self.users, "answers": self.answers,
                "seconds_left": max(0, round(self.ends - time.time()))}

    async def _user(self, i: int) -> None:
        import random
        await asyncio.sleep(random.uniform(0, 3))
        while time.time() < self.ends:
            msgs = [{"role": "user", "content": random.choice(self.PROMPTS)}]
            async for ev in dispatcher.generate(msgs, f"load-{i}", 200, exempt=True):
                if ev["kind"] == "end":
                    self.answers += 1
            await asyncio.sleep(random.uniform(2, 8))

    async def _run(self) -> None:
        log("load", f"Synthetic load: {self.users} users for {round(self.ends - time.time())}s.")
        try:
            await asyncio.gather(*(self._user(i) for i in range(self.users)))
        finally:
            log("load", f"Synthetic load finished with {self.answers} answers.")
            self.users = 0

    def start(self, users: int, seconds: int) -> dict:
        self.stop()
        self.users, self.ends, self.answers = users, time.time() + seconds, 0
        self.task = asyncio.create_task(self._run())
        return self.status()

    def stop(self) -> dict:
        if self.task and not self.task.done():
            self.task.cancel()
        self.users, self.ends = 0, 0.0
        return self.status()


load_driver = LoadDriver()
