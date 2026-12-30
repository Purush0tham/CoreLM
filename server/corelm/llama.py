"""Supervise llama-server processes and talk to them.

Each role (primary, lite, probe) is one llama-server child process bound to 127.0.0.1.
A supervisor task brings back any role that dies while it is supposed to be running.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass, replace
from typing import AsyncIterator

import httpx
import psutil

from . import footprint, store
from .config import ENGINE_BIN, LOGS, ROLE_PORTS
from .hub import hub, log


@dataclass(frozen=True)
class Recipe:
    """Everything that defines how one engine instance runs."""
    model_file: str
    model_path: str
    threads: int                # decode threads (memory-bandwidth bound)
    threads_prefill: int = 0    # prompt threads (compute bound); 0 = all logical cores
    ctx_per_slot: int = 4096
    slots: int = 1              # parallel decode streams (continuous batching)
    ubatch: int = 512
    kv_quant: str = "q8_0"      # q8_0 | f16
    stock: bool = False         # True = let llama.cpp pick everything (the baseline)
    cache_mb: int = 0           # RAM for saved prompt states; llama.cpp's own default is 8 GB
    idle_sleep_s: int = 0       # unload weights after this many idle seconds; 0 = never
    background: bool = True     # yield to other programs
    tag: str = ""

    def short(self) -> str:
        if self.stock:
            return f"{self.model_file} · engine defaults"
        return f"{self.model_file} · {self.threads}t · ub{self.ubatch} · {self.slots} slot(s) · kv {self.kv_quant}"

    def argv(self, port: int) -> list[str]:
        a = [str(ENGINE_BIN), "-m", self.model_path, "--host", "127.0.0.1", "--port", str(port),
             "--jinja", "--no-webui", "--metrics", "-np", str(self.slots), "-c", str(self.ctx_per_slot * self.slots),
             "-cram", str(self.cache_mb)]
        if self.stock:
            return a
        prefill = self.threads_prefill or psutil.cpu_count(logical=True) or self.threads
        a += ["-t", str(self.threads), "-tb", str(prefill), "-ub", str(self.ubatch), "-b", str(max(self.ubatch, 1024))]
        if self.background:
            a += ["--poll", "0"]          # sleep between work items instead of spinning
        if self.idle_sleep_s > 0:
            a += ["--sleep-idle-seconds", str(self.idle_sleep_s)]
        if self.kv_quant == "q8_0":
            a += ["-fa", "on", "-ctk", "q8_0", "-ctv", "q8_0"]
        return a


class Instance:
    def __init__(self, role: str) -> None:
        self.role = role
        self.port = ROLE_PORTS[role]
        self.recipe: Recipe | None = None
        self.proc: subprocess.Popen | None = None
        self.state = "off"          # off | booting | up | dead
        self.keep_alive = False
        self.boot_s: float | None = None
        self.revivals = 0
        self.cpu_mask: list[int] | None = None   # optional core pinning (old-PC emulation)

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def rss_gb(self) -> float:
        try:
            return psutil.Process(self.proc.pid).memory_info().rss / 2**30 if self.running() else 0.0
        except psutil.Error:
            return 0.0

    def describe(self) -> dict:
        return {"role": self.role, "state": self.state, "port": self.port, "boot_s": self.boot_s,
                "revivals": self.revivals, "rss_gb": round(self.rss_gb(), 2),
                "recipe": asdict(self.recipe) if self.recipe else None,
                "label": self.recipe.short() if self.recipe else None}

    async def launch(self, recipe: Recipe, timeout_s: float = 300) -> float:
        await self.halt()
        if not ENGINE_BIN.exists():
            raise RuntimeError("llama-server is missing: run tools/fetch_assets.py --only engine")
        self.recipe, self.state = recipe, "booting"
        hub.emit("engine", self.describe())
        logfile = open(LOGS / f"llama_{self.role}.log", "ab")
        logfile.write(f"\n--- {time.ctime()} {' '.join(recipe.argv(self.port))}\n".encode())
        logfile.flush()
        flags = 0
        if os.name == "nt":
            flags = subprocess.CREATE_NO_WINDOW
            if recipe.background:
                flags |= subprocess.BELOW_NORMAL_PRIORITY_CLASS
        t0 = time.perf_counter()
        self.proc = subprocess.Popen(recipe.argv(self.port), stdout=logfile, stderr=subprocess.STDOUT, creationflags=flags)
        logfile.close()   # the child keeps its own handle
        if os.name != "nt" and recipe.background:
            try:
                psutil.Process(self.proc.pid).nice(10)
            except psutil.Error:
                pass
        if self.cpu_mask:
            try:
                psutil.Process(self.proc.pid).cpu_affinity(self.cpu_mask)
            except psutil.Error:
                pass
        self.keep_alive = True
        async with httpx.AsyncClient(timeout=2) as http:
            while time.perf_counter() - t0 < timeout_s:
                if not self.running():
                    self.state, self.keep_alive = "dead", False
                    hub.emit("engine", self.describe())
                    raise RuntimeError(f"llama-server exited while loading {recipe.model_file} (see state/logs/llama_{self.role}.log)")
                try:
                    if (await http.get(self.base + "/health")).status_code == 200:
                        self.boot_s = round(time.perf_counter() - t0, 2)
                        self.state = "up"
                        hub.emit("engine", self.describe())
                        return self.boot_s
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(0.25)
        await self.halt()
        raise RuntimeError(f"{recipe.model_file} did not become ready within {timeout_s:.0f}s")

    async def halt(self) -> None:
        self.keep_alive = False
        if self.proc is not None and self.running():
            self.proc.terminate()
            try:
                await asyncio.to_thread(self.proc.wait, 10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        self.proc = None
        if self.state != "off":
            self.state = "off"
            hub.emit("engine", self.describe())


class Fleet:
    def __init__(self) -> None:
        self.by_role = {r: Instance(r) for r in ROLE_PORTS}
        self._watch: asyncio.Task | None = None

    def __getitem__(self, role: str) -> Instance:
        return self.by_role[role]

    def up(self, role: str) -> bool:
        return self.by_role[role].state == "up"

    def describe(self) -> list[dict]:
        return [i.describe() for i in self.by_role.values()]

    async def halt_all(self) -> None:
        await asyncio.gather(*(i.halt() for i in self.by_role.values()))

    def start_supervisor(self) -> None:
        if self._watch is None:
            self._watch = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        while True:
            await asyncio.sleep(2)
            for inst in self.by_role.values():
                if inst.keep_alive and inst.state == "up" and not inst.running():
                    inst.state = "dead"
                    inst.revivals += 1
                    log("revive", f"The {inst.role} engine stopped unexpectedly; restarting it.", role=inst.role)
                    try:
                        await inst.launch(inst.recipe)
                        log("revive", f"The {inst.role} engine is back after {inst.boot_s}s.", role=inst.role)
                    except Exception as ex:
                        log("error", f"Could not restart the {inst.role} engine: {ex}", role=inst.role)


fleet = Fleet()


def within_limits(recipe: Recipe, lim: footprint.Limits) -> Recipe:
    """Lower a recipe's threads to the CPU ceiling; never raises them."""
    return replace(recipe, threads=min(recipe.threads, lim.decode),
                   threads_prefill=min(recipe.threads_prefill or lim.prefill, lim.prefill), background=lim.background)


