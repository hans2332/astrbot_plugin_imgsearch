"""Google Lens 网页图片上传及视觉匹配。"""

import re
from collections.abc import Mapping

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import image_part, set_cookies
from .web_results import (
    candidate, check_web_response, engine_url, follow_result, get_result, is_empty_page,
)

ORIGIN = "https://lens.google.com"
HOSTS = frozenset({"lens.google.com", "www.google.com", "google.com"})
REFERER = "https://www.google.com/"


class GoogleLens:
    id = "google_lens"
    name = "Google Lens"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        cookies = _parse_cookies(credentials.get("cookie", ""))
        set_cookies(client, "https://google.com", cookies)

        response = await client.post(
            f"{ORIGIN}/v3/upload",
            params={"hl": "en"},
            files={"encoded_image": image_part(image)},
            headers={"Origin": REFERER.rstrip("/"), "Referer": REFERER},
            follow_redirects=False,
        )
        response = await follow_result(client, response, HOSTS)
        page = check_web_response(response)
        if page is None or not _is_lens_result(response.url):
            raise EngineError(EngineFailure.RESPONSE)
        hits = _visual_hits(page, response.url)
        if hits:
            return hits

        visual_tab = page.select_one('a[href*="udm=44"], a[href*="lns_mode=un"]')
        if visual_tab:
            url = engine_url(visual_tab.get("href"), response.url, HOSTS)
            if url != response.url and _is_lens_result(url):
                response = await get_result(client, url, HOSTS, referer=str(response.url))
                page = check_web_response(response)
                if page is None or not _is_lens_result(response.url):
                    raise EngineError(EngineFailure.RESPONSE)
                hits = _visual_hits(page, response.url)
                if hits:
                    return hits
        if is_empty_page(page, "#search, main, .no-results, [role='status']", (
            "no visual matches", "no exact matches", "no results found", "未找到相关视觉结果", "未找到完全匹配",
        )):
            return []
        raise EngineError(EngineFailure.RESPONSE)


def _parse_cookies(value: str) -> dict[str, str]:
    result = {}
    for field in value.split(";"):
        if not field.strip():
            continue
        name, separator, content = field.strip().partition("=")
        if not separator or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise EngineError(EngineFailure.CREDENTIALS)
        result[name] = content
    return result


def _is_lens_result(url: httpx.URL) -> bool:
    return url.path == "/search" and any(url.params.get(key) for key in ("p", "vsrid", "lns"))


def _visual_hits(page: BeautifulSoup, base: httpx.URL) -> list[SearchHit]:
    links = page.select(
        ".Vd9M6 a[href], a.LBcIee[href], [data-visual-match] a[href], "
        "#rso a[href]:has(h3), .G19kAf a[href]:has(img)"
    )
    hits = {}
    for link in links:
        raw = link.get("href", "")
        if raw.startswith("/url?"):
            redirect = httpx.URL(raw)
            raw = redirect.params.get("url") or redirect.params.get("q") or ""
        thumbnail = link.select_one("img")
        if thumbnail is None:
            card = link.find_parent(class_="Vd9M6")
            thumbnail = card.select_one("img") if card else None
        hit = candidate(
            link.get("title") or link.get("aria-label") or link.get_text(" ", strip=True),
            raw, (thumbnail.get("data-src") or thumbnail.get("src")) if thumbnail else None,
            base=str(base), exclude_hosts=HOSTS,
        )
        if hit:
            hits.setdefault(hit.url, hit)
    return list(hits.values())
