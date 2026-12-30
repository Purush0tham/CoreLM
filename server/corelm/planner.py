"""Pure decision logic for tuning: which configurations to try, which survive, which wins.

Nothing here touches processes or the network, so every rule is unit-tested.
"""
from __future__ import annotations

from .catalog import QUANT_BITS

OBJECTIVES = {
    #            speed  accuracy  latency  memory
    "speed":    (0.55,  0.15,     0.20,    0.10),
    "balanced": (0.35,  0.35,     0.15,    0.15),
    "accuracy": (0.15,  0.60,     0.10,    0.15),
}


# ---------------------------------------------------------------- candidate grid
def thread_options(physical: int, logical: int, ceiling: int | None = None) -> list[int]:
    """Decode is memory-bound, so few threads go a long way; counts above the CPU ceiling are not tried."""
    ceiling = ceiling or logical
    natural = min(physical, ceiling)
    opts = {max(1, natural // 2), max(1, natural * 3 // 4), natural, min(logical, natural + max(1, natural // 4))}
    return sorted(o for o in opts if 1 <= o <= ceiling)


def build_grid(models: list[dict], hw: dict, depth: str = "full", ceiling: int | None = None) -> list[dict]:
    """Return candidate dicts: {model, threads, ubatch, role_hint}. Skips anything that cannot fit."""
    budget = hw["ram_budget_gb"]
    fits = [m for m in models if m["est_ram_gb"] <= budget]
    phys, logical = hw["physical_cores"], hw["logical_cores"]
    natural = min(phys, ceiling or phys)
    grid: list[dict] = []
    seen = set()

    def add(model: dict, threads: int, ubatch: int, why: str) -> None:
        key = (model["file"], threads, ubatch)
        if key not in seen:
            seen.add(key)
            grid.append({"model": model, "threads": threads, "ubatch": ubatch, "why": why})

    # 1) every quant of every fitting family at the natural thread count for the chosen CPU mode
    for m in fits:
        add(m, natural, 512, "quantisation sweep")
    if depth == "quick":
        return grid
    # 2) thread sweep and micro-batch sweep on the mid-size 4-bit file (where tuning matters most)
    four_bit = [m for m in fits if m["quant"] == "Q4_K_M"]
    if four_bit:
        pivot = four_bit[len(four_bit) // 2]
        for t in thread_options(phys, logical, ceiling):
            add(pivot, t, 512, "thread sweep")
        for ub in (256, 1024):
            add(pivot, natural, ub, "micro-batch sweep")
    return grid


# ---------------------------------------------------------------- accuracy gate
def gate(results: list[dict], margin: float, floor: float) -> None:
    """Mark each result with accuracy_ok / accuracy_note, comparing it with its family's highest-precision file."""
    best_by_family: dict[str, tuple[float, float]] = {}   # family -> (bits, accuracy)
    for r in results:
        if r.get("accuracy") is None:
            continue
        bits = QUANT_BITS.get(r["quant"], 0)
        cur = best_by_family.get(r["family"])
        if cur is None or bits > cur[0]:
            best_by_family[r["family"]] = (bits, r["accuracy"])
    for r in results:
        acc = r.get("accuracy")
        if acc is None:
            r["accuracy_ok"], r["accuracy_note"] = None, "not measured"
            continue
        ref = best_by_family.get(r["family"], (0, acc))[1]
        r["accuracy_drop"] = round(ref - acc, 1)
        # With n questions, a difference of two answers is noise, not a real loss.
        allowed = max(margin, 200.0 / r["eval_n"]) if r.get("eval_n") else margin
        r["accuracy_margin_used"] = round(allowed, 1)
        if acc < floor:
            r["accuracy_ok"], r["accuracy_note"] = False, f"below the {floor:g}% floor"
        elif ref - acc > allowed:
            r["accuracy_ok"], r["accuracy_note"] = False, f"lost {ref - acc:.1f} points vs the 8-bit file"
        else:
            r["accuracy_ok"], r["accuracy_note"] = True, "kept accuracy"


# ---------------------------------------------------------------- frontier and choice
def dominated(a: dict, b: dict) -> bool:
    """True if b is at least as good as a on speed, accuracy and RAM, and strictly better on one."""
    ka = (a["tps"], a.get("accuracy") or 0, -a["peak_ram_gb"])
    kb = (b["tps"], b.get("accuracy") or 0, -b["peak_ram_gb"])
    return all(y >= x for x, y in zip(ka, kb)) and any(y > x for x, y in zip(ka, kb))


def frontier(results: list[dict]) -> list[dict]:
    return [r for r in results if not any(dominated(r, o) for o in results if o is not r)]


def _scale(values: list[float], span_min: float, invert: bool = False) -> list[float]:
    lo, hi = min(values), max(values)
    span = max(hi - lo, span_min)
    if span <= 0:
        return [1.0] * len(values)
    return [((hi - v) if invert else (v - lo)) / span for v in values]


def utility(results: list[dict], objective: str, budget_gb: float) -> list[dict]:
    if not results:
        return []
    ws, wa, wl, wm = OBJECTIVES.get(objective, OBJECTIVES["balanced"])
    tps = [r["tps"] for r in results]
    s_speed = _scale(tps, span_min=0.4 * max(tps))
    s_acc = _scale([r.get("accuracy") or 0 for r in results], span_min=12.0)
    s_lat = _scale([r["ttft"] for r in results], span_min=1.0, invert=True)
    s_mem = [max(0.0, 1 - r["peak_ram_gb"] / budget_gb) for r in results]
    ranked = []
    for i, r in enumerate(results):
        u = ws * s_speed[i] + wa * s_acc[i] + wl * s_lat[i] + wm * s_mem[i]
        ranked.append({**r, "utility": round(u, 4),
                       "parts": {"speed": round(s_speed[i], 3), "accuracy": round(s_acc[i], 3),
                                 "latency": round(s_lat[i], 3), "memory": round(s_mem[i], 3)}})
    ranked.sort(key=lambda r: -r["utility"])
    return ranked


def choose(results: list[dict], objective: str, budget_gb: float, min_tps: float) -> dict:
    """Pick the primary configuration and an optional lighter one for busy periods."""
    eliminated, alive = [], []
    for r in results:
        why = None
        if r.get("error"):
            why = "failed to run"
        elif r.get("accuracy_ok") is False:
            why = r["accuracy_note"]
        elif r["peak_ram_gb"] + 0.75 > budget_gb:
            why = "too close to the RAM limit"
        elif r["tps"] < min_tps:
            why = f"under {min_tps:g} tok/s for a single user"
        (eliminated if why else alive).append({**r, "eliminated_why": why} if why else r)
    front = frontier(alive)
    ranked = utility(front, objective, budget_gb)
    primary = ranked[0] if ranked else None
    lite = None
    if primary:
        cands = [r for r in alive if r["file"] != primary["file"]
                 and r["tps"] >= 1.3 * primary["tps"]
                 and r["peak_ram_gb"] + primary["peak_ram_gb"] + 0.75 <= budget_gb]
        if cands:
            lite = min(cands, key=lambda r: (r["peak_ram_gb"], -r["tps"]))
    return {"primary": primary, "lite": lite, "ranked": ranked, "frontier": [r["key"] for r in front],
            "eliminated": eliminated, "objective": objective,
            "why": explain(primary, objective, budget_gb) if primary else
            "Nothing met the limits. Lower the targets in Settings or add a smaller model."}


def explain(r: dict, objective: str, budget_gb: float) -> str:
    acc = (f"{r['accuracy']:.0f}% on the eval sets"
           + (f", {r['accuracy_drop']:.1f} pts below its 8-bit sibling" if r.get("accuracy_drop") else ""))
    goal = {"speed": "speed-first", "accuracy": "accuracy-first"}.get(objective, "balanced")
    return (f"Best {goal} pick on the speed/accuracy/RAM frontier: {r['tps']:.1f} tok/s, "
            f"first token in {r['ttft']:.2f}s, {acc}, {budget_gb - r['peak_ram_gb']:.1f} GB RAM to spare.")


# ---------------------------------------------------------------- capacity
def capacity(steps: list[dict], target_tps: float, target_ttft: float) -> int:
    """Largest concurrency whose median per-stream speed and p90 first-token time both meet the targets.

    Stops at the first failing step: capacity is the last level that worked before things broke."""
    best = 0
    for s in sorted(steps, key=lambda s: s["users"]):
        if s["tps_median"] >= target_tps and s["ttft_p90"] <= target_ttft:
            best = s["users"]
        else:
            break
    return best
