"""The tuning job: measure every candidate on this machine, check accuracy, choose, then size capacity.

Runs as one background asyncio task and reports progress on the hub ("tune" channel).
"""
from __future__ import annotations

import asyncio
import json
import random
import re
import statistics
import time
from dataclasses import asdict, replace

import httpx
import psutil

from . import catalog, footprint, planner, probe, store
from .config import EVAL_DIR
from .hub import hub, log
from .llama import Recipe, complete, fleet, for_serving, stream, within_limits

LONG_TEXT = (
    "The printing press, developed in the fifteenth century, changed how knowledge spread. Before it, books were "
    "copied by hand, which made them rare and expensive. Movable type allowed hundreds of identical copies to be "
    "produced quickly, lowering prices and encouraging literacy. Scientists could share results faster, religious "
    "reformers reached wider audiences, and standardised spelling slowly emerged. Governments and churches tried to "
    "control what was printed, but pamphlets and newspapers multiplied anyway. Historians often compare its impact "
    "to that of the internet, because both reduced the cost of copying information to nearly nothing. ") * 3

WORKLOAD = [
    ("short", "In one sentence, what is RAM?"),
    ("explain", "Explain how a refrigerator keeps food cold, in about 120 words."),
    ("code", "Write a Python function that returns the n-th Fibonacci number iteratively, with a docstring."),
    ("summarise", "Summarise this text in four bullet points:\n\n" + LONG_TEXT),
]

DEPTHS = {
    "quick": {"repeats": 1, "max_tokens": 96, "eval_per_set": 20, "cooldown_s": 2, "cap_steps": [1, 2, 4, 6], "cap_step_s": 25},
    "full": {"repeats": 3, "max_tokens": 160, "eval_per_set": 50, "cooldown_s": 6, "cap_steps": [1, 2, 4, 6, 8, 10, 12], "cap_step_s": 75},
}

_LETTER = re.compile(r"\b([ABCD])\b")


def load_eval(n_per_set: int) -> list[dict]:
    items = []
    for path in sorted(EVAL_DIR.glob("*.json")):
        rows = json.loads(path.read_text(encoding="utf-8"))
        for r in rows[:n_per_set]:
            if len(r["options"]) <= 4:
                items.append({**r, "set": path.stem})
    return items


def mcq_messages(item: dict) -> list[dict]:
    letters = "ABCD"
    opts = "\n".join(f"{letters[i]}. {o}" for i, o in enumerate(item["options"]))
    return [{"role": "system", "content": "Answer the multiple-choice question with a single letter."},
            {"role": "user", "content": f"{item['q']}\n\n{opts}\n\nAnswer:"}]


def read_choice(text: str) -> int | None:
    m = _LETTER.search(text.strip().upper()[:40])
    return "ABCD".index(m.group(1)) if m else None


class RamPeak:
    """Samples a process's resident memory in the background and keeps the maximum."""

    def __init__(self, pid: int) -> None:
        self.pid, self.peak, self._task = pid, 0.0, None

    async def _run(self) -> None:
        proc = psutil.Process(self.pid)
        while True:
            try:
                self.peak = max(self.peak, proc.memory_info().rss / 2**30)
            except psutil.Error:
                return
            await asyncio.sleep(0.2)

    def __enter__(self):
        self._task = asyncio.create_task(self._run())
        return self

    def __exit__(self, *exc):
        self._task.cancel()


