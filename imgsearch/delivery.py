"""从结构化结果生成结论，并通过 OneBot 转发或普通文本发送。"""

import asyncio
from collections.abc import Awaitable, Callable
from time import monotonic

from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

from .diagnostics import log_stage
from .engines import EngineResult, SearchHit, is_confirmed
from .verify import ImageFetcher

MAX_HITS_PER_ENGINE = 3


def _summary(results: list[EngineResult]) -> str:
    source = next(
        (hit for result in results for hit in result.hits if is_confirmed(hit)), None
    )
    if source:
        return f"来源：{source.title}\n{source.url}"
    if results and all(result.error or result.unfinished for result in results):
        return "本轮未能完成搜索。"
    if any(result.unfinished for result in results):
        return "已完成的引擎暂无确认匹配，部分引擎未完成。"
    return "已查完全部引擎，没有找到这张图"


def _effective_score(hit: SearchHit) -> float | None:
    return hit.similarity if hit.similarity is not None else hit.hash_similarity


def _score_text(hit: SearchHit) -> str:
    if hit.similarity is not None:
        return f"{hit.similarity:.1%}"
    if hit.hash_similarity is not None:
        return f"{hit.hash_similarity:.1%}（哈希）"
    return "无分数"


def _top_hits(result: EngineResult) -> list[SearchHit]:
    # 引擎自带分数优先；无分数的引擎用哈希相似度；两者皆无保持引擎原序并靠后。
    ordered = sorted(
        result.hits,
        key=lambda hit: (1, score) if (score := _effective_score(hit)) is not None else (0, 0.0),
        reverse=True,
    )
    return ordered[:MAX_HITS_PER_ENGINE]


def _match_label(hit: SearchHit) -> str:
    if is_confirmed(hit):
        level = "画面匹配"
    else:
        level = "疑似"
    basis = f"（{hit.match_basis}）" if hit.match_basis else ""
    return f"匹配：{level}{basis}"


def _engine_block(result: EngineResult, *, image_failed: bool = False) -> tuple[str, SearchHit | None]:
    """返回单个引擎的文本（首条完整展示、其余只给网址）和排名第一的候选条目。"""
    name = result.engine.name
    if result.unfinished:
        return f"{name}\n本轮未完成（达到搜索截止时间）", None
    if result.error:
        return f"{name}\n失败：{result.error}", None
    if not result.hits:
        return f"{name}\n无匹配", None
    top, *rest = _top_hits(result)
    lines = [name, top.title, top.url, f"相似度：{_score_text(top)}", _match_label(top)]
    if image_failed:
        lines.append("图片获取失败")
    lines.extend(f"{hit.url}\n{_match_label(hit)}" for hit in rest)
    return "\n".join(lines), top


def result_lines(results: list[EngineResult], *, image_failed: list[bool] | None = None) -> list[str]:
    flags = image_failed if image_failed is not None else [False] * len(results)
    return [_summary(results)] + [
        _engine_block(result, image_failed=failed)[0]
        for result, failed in zip(results, flags)
    ]


async def _resolve_images(
    results: list[EngineResult],
    tops: list[SearchHit | None],
    *,
    fetch_image: Callable[[str], Awaitable[bytes | None]] | None,
    image_fetcher: ImageFetcher | None,
    search_id: str,
) -> list[bytes | None]:
    started = monotonic()
    images: list[bytes | None] = [None] * len(results)
    fetcher = image_fetcher
    if fetcher is None and fetch_image is not None:
        fetcher = ImageFetcher(fetch_fn=fetch_image)

    pending: dict[asyncio.Task[bytes | None], int] = {}
    for idx, top in enumerate(tops):
        if top is None:
            continue
        if top.preview_bytes:
            images[idx] = top.preview_bytes
            continue
        if fetcher is not None:
            pending[asyncio.create_task(fetcher.fetch_hit_image(top, prefer_original=False))] = idx

    if pending:
        try:
            done, _ = await asyncio.wait(pending, timeout=10)
            for task in done:
                if not task.cancelled() and task.exception() is None:
                    images[pending[task]] = task.result()
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    log_stage(search_id, "thumbnails", started)
    return images


async def send_results(
    event: AstrMessageEvent,
    results: list[EngineResult],
    fetch_image: Callable[[str], Awaitable[bytes | None]] | None = None,
    *,
    image_fetcher: ImageFetcher | None = None,
    search_id: str = "",
) -> None:
    tops = [_engine_block(result)[1] for result in results]
    images = await _resolve_images(
        results, tops, fetch_image=fetch_image, image_fetcher=image_fetcher, search_id=search_id,
    )
    image_failed = [top is not None and data is None for top, data in zip(tops, images)]
    blocks = [_engine_block(result, image_failed=failed)[0] for result, failed in zip(results, image_failed)]
    summary = _summary(results)

    if isinstance(event, AiocqhttpMessageEvent):
        started = monotonic()
        nodes = [Node(
            content=[Plain(summary)], name="以图搜图", uin=event.get_self_id(),
        )]
        for text, data in zip(blocks, images):
            content = [Plain(text)]
            if data:
                # 首条结果直接展示图片，不用点进网址也能看到图。
                content.append(Image.fromBytes(data))
            nodes.append(Node(content=content, name="以图搜图", uin=event.get_self_id()))
        log_stage(search_id, "forward_build", started)
        for with_images in (True, False) if any(images) else (False,):
            if not with_images:
                nodes = [Node(content=[node.content[0]], name=node.name, uin=node.uin) for node in nodes]
            outcome = "failed"
            started = monotonic()
            try:
                await event.send(MessageChain([Nodes(nodes)]))
                outcome = "ok"
                return
            except ActionFailed as exc:
                logger.warning("合并转发被适配器拒绝（%s）", type(exc).__name__)
            except (ApiNotAvailable, NotImplementedError):
                break
            except HttpFailed as exc:
                if exc.status_code not in {404, 405, 501}:
                    raise
                break
            finally:
                log_stage(search_id, "forward_send" if with_images else "text_forward_send", started, outcome)

    started = monotonic()
    components = [Plain("\n\n".join([summary, *blocks]))]
    for data in images:
        if data:
            components.append(Image.fromBytes(data))
    await event.send(MessageChain(components))
    log_stage(search_id, "text_send", started)
