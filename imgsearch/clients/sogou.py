"""搜狗图片上传及反向结果搜索。"""

import re
from collections.abc import Mapping

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import image_part, json_object, web_url
from .web_results import (
    candidate, check_json_status, check_web_response, engine_url, follow_result,
    get_result, is_empty_page, result_cards, state_json,
)

ORIGIN = "https://pic.sogou.com"
HOSTS = frozenset({"pic.sogou.com"})
RESULT_PATHS = {"/ris", "/pic/ris"}
STATE = re.compile(r"\b(?:window\.)?__INITIAL_STATE__\s*=\s*")


class SogouImages:
    id = "sogou"
    name = "搜狗图片"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        response = await client.post(
            f"{ORIGIN}/pic/upload_pic.jsp",
            files={"file": image_part(image)},
            headers={"Origin": ORIGIN, "Referer": f"{ORIGIN}/"},
            follow_redirects=False,
        )
        response = await follow_result(client, response, HOSTS)
        page = check_web_response(response)
        if response.url.path == "/pic/upload_pic.jsp" and page is None:
            url = _upload_result(response)
            response = await get_result(client, url, HOSTS, referer=f"{ORIGIN}/")
            page = check_web_response(response)
        if response.url.path not in RESULT_PATHS:
            raise EngineError(EngineFailure.RESPONSE)
        if page is None:
            data = json_object(response)
        else:
            hits = result_cards(page, str(response.url), HOSTS, (
                "#result .result-item, .similar-result .result-item, "
                ".similar-pic-list .pic-item, .same-pic-list .pic-item"
            ))
            if hits:
                return hits
            data = state_json(page, STATE)
            if data is None and is_empty_page(page, "#result, .similar-result, .no-result, main", (
                "未找到相似图片", "没有找到相关图片", "暂无匹配结果", "未搜索到相关图片",
            )):
                return []
        return _parse_matches(data, str(response.url))


def _upload_result(response: httpx.Response) -> httpx.URL:
    content = response.text.strip()
    if content.startswith("{"):
        payload = json_object(response)
        check_json_status(payload)
        data = payload.get("data", payload)
        content = (data.get("url") or data.get("imageUrl")) if isinstance(data, dict) else data
    link = web_url(content, ORIGIN) if isinstance(content, str) and content.startswith((
        "https://", "http://", "/", "pic/",
    )) else ""
    if not link:
        raise EngineError(EngineFailure.RESPONSE)
    url = httpx.URL(link)
    if url.host == "sogoucdn.com" or url.host.endswith(".sogoucdn.com"):
        # 上传返回的 CDN 地址只作为搜狗查询参数，插件不会访问该地址。
        return httpx.URL(f"{ORIGIN}/ris", params={"query": link})
    url = engine_url(link, response.url, HOSTS)
    if url.path not in RESULT_PATHS:
        raise EngineError(EngineFailure.RESPONSE)
    return url


def _parse_matches(data: object, base: str) -> list[SearchHit]:
    if not isinstance(data, dict):
        raise EngineError(EngineFailure.RESPONSE)
    check_json_status(data)
    data = data.get("data", data)
    rows = data.get("items", data.get("results")) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise EngineError(EngineFailure.RESPONSE)
    hits = []
    for row in rows:
        if not isinstance(row, dict):
            raise EngineError(EngineFailure.RESPONSE)
        hit = candidate(
            row.get("title"), row.get("page_url") or row.get("pageUrl") or row.get("url"),
            row.get("thumb_url") or row.get("thumbUrl") or row.get("pic_url"),
            base=base, exclude_hosts=HOSTS,
        )
        if not hit:
            raise EngineError(EngineFailure.RESPONSE)
        hits.append(hit)
    return hits
