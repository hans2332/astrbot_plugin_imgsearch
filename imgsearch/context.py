"""会话图片上下文：记住每个会话最近的图片，供稍后搜图时回退使用。

只保存附件引用（与待选图片相同的 Attachment），不保存图片内容；
真正搜索时仍走参考图读取与同一性校验，引用失效会按既有错误提示处理。
"""

import time
from collections import OrderedDict, deque
from dataclasses import dataclass

from .images import Attachment


@dataclass(frozen=True)
class ContextImage:
    attachment: Attachment
    sender_id: str
    captured_at: float


class ImageContext:
    def __init__(self):
        self._sessions: OrderedDict[str, deque[ContextImage]] = OrderedDict()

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
    ) -> None:
        now = time.monotonic() if now is None else now
        self._prune(now, ttl_seconds)
        entries = self._sessions.get(origin)
        if entries is None:
            entries = self._sessions[origin] = deque()
        self._sessions.move_to_end(origin)
        entry = ContextImage(attachment, sender_id, now)
        if entries and entries[-1].attachment == attachment and entries[-1].sender_id == sender_id:
            entries[-1] = entry  # 同一张图重复出现只刷新时间，不重复占位。
        else:
            entries.append(entry)
        while len(entries) > max_images:
            entries.popleft()
        while len(self._sessions) > max_sessions:
            self._sessions.popitem(last=False)

    def latest(
        self, origin: str, sender_id: str, *, ttl_seconds: float, now: float | None = None
    ) -> ContextImage | None:
        now = time.monotonic() if now is None else now
        self._prune(now, ttl_seconds)
        entries = self._sessions.get(origin)
        if not entries:
            return None
        self._sessions.move_to_end(origin)
        return next((entry for entry in reversed(entries) if entry.sender_id == sender_id), None)

    def _prune(self, now: float, ttl_seconds: float) -> None:
        if ttl_seconds <= 0:
            return
        for origin in list(self._sessions):
            entries = self._sessions[origin]
            while entries and now - entries[0].captured_at > ttl_seconds:
                entries.popleft()
            if not entries:
                del self._sessions[origin]

    def clear(self) -> None:
        self._sessions.clear()
