"""从结构化结果生成结论，并通过 OneBot 转发或普通文本发送。"""

import asyncio
import math
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import replace
from time import monotonic
from urllib.parse import urlsplit

from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Image, Node, Nodes, Plain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

from .clients.common import is_image_file_url, is_media_file_url, separate_media_source, web_url
from .diagnostics import log_stage
from .engines import EngineResult, SearchHit, is_confirmed
from .verify import ImageFetcher

MAX_HITS_PER_ENGINE = 3


def _has_unverifiable(results: list[EngineResult]) -> bool:
    return any(hit.verify_status in {"", "unverifiable"} for result in results for hit in result.hits)


_TEXT_URL = re.compile(r"""https?://[^\s<>"'，。；、）】]+""", re.IGNORECASE)


def _safe_text(text: str, hit: SearchHit, fallback: str = "") -> str:
    def strip_media(match: re.Match[str]) -> str:
        url = match[0].rstrip(".,;)]")
        if url in (hit.image_url, hit.thumbnail) or is_media_file_url(url):
            return match[0][len(url):]
        return match[0]

    return " ".join(_TEXT_URL.sub(strip_media, text).split()) or fallback


def _source_label(hit: SearchHit, *, summary: bool = False) -> str:
    url = web_url(hit.url)
    if url and not is_media_file_url(url):
        return f"来源：{url}" if summary else url
    host = hit.source_host or (urlsplit(url).hostname if url else "")
    return f"来源站：{host}" if host else ""


def _summary(results: list[EngineResult]) -> str:
    # 调用方按引擎首选候选排序，摘要与第一个候选节点共用同一结果。
    best = next(((result, hits[0]) for result in results if (hits := _top_hits(result))), None)
    if best and is_confirmed(best[1]):
        result, hit = best
        url = web_url(hit.url)
        host = (urlsplit(url).hostname if url else "") or hit.source_host
        where = f"{result.engine.name}（{host}）" if host else result.engine.name
        lines = [f"已确认来源：{where}"]
        work = _safe_text(hit.work, hit) or _safe_text(hit.title, hit)
        if work:
            lines.append(f"作品：{work}")
        if author := _safe_text(hit.author, hit):
            lines.append(f"作者/画师：{author}")
        if character := _safe_text(hit.character, hit):
            lines.append(f"角色：{character}")
        if source := _source_label(hit, summary=True):
            lines.append(source)
        return "\n".join(lines)

    if best and best[1].verify_status == "gray":
        result, hit = best
        score = f"（核验分 {hit.verify_score:.1%}）" if hit.verify_score is not None else ""
        title_text = _safe_text(hit.title, hit, result.engine.name)
        lines = [
            "找到高度疑似结果，可能为裁剪或改图版本",
            f"候选：{result.engine.name} · {title_text}{score}",
        ]
        if source := _source_label(hit, summary=True):
            lines.append(source)
        if _has_unverifiable(results):
            lines.append("部分候选未能完成图像核验。")
        return "\n".join(lines)

    unavailable = sum(bool(result.error or result.unfinished) for result in results)
    if unavailable and unavailable == len(results):
        base = "本轮未能完成搜索。"
    elif unavailable:
        base = f"已完成搜索的引擎暂无确认匹配，另有 {unavailable} 个引擎未给出可用结果。"
    else:
        base = "已查完全部引擎，没有找到这张图"
    if _has_unverifiable(results):
        return f"{base}\n部分候选未能完成图像核验。"
    return base


_VERDICT_RANK = {"confirmed": 5, "gray": 4, "no": 3}
_HitEntry = tuple[EngineResult, SearchHit | None]


def _entry_rank(entry: _HitEntry) -> int:
    result, hit = entry
    if result.error or result.unfinished:
        return 0
    return _VERDICT_RANK.get(hit.verify_status, 2) if hit is not None else 1


def _rank_entries(entries: list[_HitEntry]) -> list[_HitEntry]:
    ordered = sorted(entries, key=_entry_rank, reverse=True)
    groups: dict[tuple[int, str, str], list[tuple[int, float]]] = defaultdict(list)
    for index, (result, hit) in enumerate(ordered):
        if hit is None:
            continue
        rank = _entry_rank((result, hit))
        if rank > 2 and hit.verify_score is not None and math.isfinite(hit.verify_score):
            if hit.verify_backend not in {"", "none"}:
                groups[(rank, "verify", hit.verify_backend)].append((index, hit.verify_score))
        elif rank == 2 and hit.similarity is not None and math.isfinite(hit.similarity):
            groups[(rank, "engine", result.engine.id)].append((index, hit.similarity))

    # 不同评分来源保留各自的位置，由同来源的分数决定谁占据这些位置。
    ranked = ordered.copy()
    for slots in groups.values():
        scored = sorted(slots, key=lambda slot: slot[1], reverse=True)
        for (target, _), (source, _) in zip(slots, scored):
            ranked[target] = ordered[source]
    return ranked


def _top_hits(result: EngineResult) -> list[SearchHit]:
    if result.error or result.unfinished:
        return []
    ordered = _rank_entries([(result, hit) for hit in result.hits])
    return [hit for _, hit in ordered[:MAX_HITS_PER_ENGINE] if hit is not None]


def order_results(results: list[EngineResult]) -> list[EngineResult]:
    entries = [(result, next(iter(_top_hits(result)), None)) for result in results]
    return [result for result, _ in _rank_entries(entries)]


def _score_text(hit: SearchHit) -> str:
    if hit.verify_score is not None:
        return f"核验分 {hit.verify_score:.1%}"
    if hit.similarity is not None:
        return f"{hit.similarity:.1%}"
    return "无分数"


