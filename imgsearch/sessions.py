"""等待选择的状态按会话和发送者隔离。"""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from .images import Attachment

SessionKey = tuple[str, str]


@dataclass(frozen=True)
class PendingImage:
    attachment: Attachment
    reference: asyncio.Task[list[float] | None]
    search_id: str = ""
    reference_model_path: Path | None = None


class PendingSessions:
    def __init__(self):
        self._waiting: dict[SessionKey, PendingImage | None] = {}
        self._timers: dict[SessionKey, asyncio.TimerHandle] = {}

    def __contains__(self, key: SessionKey) -> bool:
        return key in self._waiting

    def get(self, key: SessionKey) -> PendingImage | None:
        return self._waiting.get(key)

    def put(self, key: SessionKey, pending: PendingImage, timeout: float) -> None:
        self.discard(key)
        self._waiting[key] = pending
        self._timers[key] = asyncio.get_running_loop().call_later(timeout, self._expire, key, timeout)

    def _expire(self, key: SessionKey, timeout: float) -> None:
        # 释放图片引用，只保留短期过期标记以便解释迟到的选择。
        self._waiting[key] = None
        self._timers[key] = asyncio.get_running_loop().call_later(timeout, self.discard, key)

    def discard(self, key: SessionKey) -> None:
        self._waiting.pop(key, None)
        if timer := self._timers.pop(key, None):
            timer.cancel()

    def clear(self) -> None:
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        self._waiting.clear()
