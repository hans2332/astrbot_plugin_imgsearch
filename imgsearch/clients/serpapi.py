"""通过 SerpApi 的 Google Reverse Image API 搜索图片地址。"""

from collections.abc import Mapping
from dataclasses import replace

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import array, check_status, clean_text, json_object, web_url
from .web_results import candidate, report_gate_message

ENDPOINT = "https://serpapi.com/search.json"


class SerpApi:
    id = "serpapi"
    name = "SerpApi"
    supports_url_search = True
    requires_image_url = True

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        key = credentials.get("api_key", "").strip()
        if not key:
            raise EngineError(EngineFailure.CREDENTIALS)
        # 公开链接由调度层统一准备（原图自带或经 imgbb 图床中转）。
        image_url = web_url(image.image_url)
        if not image_url:
            raise EngineError(EngineFailure.IMAGE_URL)
        lens = bool(options and options.get("lens"))
        params = {"engine": "google_reverse_image", "image_url": image_url, "api_key": key}
        if lens:
            params = {"engine": "google_lens", "url": image_url, "api_key": key, "type": "all", "hl": "zh-cn"}
        response = await client.get(
            ENDPOINT,
            params=params,
            follow_redirects=False,
        )
        if response.headers.get("cf-mitigated", "").casefold() == "challenge":
            raise EngineError(EngineFailure.CAPTCHA)
        if response.is_redirect:
            raise EngineError(EngineFailure.ACCESS)
        if response.is_server_error:
            raise EngineError(EngineFailure.UNAVAILABLE)
        if response.status_code != 400:
            check_status(response)

        data = json_object(response)
        metadata = data.get("search_metadata", {})
        if not isinstance(metadata, dict):
            raise EngineError(EngineFailure.RESPONSE)
        status = metadata.get("status")
        error = data.get("error")
        if error:
            message = clean_text(error).casefold()
            if (
                response.is_success and status == "Success"
                and message == "google hasn't returned any results for this query."
            ):
                return []
            _raise_api_error(message)
        if not response.is_success or status not in (None, "Success"):
            raise EngineError(EngineFailure.RESPONSE)
        return _candidates(data, lens=lens)


def _raise_api_error(message: str) -> None:
    if any(word in message for word in ("api key", "api_key")):
        raise EngineError(EngineFailure.CREDENTIALS)
    if any(word in message for word in ("run out of searches", "quota", "search credits", "rate limit")):
        raise EngineError(EngineFailure.RATE_LIMIT)
    if any(word in message for word in ("image_url", "image url", "couldn't download the image")):
        raise EngineError(EngineFailure.IMAGE_URL)
    report_gate_message(message)
    raise EngineError(EngineFailure.RESPONSE)


def _candidates(data: dict, *, lens: bool = False) -> list[SearchHit]:
    hits = {}
    # 接口会返回视觉匹配或传统反搜结果，保留各列表内的排序。
    groups = [array(data[key]) for key in ("visual_matches", "image_results") if key in data]
    info = data.get("search_information")
    if not groups and isinstance(info, dict) and info.get("organic_results_state") == "Fully empty":
        return []
    if not groups:
        raise EngineError(EngineFailure.RESPONSE)
    for group in groups:
        for row in group:
            if isinstance(row, dict):
                hit = candidate(row.get("title") or row.get("source"), row.get("link"), row.get("thumbnail"))
                if hit:
                    if lens and row.get("exact_matches") is True:
                        hit = replace(hit, match_basis="Lens 提示有精确匹配可查")
                    hits.setdefault(hit.url or hit.image_url, hit)
    if not hits and any(groups):
        raise EngineError(EngineFailure.RESPONSE)
    return list(hits.values())
