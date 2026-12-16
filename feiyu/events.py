import asyncio
from datetime import datetime, timezone
import json


def _stamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class EventHub:
    """In-process fan-out of state changes so dashboards and integrations update in real time."""

    def __init__(self, queue_size: int = 32):
        self.queue_size = queue_size
        self.revision = 0
        self._subscribers: set[asyncio.Queue] = set()

    @property
    def listeners(self) -> int:
        return len(self._subscribers)

    def subscribe(self) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=self.queue_size)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue):
        self._subscribers.discard(queue)

    def notify(self, kind: str):
        self.revision += 1
        payload = {"kind": kind, "at": _stamp(), "revision": self.revision}
        for queue in tuple(self._subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(payload)


def format_sse(event: str, data: dict | None = None) -> str:
    lines = [f"event: {event}"]
    if data is not None:
        lines.append(f"data: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}")
    return "\n".join(lines) + "\n\n"


async def event_stream(hub: EventHub, *, keepalive: float = 15.0):
    """Yield Server-Sent Events: one `ready` frame, then `update` frames and keepalive comments."""
    queue = hub.subscribe()
    try:
        yield format_sse("ready", {"revision": hub.revision, "at": _stamp()})
        while True:
            try:
                payload = await asyncio.wait_for(queue.get(), timeout=keepalive)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            yield format_sse("update", payload)
    finally:
        hub.unsubscribe(queue)
