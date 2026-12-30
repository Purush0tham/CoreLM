"""What models are on disk and roughly how much RAM each needs."""
from __future__ import annotations

import json
import re

from .config import MANIFEST, MODEL_DIR

QUANT_BITS = {"Q4_K_M": 4.8, "Q5_K_M": 5.7, "Q6_K": 6.6, "Q8_0": 8.5, "F16": 16.0}
_NAME = re.compile(r"^(?P<family>.+?)-(?P<quant>Q\d_[A-Z0-9_]+|F16|BF16)\.gguf$", re.I)


def parse(name: str) -> dict | None:
    m = _NAME.match(name)
    if not m:
        return None
    family = m["family"]
    size_m = re.search(r"(\d+(?:\.\d+)?)B", family)
    return {"file": name, "family": family, "quant": m["quant"].upper(),
            "params_b": float(size_m.group(1)) if size_m else None}


def available() -> list[dict]:
    meta = {}
    if MANIFEST.exists():
        meta = json.loads(MANIFEST.read_text()).get("models", {})
    out = []
    for p in sorted(MODEL_DIR.glob("*.gguf")):
        info = parse(p.name)
        if not info:
            continue
        gb = p.stat().st_size / 2**30
        info.update({
            "path": str(p),
            "file_gb": round(gb, 2),
            # weights + KV cache and scratch buffers for a few parallel streams
            "est_ram_gb": round(gb * 1.12 + 0.35, 2),
            "sha256": meta.get(p.name, {}).get("sha256"),
        })
        out.append(info)
    out.sort(key=lambda m: (m["params_b"] or 0, QUANT_BITS.get(m["quant"], 9)))
    return out


def reference_for(model: dict, models: list[dict]) -> dict | None:
    """The highest-precision file of the same family: the accuracy yardstick."""
    same = [m for m in models if m["family"] == model["family"]]
    return max(same, key=lambda m: QUANT_BITS.get(m["quant"], 0), default=None)
