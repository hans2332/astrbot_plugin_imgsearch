"""TinEye 网页图片匹配和来源网页。"""

import re
from collections.abc import Mapping

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import array, image_part, json_object, similarity
from .web_results import (
    candidate, check_json_status, check_web_response, follow_result, get_result, is_empty_page, result_cards,
)

ORIGIN = "https://tineye.com"
HOSTS = frozenset({"tineye.com", "www.tineye.com"})


class TinEye:
    id = "tineye"
    name = "TinEye"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str]
    ) -> list[SearchHit]:
        response = await client.post(
            f"{ORIGIN}/search", files={"image": image_part(image)},
            headers={"Referer": f"{ORIGIN}/"}, follow_redirects=False,
        )
        response = await follow_result(client, response, HOSTS)
        try:
            page = check_web_response(response)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in {404, 405} or response.request.method != "POST":
                raise
            # 浏览器版本也可能直接通过 JSON 结果端点提交文件。
            response = await client.post(
                f"{ORIGIN}/api/v1/result_json/", files={"image": image_part(image)},
                headers={"Referer": f"{ORIGIN}/"}, follow_redirects=False,
            )
            response = await follow_result(client, response, HOSTS)
            page = check_web_response(response)
        if page is None:
            return _matches(json_object(response))
        hits = result_cards(page, str(response.url), HOSTS, ".match, .match-row, .result-match")
        if hits:
            return hits
        if is_empty_page(page, ".no-results, .match-count, h1, h2", ("no matches", "no results")):
            return []
        if any(re.search(r"\b0 (?:matches|results)\b", obj.get_text(" ", strip=True), re.I)
               for obj in page.select(".match-count, h1, h2")):
            return []
        # 前端的结果页仅有应用壳时，按结果页的搜索哈希读取对应的结果数据。
        match = re.fullmatch(r"/search/([a-f0-9]{32,128})/?", response.url.path, re.I)
        if not match:
            raise EngineError(EngineFailure.RESPONSE)
        url = response.url.copy_with(
            path="/api/v1/result_json/", query=None,
        ).copy_merge_params({"hash": match[1], "sort": "score", "order": "desc"})
        response = await get_result(client, url, HOSTS, referer=str(response.url))
        check_web_response(response)
        return _matches(json_object(response))


def _matches(payload: dict) -> list[SearchHit]:
    check_json_status(payload)
    data = payload.get("results", payload.get("result", payload))
    if not isinstance(data, dict):
        raise EngineError(EngineFailure.RESPONSE)
    hits = []
    for match in array(data.get("matches")):
        if not isinstance(match, dict):
            raise EngineError(EngineFailure.RESPONSE)
        links = array(match.get("backlinks", []))
        pages = [
            link.get("backlink") or link.get("url") if isinstance(link, dict) else link
            for link in links
        ]
        thumbnail = match.get("image_url") or match.get("image")
        score = similarity(match.get("score", match.get("match_score")), 100)
        for url in [*pages, thumbnail]:
            hit = candidate(
                match.get("domain"), url, thumbnail, base=ORIGIN, score=score, exclude_hosts=HOSTS,
            )
            if hit:
                hits.append(hit)
                break
        else:
            raise EngineError(EngineFailure.RESPONSE)
    return hits
