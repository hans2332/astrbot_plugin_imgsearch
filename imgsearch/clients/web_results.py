"""第二梯队网页引擎共用的导航、验证页识别和候选解析。"""

import json
import re
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit
from .common import check_status, clean_text, web_url

REDIRECTS = {301, 302, 303, 307, 308}


def _gate_url(url: httpx.URL) -> None:
    path = url.path.casefold().rstrip("/")
    if (
        path.startswith(("/sorry", "/showcaptcha", "/checkcaptcha", "/captcha", "/verify"))
        or url.host in {"captcha.baidu.com", "captcha.so.com", "antispider.sogou.com"}
        or path.endswith(("/verify.html", "/captcha.html"))
    ):
        raise EngineError(EngineFailure.CAPTCHA)
    if (
        url.host in {"consent.google.com", "accounts.google.com", "passport.yandex.com", "passport.baidu.com"}
        or path in {"/login", "/signin", "/sign-in", "/consent"}
    ):
        raise EngineError(EngineFailure.SESSION)


def report_gate_message(message: object) -> None:
    text = clean_text(message).casefold()
    if any(word in text for word in (
        "captcha", "verify you are human", "human verification", "unusual traffic",
        "robot check", "人机验证", "安全验证", "验证码", "проверка капчи",
    )):
        raise EngineError(EngineFailure.CAPTCHA)
    if any(word in text for word in (
        "session expired", "login required", "please log in", "sign in to continue", "before you continue to google",
        "会话已过期", "会话失效", "请先登录", "登录过期",
    )):
        raise EngineError(EngineFailure.SESSION)
    if any(word in text for word in (
        "access denied", "forbidden", "request blocked", "temporarily blocked",
        "automated requests", "访问受限", "拒绝访问", "请求被拦截",
    )):
        raise EngineError(EngineFailure.ACCESS)


def check_json_status(data: dict) -> None:
    report_gate_message(data.get("error") or data.get("message") or data.get("msg"))
    codes = [data[key] for key in ("status", "code", "errno") if key in data]
    valid_codes = (None, 0, "0", 200, "200", "ok", "success")
    if data.get("error") or any(type(code) is bool or code not in valid_codes for code in codes):
        raise EngineError(EngineFailure.RESPONSE)


def engine_url(value: object, base: httpx.URL, hosts: frozenset[str]) -> httpx.URL:
    # 用于发送请求的 URL 只允许当前引擎预先列出的 HTTPS 主机。
    url = web_url(value, str(base))
    if not url:
        raise EngineError(EngineFailure.RESPONSE)
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        raise EngineError(EngineFailure.RESPONSE) from None
    _gate_url(target)
    if target.scheme != "https" or target.host not in hosts or target.port not in {None, 443}:
        raise EngineError(EngineFailure.ACCESS)
    return target


def check_web_response(response: httpx.Response) -> BeautifulSoup | None:
    _gate_url(response.url)
    if response.headers.get("cf-mitigated", "").casefold() == "challenge":
        raise EngineError(EngineFailure.CAPTCHA)
    if response.status_code in {401, 419, 440}:
        raise EngineError(EngineFailure.SESSION)
    if response.status_code == 451:
        raise EngineError(EngineFailure.ACCESS)

    soup = None
    media = response.headers.get("content-type", "").casefold()
    if "html" in media or response.content.lstrip().startswith(b"<"):
        soup = BeautifulSoup(response.text, "html.parser")
        if soup.select_one('#captcha-form, #challenge-form, form[action*="captcha"], .g-recaptcha, #captcha'):
            raise EngineError(EngineFailure.CAPTCHA)
        if soup.select_one('form[action*="login"] input[type="password"], form[action*="signin"] input[type="password"]'):
            raise EngineError(EngineFailure.SESSION)
        for heading in soup.select("title, h1, [role='alert']"):
            report_gate_message(heading.get_text(" ", strip=True))
        if soup.title and soup.title.get_text(strip=True).casefold() in {"just a moment...", "checking your browser..."}:
            raise EngineError(EngineFailure.CAPTCHA)
    elif "json" not in media and len(response.content) <= 2048:
        report_gate_message(response.text)
    check_status(response)
    return soup


async def follow_result(
    client: httpx.AsyncClient, response: httpx.Response, hosts: frozenset[str]
) -> httpx.Response:
    for _ in range(5):
        if response.status_code not in REDIRECTS:
            return response
        if response.headers.get("cf-mitigated", "").casefold() == "challenge":
            raise EngineError(EngineFailure.CAPTCHA)
        target = engine_url(response.headers.get("location"), response.url, hosts)
        if response.status_code in {307, 308} and response.request.method not in {"GET", "HEAD"}:
            # 不自动重复提交图片。
            raise EngineError(EngineFailure.RESPONSE)
        response = await client.get(
            target, headers={"Referer": str(response.url.copy_with(query=None))},
            follow_redirects=False,
        )
    raise EngineError(EngineFailure.RESPONSE)


async def get_result(
    client: httpx.AsyncClient, target: httpx.URL, hosts: frozenset[str], *, referer: str
) -> httpx.Response:
    response = await client.get(target, headers={"Referer": referer}, follow_redirects=False)
    return await follow_result(client, response, hosts)


def state_json(page: BeautifulSoup, pattern: re.Pattern[str]) -> object | None:
    """只读取网页脚本里指定标记后面的 JSON，不运行站点脚本。"""
    for script in page.find_all("script"):
        source = script.string or ""
        marker = pattern.search(source)
        if marker:
            try:
                value, _ = json.JSONDecoder().raw_decode(source[marker.end():].lstrip())
            except ValueError:
                continue
            return value
    return None


def candidate(
    title: object, url: object, thumbnail: object = None, *,
    base: str = "", score: float | None = None, exclude_hosts: Iterable[str] = (),
) -> SearchHit | None:
    link = web_url(url, base)
    host = urlsplit(link).hostname if link else None
    if not host or host in exclude_hosts:
        return None
    return SearchHit(clean_text(title) or host, link, score, web_url(thumbnail, base) or None)


def result_cards(
    page: BeautifulSoup, base: str, hosts: frozenset[str], selector: str,
    *, link_selector: str = "a[href]",
) -> list[SearchHit]:
    """仅从引擎指定的结果卡片抽取候选页链接。"""
    hits = {}
    for card in page.select(selector):
        links = [card] if card.name == "a" and card.has_attr("href") else card.select(link_selector)
        for link in links:
            thumbnail = card.select_one("img[data-src], img[src]")
            title = link.get("title") or link.get_text(" ", strip=True) or card.get("data-title")
            hit = candidate(
                title, link.get("href"),
                (thumbnail.get("data-src") or thumbnail.get("src")) if thumbnail else None,
                base=base, exclude_hosts=hosts,
            )
            if hit:
                hits.setdefault(hit.url, hit)
                break
    return list(hits.values())


def is_empty_page(page: BeautifulSoup, selector: str, markers: tuple[str, ...]) -> bool:
    return any(
        any(marker in node.get_text(" ", strip=True).casefold() for marker in markers)
        for node in page.select(selector)
    )
