"""Load governor: turns live latency numbers into a service level.

Levels, from gentlest to strictest:
    full   - every request goes to the primary engine
    lite   - new requests go to the lighter engine (or get shorter answers if there is none)
    shed   - short answers only, and new requests wait in line

A single "pressure" number summarises how far the system is from its targets (1.0 = exactly at the limit).
It is smoothed with an exponential moving average, and the level only moves after the pressure has stayed
past a threshold for a hold time, so a single slow answer never causes flapping.
"""
from __future__ import annotations

from dataclasses import dataclass, field

LEVELS = ("full", "lite", "shed")
RAISE_AT, LOWER_AT = 1.0, 0.55        # pressure thresholds
RAISE_HOLD_S, LOWER_HOLD_S = 15.0, 45.0
ALPHA = 0.35                           # EWMA weight of the newest sample


@dataclass
class Sample:
    at: float
    ttft_p90: float | None
    tps_median: float | None
    waiting: int
    slots: int
    ram_free_gb: float


@dataclass
class GovernorState:
    level: str = "full"
    pressure: float = 0.0
    above_since: float | None = None
    below_since: float | None = None
    pinned: str | None = None
    trail: list = field(default_factory=list)


def raw_pressure(s: Sample, target_ttft: float, target_tps: float) -> tuple[float, str]:
    """Return (pressure, the factor that dominates it) for one sample."""
    parts = {"idle": 0.0}
    if s.ttft_p90 is not None:
        parts["first-token wait"] = s.ttft_p90 / target_ttft
    if s.tps_median is not None and s.tps_median > 0:
        parts["writing speed"] = target_tps / s.tps_median
    if s.waiting:
        parts["queue"] = 1.0 + s.waiting / max(1, s.slots)
    if s.ram_free_gb < 0.4:
        parts["low RAM"] = 1.5
    worst = max(parts, key=parts.get)
    return parts[worst], worst


def step(st: GovernorState, s: Sample, target_ttft: float, target_tps: float) -> str | None:
    """Advance the state by one sample. Returns a plain-English reason when the level changes."""
    if st.pinned in LEVELS:
        if st.level != st.pinned:
            prev, st.level = st.level, st.pinned
            st.above_since = st.below_since = None
            return f"Level pinned to '{st.pinned}' by the operator (was '{prev}')."
        return None

    p, cause = raw_pressure(s, target_ttft, target_tps)
    st.pressure = ALPHA * p + (1 - ALPHA) * st.pressure

    if st.pressure >= RAISE_AT:
        st.below_since = None
        st.above_since = st.above_since if st.above_since is not None else s.at
    elif st.pressure <= LOWER_AT:
        st.above_since = None
        st.below_since = st.below_since if st.below_since is not None else s.at
    else:
        st.above_since = st.below_since = None

    i = LEVELS.index(st.level)
    if st.above_since is not None and s.at - st.above_since >= RAISE_HOLD_S and i < len(LEVELS) - 1:
        st.level, st.above_since = LEVELS[i + 1], None
        return (f"Moved to '{st.level}': pressure {st.pressure:.2f} for {RAISE_HOLD_S:.0f}s, "
                f"driven by {cause} (p90 first token {fmt(s.ttft_p90)}s, median {fmt(s.tps_median)} tok/s, "
                f"{s.waiting} waiting).")
    if st.below_since is not None and s.at - st.below_since >= LOWER_HOLD_S and i > 0:
        st.level, st.below_since = LEVELS[i - 1], None
        return f"Relaxed to '{st.level}': pressure stayed under {LOWER_AT} for {LOWER_HOLD_S:.0f}s."
    return None


def fmt(v: float | None) -> str:
    return "–" if v is None else f"{v:.1f}"
