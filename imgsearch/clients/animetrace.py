"""AnimeTrace 官方角色识别接口。"""

from collections.abc import Mapping

import httpx

from ..engines import EngineError, EngineFailure, SearchHit, SearchImage
from .common import array, check_status, clean_text, image_part, json_object


class AnimeTrace:
    id = "animetrace"
    name = "AnimeTrace"

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None
    ) -> list[SearchHit]:
        response = await client.post(
            "https://api.animetrace.com/v1/search",
            files={"file": image_part(image)},
            follow_redirects=False,
        )
        try:
            payload = json_object(response)
        except EngineError:
            check_status(response)
            raise
        code = payload.get("code")
        if type(code) is not int:
            check_status(response)
            raise EngineError(EngineFailure.RESPONSE)
        failure = {
            17701: EngineFailure.IMAGE,
            17702: EngineFailure.UNAVAILABLE,
            17703: EngineFailure.IMAGE,
            17704: EngineFailure.UNAVAILABLE,
            17705: EngineFailure.IMAGE,
            17708: EngineFailure.IMAGE,
            17728: EngineFailure.RATE_LIMIT,
            17731: EngineFailure.UNAVAILABLE,
        }.get(code)
        if failure:
            raise EngineError(failure)
        check_status(response)
        if code not in {0, 200, 17720}:
            raise EngineError(EngineFailure.RESPONSE)
        hits = []
        for box in array(payload.get("data")):
            if not isinstance(box, dict):
                raise EngineError(EngineFailure.RESPONSE)
            for entry in array(box.get("character")):
                if not isinstance(entry, dict):
                    raise EngineError(EngineFailure.RESPONSE)
                work = clean_text(entry.get("work"))
                character = clean_text(entry.get("character"))
                if not (work or character):
                    raise EngineError(EngineFailure.RESPONSE)
                title = " · ".join(value for value in (work, character) if value)
                if box.get("not_confident") is True:
                    title += "（低置信度）"
                # 角色识别没有可核验的原图链接，官网仅作为服务入口。
                hits.append(SearchHit(title, "https://www.animetrace.com/"))
        return hits
