"""从结构化结果生成结论，并通过 OneBot 转发或普通文本发送。"""

import asyncio
from time import monotonic
from collections.abc import Awaitable, Callable

from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

from .diagnostics import log_stage
from .engines import EngineResult, SearchHit

MAX_HITS_PER_ENGINE = 3


def _summary(results: list[EngineResult]) -> str:
    source = next(
        (hit for result in results for hit in result.hits if hit.verified_source), None
    )
    if source:
        return f"来源：{source.title}\n{source.url}"
    if any(result.hits for result in results):
        return "找到候选结果，暂未确认可信来源。"
    return "没搜到"


def _top_hits(result: EngineResult) -> list[SearchHit]:
    # 相似度最高的排在最前；没有相似度的保持引擎原有顺序并靠后。
    ordered = sorted(
        result.hits,
        key=lambda hit: hit.similarity if hit.similarity is not None else -1,
        reverse=True,
    )
    return ordered[:MAX_HITS_PER_ENGINE]


def _engine_block(result: EngineResult) -> tuple[str, str | None]:
    """返回单个引擎的文本（首条完整展示、其余只给网址）和首条结果的缩略图。"""
    name = result.engine.name
    if result.error:
        return f"{name}\n失败：{result.error}", None
    if not result.hits:
        return f"{name}\n无匹配", None
    top, *rest = _top_hits(result)
    score = f"{top.similarity:.1%}" if top.similarity is not None else "未提供"
    lines = [name, top.title, top.url, f"相似度：{score}"]
    lines.extend(hit.url for hit in rest)
    return "\n".join(lines), top.thumbnail


def result_lines(results: list[EngineResult]) -> list[str]:
    return [_summary(results)] + [_engine_block(result)[0] for result in results]


async def send_results(
    event: AstrMessageEvent,
    results: list[EngineResult],
    fetch_image: Callable[[str], Awaitable[bytes | None]] | None = None,
    *,
    search_id: str = "",
) -> None:
    if isinstance(event, AiocqhttpMessageEvent):
        started = monotonic()
        blocks = [_engine_block(result) for result in results]
        # 转发节点里的远程图会被 AstrBot 在发送时下载转 base64，链接失效会拖垮整条
        # 转发；改为先由插件自己下载（走插件代理、失败即跳过），拿到字节才嵌图。
        images: list[bytes | None] = [None] * len(blocks)
        if fetch_image is not None:
            wanted = [(i, thumb) for i, (_, thumb) in enumerate(blocks) if thumb]
            if wanted:
                fetched = await asyncio.gather(*(fetch_image(thumb) for _, thumb in wanted))
                for (i, _), data in zip(wanted, fetched):
                    images[i] = data
        log_stage(search_id, "thumbnails", started)
        started = monotonic()
        nodes = [Node(
            content=[Plain(_summary(results))], name="以图搜图", uin=event.get_self_id(),
        )]
        for (text, _), data in zip(blocks, images):
            content = [Plain(text)]
            if data:
                # 首条结果直接展示缩略图，不用点进网址也能看到图。
                content.append(Image.fromBytes(data))
            nodes.append(Node(content=content, name="以图搜图", uin=event.get_self_id()))
        log_stage(search_id, "forward_build", started)
        started = monotonic()
        try:
            await event.send(MessageChain([Nodes(nodes)]))
            log_stage(search_id, "forward_send", started)
            return
        except (ActionFailed, ApiNotAvailable, NotImplementedError) as exc:
            logger.warning("合并转发被适配器拒绝，降级为文本（%s）", type(exc).__name__)
        except HttpFailed as exc:
            if exc.status_code not in {404, 405, 501}:
                raise
            logger.warning("适配器不支持合并转发，降级为文本（HTTP %s）", exc.status_code)
    started = monotonic()
    for line in result_lines(results):
        await event.send(MessageChain([Plain(line)]))
    log_stage(search_id, "text_send", started)