class Tuner:
    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.halt = asyncio.Event()
        self.progress: dict = {"state": "idle"}

    def busy(self) -> bool:
        return bool(self.task and not self.task.done())

    def _report(self, **kw) -> None:
        self.progress.update(kw)
        hub.emit("tune", self.progress)

    def start(self, depth: str = "full", objective: str | None = None) -> dict:
        if self.busy():
            raise RuntimeError("A tuning run is already in progress.")
        if depth not in DEPTHS:
            raise RuntimeError(f"depth must be one of {', '.join(DEPTHS)}")
        self.halt.clear()
        self.task = asyncio.create_task(self._run(depth, objective or store.setting("objective")))
        self.progress = {"state": "running", "depth": depth, "step": "starting", "done": 0, "total": 0, "results": []}
        return self.progress

    def stop(self) -> None:
        self.halt.set()

    # ------------------------------------------------------------------ the run
    async def _run(self, depth: str, objective: str) -> None:
        cfg = DEPTHS[depth]
        hw = probe.snapshot(refresh=True)
        models = catalog.available()
        lim = footprint.current()
        grid = planner.build_grid(models, hw, depth, lim.decode)
        evalset = load_eval(cfg["eval_per_set"])
        # Results only carry over to a run that would measure the same thing the same way.
        signature = [hw["fingerprint"], depth, store.setting("cpu_mode"), store.setting("kv_quant"), len(evalset)]
        run_id, results = resumable(signature)
        if run_id:
            store.run("UPDATE tuning_runs SET state='running', finished=NULL WHERE id=?", (run_id,))
        else:
            run_id = store.run("INSERT INTO tuning_runs(started,state,depth,hardware) VALUES(?,?,?,?)",
                               (time.time(), "running", depth, json.dumps(hw))).lastrowid
        serving = [r for r in ("primary", "lite") if fleet[r].state in ("up", "booting")]
        if serving:
            log("tune", "Pausing the serving engines so measurements are not disturbed.")
            for r in serving:
                await fleet[r].halt()
        total = len(grid) + len({c["model"]["file"] for c in grid}) + 2
        self._report(step="measuring", total=total, hardware=hw)
        log("tune", f"Tuning started ({depth}): {len(grid)} configurations, {len(evalset)} eval questions.")
        if results:
            log("tune", f"Resuming run {run_id}: {len(results)} configurations were already measured.")
        accuracy_by_file: dict[str, float] = {r["file"]: r["accuracy"] for r in results if r.get("accuracy") is not None}
        measured = {r["key"] for r in results}
        self.progress["done"] = len(results) + len(accuracy_by_file)
        self._report(results=[_brief(r) for r in results])
        http = httpx.AsyncClient(timeout=httpx.Timeout(600, connect=5))
        try:
            for cand in grid:
                if self.halt.is_set():
                    raise asyncio.CancelledError
                m = cand["model"]
                recipe = within_limits(Recipe(model_file=m["file"], model_path=m["path"], threads=cand["threads"],
                                              ubatch=cand["ubatch"], slots=1, ctx_per_slot=4096,
                                              kv_quant=store.setting("kv_quant"), tag=cand["why"]), lim)
                if recipe.short() in measured:
                    continue
                self._report(step="measuring", current=recipe.short())
                res = await self._measure(recipe, cfg, http, m["est_ram_gb"])
                res.update({"family": m["family"], "quant": m["quant"], "file": m["file"], "why": cand["why"]})
                if not res.get("error") and m["file"] not in accuracy_by_file:
                    self._report(step="accuracy", current=m["file"])
                    try:
                        accuracy_by_file[m["file"]] = await self._accuracy(evalset, http)
                    except footprint.LowMemory as ex:
                        res.update(error=str(ex), low_memory=True)
                    self.progress["done"] += 1
                res["accuracy"] = accuracy_by_file.get(m["file"])
                res["eval_n"] = len(evalset)
                results.append(res)
                if res.get("low_memory"):
                    log("tune", f"Skipped {res['key']}: {res['error']}.")
                # Save as we go, so a crash or restart costs one configuration rather than the whole run.
                store.run("UPDATE tuning_runs SET report=? WHERE id=?",
                          (json.dumps({"signature": signature, "partial": results}, default=str), run_id))
                self.progress["done"] += 1
                self._report(results=[_brief(r) for r in results])
                await fleet["probe"].halt()
                await asyncio.sleep(cfg["cooldown_s"])

            planner.gate(results, store.setting("accuracy_margin"), store.setting("accuracy_floor"))
            choice = planner.choose(results, objective, hw["ram_budget_gb"], store.setting("target_tps"))
            cap_report, baseline = None, None
            if choice["primary"]:
                self._report(step="capacity", current=choice["primary"]["key"])
                cap_report = await self._capacity(choice["primary"], cfg, hw, http)
                self.progress["done"] += 1
                self._report(step="baseline", current="engine defaults vs tuned")
                baseline = await self._baseline(choice["primary"], cfg, http)
                self.progress["done"] += 1
            report = {"run_id": run_id, "depth": depth, "objective": objective, "hardware": hw,
                      "summary": probe.plain_summary(hw), "results": results, "choice": choice,
                      "capacity": cap_report, "baseline": baseline, "finished": time.time()}
            store.run("UPDATE tuning_runs SET finished=?, state=?, report=? WHERE id=?",
                      (time.time(), "done", json.dumps(report, default=str), run_id))
            self._report(state="done", step="done", report_id=run_id)
            n = cap_report["capacity"] if cap_report else 0
            log("tune", f"Tuning finished: {choice['primary']['key'] if choice['primary'] else 'no winner'}; "
                        f"comfortable concurrency {n}.")
        except asyncio.CancelledError:
            store.run("UPDATE tuning_runs SET finished=?, state=? WHERE id=?", (time.time(), "stopped", run_id))
            self._report(state="stopped", step="stopped")
            log("tune", "Tuning stopped by the operator.")
        except Exception as ex:
            store.run("UPDATE tuning_runs SET finished=?, state=? WHERE id=?", (time.time(), "failed", run_id))
            self._report(state="failed", step="failed", error=str(ex))
            log("error", f"Tuning failed: {ex}")
        finally:
            await fleet["probe"].halt()
            await http.aclose()
            if serving:
                await restore_plan()

    # ------------------------------------------------------------------ measurements
    async def _measure(self, recipe: Recipe, cfg: dict, http: httpx.AsyncClient, est_ram_gb: float) -> dict:
        key = recipe.short()
        try:
            footprint.check_ram(est_ram_gb)
            boot = await fleet["probe"].launch(recipe)
        except Exception as ex:
            return _failed(recipe, ex)
        inst = fleet["probe"]
        await complete(inst, [{"role": "user", "content": "Say hello."}], 16, http)   # warm-up, not counted
        tps, ttft, prefill = [], [], []
        cpu_samples = []
        with RamPeak(inst.proc.pid) as ram:
            psutil.cpu_percent(None)
            for _, prompt in WORKLOAD * cfg["repeats"]:
                try:
                    footprint.check_ram()
                except footprint.LowMemory as ex:
                    return _failed(recipe, ex)
                _, st = await complete(inst, [{"role": "user", "content": prompt}], cfg["max_tokens"], http, 0.2)
                tps.append(st["tps"])
                ttft.append(st["ttft"])
                if st["prefill_tps"]:
                    prefill.append(st["prefill_tps"])
                cpu_samples.append(psutil.cpu_percent(None))
            peak = ram.peak
        med = statistics.median(tps)
        spread = (max(tps) - min(tps)) / med if med else 0
        return {"key": key, "recipe": asdict(recipe), "boot_s": boot, "tps": round(med, 2),
                "ttft": round(statistics.median(ttft), 3), "prefill_tps": round(statistics.median(prefill), 1) if prefill else None,
                "peak_ram_gb": round(peak, 2), "cpu_pct": round(statistics.mean(cpu_samples), 1),
                "noisy": cfg["repeats"] > 1 and spread > 0.25}

    async def _accuracy(self, evalset: list[dict], http: httpx.AsyncClient) -> float | None:
        if not evalset:
            return None
        right = 0
        for item in evalset:
            if self.halt.is_set():
                raise asyncio.CancelledError
            footprint.check_ram()
            text, _ = await complete(fleet["probe"], mcq_messages(item), 4, http)
            right += read_choice(text) == item["answer"]
        return round(100 * right / len(evalset), 1)

    async def _capacity(self, winner: dict, cfg: dict, hw: dict, http: httpx.AsyncClient) -> dict:
        steps_wanted = cfg["cap_steps"]
        slots = max(steps_wanted)
        base = Recipe(**{**winner["recipe"], "slots": slots, "ctx_per_slot": 2048})
        await fleet["probe"].launch(base)
        steps = []
        for users in steps_wanted:
            if self.halt.is_set():
                raise asyncio.CancelledError
            self._report(step="capacity", current=f"{users} simulated users")
            steps.append(await simulate(fleet["probe"], users, cfg["cap_step_s"], http))
            if steps[-1]["tps_median"] < store.setting("target_tps") * 0.6:
                break  # well past the limit; more users only waste time
        await fleet["probe"].halt()
        n = planner.capacity(steps, store.setting("target_tps"), store.setting("target_ttft_s"))
        return {"capacity": n, "steps": steps, "tested_up_to": steps[-1]["users"] if steps else 0,
                "slots_used": slots}

    async def _baseline(self, winner: dict, cfg: dict, http: httpx.AsyncClient) -> dict:
        tuned = Recipe(**winner["recipe"])
        stock = replace(tuned, stock=True, slots=1)
        out = {}
        for name, rec in (("engine_defaults", stock), ("tuned", tuned)):
            await fleet["probe"].launch(rec)
            await complete(fleet["probe"], [{"role": "user", "content": "Say hello."}], 16, http)
            runs, cpu = [], []
            psutil.cpu_percent(None)
            for _ in range(3):
                _, st = await complete(fleet["probe"], [{"role": "user", "content": WORKLOAD[1][1]}], 160, http, 0.2)
                runs.append(st["tps"])
                cpu.append(psutil.cpu_percent(None))
            out[name] = {"tps_median": round(statistics.median(runs), 2), "cpu_pct": round(statistics.mean(cpu), 1),
                         "runs": runs, "label": rec.short()}
            await fleet["probe"].halt()
        d, t = out["engine_defaults"]["tps_median"], out["tuned"]["tps_median"]
        out["gain_pct"] = round(100 * (t - d) / d, 1) if d else None
        return out


