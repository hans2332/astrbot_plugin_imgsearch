"""AstrBot 关键词和 LLM 搜图入口。"""

import asyncio
import hashlib
import math
import re
from dataclasses import dataclass
from pathlib import Path
from time import monotonic, time
from uuid import uuid4

import httpx

from astrbot.api import AstrBotConfig, ToolSet, llm_tool, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, StarTools
from astrbot.core.star.star import star_map

from .imgsearch.clients.animetrace import AnimeTrace
from .imgsearch.clients.ehentai import EHentai
from .imgsearch.clients.iqdb import IQDB
from .imgsearch.clients.saucenao import SauceNAO
from .imgsearch.clients.serpapi import SerpApi
from .imgsearch.clients.tracemoe import TraceMoe
from .imgsearch.clients.yandex import YandexImages
from .imgsearch.context import ImageContext
from .imgsearch.delivery import send_results
from .imgsearch.diagnostics import log_stage
from .imgsearch.engines import Engine, EngineRegistry, EngineResult, SearchImage, normalize, search_engines
from .imgsearch.images import (
    Attachment,
    ImageError,
    cache_file_attachment,
    find_attachment,
    read_search_image,
    reference_embedding,
    verified_image,
)
from .imgsearch.sessions import PendingImage, PendingSessions, SessionKey
from .imgsearch.settings import identity_threshold
from .imgsearch.verify import CandidateVerifier, ImageFetcher, LocalDINOv2Backend, VerifyConfig, local_model_file
from .imgsearch.webui.server import WebUI

TOOL_NAME = "multi_engine_image_search"
HANDLED = "astrbot_plugin_imgsearch.handled"
FILE_ATTACHMENT = "astrbot_plugin_imgsearch.file_attachment"
IMAGE_SOURCE_INTENT = ("原图", "画师", "谁画的", "哪部番", "什么番")
GENERAL_SOURCE_INTENT = ("出自哪里", "出自哪儿", "出自哪", "出处", "来源", "作者是谁", "哪个作品", "哪部作品")
_IMAGE_SUBJECT = re.compile(
    r"图片|图像|截图|插画|画面|壁纸|配图|表情包|海报|封面|头像"
    r"|[这那上](?:一?张)?图|[这那](?:一?幅)?画|图(?:的)?(?:出处|来源)"
)
_SHORT_SOURCE_QUESTION = re.compile(
    r"(?:(?:请问|请|帮我|麻烦|求)\s*)?(?:再\s*)?"
    r"(?:(?:查找|查|找|问|看)(?:一下|下)?\s*)?"
    r"(?:(?:刚才|前面)?(?:这张|那张|这个|那个)的?\s*)?"
    r"(?:" + "|".join(GENERAL_SOURCE_INTENT) + r")(?:呢|吗|是啥|是什么)?"
)


@dataclass
class _SearchDelivery:
    delivered_at: float | None = None


class ImageSearchFilter(filter.CustomFilter):
    def filter(self, event: AstrMessageEvent, cfg: AstrBotConfig) -> bool:
        # 仅匹配本插件的触发词及有效选择，避免唤醒所有群消息。
        metadata = star_map.get(__name__)
        plugin = metadata.star_cls if metadata else None
        return isinstance(plugin, ImgSearchPlugin) and plugin.accepts(event)


