"""Yandex Images 上传并搜索包含相似图片的网站。"""

import json
from collections.abc import Mapping

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import image_part, json_object
from .web_results import (
    candidate, check_json_status, check_web_response, engine_url, follow_result,
    get_result, is_empty_page, result_cards,
)

ORIGIN = "https://yandex.com"
FALLBACK_ORIGIN = "https://yandex.ru"
HOSTS = frozenset({"yandex.com", "www.yandex.com", "yandex.ru", "www.yandex.ru"})
REFERER = f"{ORIGIN}/images/"


class _UnderConstruction(Exception):
    pass


def _is_under_construction(response: httpx.Response) -> bool:
    return "under construction" in response.text.casefold()


class YandexImages:
    id = "yandex"
    name = "Yandex Images"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        try:
            return await self._search_origin(ORIGIN, image, client)
        except _UnderConstruction:
            try:
                return await self._search_origin(FALLBACK_ORIGIN, image, client)
            except _UnderConstruction:
                raise EngineError(
                    EngineFailure.UNAVAILABLE,
                    detail="upstream_construction",
                    branch="upload_construction",
                ) from None
            except EngineError as exc:
                detail = f"upstream_construction; {exc.detail}" if exc.detail else "upstream_construction"
                raise EngineError(
                    exc.reason, detail=detail, branch=exc.branch or "upload_construction",
                ) from exc
            except (httpx.HTTPStatusError, httpx.RequestError) as exc:
                raise EngineError(
                    EngineFailure.UNAVAILABLE,
                    detail="upstream_construction",
                    branch="upload_construction",
                ) from exc

    async def _search_origin(
        self, origin: str, image: SearchImage, client: httpx.AsyncClient
    ) -> list[SearchHit]:
        referer = f"{origin}/images/"
        response = await client.post(
            f"{origin}/images/search",
            params={
                "rpt": "imageview", "format": "json",
                "request": json.dumps({"blocks": [{"block": "b-page_type_search-by-image__link"}]}),
            },
            files={"upfile": image_part(image)},
            headers={"Referer": referer}, follow_redirects=False,
        )
        response = await follow_result(client, response, HOSTS)
        try:
            page = check_web_response(response)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405} or response.request.method != "POST":
                raise
            response = await client.post(
                f"{origin}/images-apphost/image-download", params={"cbir_page": "search"},
                files={"upfile": image_part(image)}, headers={"Referer": referer},
                follow_redirects=False,
            )
            response = await follow_result(client, response, HOSTS)
            page = check_web_response(response)
        if _is_under_construction(response):
            raise _UnderConstruction()
        if page is None:
            payload = json_object(response)
            check_json_status(payload)
            link = _search_link(payload)
            if not link:
                raise EngineError(EngineFailure.RESPONSE, detail="upload_json: missing result link", branch="upload_json_link")
            if link.startswith(("cbir_id=", "rpt=")):
                link = f"/images/search?{link}"
            url = engine_url(link, response.url, HOSTS)
            if url.path != "/images/search":
                raise EngineError(EngineFailure.RESPONSE, branch="upload_json_path")
            response = await get_result(client, url, HOSTS, referer=referer)
            page = check_web_response(response)
        if page is None or response.url.path != "/images/search":
            raise EngineError(EngineFailure.RESPONSE, branch="search_page_path")

        hits = _parse_sites(page, str(response.url))
        if hits:
            return hits
        # 网站列表可作为结果页中的独立标签打开。
        sites = page.select_one('a[href*="cbir_id"][href*="tab=sites"]')
        if sites and response.url.params.get("tab") != "sites":
            url = engine_url(sites.get("href"), response.url, HOSTS)
            if url.path != "/images/search":
                raise EngineError(EngineFailure.RESPONSE, branch="sites_tab_path")
            response = await get_result(client, url, HOSTS, referer=referer)
            page = check_web_response(response)
            if page is None or response.url.path != "/images/search":
                raise EngineError(EngineFailure.RESPONSE, branch="sites_tab_page")
            hits = _parse_sites(page, str(response.url))
            if hits:
                return hits
        if is_empty_page(page, ".CbirSites-NoResults, .CbirEmpty, .EmptyPage, h1, h2", (
            "no similar images", "no sites found", "no matches", "no matching images found",
            "ничего не найдено", "похожие изображения не найдены",
            "未找到相似图片", "没有找到相似图片", "找不到相似圖片", "沒有找到相似圖片",
        )):
            return []
        raise EngineError(EngineFailure.RESPONSE, branch="result_page_sites")


def _search_link(payload: dict) -> str:
    direct = payload.get("url")
    if isinstance(direct, str):
        return direct
    image_id = payload.get("image_id")
    if isinstance(image_id, str) and image_id:
        return _cbir_link(image_id)
    blocks = payload.get("blocks")
    if isinstance(blocks, list):
        for block in blocks:
            params = block.get("params") if isinstance(block, dict) else None
            if not isinstance(params, dict):
                continue
            if isinstance(params.get("url"), str) and params["url"]:
                return params["url"]
            image_id = params.get("cbirId")
            if isinstance(image_id, str) and image_id:
                return _cbir_link(image_id)
    return ""


def _cbir_link(image_id: str) -> str:
    return str(httpx.URL("/images/search", params={"rpt": "imageview", "cbir_id": image_id}))


IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".svg")


def _is_image_link(href: object) -> bool:
    if not isinstance(href, str):
        return False
    path = href.split("?", 1)[0].split("#", 1)[0].casefold()
    return path.endswith(IMAGE_SUFFIXES)


def _site_hits(page: BeautifulSoup, base: str) -> list[SearchHit]:
    hits: dict[str, SearchHit] = {}
    for card in page.select(".CbirSites-Item"):
        anchors = card.select("a[href]")
        if not anchors:
            continue
        # 真实页面里卡片的第一个链接常是图片直链，优先选指向网页的链接。
        chosen = next((a for a in anchors if not _is_image_link(a.get("href"))), anchors[0])
        thumbnail = card.select_one("img[data-src], img[src]")
        hit = candidate(
            chosen.get("title") or chosen.get_text(" ", strip=True) or card.get("data-title"),
            chosen.get("href"),
            (thumbnail.get("data-src") or thumbnail.get("src")) if thumbnail else None,
            base=base, exclude_hosts=HOSTS,
        )
        if hit:
            hits.setdefault(hit.url, hit)
    return list(hits.values())


def _parse_sites(page: BeautifulSoup, base: str) -> list[SearchHit]:
    hits = _site_hits(page, base)
    if hits:
        return hits
    hits = result_cards(page, base, HOSTS, ".CbirSites-ItemTitle, .CbirSites-ItemLink")
    if hits:
        return hits
    # 图片结果卡可能把目标网页放在 data-bem 中。
    for item in page.select(".serp-item[data-bem]"):
        try:
            data = json.loads(item["data-bem"])
        except ValueError:
            continue
        model = data.get("serp-item") if isinstance(data, dict) else None
        if isinstance(model, dict):
            preview = model.get("thumb")
            snippet = model.get("snippet")
            hit = candidate(
                model.get("title"), snippet.get("url") if isinstance(snippet, dict) else None,
                preview.get("url") if isinstance(preview, dict) else None,
                base=base, exclude_hosts=HOSTS,
            )
            if hit:
                hits.append(hit)
    return hits
