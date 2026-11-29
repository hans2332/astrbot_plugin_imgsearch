"""Ascii2D 官网的色合搜索表单。"""

from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import follow_pages, parse_page, set_cookies, submit_image_form, web_url


class Ascii2D:
    id = "ascii2d"
    name = "Ascii2D"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        origin = "https://ascii2d.net"
        if not credentials.get("_session_id"):
            raise EngineError(EngineFailure.CREDENTIALS)
        set_cookies(client, origin, {key: credentials.get(key, "") for key in ("_session_id", "cf_clearance")})
        landing = await follow_pages(client, await client.get(origin, follow_redirects=False), origin)
        page = _page(landing)
        form = page.select_one('form:has(input[type="file"][name])')
        if form is None:
            raise EngineError(EngineFailure.RESPONSE)

        response = await submit_image_form(client, landing, form, origin, image)
        page = _page(response, submitted=True)
        path = response.url.path
        if not path.startswith(("/search/color/", "/search/bovw/")):
            raise EngineError(EngineFailure.RESPONSE)

        text = page.get_text(" ", strip=True)
        if "一致する画像が見つかりません" in text or "該当する画像がありません" in text:
            return []
        rows = page.select(".item-box:has(.detail-box)")
        if not rows:
            raise EngineError(EngineFailure.RESPONSE)

        hits = []
        for row in rows:
            details = row.select_one(".detail-box")
            if details is None:
                continue
            link = details.select_one("h6 a[href]")
            if link is None:
                continue
            url = web_url(link.get("href"), origin)
            if not url or urlsplit(url).hostname == "ascii2d.net":
                continue
            thumbnail = row.select_one(".image-box img[src]")
            thumbnail_url = web_url(thumbnail.get("src"), origin) if thumbnail else ""
            hits.append(SearchHit(
                link.get_text(" ", strip=True) or self.name,
                url,
                thumbnail=thumbnail_url or None,
            ))
        return hits


def _page(response: httpx.Response, *, submitted: bool = False) -> BeautifulSoup:
    if response.headers.get("cf-mitigated") == "challenge":
        raise EngineError(EngineFailure.ACCESS)
    if response.status_code in {401, 419, 422}:
        raise EngineError(EngineFailure.SESSION)
    page = parse_page(response)
    text = page.get_text(" ", strip=True).casefold()
    if (
        response.url.path in {"/login", "/sign_in", "/users/sign_in"}
        or page.select_one('form input[type="password"]')
        or any(marker in text for marker in (
            "invalid authenticity token", "session expired", "セッションの有効期限",
        ))
        or (submitted and response.url.path == "/"
            and page.select_one('form:has(input[type="file"][name])'))
    ):
        raise EngineError(EngineFailure.SESSION)
    return page
