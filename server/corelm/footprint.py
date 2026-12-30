"""How much of the computer CoreLM may use.

Writing tokens is limited by memory bandwidth, not by core count, so half the cores give most of the speed for
about half the CPU time. Each mode sets a thread ceiling for writing and for reading prompts, and whether the
engine yields to other programs.
"""
from __future__ import annotations

from dataclasses import dataclass

import psutil

from . import store

MODES = ("gentle", "balanced", "full")
LOW_RAM_GB = 0.8          # below this, Windows starts swapping and everything crawls
LAUNCH_HEADROOM_GB = 0.8  # must stay free after a model has loaded


class LowMemory(RuntimeError):
    """The PC is short of free RAM right now; the same work may succeed later."""


@dataclass(frozen=True)
class Limits:
    decode: int         # most threads while writing
    prefill: int        # most threads while reading the prompt
    background: bool    # below-normal priority and no busy-waiting


def limits_for(mode: str, physical: int, logical: int) -> Limits:
    if mode == "full":
        return Limits(logical, logical, False)
    share = 0.75 if mode == "balanced" else 0.5
    n = max(1, int(physical * share))
    return Limits(n, n, True)


def current() -> Limits:
    logical = psutil.cpu_count(logical=True) or 1
    return limits_for(store.setting("cpu_mode"), psutil.cpu_count(logical=False) or logical, logical)


def free_ram_gb() -> float:
    return psutil.virtual_memory().available / 2**30


def check_ram(needed_gb: float = 0.0) -> None:
    """Raise LowMemory if loading `needed_gb` more (or simply carrying on) would exhaust RAM."""
    free = free_ram_gb()
    if needed_gb and free < needed_gb + LAUNCH_HEADROOM_GB:
        raise LowMemory(f"needs about {needed_gb:.1f} GB but only {free:.1f} GB is free; close some apps and tune again")
    if free < LOW_RAM_GB:
        raise LowMemory(f"stopped early: only {free:.1f} GB of RAM was left")
