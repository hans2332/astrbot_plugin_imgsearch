"""百度识图的 PC 上传和结果页。"""

import re
from collections.abc import Mapping

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import image_part, json_object
from .web_results import (
    candidate, check_json_status, check_web_response, engine_url, follow_result,
    get_result, is_empty_page, result_cards, state_json,
)

ORIGIN = "https://graph.baidu.com"
HOSTS = frozenset({"graph.baidu.com", "image.baidu.com", "m.baidu.com"})
REFERER = f"{ORIGIN}/pcpage/index?tpl_from=pc"
STATE = re.compile(r"\b(?:window\.)?(?:__INITIAL_STATE__|__PRELOADED_STATE__|cardData)\s*=\s*")


class BaiduImages:
    id = "baidu"
    name = "百度识图"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        response = await client.post(
            f"{ORIGIN}/upload",
            params={"tn": "pc", "from": "pc", "image_source": "PC_UPLOAD_SEARCH_FILE"},
            files={"image": image_part(image)},
            headers={"Origin": ORIGIN, "Referer": REFERER},
            follow_redirects=False,
        )
        response = await follow_result(client, response, HOSTS)
        page = check_web_response(response)
        if response.url.path == "/upload" and page is None:
            payload = json_object(response)
            check_json_status(payload)
            if payload.get("status") not in (0, "0"):
                raise EngineError(EngineFailure.RESPONSE)
            data = payload.get("data")
            if not isinstance(data, dict):
                raise EngineError(EngineFailure.RESPONSE)
            url = engine_url(data.get("url"), response.url, HOSTS)
            _check_result_url(url)
            response = await get_result(client, url, HOSTS, referer=REFERER)
            page = check_web_response(response)

        _check_result_url(response.url)
        if page is None:
            records = _records(json_object(response))
        else:
            hits = result_cards(page, str(response.url), HOSTS, (
                ".graph-similar .result-item, .graph-source .result-item, "
                ".similar-image-item, .source-image-item"
            ))
            if hits:
                return hits
            records = _records(state_json(page, STATE))
            if records is None and is_empty_page(page, "#result, .graph-similar, .graph-source, .no-result, main", (
                "未找到相似图片", "没有找到相似图片", "暂无匹配图片", "未找到图片来源",
            )):
                return []
        if records is None:
            raise EngineError(EngineFailure.RESPONSE)
        return _hits(records, str(response.url))


def _check_result_url(url: httpx.URL) -> None:
    if url.path not in {"/s", "/pcpage/index", "/details", "/search/index"}:
        raise EngineError(EngineFailure.RESPONSE)


def _records(payload: object) -> list | None:
    if isinstance(payload, dict):
        check_json_status(payload)
        data = payload.get("data", payload)
        if isinstance(data, dict):
            for key in ("similarImages", "sameImages", "results"):
                if isinstance(data.get(key), list):
                    return data[key]
    return None


def _hits(records: list, base: str) -> list[SearchHit]:
    hits = []
    for row in records:
        if not isinstance(row, dict):
            raise EngineError(EngineFailure.RESPONSE)
        hit = candidate(
            row.get("title"), row.get("pageUrl") or row.get("fromPageUrl") or row.get("url"),
            row.get("thumbUrl") or row.get("imageUrl"), base=base, exclude_hosts=HOSTS,
        )
        if not hit:
            raise EngineError(EngineFailure.RESPONSE)
        hits.append(hit)
    return hits
