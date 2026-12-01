"""SauceNAO 官方 JSON 图片搜索。"""

import re
from collections.abc import Mapping
from urllib.parse import parse_qs, urlsplit

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import (
    array, check_status, clean_text, image_part, is_media_file_url,
    json_object, similarity, web_url,
)


class SauceNAO:
    id = "saucenao"
    name = "SauceNAO"
    supports_url_search = True

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        key = credentials.get("api_key", "").strip()
        if not key:
            raise EngineError(EngineFailure.CREDENTIALS)
        params = {"output_type": 2, "db": 999, "numres": 6, "api_key": key}
        image_url = web_url(image.image_url)
        if image_url:
            # 官方 API 支持直接提交图片链接，免上传。
            params["url"] = image_url
            response = await client.post(
                "https://saucenao.com/search.php", params=params, follow_redirects=False,
            )
        else:
            response = await client.post(
                "https://saucenao.com/search.php",
                params=params,
                files={"file": image_part(image)},
                follow_redirects=False,
            )
        if response.status_code == 429:
            raise EngineError(EngineFailure.RATE_LIMIT)
        if response.headers.get("cf-mitigated") == "challenge":
            raise EngineError(EngineFailure.ACCESS)
        # 某些 API 错误也使用 JSON 响应头中的 message。
        try:
            payload = json_object(response)
        except EngineError:
            check_status(response)
            raise
        header = payload.get("header")
        if not isinstance(header, dict) or type(header.get("status")) is not int:
            check_status(response)
            raise EngineError(EngineFailure.RESPONSE)
        status = header["status"]
        if status != 0:
            message = clean_text(header.get("message")).casefold()
            if any(word in message for word in ("limit", "quota", "too many searches")):
                raise EngineError(EngineFailure.RATE_LIMIT)
            key_errors = ("api key", "api_key", "invalid key", "incorrect key")
            if response.status_code == 401 or any(word in message for word in key_errors):
                raise EngineError(EngineFailure.CREDENTIALS)
            check_status(response)
            if status < 0:
                raise EngineError(EngineFailure.RESPONSE)
        check_status(response)

        rows = array(payload.get("results"))
        minimum_score = similarity(header.get("minimum_similarity"), 100)
        hits = []
        for row in rows:
            if not isinstance(row, dict):
                raise EngineError(EngineFailure.RESPONSE)
            match, data = row.get("header"), row.get("data")
            if not isinstance(match, dict) or not isinstance(data, dict):
                raise EngineError(EngineFailure.RESPONSE)
            score = similarity(match.get("similarity"), 100)
            if score is None:
                raise EngineError(EngineFailure.RESPONSE)
            if minimum_score is not None and score < minimum_score:
                continue
            links = [url for value in array(data.get("ext_urls", [])) if (url := web_url(value))]
            source_raw = data.get("source")
            title = next(
                (text for field in ("title", "eng_name", "jp_name", "source", "material")
                 if (text := clean_text(data.get(field))) and not web_url(text)),
                "",
            )
            pximg_artwork = _pximg_artwork_url(source_raw) or next(
                (art for item in links if (art := _pximg_artwork_url(item))), "",
            )
            pixiv_link = next((link for url in links if (link := _pixiv_work(url, data.get("pixiv_id")))), "")
            page_links = [item for item in links if not is_media_file_url(item)]
            source_url = web_url(source_raw)
            source_page = source_url if source_url and not is_media_file_url(source_url) else ""
            url = pximg_artwork or pixiv_link or next(iter(page_links), "") or source_page
            media = next((item for item in (source_url, *links) if is_media_file_url(item)), "")
            author = next(
                (text for field in ("member_name", "author_name", "creator", "author")
                 if (text := clean_text(data.get(field)))),
                "",
            )
            work = next(
                (text for field in ("title", "material", "eng_name", "jp_name")
                 if (text := clean_text(data.get(field))) and not web_url(text)),
                "",
            )
            character = clean_text(data.get("characters"))
            hits.append(SearchHit(
                title or clean_text(match.get("index_name")) or self.name,
                url,
                score,
                web_url(match.get("thumbnail")) or None,
                verified_source=bool(pixiv_link and score >= 0.90),
                match_level="similar" if score >= 0.65 else "unverified",
                match_basis="SauceNAO 相似度",
                work=work,
                author=author,
                character=character,
                image_url=media or None,
                source_host=(urlsplit(media).hostname or "") if media and not url else "",
            ))
        return hits


_PXIMG_PATH_RE = re.compile(
    r"^/img-(?:original|master)/.*/([1-9][0-9]*)_p\d+(?:_[^/]+)?\.(?:jpg|jpeg|png|gif)$",
    re.IGNORECASE,
)


def _pximg_artwork_url(value: object) -> str:
    url = web_url(value)
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.hostname != "i.pximg.net":
        return ""
    match = _PXIMG_PATH_RE.fullmatch(parts.path)
    if not match:
        return ""
    return f"https://www.pixiv.net/artworks/{match[1]}"


def _pixiv_work(url: str, pixiv_id: object) -> str:
    parts = urlsplit(url)
    if parts.hostname not in {"www.pixiv.net", "pixiv.net"} or not re.fullmatch(r"[1-9][0-9]*", str(pixiv_id)):
        return ""
    match = re.fullmatch(r"/(?:[a-z]{2}/)?artworks/([0-9]+)/?", parts.path)
    if match and match[1] == str(pixiv_id):
        return url
    if parts.path == "/member_illust.php" and parse_qs(parts.query).get("illust_id") == [str(pixiv_id)]:
        return f"https://www.pixiv.net/artworks/{pixiv_id}"
    return ""
