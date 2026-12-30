"""In-process publish/subscribe used to push live updates to browsers over SSE."""
from __future__ import annotations

import asyncio
import json
from typing import Any

from . import store


class Hub:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue] = set()
        self.loop: asyncio.AbstractEventLoop | None = None

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def _fanout(self, payload: str) -> None:
        for q in list(self._subs):
            if q.full():
                try:
                    q.get_nowait()   # drop the oldest rather than block the server
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(payload)

    def emit(self, channel: str, data: Any) -> None:
        payload = json.dumps({"channel": channel, "data": data}, ensure_ascii=False, default=str)
        if self.loop is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self.loop:
            self._fanout(payload)
        else:
            self.loop.call_soon_threadsafe(self._fanout, payload)


hub = Hub()


def log(kind: str, text: str, **extra: Any) -> None:
    """Write to the journal and tell every open dashboard."""
    hub.emit("journal", store.note(kind, text, **extra))
