"""E-Hentai 官网的文件搜索。"""

import re
from collections.abc import Mapping

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import follow_pages, image_part, parse_page, set_cookies, submit_image_form, web_url

UPLOAD_URL = "https://upld.e-hentai.org/image_lookup.php"


class EHentai:
    id = "ehentai"
    name = "E-Hentai"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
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
            raise EngineError(EngineFailure.RESPONSE, branch="home_path")

        landing = await follow_pages(client, await client.get(origin, follow_redirects=False), origin)
        landing_page = _page(landing)
        form = landing_page.select_one('form:has(input[type="file"][name])')
        if form is not None:
            response = await submit_image_form(client, landing, form, origin, image)
        elif landing_page.select_one("#fsdiv") and landing_page.select_one('a[onclick*="toggle_filesearch_pane"]'):
            # 当前首页由脚本生成文件搜索表单，上传目标固定为官网的上传域名。
            response = await client.post(
                UPLOAD_URL,
                data={"fs_similar": "on", "f_sfile": "File Search"},
                files={"sfile": image_part(image)},
                headers={"Origin": origin, "Referer": str(landing.url)},
                follow_redirects=False,
            )
            response = await follow_pages(client, response, origin)
        else:
            raise EngineError(EngineFailure.RESPONSE, branch="landing_form")
        page = _page(response)
        if not response.url.params.get("f_shash") and response.url.path != "/image_lookup.php":
            raise EngineError(EngineFailure.RESPONSE, branch="result_url")

        results = page.select_one(".itg")
        if results is None:
            if any(
                any(marker in p.get_text(" ", strip=True).casefold() for marker in ("no hits found", "no unfiltered results"))
                for p in page.select("p")
            ):
                return []
            raise EngineError(EngineFailure.RESPONSE, branch="result_table")
        if any(marker in results.get_text(" ", strip=True).casefold() for marker in ("no hits found", "no unfiltered results")):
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
            raise EngineError(EngineFailure.RESPONSE, branch="result_rows")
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
    if "your ip address has been" in text and "banned" in text:
        raise EngineError(EngineFailure.ACCESS, detail="ip_banned")
    if "please wait a bit longer between each file search" in text:
        raise EngineError(EngineFailure.RATE_LIMIT)
    return page
