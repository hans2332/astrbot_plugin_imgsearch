"""E-Hentai 官网的文件搜索。"""

import re
from collections.abc import Mapping

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import follow_pages, parse_page, set_cookies, submit_image_form, web_url


class EHentai:
    id = "ehentai"
    name = "E-Hentai"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        origin = "https://e-hentai.org"
        cookies = {key: credentials.get(key, "") for key in ("ipb_member_id", "ipb_pass_hash", "igneous")}
        if not cookies["ipb_member_id"] or not cookies["ipb_pass_hash"]:
            raise EngineError(EngineFailure.CREDENTIALS)
        set_cookies(client, origin, cookies)

        # 公共首页可以匿名访问。先访问需要登录的 My Home，避免把匿名结果当成登录后的结果。
        home = await follow_pages(
            client, await client.get(f"{origin}/home.php", follow_redirects=False), origin
        )
        _page(home)
        if home.url.path != "/home.php":
            raise EngineError(EngineFailure.RESPONSE)

        landing = await follow_pages(client, await client.get(origin, follow_redirects=False), origin)
        form = _page(landing).select_one('form:has(input[type="file"][name])')
        if form is None:
            raise EngineError(EngineFailure.RESPONSE)
        response = await submit_image_form(client, landing, form, origin, image)
        page = _page(response)
        if not response.url.params.get("f_shash") and response.url.path != "/image_lookup.php":
            raise EngineError(EngineFailure.RESPONSE)

        results = page.select_one(".itg")
        if results is None:
            raise EngineError(EngineFailure.RESPONSE)
        if "no hits found" in results.get_text(" ", strip=True).casefold():
            return []
        hits = []
        seen = set()
        for link in results.select("a[href]:has(.glink), a.glink[href]"):
            url = web_url(link.get("href"), origin)
            if not url:
                continue
            target = httpx.URL(url)
            if target.host != "e-hentai.org" or not re.fullmatch(r"/g/\d+/[a-f0-9]+/?", target.path):
                continue
            if url in seen:
                continue
            title = (link.select_one(".glink") or link).get_text(" ", strip=True)
            if title:
                seen.add(url)
                # 匹配到包含该图片的画廊，仍可能是转载或相似图。
                hits.append(SearchHit(title, url))
        if not hits:
            raise EngineError(EngineFailure.RESPONSE)
        return hits


def _page(response: httpx.Response) -> BeautifulSoup:
    if response.headers.get("cf-mitigated") == "challenge":
        raise EngineError(EngineFailure.ACCESS)
    if (
        response.status_code == 401
        or response.url.path in {"/bounce_login.php", "/login.php"}
        or "requires you to log on" in response.text.casefold()
    ):
        raise EngineError(EngineFailure.CREDENTIALS)
    page = parse_page(response)
    text = page.get_text(" ", strip=True).casefold()
    if page.select_one('form input[type="password"]'):
        raise EngineError(EngineFailure.CREDENTIALS)
    if "please wait a bit longer between each file search" in text:
        raise EngineError(EngineFailure.RATE_LIMIT)
    return page
