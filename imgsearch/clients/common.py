"""客户端共用的响应校验及同站网页表单处理。"""

import math
from collections.abc import Mapping
from dataclasses import replace
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup, Tag

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage


def check_status(response: httpx.Response) -> None:
    if response.headers.get("cf-mitigated") == "challenge":
        raise EngineError(EngineFailure.ACCESS)
    reason = {
        401: EngineFailure.CREDENTIALS,
        403: EngineFailure.ACCESS,
        413: EngineFailure.IMAGE,
        429: EngineFailure.RATE_LIMIT,
    }.get(response.status_code)
    if reason:
        raise EngineError(reason)
    response.raise_for_status()


def json_object(response: httpx.Response) -> dict:
    try:
        data = response.json()
    except ValueError as exc:
        raise EngineError(EngineFailure.RESPONSE, branch="json_decode") from exc
    if not isinstance(data, dict):
        raise EngineError(EngineFailure.RESPONSE, branch="json_type")
    return data


def array(value: object) -> list:
    if not isinstance(value, list):
        raise EngineError(EngineFailure.RESPONSE, branch="json_array")
    return value


def clean_text(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def similarity(value: object, scale: float = 1) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        score = float(value) / scale
    except (OverflowError, ValueError):
        return None
    return score if math.isfinite(score) and 0 <= score <= 1 else None


def web_url(value: object, base: str = "") -> str:
    if not isinstance(value, str) or not value.strip():
        return ""
    # 控制字符和反斜杠在部分浏览器中会改变 URL 的解释。
    if any(ord(char) < 32 or char == "\\" for char in value):
        return ""
    try:
        absolute = urljoin(base, value.strip())
        split = urlsplit(absolute)
        if split.scheme in {"https", "http"} and split.hostname and split.username is None:
            return absolute
    except ValueError:
        pass
    return ""


_IMAGE_FILE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".svg", ".tif", ".tiff", ".ico", ".heic", ".jxl")
_VIDEO_FILE_SUFFIXES = (".mp4", ".webm", ".mov", ".m4v", ".mkv", ".avi", ".m3u8")
# 只提供图片文件的 CDN host，发现新的漏网 host 时往里加。
_IMAGE_FILE_HOSTS = frozenset({
    "i.pximg.net",
    "images-ng.pixai.art",
    "images.steamusercontent.com",
    "steamuserimages-a.akamaihd.net",
})


def is_image_file_url(value: object) -> bool:
    url = web_url(value)
    if not url:
        return False
    parts = urlsplit(url)
    if parts.hostname in _IMAGE_FILE_HOSTS:
        return True
    return unquote(parts.path).casefold().endswith(_IMAGE_FILE_SUFFIXES)


def is_media_file_url(value: object) -> bool:
    url = web_url(value)
    return bool(url and (
        is_image_file_url(url) or unquote(urlsplit(url).path).casefold().endswith(_VIDEO_FILE_SUFFIXES)
    ))


def separate_media_source(hit: SearchHit, *, media_response: bool = False) -> SearchHit:
    if not hit.url or not (media_response or is_media_file_url(hit.url)):
        return hit
    return replace(hit, url="", image_url=hit.url, source_host=urlsplit(hit.url).hostname or "")


def image_part(image: SearchImage) -> tuple[str, bytes, str]:
    return image.filename, image.content, image.media_type


def same_origin_url(value: object, base: httpx.URL, origin: str) -> str:
    url = web_url(value, str(base))
    if url:
        target = httpx.URL(url)
        expected = httpx.URL(origin)
        if (target.scheme, target.host, target.port) == (expected.scheme, expected.host, expected.port):
            return url
    raise EngineError(EngineFailure.ACCESS)


def set_cookies(
    client: httpx.AsyncClient, origin: str, credentials: Mapping[str, str]
) -> None:
    host = httpx.URL(origin).host
    for name, value in credentials.items():
        if not value:
            continue
        if not value.isascii() or any(ord(char) < 33 or char in ';,"\\' for char in value):
            raise EngineError(EngineFailure.CREDENTIALS)
        client.cookies.set(name, value, domain=host, path="/")


async def follow_pages(
    client: httpx.AsyncClient, response: httpx.Response, origin: str
) -> httpx.Response:
    # 表单上传只跟随转换成 GET 的导航，避免重发文件或向第三方发送数据。
    for _ in range(5):
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response
        if response.status_code in {307, 308} and response.request.method == "POST":
            raise EngineError(EngineFailure.RESPONSE, branch="redirect_post")
        target = same_origin_url(response.headers.get("location"), response.url, origin)
        response = await client.get(target, follow_redirects=False)
    raise EngineError(EngineFailure.RESPONSE, branch="redirect_limit")


def parse_page(response: httpx.Response) -> BeautifulSoup:
    check_status(response)
    page = BeautifulSoup(response.text, "html.parser")
    title = clean_text(page.title.get_text()) if page.title else ""
    if page.select_one("#challenge-form") or title.casefold() in {"just a moment...", "attention required! | cloudflare"}:
        raise EngineError(EngineFailure.ACCESS)
    return page


async def _submit_form(
    client: httpx.AsyncClient, current: httpx.Response, form: Tag, origin: str,
    *, image: SearchImage | None = None, image_url: str | None = None,
) -> httpx.Response:
    if form.get("method", "get").casefold() != "post":
        raise EngineError(EngineFailure.RESPONSE, branch="form_method")
    files = None
    url_name = None
    if image is not None:
        file_input = form.select_one('input[type="file"][name]:not([disabled])')
        if not file_input:
            raise EngineError(EngineFailure.RESPONSE, branch="form_file_input")
        files = {file_input["name"]: image_part(image)}
    if image_url is not None:
        url_input = form.select_one('input[name="url"]:not([disabled])')
        if not url_input:
            raise EngineError(EngineFailure.RESPONSE, branch="form_url_input")
        url_name = url_input["name"]
    target = same_origin_url(form.get("action") or str(current.url), current.url, origin)
    fields: dict[str, list[str]] = {}
    for control in form.select("input[name]:not([disabled])"):
        kind = control.get("type", "text").casefold()
        if kind in {"hidden", "text", "url"}:
            value = image_url if control["name"] == url_name and image_url else control.get("value", "")
        elif kind in {"checkbox", "radio"} and control.has_attr("checked"):
            value = control.get("value", "on")
        else:
            continue
        fields.setdefault(control["name"], []).append(value)
    submit = form.select_one('input[type="submit"][name]:not([disabled]), button[type="submit"][name]:not([disabled])')
    if submit:
        fields.setdefault(submit["name"], []).append(submit.get("value", ""))
    response = await client.post(
        target,
        data=fields,
        files=files,
        headers={"Origin": origin, "Referer": str(current.url)},
        follow_redirects=False,
    )
    return await follow_pages(client, response, origin)


async def submit_image_form(
    client: httpx.AsyncClient, current: httpx.Response, form: Tag, origin: str, image: SearchImage
) -> httpx.Response:
    return await _submit_form(client, current, form, origin, image=image)


async def submit_url_form(
    client: httpx.AsyncClient, current: httpx.Response, form: Tag, origin: str, image_url: str
) -> httpx.Response:
    return await _submit_form(client, current, form, origin, image_url=image_url)
