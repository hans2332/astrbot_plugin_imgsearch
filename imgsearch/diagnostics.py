"""引擎失败日志：只摘取错误字段，原文脱敏后单行输出。"""

import html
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
_TITLE_RE = re.compile(r"(?is)<title\b[^>]*>(.*?)</title>")
_CAPTCHA_FORM_RE = re.compile(r"""(?i)(?:<form\b[^>]*action\s*=\s*["'][^"']*captcha|\bid\s*=\s*["'](?:captcha|captcha-form|challenge-form)["'])""")
_PASSWORD_INPUT_RE = re.compile(r"""(?i)<input\b[^>]*type\s*=\s*["']password["']""")

_CAPTCHA_PATHS = ("/sorry", "/showcaptcha", "/checkcaptcha", "/captcha", "/verify")
_CAPTCHA_SUFFIXES = ("/verify.html", "/captcha.html")
_CAPTCHA_TEXT = (
    "smartcaptcha", "checkboxcaptcha", "g-recaptcha", "h-captcha", "cf-turnstile",
    "verify you are human", "human verification", "are you not a robot",
    "i'm not a robot", "вы не робот", "unusual traffic", "robot check",
    "人机验证", "安全验证", "验证码", "проверка капчи",
    "just a moment...", "checking your browser...",
)
_LOGIN_HOSTS = {"consent.google.com", "accounts.google.com", "passport.yandex.com", "passport.yandex.ru"}
_LOGIN_PATHS = {"/login", "/signin", "/sign-in", "/bounce_login.php", "/login.php", "/consent"}
_LOGIN_TEXT = (
    "requires you to log on", "session expired", "login required", "please log in",
    "sign in to continue", "before you continue to google",
    "会话已过期", "会话失效", "请先登录", "登录过期",
)
_DENIED_TEXT = (
    "access denied", "request blocked", "temporarily blocked", "temporarily banned",
    "your ip address has been", "automated requests", "访问受限", "拒绝访问", "请求被拦截",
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


def _response_structure(response: httpx.Response, secrets: Iterable[str]) -> list[str]:
    """提取响应的结构特征（脱敏）：content-type、页面 title、明确验证/登录/拒绝标记及分类。"""
    ct = response.headers.get("content-type", "").split(";", 1)[0].strip().casefold() or "-"
    try:
        raw = response.content
    except httpx.ResponseNotRead:
        raw = b""
    sample = raw[:262144].decode(response.encoding or "utf-8", errors="replace") if raw else ""
    is_html = "html" in ct or raw.lstrip().startswith(b"<")

    title = "-"
    if is_html and sample:
        match = _TITLE_RE.search(sample)
        if match:
            cleaned = _redact(html.unescape(match.group(1)), secrets)[:80]
            if cleaned:
                title = cleaned

    markers: set[str] = set()
    url = response.url
    path = (url.path or "").casefold().rstrip("/")
    host = (url.host or "").casefold()
    lower = sample.casefold()

    if (
        response.headers.get("cf-mitigated", "").casefold() == "challenge"
        or path.startswith(_CAPTCHA_PATHS)
        or path.endswith(_CAPTCHA_SUFFIXES)
        or any(word in lower for word in _CAPTCHA_TEXT)
        or (is_html and bool(_CAPTCHA_FORM_RE.search(sample)))
    ):
        markers.add("captcha")

    if (
        host in _LOGIN_HOSTS
        or host.endswith((".passport.yandex.com", ".passport.yandex.ru"))
        or path in _LOGIN_PATHS
        or any(word in lower for word in _LOGIN_TEXT)
        or (is_html and bool(_PASSWORD_INPUT_RE.search(sample)))
    ):
        markers.add("login")

    if response.status_code in {403, 451} or any(word in lower for word in _DENIED_TEXT):
        markers.add("denied")

    kind = "blocked" if markers else "parse"
    marker_text = ",".join(sorted(markers)) if markers else "none"
    return [f"ct={ct}", f"title={title}", f"markers={marker_text}", f"kind={kind}"]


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
        if getattr(getattr(exc, "reason", None), "name", None) == "RESPONSE":
            parts.extend(_response_structure(response, secrets))
    branch = getattr(exc, "branch", "")
    if isinstance(branch, str) and branch:
        parts.append(f"branch={branch}")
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
    detail = getattr(exc, "detail", "")
    if isinstance(detail, str) and detail:
        upstream = f"{detail} {upstream}".strip() if upstream and detail not in upstream else (upstream or detail)
    if isinstance(upstream, str) and upstream:
        parts.append(f"upstream={upstream}")
    return _redact(" ".join(parts), secrets)

def log_stage(search_id: str, stage: str, started: float, outcome: str = "ok") -> None:
    if search_id:
        logger.info(
            "搜图 %s stage=%s elapsed_ms=%.0f outcome=%s",
            search_id, stage, (monotonic() - started) * 1000, outcome,
        )
