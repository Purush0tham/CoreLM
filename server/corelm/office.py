"""Several PCs acting as one. Every PC is equal: each finds the others, shares its state, and can take questions.

An answer that is cut off (PC unplugged, or its owner needs it back) is continued by another PC from the words
already written, so the reader sees one answer.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import platform
import socket
import time
import uuid
from contextlib import aclosing
from typing import AsyncIterator

import httpx
import psutil

from . import catalog, presence, routing, store
from .config import PORT
from .dispatch import dispatcher
from .hub import hub, log
from .llama import fleet
from .sealed import Box, Rejected, new_code, tidy

BEACON_PORT = int(os.environ.get("CORELM_BEACON_PORT", "7869"))
BEACON_EVERY_S = 3
GONE_AFTER_S = 5          # no reply for this long: treat the PC as off
SILENCE_S = 4             # a running answer sends something at least every second
MAX_MOVES = 4
GUESS_TPS = ((1, 25.0), (3, 14.0), (99, 6.0))    # until real speeds are known


class Office:
    def __init__(self) -> None:
        self.box: Box | None = None
        self.peers: dict[str, dict] = {}              # id -> {"state", "addr", "seen"}
        self.addrs: set[tuple[str, int]] = set()      # everywhere worth saying hello to
        self.sent: dict[str, int] = {}                # answers I currently have running on each PC
        self.guests = 0
        self.moves = 0
        self.watch = presence.Watch()
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(3), trust_env=False)
        self._udp: asyncio.DatagramTransport | None = None

    # ------------------------------------------------------------ membership
    @property
    def joined(self) -> bool:
        return self.box is not None

    @property
    def id(self) -> str:
        me = store.setting("node_id")
        if not me:
            me = uuid.uuid4().hex[:12]
            store.set_setting("node_id", me)
        return me

    def load(self) -> None:
        saved = store.setting("office")
        if saved:
            self.box = Box(saved["code"])
            self.addrs = {(h, int(p)) for h, p in saved.get("addrs", [])}
        for item in filter(None, os.environ.get("CORELM_PEERS", "").split(",")):
            self.addrs.add(parse_addr(item))

    def _save(self, **kw) -> None:
        store.set_setting("office", {**(store.setting("office") or {}), **kw})

    def create(self, name: str) -> dict:
        if self.joined:
            raise ValueError("This PC is already in an office. Leave it first.")
        self._enter(new_code(), name.strip()[:40] or "My office", None)
        return self.snapshot(private=True)

    def join(self, code: str, address: str | None = None) -> dict:
        if self.joined:
            raise ValueError("This PC is already in an office. Leave it first.")
        tidy(code)
        self._enter(code, "", parse_addr(address) if address else None)
        return self.snapshot(private=True)

    def _enter(self, code: str, name: str, addr: tuple[str, int] | None) -> None:
        raw = tidy(code)
        pretty = "-".join(raw[i:i + 5] for i in range(0, len(raw), 5))
        self.box = Box(raw)
        if addr:
            self.addrs.add(addr)
        store.set_setting("office", {"code": pretty, "name": name, "addrs": [list(a) for a in self.addrs]})
        log("office", f"This PC created the office '{name}'." if name else "This PC is joining an office.")

    def leave(self) -> None:
        self.box = None
        self.peers.clear()
        self.addrs.clear()
        store.set_setting("office", None)
        log("office", "This PC left the office.")

    # ------------------------------------------------------------ what I tell others
    def my_state(self) -> dict:
        role = "primary" if fleet.up("primary") else "lite" if fleet.up("lite") else None
        recipe = fleet[role].recipe if role else None
        params = (catalog.parse(recipe.model_file) or {}).get("params_b") if recipe else None
        speeds = sorted(d[3] for d in list(dispatcher.done)[-20:] if d[3] > 0)
        guess = next(t for top, t in GUESS_TPS if (params or 0) <= top)
        return {"id": self.id, "name": store.setting("node_name") or platform.node(), "port": PORT,
                "office": (store.setting("office") or {}).get("name", ""),
                "ready": role is not None, "model": recipe.model_file if recipe else None, "params_b": params or 0,
                "slots": recipe.slots if recipe else 0, "tps": speeds[len(speeds) // 2] if speeds else guess,
                "busy": sum(1 for r in dispatcher.live.values()), "waiting": sum(len(g.line) for g in dispatcher.gates.values()),
                "presence": self.watch.state, "paused": bool(store.setting("office_paused")), "guests": self.guests,
                "cpu": round(self.watch.others_cpu, 1)}

    def nodes(self) -> list[dict]:
        """Me first, then every PC that answered recently. In-flight work I just sent counts immediately."""
        now = time.monotonic()
        out = [{**self.my_state(), "mine": True}]
        for pid, p in self.peers.items():
            if now - p["seen"] <= GONE_AFTER_S:
                mine = self.sent.get(pid, 0)
                out.append({**p["state"], "mine": False, "busy": max(p["state"]["busy"], mine),
                            "guests": max(p["state"]["guests"], mine)})
        return out

    def snapshot(self, private: bool = False) -> dict:
        if not self.joined:
            return {"joined": False}
        saved = store.setting("office") or {}
        live = self.nodes()
        up = {n["id"] for n in live}
        gone = [{**p["state"], "mine": False, "gone": True} for pid, p in self.peers.items() if pid not in up]
        return {"joined": True, "name": saved.get("name") or "Office", "nodes": live + gone, "moves": self.moves,
                **({"code": saved.get("code")} if private else {})}

    # ------------------------------------------------------------ finding each other
    async def run_forever(self) -> None:
        self.load()
        await self._open_udp()
        last_beacon = 0.0
        while True:
            await asyncio.sleep(1)
            try:
                self.watch.sample()
                if not self.joined:
                    continue
                if time.monotonic() - last_beacon > BEACON_EVERY_S:
                    last_beacon = time.monotonic()
                    self._beacon()
                await asyncio.gather(*(self._hello(a) for a in list(self.addrs)))
                self._notice_departures()
                hub.emit("office", self.snapshot())
            except Exception as ex:            # never let the loop die
                log("error", f"Office error: {ex}")

    async def _open_udp(self) -> None:
        office = self

        class Listener(asyncio.DatagramProtocol):
            def datagram_received(self, data: bytes, addr) -> None:
                office._heard(data, addr[0])

            def error_received(self, exc) -> None:
                pass
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.setblocking(False)
            s.bind(("", BEACON_PORT))
            self._udp, _ = await asyncio.get_running_loop().create_datagram_endpoint(Listener, sock=s)
        except OSError as ex:
            log("office", f"Automatic discovery is off ({ex}); PCs can still be added by address.")

    def _beacon(self) -> None:
        if self._udp is None:
            return
        packet = self.box.seal("beacon", {"id": self.id, "port": PORT}).encode()
        for target in broadcast_targets():
            try:
                self._udp.sendto(packet, (target, BEACON_PORT))
            except OSError:
                pass

    def _heard(self, data: bytes, host: str) -> None:
        if not self.joined or len(data) > 1024:
            return
        try:
            msg = self.box.open("beacon", data)
        except Rejected:
            return                             # another office on the same network, or noise
        if msg["id"] != self.id:
            self.addrs.add((host, int(msg["port"])))

    async def _hello(self, addr: tuple[str, int]) -> None:
        box = self.box
        try:
            r = await self.http.post(f"http://{addr[0]}:{addr[1]}/api/office/hello",
                                     content=box.seal("hello", self._greeting()))
            if r.status_code != 200:
                return
            self.meet(box.open("hello-reply", r.text), addr)
        except (httpx.HTTPError, Rejected):
            pass

    def _greeting(self) -> dict:
        now = time.monotonic()
        return {"state": self.my_state(),
                "others": [list(p["addr"]) for p in self.peers.values() if now - p["seen"] <= GONE_AFTER_S]}

    def answer_hello(self, token: str, host: str) -> str:
        if not self.joined:
            raise Rejected("not in an office")
        msg = self.box.open("hello", token)
        self.meet(msg, (host, int(msg["state"]["port"])))
        return self.box.seal("hello-reply", self._greeting())

    def meet(self, msg: dict, addr: tuple[str, int]) -> None:
        state = msg["state"]
        if state["id"] == self.id:
            self.addrs.discard(addr)           # that was my own address
            return
        known = self.peers.get(state["id"])
        back = known is None or time.monotonic() - known["seen"] > GONE_AFTER_S
        self.peers[state["id"]] = {"state": state, "addr": addr, "seen": time.monotonic(), "told": False}
        # A loopback address only means something on this PC, so it is never taken from another one's list.
        fresh = {(h, int(p)) for h, p in msg.get("others", []) if is_loopback(addr[0]) or not is_loopback(h)}
        new = ({addr} | fresh) - self.addrs
        self.addrs |= new
        if back:
            log("office", f"{state['name']} is online" + (f" with {state['model']}." if state["model"] else ", no model running yet."))
        if new or (state["office"] and not store.setting("office").get("name")):
            self._save(addrs=[list(a) for a in self.addrs], name=store.setting("office").get("name") or state["office"])

    def _notice_departures(self) -> None:
        for p in self.peers.values():
            if not p["told"] and time.monotonic() - p["seen"] > GONE_AFTER_S:
                p["told"] = True
                log("office", f"{p['state']['name']} went offline.")

    # ------------------------------------------------------------ doing work for others
    def lending(self) -> bool:
        return self.watch.state != "busy" and not store.setting("office_paused")

    async def serve_guest(self, token: str) -> AsyncIterator[str]:
        """Run one question for another PC. Sends at least one line a second so a dead PC is noticed quickly."""
        box = self.box
        if box is None:
            raise Rejected("not in an office")
        job = box.open("run", token, once=True)
        return self._guest_lines(box, job)

    async def _guest_lines(self, box: Box, job: dict) -> AsyncIterator[str]:
        seq = 0

        def line(ev: dict) -> str:
            nonlocal seq
            seq += 1
            return box.seal(f"event:{job['id']}:{seq}", ev) + "\n"

        if not self.lending():
            yield line({"kind": "handover"})
            return
        self.guests += 1
        stop, q = asyncio.Event(), asyncio.Queue()

        async def pump() -> None:
            try:
                async for ev in dispatcher.generate(job["messages"], f"office:{job['id']}", job["max_tokens"],
                                                    job["temperature"], stop, exempt=True):
                    q.put_nowait(ev)
            except Exception as ex:
                q.put_nowait({"kind": "error", "code": "engine", "text": str(ex)[:160]})
            q.put_nowait(None)

        task = asyncio.create_task(pump())
        try:
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), 1)
                except asyncio.TimeoutError:
                    ev = {"kind": "alive"}
                if ev is None:
                    return
                yield line(ev)
                if ev["kind"] not in ("end", "error") and not self.lending():
                    log("office", "Someone needs this PC, so its answer was handed to another one.")
                    yield line({"kind": "handover"})
                    return
        finally:
            self.guests -= 1
            stop.set()
            task.cancel()

    async def _remote(self, node: dict, messages: list[dict], max_tokens: int, temperature: float) -> AsyncIterator[dict]:
        box, addr = self.box, self.peers[node["id"]]["addr"]
        job = uuid.uuid4().hex
        body = box.seal("run", {"id": job, "messages": messages, "max_tokens": max_tokens, "temperature": temperature})
        self.sent[node["id"]] = self.sent.get(node["id"], 0) + 1
        try:
            async with self.http.stream("POST", f"http://{addr[0]}:{addr[1]}/api/office/run", content=body,
                                        timeout=httpx.Timeout(SILENCE_S, connect=2)) as r:
                if r.status_code != 200:
                    yield {"kind": "lost"}
                    return
                seq = 0
                async for raw in r.aiter_lines():
                    if raw:
                        seq += 1
                        yield box.open(f"event:{job}:{seq}", raw)
            yield {"kind": "lost"}             # closed without an ending
        except (httpx.HTTPError, Rejected):
            yield {"kind": "lost"}
        finally:
            self.sent[node["id"]] -= 1

    # ------------------------------------------------------------ the front door
    async def generate(self, messages: list[dict], client: str, max_tokens: int, temperature: float,
                       stop: asyncio.Event) -> AsyncIterator[dict]:
        if not self.joined:
            async for ev in dispatcher.generate(messages, client, max_tokens, temperature, stop):
                yield ev
            return
        if dispatcher.over_limit(client):
            yield {"kind": "error", "code": "busy_client", "text": "One answer at a time, please: wait for the current one to finish."}
            return
        dispatcher.client_busy[client] += 1
        try:
            async for ev in self._answer(messages, client, max_tokens, temperature, stop):
                yield ev
        finally:
            dispatcher.client_busy[client] -= 1

    async def _answer(self, messages, client, max_tokens, temperature, stop) -> AsyncIterator[dict]:
        hard = routing.looks_hard(messages)
        t0, first, text, pieces, left = time.perf_counter(), None, "", 0, set()
        path: list[str] = []
        while not stop.is_set():
            node = routing.choose(self.nodes(), hard, left)
            if node is None or len(path) > MAX_MOVES:
                yield {"kind": "error", "code": "no_pc", "text": "No PC in the office can answer right now. Try again in a moment."}
                return
            if path:
                self.moves += 1
                log("office", f"{node['name']} took over an answer from {path[-1]}.")
                yield {"kind": "moved", "from": path[-1], "to": node["name"], "why": why}
            path.append(node["name"])
            convo = messages + ([{"role": "assistant", "content": text}] if text else [])
            budget = max(16, max_tokens - pieces)
            why = "lost"
            source = (dispatcher.generate(convo, client, budget, temperature, stop, exempt=True) if node["mine"]
                      else self._remote(node, convo, budget, temperature))
            async with aclosing(source):
                async for ev in source:
                    kind = ev["kind"]
                    if kind == "delta":
                        first = first or time.perf_counter()
                        text += ev["text"]
                        pieces += 1
                        yield ev
                    elif kind == "end":
                        yield {**ev, "ttft": round((first or time.perf_counter()) - t0, 3), "out_tokens": pieces,
                               "wall": round(time.perf_counter() - t0, 3), "node": node["name"], "path": path, "hard": hard}
                        return
                    elif kind == "start":
                        yield {**ev, "node": node["name"], "hard": hard}
                    elif kind == "queued":
                        yield ev
                    elif kind in ("lost", "handover", "error"):
                        why = kind
                        break
            left.add(node["id"])


def parse_addr(text: str) -> tuple[str, int]:
    host, _, port = text.strip().removeprefix("http://").rstrip("/").partition(":")
    if not host or (port and not port.isdigit()):
        raise ValueError("Write the address like 192.168.1.20 or 192.168.1.20:7860.")
    return host, int(port or 7860)


def is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def broadcast_targets() -> set[str]:
    """Each network card's own broadcast address: Windows sends 255.255.255.255 out of only one of them."""
    out = set()
    for cards in psutil.net_if_addrs().values():
        for a in cards:
            if a.family == socket.AF_INET and a.netmask and not is_loopback(a.address):
                out.add(str(ipaddress.ip_network(f"{a.address}/{a.netmask}", strict=False).broadcast_address))
    return out


office = Office()
