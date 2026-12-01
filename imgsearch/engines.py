"""引擎接口、注册表和并行调度。"""

import asyncio
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from time import monotonic
from typing import Protocol
from urllib.parse import unquote, urlparse
from uuid import uuid4

import httpx
from astrbot.api import logger

from .diagnostics import failure_detail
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
    url: str  # 出处页，媒体文件使用 image_url
    similarity: float | None = None  # 统一为 0 到 1
    thumbnail: str | None = None
    verified_source: bool = False  # 客户端确认链接指向可作为结论的来源
    match_level: str = "unverified"
    match_basis: str = ""
    image_url: str | None = None
    verify_score: float | None = None
    verify_status: str = ""  # confirmed / gray / no / unverifiable / ""
    verify_backend: str = ""
    verify_tier: str = ""  # full / multi / none / ""
    confirmed: bool = False
    preview_bytes: bytes | None = None
    work: str = ""
    author: str = ""
    character: str = ""
    source_host: str = ""  # 无出处页时可展示的来源站
    verify_backends: tuple[str, ...] = ()  # 对该候选给出视觉判定的后端


def is_confirmed(hit: SearchHit) -> bool:
    return hit.verify_status == "confirmed"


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
    def __init__(self, reason: EngineFailure, *, detail: str = "", branch: str = ""):
        super().__init__(reason.value)
        self.reason = reason
        self.detail = detail
        self.branch = branch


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
    unfinished: bool = False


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


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return _TIMEOUT_REASON
    if isinstance(exc, EngineError):
        return exc.reason.value
    if isinstance(exc, httpx.HTTPStatusError):
        return f"引擎返回 HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.ProxyError):
        return "代理连接失败"
    if isinstance(exc, httpx.RequestError):
        return f"请求失败（{type(exc).__name__}）"
    return f"搜索失败（{type(exc).__name__}）"