def _match_label(hit: SearchHit) -> str:
    if is_confirmed(hit):
        level = "画面匹配"
    elif hit.verify_status == "no":
        level = "核验未通过"
    elif hit.verify_status == "gray":
        level = "疑似"
    else:
        level = "未能核验"
    safe_basis = _safe_text(hit.match_basis, hit)
    basis = f"（{safe_basis}）" if safe_basis and safe_basis != "未能核验" else ""
    return f"匹配：{level}{basis}"


def _missing_image_note(hit: SearchHit | None, fetcher: ImageFetcher | None = None) -> str:
    if hit is None:
        return ""
    if hit.thumbnail or hit.image_url or is_image_file_url(hit.url) or (
        fetcher is not None and fetcher.has_page_image(hit.url)
    ):
        return "图片获取失败"
    return "引擎未提供展示图"


def _engine_block_parts(
    result: EngineResult, *, image_note: str = ""
) -> tuple[str, str, SearchHit | None]:
    """返回 (首条文案, 其余文案, 首条候选)，便于将图片紧跟第一条链接之后。"""
    name = result.engine.name
    if result.unfinished:
        return f"{name}\n本轮未完成（达到搜索截止时间）", "", None
    if result.error:
        return f"{name}\n失败：{result.error}", "", None
    if not result.hits:
        return f"{name}\n无匹配", "", None
    top, *rest = _top_hits(result)
    head_lines = [name, _safe_text(top.title, top, name)]
    if link_line := _source_label(top):
        head_lines.append(link_line)
    head_lines.extend([f"相似度：{_score_text(top)}", _match_label(top)])
    if image_note:
        head_lines.append(image_note)
    tail_lines = []
    for hit in rest:
        score = f"（{_score_text(hit)}）" if (hit.verify_score is not None or hit.similarity is not None) else ""
        if link_line := _source_label(hit):
            tail_lines.append(f"{link_line}{score}\n{_match_label(hit)}")
        else:
            tail_lines.append(f"{_safe_text(hit.title, hit, name)}{score}\n{_match_label(hit)}")
    return "\n".join(head_lines), "\n".join(tail_lines), top


def _join_block(head: str, tail: str) -> str:
    return f"{head}\n{tail}" if tail else head


def result_lines(results: list[EngineResult], *, image_failed: list[bool] | None = None) -> list[str]:
    ordered = order_results(results)
    flags = image_failed if image_failed is not None else [False] * len(ordered)
    blocks = []
    for result, failed in zip(ordered, flags):
        top = next(iter(_top_hits(result)), None) if failed else None
        head, tail, _ = _engine_block_parts(result, image_note=_missing_image_note(top))
        blocks.append(_join_block(head, tail))
    return [_summary(ordered)] + blocks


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
    for idx, (result, top) in enumerate(zip(results, tops)):
        if top is None:
            continue
        if top.preview_bytes:
            images[idx] = top.preview_bytes
            continue
        if fetcher is not None:
            images[idx] = fetcher.cached_thumbnail(top)
            pending[asyncio.create_task(
                fetcher.fetch_display_image(top, search_id=search_id, engine_id=result.engine.id)
            )] = idx

    if pending:
        try:
            done, _ = await asyncio.wait(pending, timeout=10)
            for task in done:
                if not task.cancelled() and task.exception() is None and (image := task.result()):
                    images[pending[task]] = image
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
    if image_fetcher is None and fetch_image is not None:
        image_fetcher = ImageFetcher(fetch_fn=fetch_image)
    ordered = order_results(results)
    tops = [_engine_block_parts(result)[2] for result in ordered]
    images = await _resolve_images(
        ordered, tops, fetch_image=None, image_fetcher=image_fetcher, search_id=search_id,
    )
    # 下载过的无后缀链接也可能直接返回图片；渲染前按实际响应重新归类。
    if image_fetcher is not None:
        ordered = [
            replace(result, hits=tuple(
                separate_media_source(hit, media_response=image_fetcher.is_media_response(hit.url))
                for hit in result.hits
            ))
            for result in ordered
        ]
    # 归类媒体响应可能改变候选的取图字段。
    tops = [_engine_block_parts(result)[2] for result in ordered]
    parts = [
        _engine_block_parts(result, image_note="" if data else _missing_image_note(top, image_fetcher))
        for result, top, data in zip(ordered, tops, images)
    ]
    summary = _summary(ordered)

    if isinstance(event, AiocqhttpMessageEvent):
        started = monotonic()
        nodes = [Node(
            content=[Plain(summary)], name="以图搜图", uin=event.get_self_id(),
        )]
        for (head, tail, _), data in zip(parts, images):
            if data:
                # 第一条图片紧跟其链接之后，再接其余候选链接。
                content = [Plain(head), Image.fromBytes(data)]
                if tail:
                    content.append(Plain(tail))
            else:
                content = [Plain(_join_block(head, tail))]
            nodes.append(Node(content=content, name="以图搜图", uin=event.get_self_id()))
        log_stage(search_id, "forward_build", started)
        for with_images in (True, False) if any(images) else (False,):
            if not with_images:
                nodes = [
                    Node(content=[Plain(_join_block(head, tail))], name="以图搜图", uin=event.get_self_id())
                    for head, tail in [(summary, "")] + [(h, t) for h, t, _ in parts]
                ]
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
    blocks = [_join_block(head, tail) for head, tail, _ in parts]
    components = [Plain("\n\n".join([summary, *blocks]))]
    for data in images:
        if data:
            components.append(Image.fromBytes(data))
    await event.send(MessageChain(components))
    log_stage(search_id, "text_send", started)