async def simulate(inst, users: int, seconds: float, http: httpx.AsyncClient) -> dict:
    """`users` concurrent synthetic users, each asking, reading, thinking, asking again."""
    end = time.time() + seconds
    ttft, tps = [], []

    async def user(i: int) -> None:
        await asyncio.sleep(random.uniform(0, 2))
        while time.time() < end:
            prompt = random.choice(WORKLOAD[:3])[1]
            async for ev in stream(inst, [{"role": "user", "content": prompt}], 160, 0.6, http):
                if ev["kind"] == "end":
                    ttft.append(ev["ttft"])
                    tps.append(ev["tps"])
            await asyncio.sleep(random.uniform(4, 12))

    await asyncio.gather(*(user(i) for i in range(users)))
    srt = sorted(ttft)
    p90 = srt[min(len(srt) - 1, int(0.9 * len(srt)))] if srt else 99.0
    return {"users": users, "answers": len(tps), "tps_median": round(statistics.median(tps), 2) if tps else 0.0,
            "ttft_p90": round(p90, 2)}


def _failed(recipe: Recipe, ex: Exception) -> dict:
    return {"key": recipe.short(), "recipe": asdict(recipe), "error": str(ex), "tps": 0, "ttft": 99, "peak_ram_gb": 99,
            "low_memory": isinstance(ex, footprint.LowMemory)}