def _can_retry_as_file(exc: Exception) -> bool:
    if isinstance(exc, EngineError):
        if exc.reason in {EngineFailure.IMAGE, EngineFailure.IMAGE_URL}:
            return True
        # 部分 JSON 接口没有专门的取图错误码，IQDB 也可能只提供文件表单。
        return exc.reason == EngineFailure.RESPONSE and exc.branch in {"", "form_url_input"}
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        return status in {400, 404, 405, 408, 415, 422} or status >= 500
    return isinstance(exc, (httpx.NetworkError, httpx.RemoteProtocolError))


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
    search_id: str = "",
    soft_deadline: float | None = None,
    verifier: object | None = None,
) -> list[EngineResult]:
    search_id = search_id or uuid4().hex[:12]
    started = monotonic()
    key = image_host_key.strip()
    should_upload = (
        image_host and key and image.content
        and not _is_imgbb_url(image.image_url)
        and any(getattr(engine, "supports_url_search", False) for engine in engines)
    )

    async def prepare_url() -> SearchImage:
        # QQ 等来源的签名链接可能只对机器人可读；链接型引擎共用这次上传。
        try:
            upload_budget = timeout if soft_deadline is None else min(timeout, soft_deadline + 5)
            async with asyncio.timeout(upload_budget):
                async with httpx.AsyncClient(proxy=proxy, timeout=None, trust_env=False) as client:
                    hosted_url = await upload_imgbb(image.content, client, key)
        except asyncio.CancelledError:
            logger.info("搜图 %s stage=imgbb elapsed_ms=%.0f outcome=cancelled", search_id, (monotonic() - started) * 1000)
            raise
        except Exception:
            hosted_url = ""
        logger.info(
            "搜图 %s stage=imgbb elapsed_ms=%.0f outcome=%s host=%s",
            search_id, (monotonic() - started) * 1000,
            "ok" if hosted_url else "failed", "i.ibb.co" if _is_imgbb_url(hosted_url) else "-",
        )
        return replace(image, image_url=hosted_url) if hosted_url else image

    secrets = [value for config in credentials.values() for value in config.values() if isinstance(value, str)]
    secrets.extend([key, image.image_url or ""])
    if proxy:
        try:
            parsed = urlparse(proxy)
            secrets.extend(unquote(v) for v in (parsed.username, parsed.password) if v)
        except ValueError:
            pass

    async def attempt(engine: Engine, target: SearchImage, number: int) -> tuple[EngineResult, bool]:
        started = monotonic()
        mode = "file"
        if getattr(engine, "requires_image_url", False) or (
            getattr(engine, "supports_url_search", False) and _is_public_url(target.image_url)
        ):
            mode = "url"
        source = "none"
        if mode == "url" and target.image_url:
            source = "imgbb" if _is_imgbb_url(target.image_url) else "original"
        last_response = None

        async def begin_request(request: httpx.Request) -> None:
            # 多步网页搜索中，当前请求断连时不能把上一步的响应当作失败原因。
            nonlocal last_response
            last_response = None

        async def remember_response(response: httpx.Response) -> None:
            nonlocal last_response
            last_response = response

        try:
            # 独立客户端隔离各引擎的 Cookie 和连接状态；总超时预算由外层 run(engine) 统一控制。
            async with httpx.AsyncClient(proxy=proxy, timeout=None, trust_env=False) as client:
                client.event_hooks["request"].append(begin_request)
                client.event_hooks["response"].append(remember_response)
                options = engine_options.get(engine.id) if engine_options else None
                hits = await engine.search(target, client, credentials.get(engine.id, {}), options)
                raw_count = len(hits)
                ordered = sorted(
                    hits, key=lambda hit: hit.similarity if hit.similarity is not None else -1,
                    reverse=True,
                )
                unique_hits = {}
                for hit in ordered:
                    unique_hits.setdefault((hit.url or hit.image_url, hit.title), hit)
                result = EngineResult(engine, tuple(unique_hits.values())[:10])
        except Exception as exc:
            reason = _failure_reason(exc)
            logger.warning(
                "搜图 %s engine=%s attempt=%d mode=%s source=%s elapsed_ms=%.0f hits=0 reason=%s detail=%s",
                search_id, engine.id, number, mode, source, (monotonic() - started) * 1000,
                reason, failure_detail(exc, last_response, [*secrets, target.image_url or ""]),
            )
            return EngineResult(engine, error=reason), mode == "url" and _can_retry_as_file(exc)
        logger.info(
            "搜图 %s engine=%s attempt=%d mode=%s source=%s elapsed_ms=%.0f hits=%d raw_hits=%d",
            search_id, engine.id, number, mode, source, (monotonic() - started) * 1000, len(result.hits), raw_count,
        )
        return result, False

    async def run(engine: Engine) -> EngineResult:
        target = image
        if upload_task is not None and getattr(engine, "supports_url_search", False):
            target = await asyncio.shield(upload_task)
        started = monotonic()
        attempts = 1
        deadline = asyncio.get_running_loop().time() + timeout
        try:
            async with asyncio.timeout_at(deadline):
                result, retry_as_file = await attempt(engine, target, attempts)
                if retry_as_file and not getattr(engine, "requires_image_url", False):
                    # 引擎没能使用链接（例如抓取失败）时回退到文件直传，总预算不重置。
                    attempts += 1
                    result, _ = await attempt(engine, replace(image, image_url=None), attempts)
        except TimeoutError:
            logger.warning(
                "搜图 %s engine=%s attempts=%d elapsed_ms=%.0f hits=0 reason=%s detail=TimeoutError: budget_exceeded",
                search_id, engine.id, attempts, (monotonic() - started) * 1000, _TIMEOUT_REASON,
            )
            result = EngineResult(engine, error=_TIMEOUT_REASON)
        logger.info(
            "搜图 %s engine=%s final=%s attempts=%d elapsed_ms=%.0f hits=%d",
            search_id, engine.id, "failed" if result.error else "ok", attempts,
            (monotonic() - started) * 1000, len(result.hits),
        )
        if result.hits and verifier is not None:
            latest = result.hits

            def save_progress(hits: Sequence[SearchHit]) -> None:
                nonlocal latest
                latest = tuple(hits)

            verify_started = monotonic()
            outcome = "ok"
            try:
                async with asyncio.timeout_at(deadline):
                    save_progress(await verifier.verify_hits(
                        engine.id, result.hits, search_id=search_id, on_progress=save_progress,
                    ))
            except TimeoutError:
                outcome = "timeout"
                latest = tuple(
                    hit if hit.verify_status else replace(hit, verify_status="unverifiable")
                    for hit in latest
                )
            except asyncio.CancelledError:
                outcome = "cancelled"
                raise
            finally:
                logger.info(
                    "搜图 %s engine=%s stage=verify_complete outcome=%s elapsed_ms=%.0f",
                    search_id, engine.id, outcome, (monotonic() - verify_started) * 1000,
                )
            result = replace(result, hits=latest)
        return result

    def _has_confirmed(result: EngineResult) -> bool:
        return any(is_confirmed(hit) for hit in result.hits)

    upload_task = asyncio.create_task(prepare_url()) if should_upload else None
    if upload_task is None:
        logger.info(
            "搜图 %s stage=imgbb elapsed_ms=%.0f outcome=skipped host=%s",
            search_id, (monotonic() - started) * 1000,
            "i.ibb.co" if _is_imgbb_url(image.image_url) else "-",
        )
    tasks = [asyncio.create_task(run(engine)) for engine in engines]
    pending = set(tasks)
    try:
        if soft_deadline is None:
            return await asyncio.gather(*tasks)

        # 文件型引擎已开始工作。软截止仍从共享上传结束（成功或降级）时起算。
        if upload_task is not None:
            await asyncio.shield(upload_task)
        deadline = monotonic() + soft_deadline
        while pending and (remaining := deadline - monotonic()) > 0:
            _, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED,
            )
        if pending and not any(task.done() and _has_confirmed(task.result()) for task in tasks):
            while pending:
                completed, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED,
                )
                if any(_has_confirmed(task.result()) for task in completed):
                    break
        results = []
        late_count = 0
        for engine, task in zip(engines, tasks):
            if task.done():
                results.append(task.result())
            else:
                late_count += 1
                logger.info("搜图 %s engine=%s final=late", search_id, engine.id)
                results.append(EngineResult(engine, unfinished=True))
        any_confirmed = any(_has_confirmed(result) for result in results)
        mode = "confirmed_early" if (late_count > 0 and any_confirmed) else "all_completed"
        logger.info(
            "搜图 %s stage=deliver mode=%s confirmed=%s completed=%d late=%d",
            search_id, mode, "true" if any_confirmed else "false", len(engines) - late_count, late_count,
        )
        return results
    finally:
        # 上传任务由整轮持有，单个引擎取消不能影响其他等待者。
        owned_tasks = [*tasks, upload_task] if upload_task is not None else tasks
        for task in owned_tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*owned_tasks, return_exceptions=True)
