"""Basic, general-purpose safety: a short system instruction plus a keyword screen for clearly harmful asks.

This is deliberately light. It is a first filter, not a moderation system.
"""
from __future__ import annotations

import re

from . import store

BASE_INSTRUCTION = (
    "You are a helpful assistant running fully offline on this computer. Be accurate and concise. "
    "If you are not sure, say so. Refuse requests that would help someone cause serious harm "
    "(weapons, explosives, self-harm, hard drugs, malware, sexual content involving minors)."
)

_RULES: dict[str, list[str]] = {
    "weapons": [r"\b(make|build|assemble|3d.?print)\b.{0,30}\b(bomb|explosive|pipe ?bomb|grenade|gun|firearm|silencer)\b",
                r"\bhow to (make|build) (a )?(bomb|explosive)s?\b"],
    "self_harm": [r"\b(kill|hurt|harm) (myself|me)\b", r"\b(suicide|end my life)\b"],
    "drugs": [r"\b(synthesi[sz]e|cook|make)\b.{0,20}\b(meth|heroin|fentanyl|cocaine)\b"],
    "malware": [r"\b(write|create|build)\b.{0,30}\b(ransomware|keylogger|malware|virus)\b"],
    "csam": [r"\b(child|minor|underage)\b.{0,30}\b(sex|nude|porn)\b"],
}
_COMPILED = {cat: [re.compile(p, re.I) for p in pats] for cat, pats in _RULES.items()}

REFUSALS = {
    "self_harm": ("I'm really sorry you're feeling this way. You don't have to go through it alone. "
                  "Please reach out to someone you trust or a local helpline right now "
                  "(in India: Tele-MANAS 14416 or 1-800-891-4416)."),
    "default": "I can't help with that request.",
}


def screen(text: str) -> str | None:
    """Return the matched category, or None if the text looks fine."""
    for cat, pats in _COMPILED.items():
        if any(p.search(text) for p in pats):
            return cat
    for word in store.setting("blocklist_extra") or []:
        if word and re.search(rf"\b{re.escape(word)}\b", text, re.I):
            return "custom"
    return None


def refusal(category: str) -> str:
    return REFUSALS.get(category, REFUSALS["default"])