def _brief(r: dict) -> dict:
    keep = ("key", "file", "quant", "tps", "ttft", "peak_ram_gb", "accuracy", "error", "noisy", "why")
    return {k: r.get(k) for k in keep}


# ---------------------------------------------------------------------- interrupted runs
RESUME_WITHIN_S = 7 * 86400


def mark_interrupted() -> None:
    """At boot nothing can still be tuning, so a run marked 'running' was cut off by a crash or restart."""
    if store.run("UPDATE tuning_runs SET state='interrupted', finished=? WHERE state='running'", (time.time(),)).rowcount:
        log("tune", "The last tuning run was cut off. Start tuning again to continue from the saved results.")


def resumable(signature: list) -> tuple[int | None, list[dict]]:
    """The newest run, if it was cut short and matches: (its id, results worth keeping). Failures are retried."""
    r = store.rows("SELECT id, started, state, report FROM tuning_runs ORDER BY id DESC LIMIT 1")
    if not r or r[0]["state"] not in ("interrupted", "stopped", "failed") or not r[0]["report"]:
        return None, []
    saved = json.loads(r[0]["report"])
    if saved.get("signature") != signature or time.time() - r[0]["started"] > RESUME_WITHIN_S:
        return None, []
    return r[0]["id"], [x for x in saved["partial"] if not x.get("error")]


