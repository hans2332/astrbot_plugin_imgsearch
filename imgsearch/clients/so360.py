"""360 识图的文件上传与相同图片列表。"""

import re
from collections.abc import Mapping

import httpx
from bs4 import BeautifulSoup

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import image_part, json_object
from .web_results import (
    candidate, check_json_status, check_web_response, engine_url, follow_result,
    get_result, is_empty_page, result_cards, state_json,
)

ORIGIN = "https://st.so.com"
HOSTS = frozenset({"st.so.com"})
STATE = re.compile(r"\b(?:window\.)?(?:__INITIAL_STATE__|samePicData)\s*=\s*")


class So360Images:
    id = "so360"
    name = "360 识图"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        if len(image.content) > 2 * 1024 * 1024:
            raise EngineError(EngineFailure.IMAGE)
        response = await client.post(
            f"{ORIGIN}/stu",
            params={"a": "upload", "srcsp": "st_icon"},
            files={"file": image_part(image)},
            headers={"Origin": ORIGIN, "Referer": f"{ORIGIN}/"},
            follow_redirects=False,
        )
        response = await follow_result(client, response, HOSTS)
        page = check_web_response(response)
        if response.url.params.get("a") == "upload":
            target = _upload_result(response, page)
            response = await get_result(client, target, HOSTS, referer=f"{ORIGIN}/")
            page = check_web_response(response)
        if response.url.path != "/stu" or response.url.params.get("a") not in {"list", "moresiftlist"}:
            raise EngineError(EngineFailure.RESPONSE)

        if page is None:
            data = json_object(response)
        else:
            if is_empty_page(page, "body", ("暂时无法为您识别该图片",)):
                raise EngineError(EngineFailure.IMAGE)
            hits = result_cards(page, str(response.url), HOSTS, (
                "#same-list .pic-item, .same-pic-list .pic-item, "
                "#result .result-item, .same-pic-item"
            ))
            if hits:
                return hits
            data = state_json(page, STATE)
            if data is None and is_empty_page(page, "#result, .no-result, main", (
                "没有找到相似图片", "未找到相同图片", "未找到匹配图片", "没有找到相关图片",
            )):
                return []
        return _parse_matches(data, str(response.url))


def _upload_result(response: httpx.Response, page: BeautifulSoup | None) -> httpx.URL:
    if page is not None:
        payload = state_json(page, re.compile(r"\b(?:window\.)?uploadResult\s*=\s*"))
        if not isinstance(payload, dict):
            raise EngineError(EngineFailure.RESPONSE)
    else:
        payload = json_object(response)
    check_json_status(payload)
    data = payload.get("data", payload)
    if not isinstance(data, dict):
        raise EngineError(EngineFailure.RESPONSE)
    if data.get("url"):
        url = engine_url(data["url"], response.url, HOSTS)
        if url.path != "/stu" or url.params.get("a") != "list":
            raise EngineError(EngineFailure.RESPONSE)
        return url
    imgkey = data.get("imgkey") or data.get("imgKey")
    if not isinstance(imgkey, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,128}", imgkey):
        raise EngineError(EngineFailure.RESPONSE)
    return httpx.URL(
        f"{ORIGIN}/stu", params={"a": "list", "imgkey": imgkey, "srcsp": "st_icon", "tp": "imgfile"},
    )


def _parse_matches(data: object, base: str) -> list[SearchHit]:
    if not isinstance(data, dict):
        raise EngineError(EngineFailure.RESPONSE)
    check_json_status(data)
    data = data.get("data", data)
    rows = data.get("samePics", data.get("results")) if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise EngineError(EngineFailure.RESPONSE)
    hits = []
    for row in rows:
        if not isinstance(row, dict):
            raise EngineError(EngineFailure.RESPONSE)
        hit = candidate(
            row.get("title"), row.get("page_url") or row.get("link") or row.get("url"),
            row.get("thumb") or row.get("img"), base=base, exclude_hosts=HOSTS,
        )
        if not hit:
            raise EngineError(EngineFailure.RESPONSE)
        hits.append(hit)
    return hits
