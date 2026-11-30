"""TraceMoe 动画画面定位。"""

import math
from collections.abc import Mapping

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import array, check_status, clean_text, image_part, json_object, similarity, web_url


class TraceMoe:
    id = "tracemoe"
    name = "TraceMoe"
    supports_url_search = True

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        key = credentials.get("api_key", "").strip()
        params = {"anilistInfo": ""}
        if options and options.get("cut_borders"):
            # 官方参数：搜索前裁去截图黑边，提高带黑边截图的命中率。
            params["cutBorders"] = ""
        headers = {"x-trace-key": key} if key else {}
        image_url = web_url(image.image_url)
        if image_url:
            # 官方接口支持用图片链接搜索，免上传。
            response = await client.get(
                "https://api.trace.moe/search",
                params={**params, "url": image_url},
                headers=headers,
                follow_redirects=False,
            )
        else:
            response = await client.post(
                "https://api.trace.moe/search",
                params=params,
                files={"image": image_part(image)},
                headers=headers,
                follow_redirects=False,
            )
        if response.status_code == 402:
            raise EngineError(EngineFailure.RATE_LIMIT)
        if response.status_code == 403 and key and "invalid api key" in response.text.casefold():
            raise EngineError(EngineFailure.CREDENTIALS)
        check_status(response)
        payload = json_object(response)
        if payload.get("error") != "":
            raise EngineError(EngineFailure.RESPONSE)
        hits = []
        for row in array(payload.get("result")):
            if not isinstance(row, dict):
                raise EngineError(EngineFailure.RESPONSE)
            score = similarity(row.get("similarity"))
            metadata = row.get("anilist")
            titles = metadata.get("title") if isinstance(metadata, dict) else None
            title = next(
                (text for key in ("native", "romaji", "english")
                 if isinstance(titles, dict) and (text := clean_text(titles.get(key)))),
                clean_text(row.get("filename")),
            )
            anilist_id = metadata.get("id") if isinstance(metadata, dict) else metadata
            valid_id = type(anilist_id) is int and anilist_id > 0
            link = f"https://anilist.co/anime/{anilist_id}" if valid_id else web_url(row.get("video"))
            timestamp = _timestamp(row.get("at")) or _timestamp(row.get("from"))
            if score is None or not title or not link or not timestamp:
                raise EngineError(EngineFailure.RESPONSE)
            episode = row.get("episode")
            episodes = episode if isinstance(episode, list) else [episode]
            episode_text = "、".join(str(part) for part in episodes if type(part) in (int, float, str))
            episode_label = f"第 {episode_text} 集" if episode_text else ""
            full_title = " · ".join(part for part in (title, episode_label, timestamp) if part)
            hits.append(SearchHit(
                full_title, link, score, web_url(row.get("image")) or None,
                verified_source=valid_id and score >= 0.92,
                match_level="exact" if valid_id and score >= 0.92 else "unverified",
                match_basis="TraceMoe 分数与 AniList 条目",
                work=title,
            ))
        return hits


def _timestamp(value: object) -> str:
    if type(value) not in (int, float) or not 0 <= value < 100 * 3600 or not math.isfinite(value):
        return ""
    minutes, seconds = divmod(int(value), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02}:{minutes:02}:{seconds:02}"