class ImgSearchPlugin(Star):
    """以图搜图。"""

    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config if config is not None else {}
        self.engines = EngineRegistry()
        self.engines.register(SauceNAO)
        self.engines.register(TraceMoe)
        self.engines.register(IQDB)
        self.engines.register(AnimeTrace)
        self.engines.register(EHentai)
        self.engines.register(YandexImages)
        self.engines.register(SerpApi)
        self.sessions = PendingSessions()
        self.image_context = ImageContext()
        self._local_backend: LocalDINOv2Backend | None = None
        self._search_deliveries: dict[tuple[str, str, str], _SearchDelivery] = {}
        self.webui = WebUI(self.config, self.engines)

    async def initialize(self):
        # AstrBot 会先补齐 schema 默认值，用 null 才能区分旧配置和显式设置的 0.90。
        if isinstance(self.config, AstrBotConfig) and self.config.get("identity_threshold") is None:
            try:
                self.config.save_config({"identity_threshold": identity_threshold(self.config)})
            except OSError as exc:
                logger.warning("图片同一性阈值迁移保存失败（%s）", type(exc).__name__)
        await self.webui.start()

    async def terminate(self):
        self.sessions.clear()
        self.image_context.clear()
        self._local_backend = None
        self._search_deliveries.clear()
        await self.webui.stop()

    def _number(self, key: str, default: float, minimum: float, maximum: float = math.inf) -> float:
        value = self.config.get(key, default)
        if isinstance(value, (int, float)) and math.isfinite(value) and minimum <= value <= maximum:
            return value
        return default

    def _selection(self, text: str, names: dict[str, Engine]) -> str | None:
        # 长词优先，兼容「搜图 引擎」和「引擎 搜图」。
        words = self.config.get("trigger_words", ["以图搜图", "搜图"])
        triggers = {normalize(word) for word in words if word.strip()}
        separators = " :："
        for word in sorted(triggers, key=len, reverse=True):
            if text == word:
                return ""
            if text.startswith(word):
                remainder = text[len(word):]
                if remainder[0] in separators or remainder in names:
                    return remainder.strip(separators)
            if text.endswith(word):
                remainder = text[:-len(word)]
                if remainder[-1] in separators or remainder in names:
                    return remainder.strip(separators)
        return None

    def _enabled(self) -> list[Engine]:
        return self.engines.enabled(self.config.get("engine_enabled", {}))

    def _aliases(self) -> dict[str, list[str]]:
        return self.config.get("engine_aliases", {})

    @staticmethod
    def _key(event: AstrMessageEvent) -> SessionKey:
        return event.unified_msg_origin, event.get_sender_id()

    def _context_latest(self, event: AstrMessageEvent) -> Attachment | None:
        if not self.config.get("image_context_enabled", True):
            return None
        entry = self.image_context.latest(
            *self._key(event), ttl_seconds=self._number("image_context_ttl_seconds", 0, 0)
        )
        return entry.attachment if entry else None

    async def _resolve_attachment(self, event: AstrMessageEvent, attachment: Attachment) -> Attachment:
        if not attachment.from_file:
            return attachment
        cached = event.get_extra(FILE_ATTACHMENT)
        if (
            isinstance(cached, Attachment)
            and cached.reference == attachment.reference
            and cached.candidate == attachment.candidate
        ):
            return cached
        resolved = await cache_file_attachment(attachment)
        event.set_extra(FILE_ATTACHMENT, resolved)
        return resolved

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def observe_image_context(self, event: AstrMessageEvent) -> None:
        # 只记录图片，不处理、不拦截消息；供之后的无图搜图回退使用。
        if not self.config.get("image_context_enabled", True):
            return
        if not event.get_sender_id() or event.get_sender_id() == event.get_self_id():
            return
        attachment = find_attachment(event)
        if attachment is None:
            return
        arrival = self.image_context.mark_arrival()
        try:
            attachment = await self._resolve_attachment(event, attachment)
        except ImageError:
            return
        self.image_context.record(
            event.unified_msg_origin,
            event.get_sender_id(),
            attachment,
            max_images=int(self._number("image_context_max_images", 20, 1, 100)),
            ttl_seconds=self._number("image_context_ttl_seconds", 0, 0),
            max_sessions=int(self._number("image_context_max_sessions", 200, 1, 10000)),
            arrival=arrival,
        )

    def _matches_source_intent(self, event: AstrMessageEvent, text: str) -> bool:
        image_intent = any(keyword in text for keyword in IMAGE_SOURCE_INTENT)
        if not image_intent and not any(keyword in text for keyword in GENERAL_SOURCE_INTENT):
            return False
        if find_attachment(event) is not None:
            return True

        question = text.strip(" ？?。.!！，,～~「」“”")
        if image_intent or _IMAGE_SUBJECT.search(question) or _SHORT_SOURCE_QUESTION.fullmatch(question):
            return self._context_latest(event) is not None
        if question.startswith(("用", "请用", "帮我用")) and self.engines.mentioned(question, self._aliases()):
            return self._context_latest(event) is not None
        return False

    def _plugin_data_dir(self) -> Path | None:
        try:
            return StarTools.get_data_dir("astrbot_plugin_imgsearch")
        except Exception:
            return None

    def _verify_config(self) -> VerifyConfig:
        return VerifyConfig(
            api_key=str(self.config.get("verify_embedding_api_key", "") or ""),
            api_url=str(
                self.config.get(
                    "verify_embedding_api_url",
                    "https://dashscope.aliyuncs.com/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding",
                )
                or ""
            ),
            api_model=str(self.config.get("verify_embedding_model", "tongyi-embedding-vision-flash") or ""),
            api_confirmed=self._number("verify_api_confirmed_threshold", 0.67, 0, 1),
            api_gray=self._number("verify_api_gray_threshold", 0.58, 0, 1),
            local_model_path=str(self.config.get("verify_local_model_path", "models/dinov2-small.onnx") or ""),
            local_confirmed=self._number("verify_local_confirmed_threshold", 0.88, 0, 1),
            local_gray=self._number("verify_local_gray_threshold", 0.78, 0, 1),
            top_k=int(self._number("verify_top_k", 3, 1, 10)),
            plugin_data_dir=self._plugin_data_dir(),
        )

    def _local_backend_for(self, config: VerifyConfig) -> LocalDINOv2Backend:
        model = local_model_file(config.local_model_path, config.plugin_data_dir)
        if self._local_backend is None or self._local_backend.model_path != model:
            self._local_backend = LocalDINOv2Backend(str(model))
        return self._local_backend

    @staticmethod
    def _image_digest(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    def _select_search_engines(self, message_str: str) -> tuple[list[Engine], bool]:
        enabled = {engine.id: engine for engine in self._enabled()}
        named = self.engines.mentioned(message_str, self._aliases())
        defaults = self.config.get("default_engines", ["saucenao", "tracemoe", "iqdb"])
        requested = [engine.id for engine in named] if named else defaults
        engines = [enabled[engine_id] for engine_id in dict.fromkeys(requested) if engine_id in enabled]
        return engines, bool(named)

    def accepts(self, event: AstrMessageEvent) -> bool:
        if not event.get_sender_id() or event.get_sender_id() == event.get_self_id():
            return False
        text = normalize(event.get_message_str())
        names = self.engines.names(self._aliases())
        if self._selection(text, names) is not None:
            return True
        if text in names and (
            self._key(event) in self.sessions or find_attachment(event) is not None
        ):
            return True
        return self._matches_source_intent(event, text)

    @staticmethod
    async def _say(event: AstrMessageEvent, text: str) -> None:
        await event.send(MessageChain().message(text))

    async def _search_once(
        self,
        event: AstrMessageEvent,
        attachment: Attachment,
        engines: list[Engine],
        search_id: str = "",
    ) -> str | None:
        window = self._number("direct_trigger_dedup_seconds", 60, 0)
        if window <= 0:
            await self._search(event, attachment, engines, search_id=search_id)
            return None

        search_id = search_id or uuid4().hex[:12]
        started = monotonic()
        soft_seconds = self._number("search_soft_deadline_seconds", 20, 0)
        try:
            async with asyncio.timeout(soft_seconds + 5 if soft_seconds else None):
                candidate = await read_search_image(attachment, search_id)
        except ImageError as exc:
            return str(exc)
        except TimeoutError:
            log_stage(search_id, "deadline", started, "image_preparation_timeout")
            return "待搜索图片准备超时，请重新发送图片。"

        key = (*self._key(event), self._image_digest(candidate.content))
        now = monotonic()
        expired = [
            item for item, delivery in self._search_deliveries.items()
            if delivery.delivered_at is not None and now - delivery.delivered_at > window
        ]
        for item in expired:
            del self._search_deliveries[item]
        if previous := self._search_deliveries.get(key):
            if previous.delivered_at is None:
                return "该图正在搜图，请等待搜索结果。"
            return "该图已由插件直接发送搜索结果，无需重复搜索。"

        delivery = self._search_deliveries[key] = _SearchDelivery()
        try:
            if await self._search(
                event, attachment, engines, search_id=search_id, candidate_image=candidate, started=started,
            ):
                delivery.delivered_at = monotonic()
        finally:
            if delivery.delivered_at is None and self._search_deliveries.get(key) is delivery:
                del self._search_deliveries[key]
        return None

    async def _search(
        self,
        event: AstrMessageEvent,
        attachment: Attachment,
        engines: list[Engine],
        reference: asyncio.Task[int] | None = None,
        search_id: str = "",
        *,
        candidate_image: SearchImage | None = None,
        reference_model_path: Path | None = None,
        started: float | None = None,
    ) -> bool:
        search_id = search_id or uuid4().hex[:12]
        started = monotonic() if started is None else started
        seconds = self._number("search_soft_deadline_seconds", 20, 0)
        soft_deadline = seconds or None
        prep_deadline = started + seconds + 5 if soft_deadline is not None else None
        timestamp = getattr(event.message_obj, "timestamp", None)
        if isinstance(timestamp, (int, float)) and 0 < timestamp <= time():
            logger.info("搜图 %s stage=handoff elapsed_ms=%.0f", search_id, (time() - timestamp) * 1000)
        log_stage(search_id, "ack_dispatch", started)
        try:
            async with asyncio.timeout(2):
                await self._say(event, "正在搜图…")
        except Exception:
            log_stage(search_id, "ack_send", started, "failed")
        else:
            log_stage(search_id, "ack_send", started)
        proxy = self.config.get("proxy", "").strip() or None
        fetcher = ImageFetcher(proxy=proxy)
        config = self._verify_config()
        local = self._local_backend_for(config)
        verifier = CandidateVerifier(config, fetcher, local_backend=local)
        image_ready = False
        try:
            async with asyncio.timeout(None if prep_deadline is None else max(0, prep_deadline - monotonic())):
                waiting = monotonic()
                if reference is not None and reference_model_path == local.model_path:
                    try:
                        ref_vec = await asyncio.shield(reference)
                    finally:
                        log_stage(search_id, "reference_wait", waiting, "finished")
                else:
                    ref_vec = await reference_embedding(attachment, verifier, search_id)
                image = await verified_image(
                    attachment, ref_vec, identity_threshold(self.config), verifier, search_id,
                    candidate_image=candidate_image,
                )
        except ImageError as exc:
            await self._say(event, str(exc))
            log_stage(search_id, "total", started, "image_error")
            return False
        except TimeoutError:
            log_stage(search_id, "deadline", started, "image_preparation_timeout")
            results = [EngineResult(engine, unfinished=True) for engine in engines]
        else:
            image_ready = True
            verifier._query_bytes = image.content
            results = await search_engines(
                engines,
                image,
                proxy=proxy,
                timeout=self._number("engine_timeout_seconds", 25, 0.001),
                credentials=self.config.get("credentials", {}),
                engine_options={
                    "tracemoe": {"cut_borders": bool(self.config.get("tracemoe_cut_borders", True))},
                    "serpapi": {"lens": bool(self.config.get("serpapi_lens_trial", False))},
                },
                image_host=bool(self.config.get("image_host_enabled", True)),
                image_host_key=str(self.config.get("imgbb_api_key", "") or ""),
                search_id=search_id,
                soft_deadline=soft_deadline,
                verifier=verifier,
            )
        await send_results(
            event, results, fetch_image=self._fetch_thumbnail, image_fetcher=fetcher, search_id=search_id,
        )
        log_stage(search_id, "total", started)
        return image_ready

    async def _fetch_thumbnail(self, url: str) -> bytes | None:
        """下载引擎结果的缩略图供转发节点展示；任何失败都返回 None，只影响展示。"""
        try:
            proxy = self.config.get("proxy", "").strip() or None
            async with httpx.AsyncClient(proxy=proxy, timeout=None, trust_env=False) as client:
                response = await asyncio.wait_for(client.get(url), timeout=10)
            if response.status_code != 200:
                return None
            if not response.headers.get("content-type", "").startswith("image/"):
                return None
            content = response.content
            return content if 0 < len(content) <= 2_000_000 else None
        except Exception:
            return None

    @filter.custom_filter(ImageSearchFilter)
    async def on_image_search_message(self, event: AstrMessageEvent) -> None:
        if event.get_extra(HANDLED) or not self.accepts(event):
            return
        text = normalize(event.get_message_str())
        names = self.engines.names(self._aliases())
        selection = self._selection(text, names)
        is_keyword_flow = selection is not None or (
            text in names and (self._key(event) in self.sessions or find_attachment(event) is not None)
        )
        direct = find_attachment(event)
        try:
            attachment = await self._resolve_attachment(event, direct) if direct is not None else None
        except ImageError as exc:
            event.set_extra(HANDLED, True)
            event.stop_event()
            await self._say(event, str(exc))
            return
        if not is_keyword_flow:
            if direct is None:
                attachment = self._context_latest(event)
            if attachment is None:
                return
            event.set_extra(HANDLED, True)
            event.stop_event()
            search_id = uuid4().hex[:12]
            logger.info(
                "搜图 %s stage=direct_trigger source=%s",
                search_id, "attachment" if direct is not None else "context",
            )
            engines, named = self._select_search_engines(event.get_message_str())
            if not engines:
                await self._say(event, "指定的搜图引擎均未启用。" if named else "没有可用的默认搜图引擎。")
            else:
                if note := await self._search_once(event, attachment, engines, search_id):
                    await self._say(event, note)
            return

        event.set_extra(HANDLED, True)
        event.stop_event()
        selection = text if selection is None else selection
        key = self._key(event)
        pending = self.sessions.get(key)
        enabled = self._enabled()
        if not enabled:
            await self._say(event, "当前没有可用的搜图引擎。")
            return

        if not selection:
            used_context = False
            if attachment is None and direct is None:
                attachment = self._context_latest(event)
                used_context = attachment is not None
            if attachment is None:
                await self._say(event, "请同时发送图片，或引用一条图片消息。")
                return
            search_id = uuid4().hex[:12]
            config = self._verify_config()
            local = self._local_backend_for(config)
            verifier = CandidateVerifier(config, ImageFetcher(), local_backend=local)
            reference = asyncio.create_task(reference_embedding(attachment, verifier, search_id))
            pending = PendingImage(attachment, reference, search_id, local.model_path)
            self.sessions.put(key, pending, self._number("session_timeout_seconds", 120, 0.001))
            try:
                await asyncio.shield(reference)
            except ImageError as exc:
                if self.sessions.get(key) is pending:
                    self.sessions.discard(key)
                    await self._say(event, str(exc))
                return
            if self.sessions.get(key) is pending:
                choices = "、".join(engine.name for engine in enabled)
                note = "（已使用你在本会话最近的一张图片）" if used_context else ""
                await self._say(event, f"请选择搜图引擎，回复名称、ID 或别名：{choices}{note}")
            return

        engine = names.get(selection)
        if engine not in enabled:
            await self._say(event, "该搜图引擎未启用或无法识别，请回复可用的引擎名称、ID 或别名。")
            return
        if attachment is None and pending is None and direct is None:
            attachment = self._context_latest(event)
        if attachment is None and pending is None:
            reason = (
                "图片等待已过期，请重新发起搜图。" if key in self.sessions
                else "请同时发送图片，或引用一条图片消息。"
            )
            await self._say(event, reason)
            return
        self.sessions.discard(key)
        if attachment is not None:
            await self._search(event, attachment, [engine])
        else:
            await self._search(
                event, pending.attachment, [engine], pending.reference, pending.search_id,
                reference_model_path=pending.reference_model_path,
            )

    @filter.on_llm_request()
    async def configure_tool_for_request(self, event: AstrMessageEvent, request: ProviderRequest) -> None:
        if self.config.get("llm_tool_enabled", True):
            return
        if request.func_tool and request.func_tool.get_tool(TOOL_NAME):
            request.func_tool = ToolSet(
                tools=[tool for tool in request.func_tool.tools if tool.name != TOOL_NAME]
            )

    @llm_tool(name=TOOL_NAME)
    async def multi_engine_image_search(self, event: AstrMessageEvent):
        """用户发送或引用图片，并想查找图片出处、原图或对应动画时调用。直接搜索用户消息中的图片，识别消息中点名的引擎，未点名时并行搜索默认组合。结果由插件发送。"""
        if not self.config.get("llm_tool_enabled", True):
            yield "以图搜图工具已关闭。"
            return
        direct = find_attachment(event)
        try:
            attachment = await self._resolve_attachment(event, direct) if direct is not None else self._context_latest(event)
        except ImageError as exc:
            yield str(exc)
            return
        if attachment is None:
            yield "请发送图片，或引用一条图片消息。"
            return
        if event.get_extra(HANDLED):
            yield "这条消息已由搜图插件处理。"
            return

        event.set_extra(HANDLED, True)
        engines, named = self._select_search_engines(event.get_message_str())
        if not engines:
            await self._say(event, "指定的搜图引擎均未启用。" if named else "没有可用的默认搜图引擎。")
        elif note := await self._search_once(event, attachment, engines):
            yield note
            return
        event.stop_event()
        yield