def for_serving(recipe: Recipe) -> Recipe:
    """Apply the current settings (KV precision, CPU ceiling, cache size, idle unload) to a stored recipe."""
    if recipe.stock:
        return recipe
    return replace(within_limits(recipe, footprint.current()), kv_quant=store.setting("kv_quant"),
                   cache_mb=int(store.setting("prompt_cache_mb")), idle_sleep_s=int(store.setting("idle_sleep_s")))


async def stream(inst: Instance, messages: list[dict], max_tokens: int, temperature: float,
                 http: httpx.AsyncClient, stop: asyncio.Event | None = None) -> AsyncIterator[dict]:
    """Yield {'kind':'delta','text':..} for each piece, then one {'kind':'end', ...stats}."""
    body = {"messages": messages, "stream": True, "max_tokens": max_tokens, "temperature": temperature,
            "cache_prompt": True, "chat_template_kwargs": {"enable_thinking": False}}
    t0 = time.perf_counter()
    first = None
    pieces = 0
    timings: dict = {}
    async with http.stream("POST", inst.base + "/v1/chat/completions", json=body) as resp:
        resp.raise_for_status()
        async for line in resp.aiter_lines():
            if stop is not None and stop.is_set():
                break
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if chunk.get("timings"):
                timings = chunk["timings"]
            for choice in chunk.get("choices", []):
                text = (choice.get("delta") or {}).get("content")
                if text:
                    if first is None:
                        first = time.perf_counter()
                    pieces += 1
                    yield {"kind": "delta", "text": text}
    wall = time.perf_counter() - t0
    out_tokens = int(timings.get("predicted_n") or pieces)
    decode_s = (timings.get("predicted_ms") or 0) / 1000 or (wall - ((first or t0) - t0))
    yield {
        "kind": "end",
        "ttft": round(((first or time.perf_counter()) - t0), 3),
        "tps": round(out_tokens / decode_s, 2) if decode_s > 0 else 0.0,
        "prefill_tps": round(timings.get("prompt_per_second") or 0.0, 1),
        "in_tokens": int(timings.get("prompt_n") or 0),
        "out_tokens": out_tokens,
        "wall": round(wall, 3),
    }


async def complete(inst: Instance, messages: list[dict], max_tokens: int, http: httpx.AsyncClient,
                   temperature: float = 0.0) -> tuple[str, dict]:
    text, stats = [], {}
    async for ev in stream(inst, messages, max_tokens, temperature, http):
        if ev["kind"] == "delta":
            text.append(ev["text"])
        else:
            stats = ev
    return "".join(text), stats
