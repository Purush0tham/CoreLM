"""Pure rules: how hard a question looks, and which PC should answer it."""
from __future__ import annotations

import re

_HARD = re.compile(
    r"\b(prove|derive|debug|refactor|algorithm|optimi[sz]e|analy[sz]e|compare|contrast|trade-?offs?|step by step|"
    r"calculate|solve|equation|contract|clause|strategy|plan|design|architecture|write (?:a|the) (?:program|function|"
    r"script|query|report|proposal)|sql|python|javascript|java|c\+\+|excel formula)\b", re.I)

TYPICAL_TOKENS = 200


def looks_hard(messages: list[dict]) -> bool:
    """Simple rules for now; this is the decision a fine-tuned small model is meant to take over."""
    q = messages[-1]["content"]
    points = len(_HARD.findall(q)) * 2 + (2 if "```" in q else 0) + min(3, len(q) // 400) + (q.count("?") > 1)
    return points >= 2


def wait_estimate(n: dict) -> float:
    """Rough seconds until a typical answer finishes there: sharing slows streams, a full PC also queues."""
    sharing = 1 + 0.6 * min(n["busy"], n["slots"])
    lines = 1 + max(0, n["busy"] + n["waiting"] + 1 - n["slots"]) / max(1, n["slots"])
    return TYPICAL_TOKENS / max(0.5, n["tps"]) * sharing * lines


def can_take(n: dict) -> bool:
    if not n["ready"]:
        return False
    if n["mine"]:
        return True                       # your own question may always run on your own PC
    if n["presence"] == "busy" or n["paused"]:
        return False
    return n["presence"] == "away" or n["guests"] < 1


def choose(nodes: list[dict], hard: bool, exclude: frozenset | set = frozenset()) -> dict | None:
    """The cheapest PC. Hard questions pay a penalty on small models, easy ones only care about time."""
    open_ = [n for n in nodes if n["id"] not in exclude and can_take(n)]
    if not open_:
        return None
    biggest = max(n["params_b"] for n in open_) or 1

    def cost(n: dict) -> float:
        c = wait_estimate(n)
        if hard:
            c += 60 * (1 - n["params_b"] / biggest)
        if n["mine"]:
            c += 30 if n["presence"] == "busy" else -2
        elif n["presence"] == "using":
            c *= 1.3
        return c
    return min(open_, key=lambda n: (cost(n), n["id"]))
