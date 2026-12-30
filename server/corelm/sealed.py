"""Join codes and encryption for traffic between office PCs.

The join code is the only secret. It is random (100 bits), so it cannot be guessed, and every message between PCs
is encrypted and authenticated with a key derived from it. A PC without the code can neither read nor send anything.
"""
from __future__ import annotations

import base64
import collections
import hashlib
import json
import os
import secrets
import time

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no I, O, 0 or 1
CODE_LEN = 20
MAX_AGE_S = 300                                  # tolerates office clocks that disagree a little


class Rejected(Exception):
    """Not from this office, tampered with, too old, or a repeat."""


def new_code() -> str:
    raw = "".join(secrets.choice(ALPHABET) for _ in range(CODE_LEN))
    return "-".join(raw[i:i + 5] for i in range(0, CODE_LEN, 5))


def tidy(code: str) -> str:
    raw = "".join(c for c in code.upper() if c.isalnum())
    if len(raw) != CODE_LEN or any(c not in ALPHABET for c in raw):
        raise ValueError("That is not a valid join code. It has 20 letters and numbers.")
    return raw


class Box:
    def __init__(self, code: str) -> None:
        self._aead = AESGCM(hashlib.sha256(b"corelm-office-key|" + tidy(code).encode()).digest())
        self._seen: collections.OrderedDict[bytes, float] = collections.OrderedDict()

    def seal(self, purpose: str, obj: dict) -> str:
        nonce = os.urandom(12)
        body = json.dumps({"at": time.time(), "d": obj}, ensure_ascii=False, default=str).encode()
        return base64.b64encode(nonce + self._aead.encrypt(nonce, body, purpose.encode())).decode()

    def open(self, purpose: str, token: str | bytes, once: bool = False) -> dict:
        try:
            raw = base64.b64decode(token, validate=True)
            msg = json.loads(self._aead.decrypt(raw[:12], raw[12:], purpose.encode()))
        except (InvalidTag, ValueError) as ex:
            raise Rejected("unreadable") from ex
        now = time.time()
        if abs(now - msg["at"]) > MAX_AGE_S:
            raise Rejected("too old: check that both PCs show the same time")
        if once:
            while self._seen and next(iter(self._seen.values())) < now - 2 * MAX_AGE_S:
                self._seen.popitem(last=False)
            if raw[:12] in self._seen:
                raise Rejected("repeat")
            self._seen[raw[:12]] = now
        return msg["d"]
