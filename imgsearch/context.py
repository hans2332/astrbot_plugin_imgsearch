"""按消息到达顺序保留会话图片与有字节上限的附件快照。"""

import time
from bisect import bisect_right
from dataclasses import dataclass
from itertools import count

from .images import Attachment

# 单个来源允许 20 MiB，双来源快照最多 40 MiB。全局预算可同时保留至少三张上限双来源图。
MAX_CONTEXT_FILE_BYTES = 128 * 1024 * 1024


@dataclass(frozen=True, order=True)
class _Arrival:
    time: float
    sequence: int


@dataclass(frozen=True)
class ContextImage:
    attachment: Attachment
    sender_id: str
    arrival: _Arrival

    @property
    def captured_at(self) -> float:
        return self.arrival.time

    @property
    def cached_bytes(self) -> int:
        data = self.attachment.content
        reference = self.attachment.reference_content
        return len(data or b"") + (len(reference or b"") if reference is not data else 0)


class ImageContext:
    def __init__(self):
        self._sessions: dict[str, list[ContextImage]] = {}
        self._last_used: dict[str, _Arrival] = {}
        self._sequence = count()
        self.cached_bytes = 0

    def mark_arrival(self, now: float | None = None) -> _Arrival:
        return _Arrival(time.monotonic() if now is None else now, next(self._sequence))

    def record(
        self,
        origin: str,
        sender_id: str,
        attachment: Attachment,
        *,
        max_images: int,
        ttl_seconds: float,
        max_sessions: int,
        now: float | None = None,
        arrival: _Arrival | None = None,
    ) -> None:
        now = time.monotonic() if now is None else now
        self._prune(now, ttl_seconds)
        arrival = arrival if arrival is not None else self.mark_arrival(now)
        if ttl_seconds > 0 and now - arrival.time > ttl_seconds:
            return
        entries = self._sessions.setdefault(origin, [])
        self._last_used[origin] = max(self._last_used.get(origin, arrival), arrival)
        entry = ContextImage(attachment, sender_id, arrival)
        index = bisect_right(entries, arrival, key=lambda image: image.arrival)
        if index < len(entries) and self._same_attachment(entries[index], entry):
            return
        if index and self._same_attachment(entries[index - 1], entry):
            index -= 1
            self.cached_bytes -= entries.pop(index).cached_bytes
        entries.insert(index, entry)
        self.cached_bytes += entry.cached_bytes

        while len(entries) > max_images:
            self._remove(origin, 0)
        while len(self._sessions) > max_sessions:
            least_recent = min(self._last_used, key=self._last_used.__getitem__)
            self.cached_bytes -= sum(image.cached_bytes for image in self._sessions.pop(least_recent))
            del self._last_used[least_recent]
        while self.cached_bytes > MAX_CONTEXT_FILE_BYTES:
            _, oldest_origin, oldest_index = min(
                (image.arrival, origin, i)
                for origin, images in self._sessions.items()
                for i, image in enumerate(images)
                if image.cached_bytes
            )
            self._remove(oldest_origin, oldest_index)

    @staticmethod
    def _same_attachment(first: ContextImage, second: ContextImage) -> bool:
        return first.sender_id == second.sender_id and first.attachment == second.attachment

    def _remove(self, origin: str, index: int) -> None:
        entries = self._sessions[origin]
        self.cached_bytes -= entries.pop(index).cached_bytes
        if not entries:
            del self._sessions[origin]
            del self._last_used[origin]

    def latest(
        self, origin: str, sender_id: str, *, ttl_seconds: float, now: float | None = None
    ) -> ContextImage | None:
        now = time.monotonic() if now is None else now
        self._prune(now, ttl_seconds)
        entries = self._sessions.get(origin)
        if not entries:
            return None
        self._last_used[origin] = self.mark_arrival(now)
        return next((entry for entry in reversed(entries) if entry.sender_id == sender_id), None)

    def _prune(self, now: float, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        for origin, entries in list(self._sessions.items()):
            while entries and now - entries[0].captured_at > ttl_seconds:
                self._remove(origin, 0)

    def clear(self) -> None:
        self._sessions.clear()
        self._last_used.clear()
        self.cached_bytes = 0
