"""Is someone using this PC, and are their programs busy? Decides how much of it the office may borrow."""
from __future__ import annotations

import os
import time

import psutil

from .footprint import LOW_RAM_GB

AWAY_AFTER_S = 120
BUSY_CPU, CALM_CPU = 55.0, 35.0     # percent used by everything except CoreLM
ALPHA = 0.3


def idle_seconds() -> float:
    """Seconds since the last key press or mouse move (Windows); elsewhere the PC counts as in use."""
    if os.name != "nt":
        return 0.0
    import ctypes

    class LastInput(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint), ("tick", ctypes.c_uint)]

    info = LastInput(ctypes.sizeof(LastInput), 0)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    return ((ctypes.windll.kernel32.GetTickCount() - info.tick) & 0xFFFFFFFF) / 1000


def judge(previous: str, others_cpu: float, idle_s: float, ram_free_gb: float) -> str:
    """busy = lend nothing, using = lend a little, away = lend everything. Two thresholds stop flapping."""
    limit = CALM_CPU if previous == "busy" else BUSY_CPU
    if others_cpu > limit or ram_free_gb < LOW_RAM_GB * (1.5 if previous == "busy" else 1.0):
        return "busy"
    return "away" if idle_s >= AWAY_AFTER_S else "using"


class Watch:
    def __init__(self) -> None:
        self.state = "using"
        self.others_cpu = 0.0
        self._last: tuple[float, dict[int, float]] | None = None
        psutil.cpu_percent(None)

    def _own_cpu(self) -> float:
        me, now, used = psutil.Process(), time.perf_counter(), {}
        for p in [me, *me.children(recursive=True)]:
            try:
                t = p.cpu_times()
                used[p.pid] = t.user + t.system
            except psutil.Error:
                pass
        last, self._last = self._last, (now, used)
        if last is None or now <= last[0]:
            return 0.0
        spent = sum(v - last[1].get(pid, v) for pid, v in used.items())
        return 100 * spent / (now - last[0]) / (psutil.cpu_count() or 1)

    def sample(self) -> str:
        others = max(0.0, psutil.cpu_percent(None) - self._own_cpu())
        self.others_cpu = ALPHA * others + (1 - ALPHA) * self.others_cpu
        self.state = judge(self.state, self.others_cpu, idle_seconds(), psutil.virtual_memory().available / 2**30)
        return self.state
