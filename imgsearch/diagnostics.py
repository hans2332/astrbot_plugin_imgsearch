"""引擎失败日志：只摘取错误字段，原文脱敏后单行输出。"""

import re
from collections.abc import Iterable
from pathlib import Path
from time import monotonic

from astrbot.api import logger
from urllib.parse import unquote

import httpx


_URL = re.compile(r"(?i)\b[a-z][a-z\d+.-]*://[^\s<>\"']+")
_SENSITIVE_FIELD = re.compile(
    r"""(?ix)(?<!\w)["']?(?:[\w-]*(?:cookie|authorization|api[_ -]?key|token|password|secret|signature)
    |rkey|sig|key|session[_-]?id|ipb_member_id|ipb_pass_hash|igneous)["']?\s*[:=].*"""
)


def _redact(text: str, secrets: Iterable[str]) -> str:
    # 整条移除 URL，再检查百分号编码的文本与敏感字段。
    text = unquote(_URL.sub("[url]", text))
    for value in sorted({unquote(v) for v in secrets if v}, key=len, reverse=True):
        text = re.sub(re.escape(value), "[redacted]", text, flags=re.IGNORECASE)
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    text = _URL.sub("[url]", text)
    text = re.sub(r"(?i)\bdata:[^\s]+", "[data]", text)
    text = _SENSITIVE_FIELD.sub("[redacted]", text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+\S+", "[redacted]", text)
    text = re.sub(r"[A-Za-z0-9_+/=-]{32,}", "[redacted]", text)
    return text[:400]


def _upstream_error(response: httpx.Response) -> str:
    # 仅检查已由客户端读完的小型 JSON；不主动读取响应流，也不记录整个响应。
    try:
        if len(response.content) > 65536 or not response.content.lstrip().startswith(b"{"):
            return ""
        payload = response.json()
    except (httpx.ResponseNotRead, ValueError, RecursionError):
        return ""
    if not isinstance(payload, dict):
        return ""
    fields = []
    header = payload.get("header")
    for source, names in (
        (payload, ("code", "error", "message", "msg")),
        (header, ("status", "message")),
    ):
        if isinstance(source, dict):
            for name in names:
                value = source.get(name)
                if type(value) in (str, int) and value != "":
                    fields.append(f"{name}={value}")
    return " ".join(fields)


def failure_detail(exc: Exception, response: httpx.Response | None, secrets: Iterable[str]) -> str:
    parts = []
    if response is not None:
        parts.append(f"last_http={response.status_code}")
    tb = exc.__traceback__
    while tb and tb.tb_next:
        tb = tb.tb_next
    if tb:
        parts.append(f"at={Path(tb.tb_frame.f_code.co_filename).name}:{tb.tb_lineno}")
    parts.append(f"{type(exc).__name__}: {exc}")
    if exc.__cause__ is not None:
        cause = exc.__cause__
        parts.append(f"cause={type(cause).__name__}: {cause}")
    upstream = _upstream_error(response) if response is not None else ""
    upstream = upstream or getattr(exc, "detail", "")
    if isinstance(upstream, str) and upstream:
        parts.append(f"upstream={upstream}")
    return _redact(" ".join(parts), secrets)

def log_stage(search_id: str, stage: str, started: float, outcome: str = "ok") -> None:
    if search_id:
        logger.info(
            "搜图 %s stage=%s elapsed_ms=%.0f outcome=%s",
            search_id, stage, (monotonic() - started) * 1000, outcome,
        )
