"""引擎接口、注册表和并行调度。"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import Protocol
from urllib.parse import urlparse

import httpx
from astrbot.api import logger

from .hosting import upload_imgbb


@dataclass(frozen=True)
class SearchImage:
    content: bytes
    media_type: str
    filename: str
    image_url: str | None = None


@dataclass(frozen=True)
class SearchHit:
    title: str
    url: str
    similarity: float | None = None  # 统一为 0 到 1
    thumbnail: str | None = None
    verified_source: bool = False  # 客户端确认链接指向可作为结论的来源


class EngineFailure(Enum):
    CREDENTIALS = "凭据缺失或无效"
    SESSION = "网页会话已失效或需要登录"
    IMAGE = "引擎不接受此图片或其参数"
    IMAGE_URL = "引擎无法使用此图片地址，需要可公开访问的图片链接"
    UNAVAILABLE = "引擎繁忙或维护中"
    RATE_LIMIT = "请求额度或频率受限"
    RESPONSE = "无法解析引擎响应"
    ACCESS = "引擎限制了访问"
    CAPTCHA = "引擎要求验证码或人机验证"


class EngineError(Exception):
    def __init__(self, reason: EngineFailure):
        super().__init__(reason.value)
        self.reason = reason


class Engine(Protocol):
    id: str
    name: str
    supports_url_search: bool  # 能否直接用图片链接搜索（免上传）
    requires_image_url: bool  # 是否只接受图片链接（不能上传文件）

    async def search(
        self, image: SearchImage, client: httpx.AsyncClient, credentials: Mapping[str, str],
        options: Mapping[str, object] | None = None,
    ) -> Sequence[SearchHit]:
        """返回按引擎排序的命中列表。空列表表示无匹配。"""


@dataclass(frozen=True)
class EngineResult:
    engine: Engine
    hits: tuple[SearchHit, ...] = ()
    error: str | None = None


def normalize(name: str) -> str:
    return " ".join(name.casefold().split())


class EngineRegistry:
    def __init__(self):
        self._engines: dict[str, Engine] = {}

    def register(self, client: type[Engine]) -> None:
        engine = client()
        keys = {normalize(engine.id), normalize(engine.name)}
        if "" in keys or keys.intersection(self.names({})):
            raise ValueError(f"引擎 ID 或名称重复或为空：{engine.id}")
        self._engines[engine.id] = engine

    def get(self, engine_id: str) -> Engine | None:
        return self._engines.get(engine_id)

    def names(self, aliases: Mapping[str, list[str]]) -> dict[str, Engine]:
        names = {
            normalize(name): engine
            for engine in self._engines.values()
            for name in (engine.id, engine.name)
        }
        custom: dict[str, list[Engine]] = {}
        for engine_id, engine_aliases in aliases.items():
            if engine := self.get(engine_id):
                for alias in engine_aliases:
                    key = normalize(alias)
                    if key and key not in names:
                        custom.setdefault(key, []).append(engine)
        # 手填配置中的冲突别名不会路由到任一引擎。
        names.update({key: values[0] for key, values in custom.items() if len(values) == 1})
        return names

    def mentioned(self, text: str, aliases: Mapping[str, list[str]]) -> list[Engine]:
        names = self.names(aliases)
        if not names:
            return []
        alternatives = []
        for name in sorted(names, key=len, reverse=True):
            pattern = re.escape(name)
            if name[0].isascii() and name[0].isalnum():
                pattern = r"(?<![a-z0-9_])" + pattern
            if name[-1].isascii() and name[-1].isalnum():
                pattern += r"(?![a-z0-9_])"
            alternatives.append(pattern)
        found = {}
        for match in re.finditer("|".join(alternatives), normalize(text)):
            engine = names[match[0]]
            found[engine.id] = engine
        return list(found.values())

    def enabled(self, switches: Mapping[str, bool]) -> list[Engine]:
        return [engine for engine in self._engines.values() if switches.get(engine.id, True)]


_TIMEOUT_REASON = "搜索超时"


def _is_public_url(value: object) -> bool:
    return isinstance(value, str) and value.startswith(("https://", "http://"))


def _is_imgbb_url(url: str | None) -> bool:
    try:
        parsed = urlparse(url or "")
        return parsed.scheme in ("http", "https") and parsed.hostname == "i.ibb.co"
    except ValueError:
        return False


async def search_engines(
    engines: Sequence[Engine],
    image: SearchImage,
    *,
    proxy: str | None,
    timeout: float,
    credentials: Mapping[str, Mapping[str, str]],
    engine_options: Mapping[str, Mapping[str, object]] | None = None,
    image_host: bool = False,
    image_host_key: str = "",
) -> list[EngineResult]:
    effective = image
    key = image_host_key.strip()
    if (
        image_host and key and image.content
        and not _is_imgbb_url(image.image_url)
        and any(getattr(engine, "supports_url_search", False) for engine in engines)
    ):
        # QQ 等来源的签名链接可能只对机器人可读，各引擎共用一次上传得到的直链。
        try:
            async with asyncio.timeout(timeout):
                async with httpx.AsyncClient(proxy=proxy, timeout=None, trust_env=False) as client:
                    hosted_url = await upload_imgbb(image.content, client, key)
        except Exception:
            hosted_url = ""
        if hosted_url:
            effective = replace(image, image_url=hosted_url)

    async def attempt(engine: Engine, target: SearchImage) -> EngineResult:
        try:
            async with asyncio.timeout(timeout):
                # 独立客户端隔离各引擎的 Cookie 和连接状态。
                async with httpx.AsyncClient(proxy=proxy, timeout=None, trust_env=False) as client:
                    options = engine_options.get(engine.id) if engine_options else None
                    hits = await engine.search(target, client, credentials.get(engine.id, {}), options)
                    return EngineResult(engine, tuple(hits))
        except (TimeoutError, httpx.TimeoutException):
            reason = _TIMEOUT_REASON
        except EngineError as exc:
            reason = exc.reason.value
        except httpx.HTTPStatusError as exc:
            reason = f"引擎返回 HTTP {exc.response.status_code}"
        except httpx.ProxyError:
            reason = "代理连接失败"
        except httpx.RequestError as exc:
            reason = f"请求失败（{type(exc).__name__}）"
        except Exception as exc:
            reason = f"搜索失败（{type(exc).__name__}）"
        # 异常原文可能包含 URL 查询参数、代理密码或 Cookie。
        logger.warning("引擎 %s：%s", engine.id, reason)
        return EngineResult(engine, error=reason)

    async def run(engine: Engine) -> EngineResult:
        result = await attempt(engine, effective)
        if (
            result.error is not None
            and result.error != _TIMEOUT_REASON
            and getattr(engine, "supports_url_search", False)
            and not getattr(engine, "requires_image_url", False)
            and _is_public_url(effective.image_url)
        ):
            # 引擎没能使用链接（例如抓取失败）时回退到文件直传，即原有行为。
            return await attempt(engine, replace(image, image_url=None))
        return result

    return await asyncio.gather(*(run(engine) for engine in engines))
