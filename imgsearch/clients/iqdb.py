"""IQDB 多站点图片匹配。"""

import re
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import (
    follow_pages, parse_page, separate_media_source, similarity, submit_image_form, submit_url_form, web_url,
)


class IQDB:
    id = "iqdb"
    name = "IQDB"
    supports_url_search = True

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        origin = "https://iqdb.org"
        if image.media_type not in {"image/jpeg", "image/png", "image/gif"} or len(image.content) > 8192 * 1024:
            raise EngineError(EngineFailure.IMAGE)

        landing = await follow_pages(client, await client.get(origin, follow_redirects=False), origin)
        form = parse_page(landing).select_one('form:has(input[type="file"][name])')
        if form is None:
            if landing.url.params.get("botcheck") == "failed":
                raise EngineError(EngineFailure.ACCESS)
            raise EngineError(EngineFailure.RESPONSE, branch="landing_form")
        image_url = web_url(image.image_url)
        if image_url:
            # 表单自带 url 输入框时可直接提交图片链接，免上传。
            response = await submit_url_form(client, landing, form, origin, image_url)
        else:
            response = await submit_image_form(client, landing, form, origin, image)
        page = parse_page(response)
        result_area = page.select_one("#pages, .pages")
        if result_area is None:
            if response.url.params.get("botcheck") == "failed":
                raise EngineError(EngineFailure.ACCESS)
            if error := page.select_one(".err, #err"):
                raise EngineError(EngineFailure.IMAGE, detail=error.get_text(" ", strip=True))
            raise EngineError(EngineFailure.RESPONSE, branch="result_area")

        hits = []
        empty = False
        for table in result_area.select("table"):
            heading = table.select_one("th")
            label = heading.get_text(" ", strip=True).casefold() if heading else ""
            if label in {"no relevant matches", "no matches", "no matches found"}:
                empty = True
            if label not in {"best match", "additional match", "additional matches", "possible match", "possible matches"}:
                continue
            link = table.select_one("a[href]:has(img)") or table.select_one("a[href]")
            url = web_url(link.get("href"), origin) if link else ""
            score_text = table.get_text(" ", strip=True)
            match = re.search(r"(\d+(?:\.\d+)?)\s*%\s*similarity", score_text, re.I)
            score = similarity(match[1], 100) if match else None
            if not url or urlsplit(url).hostname in {"iqdb.org", "www.iqdb.org"} or score is None:
                raise EngineError(EngineFailure.RESPONSE, branch="result_row")
            thumbnail = link.select_one("img[src]")
            thumbnail_url = web_url(thumbnail.get("src"), origin) if thumbnail else ""
            title = link.get_text(" ", strip=True)
            hit = SearchHit(
                title or f"IQDB 匹配 · {urlsplit(url).hostname}",
                url,
                score,
                thumbnail_url or None,
            )
            hits.append(separate_media_source(hit))
        if not (hits or empty):
            raise EngineError(EngineFailure.RESPONSE, branch="result_tables")
        return hits
