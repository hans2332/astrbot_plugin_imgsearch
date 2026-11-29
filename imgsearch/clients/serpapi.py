"""通过 SerpApi 的 Google Reverse Image API 搜索图片地址。"""

import base64
from collections.abc import Mapping

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import array, check_status, clean_text, json_object, web_url
from .web_results import candidate, report_gate_message

ENDPOINT = "https://serpapi.com/search.json"
IMGBB_API = "https://api.imgbb.com/1/upload"


class SerpApi:
    id = "serpapi"
    name = "SerpApi"
    requires_image_url = True

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        key = credentials.get("api_key", "").strip()
        if not key:
            raise EngineError(EngineFailure.CREDENTIALS)
        image_url = web_url(image.image_url)
        if not image_url and options and options.get("image_host_fallback"):
            # 没有公开链接时先传 imgbb 图床（1 小时后自动删除）再搜索。
            imgbb_key = credentials.get("imgbb_api_key", "").strip()
            if imgbb_key:
                image_url = await _upload_imgbb(image, client, imgbb_key)
        if not image_url:
            raise EngineError(EngineFailure.IMAGE_URL)
        response = await client.get(
            ENDPOINT,
            params={"engine": "google_reverse_image", "image_url": image_url, "api_key": key},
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
        return _candidates(data)


async def _upload_imgbb(image: SearchImage, client: httpx.AsyncClient, api_key: str) -> str:
    try:
        response = await client.post(
            IMGBB_API,
            params={"key": api_key},
            data={
                "image": base64.b64encode(image.content).decode("ascii"),
                "expiration": "3600",
            },
            follow_redirects=False,
        )
    except httpx.HTTPError:
        return ""
    if response.status_code != 200:
        return ""
    try:
        payload = response.json()
    except ValueError:
        return ""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict) or payload.get("success") is not True:
        return ""
    url = web_url(data.get("url"))
    if not url.startswith("https://") or httpx.URL(url).host != "i.ibb.co":
        return ""
    return url


def _raise_api_error(message: str) -> None:
    if any(word in message for word in ("api key", "api_key")):
        raise EngineError(EngineFailure.CREDENTIALS)
    if any(word in message for word in ("run out of searches", "quota", "search credits", "rate limit")):
        raise EngineError(EngineFailure.RATE_LIMIT)
    if any(word in message for word in ("image_url", "image url", "couldn't download the image")):
        raise EngineError(EngineFailure.IMAGE_URL)
    report_gate_message(message)
    raise EngineError(EngineFailure.RESPONSE)


def _candidates(data: dict) -> list[SearchHit]:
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
                    hits.setdefault(hit.url, hit)
    if not hits and any(groups):
        raise EngineError(EngineFailure.RESPONSE)
    return list(hits.values())
