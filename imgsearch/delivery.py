"""从结构化结果生成结论，并通过 OneBot 转发或普通文本发送。"""

from aiocqhttp.exceptions import ActionFailed, ApiNotAvailable, HttpFailed
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Node, Nodes, Plain
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

from .engines import EngineResult


def result_lines(results: list[EngineResult]) -> list[str]:
    first_hits = [result.hits[0] for result in results if result.hits]
    source = next(
        (hit for result in results for hit in result.hits if hit.verified_source), None
    )
    if source:
        summary = f"来源：{source.title}\n{source.url}"
    elif first_hits:
        summary = "找到候选结果，暂未确认可信来源。"
    else:
        summary = "没搜到"

    lines = [summary]
    for result in results:
        if result.error:
            detail = f"失败：{result.error}"
        elif result.hits:
            hit = result.hits[0]
            score = f"{hit.similarity:.1%}" if hit.similarity is not None else "未提供"
            detail = f"{hit.title}\n{hit.url}\n相似度：{score}"
        else:
            detail = "无匹配"
        lines.append(f"{result.engine.name}\n{detail}")
    return lines


async def send_results(event: AstrMessageEvent, results: list[EngineResult]) -> None:
    lines = result_lines(results)
    if isinstance(event, AiocqhttpMessageEvent):
        nodes = Nodes([
            Node(content=[Plain(line)], name="以图搜图", uin=event.get_self_id())
            for line in lines
        ])
        try:
            await event.send(MessageChain([nodes]))
            return
        except (ActionFailed, ApiNotAvailable, NotImplementedError) as exc:
            logger.warning("合并转发被适配器拒绝，降级为文本（%s）", type(exc).__name__)
        except HttpFailed as exc:
            if exc.status_code not in {404, 405, 501}:
                raise
            logger.warning("适配器不支持合并转发，降级为文本（HTTP %s）", exc.status_code)
    for line in lines:
        await event.send(MessageChain([Plain(line)]))
