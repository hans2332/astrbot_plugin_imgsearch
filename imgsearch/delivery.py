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
    if results and all(result.error or result.unfinished for result in results):
        return "本轮未能完成搜索。"
    if any(result.unfinished for result in results):
        return "已完成的引擎暂无匹配，部分引擎未完成。"
    return "没搜到"


def _top_hits(result: EngineResult) -> list[SearchHit]:
    # 相似度最高的排在最前；没有相似度的保持引擎原有顺序并靠后。
    ordered = sorted(
        result.hits,
        key=lambda hit: hit.similarity if hit.similarity is not None else -1,
        reverse=True,
    )
    return ordered[:MAX_HITS_PER_ENGINE]


def _match_label(hit: SearchHit) -> str:
    level = {"exact": "画面匹配", "similar": "相似", "unrelated": "不相关"}.get(hit.match_level, "未核验")
    basis = f"（{hit.match_basis}）" if hit.match_basis else ""
    return f"匹配：{level}{basis}"


def _engine_block(result: EngineResult) -> tuple[str, str | None]:
    """返回单个引擎的文本（首条完整展示、其余只给网址）和首条结果的缩略图。"""
    name = result.engine.name
    if result.unfinished:
        return f"{name}\n本轮未完成（达到搜索截止时间）", None
    if result.error:
        return f"{name}\n失败：{result.error}", None
    if not result.hits:
        return f"{name}\n无匹配", None
    top, *rest = _top_hits(result)
    score = f"{top.similarity:.1%}" if top.similarity is not None else "未提供"
    lines = [name, top.title, top.url, f"相似度：{score}", _match_label(top)]
    lines.extend(f"{hit.url}\n{_match_label(hit)}" for hit in rest)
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
                tasks = {asyncio.create_task(fetch_image(thumb)): i for i, thumb in wanted}
                try:
                    done, _ = await asyncio.wait(tasks, timeout=3)
                    for task in done:
                        if not task.cancelled() and task.exception() is None:
                            images[tasks[task]] = task.result()
                finally:
                    for task in tasks:
                        if not task.done():
                            task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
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
    for line in result_lines(results):
        await event.send(MessageChain([Plain(line)]))
    log_stage(search_id, "text_send", started)
