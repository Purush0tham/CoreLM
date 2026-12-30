"""Read the machine: CPU, vector extensions, RAM, disk, OS."""
from __future__ import annotations

import hashlib
import platform
import shutil

import psutil

from .config import HOME, RAM_RESERVE_GB

_cache: dict | None = None


def _cpu_details() -> tuple[str, set[str]]:
    try:
        import cpuinfo  # py-cpuinfo; slow on first call, so cached below
        info = cpuinfo.get_cpu_info()
        return info.get("brand_raw") or platform.processor(), set(info.get("flags", []))
    except Exception:
        return platform.processor() or "unknown CPU", set()


def snapshot(refresh: bool = False) -> dict:
    global _cache
    if _cache is not None and not refresh:
        live = psutil.virtual_memory()
        return {**_cache, "ram_free_gb": round(live.available / 2**30, 2)}
    name, flags = _cpu_details()
    phys = psutil.cpu_count(logical=False) or 1
    logical = psutil.cpu_count(logical=True) or phys
    vm = psutil.virtual_memory()
    disk = shutil.disk_usage(HOME)
    simd = [f for f in ("avx512f", "avx512_vnni", "avx_vnni", "avx2", "fma", "f16c", "neon") if f in flags]
    ram = vm.total / 2**30
    tier = "light" if ram < 7 or phys < 4 else "mid" if ram < 15 or phys < 8 else "heavy"
    fingerprint = hashlib.sha1(f"{name}|{phys}|{logical}|{round(ram)}".encode()).hexdigest()[:8]
    _cache = {
        "cpu": name.strip(),
        "physical_cores": phys,
        "logical_cores": logical,
        "simd": simd,
        "ram_total_gb": round(ram, 2),
        "ram_free_gb": round(vm.available / 2**30, 2),
        "ram_budget_gb": round(max(0.5, ram - RAM_RESERVE_GB), 2),
        "disk_free_gb": round(disk.free / 2**30, 1),
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "tier": tier,
        "fingerprint": fingerprint,
    }
    return _cache


def plain_summary(hw: dict) -> str:
    vec = "AVX-512" if "avx512f" in hw["simd"] else "AVX2" if "avx2" in hw["simd"] else "basic SIMD"
    return (f"{hw['physical_cores']} cores / {hw['logical_cores']} threads with {vec}, "
            f"{hw['ram_total_gb']:.0f} GB RAM ({hw['ram_budget_gb']:.1f} GB usable for models). Tier: {hw['tier']}.")