# ---------------------------------------------------------------------- plans
def latest_report() -> dict | None:
    r = store.rows("SELECT report FROM tuning_runs WHERE state='done' ORDER BY id DESC LIMIT 1")
    return json.loads(r[0]["report"]) if r else None


def plan_from_report(report: dict, objective: str | None = None) -> dict:
    """Turn a finished report into the recipes to serve. Objective can be changed without re-measuring."""
    hw = report["hardware"]
    choice = report["choice"]
    if objective and objective != report["objective"]:
        choice = planner.choose(report["results"], objective, hw["ram_budget_gb"], store.setting("target_tps"))
    if not choice["primary"]:
        raise RuntimeError(choice["why"])
    cap = (report.get("capacity") or {}).get("capacity") or 2
    slots = max(2, min(8, cap + 1))
    primary = {**choice["primary"]["recipe"], "slots": slots, "ctx_per_slot": 4096, "stock": False}
    lite = None
    if choice["lite"]:
        lite = {**choice["lite"]["recipe"], "slots": slots, "ctx_per_slot": 2048, "stock": False}
    return {"primary": primary, "lite": lite, "capacity": cap, "why": choice["why"],
            "objective": objective or report["objective"], "run_id": report["run_id"]}


async def apply_plan(plan: dict) -> None:
    store.set_setting("active_plan", plan)
    await fleet["primary"].launch(for_serving(Recipe(**plan["primary"])))
    if plan.get("lite"):
        try:
            await fleet["lite"].launch(for_serving(Recipe(**plan["lite"])))
        except Exception as ex:
            log("error", f"Lite engine could not start ({ex}); busy periods will shorten answers instead.")
    else:
        await fleet["lite"].halt()
    log("plan", f"Serving {plan['primary']['model_file']}" + (f" with {plan['lite']['model_file']} as lite" if plan.get("lite") else "")
                + (f"; comfortable concurrency about {plan['capacity']}." if plan.get("capacity") else "; capacity not measured yet."))


async def restore_plan() -> None:
    plan = store.setting("active_plan")
    if plan:
        try:
            await apply_plan(plan)
        except Exception as ex:
            log("error", f"Could not start the saved configuration: {ex}")


async def quickstart() -> dict:
    """No tuning yet: serve the smallest 4-bit model with sensible defaults so chat works immediately."""
    hw = probe.snapshot()
    models = [m for m in catalog.available() if m["quant"] == "Q4_K_M" and m["est_ram_gb"] <= hw["ram_budget_gb"]]
    if not models:
        raise RuntimeError("No 4-bit model found in assets/models.")
    m = models[len(models) // 2] if len(models) > 2 else models[0]
    plan = {"primary": asdict(Recipe(model_file=m["file"], model_path=m["path"], threads=hw["physical_cores"], slots=4)),
            "lite": None, "capacity": None, "why": "Untuned default: run Tune for a measured choice.",
            "objective": "balanced", "run_id": None}
    await apply_plan(plan)
    return plan


tuner = Tuner()
