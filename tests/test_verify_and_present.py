"""P8+P9：候选同图核验、confirmed 提前交付、全失败结论、排序与取图兜底链测试。"""

import asyncio
import importlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from PIL import Image as PillowImage


PLUGIN = "astrbot_plugin_imgsearch"
ENGINES_MOD = f"data.plugins.{PLUGIN}.imgsearch.engines"
DELIVERY_MOD = f"data.plugins.{PLUGIN}.imgsearch.delivery"
VERIFY_MOD = f"data.plugins.{PLUGIN}.imgsearch.verify"
IMAGES_MOD = f"data.plugins.{PLUGIN}.imgsearch.images"


def _make_png(pattern: str) -> bytes:
    """生成具有明确不同 dHash 的测试图：'query' 与 'different' 汉明距离远大于阈值。"""
    img = PillowImage.new("L", (9, 8))
    if pattern == "query":
        rows = [[240 - x * 25 for x in range(9)] for _ in range(8)]
    else:
        rows = [[20 + x * 25 for x in range(9)] for _ in range(8)]
    img.putdata([px for row in rows for px in row])
    buf = BytesIO()
    img.resize((36, 32)).save(buf, format="PNG")
    return buf.getvalue()


class _StubEngine:
    def __init__(self, eid: str, name: str, fn):
        self.id = eid
        self.name = name
        self._fn = fn

    async def search(self, image, client, credentials, options=None):
        return await self._fn()


def test_fake_candidate_does_not_trigger_early_delivery_and_reports_not_found(runtime, caplog):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)

    query_bytes = _make_png("query")
    fake_bytes = _make_png("different")
    slow_finished = asyncio.Event()

    async def fake_fetch(url: str) -> bytes | None:
        return fake_bytes if url == "https://thumb.example/fake.png" else None

    async def fast_fn():
        return [engines.SearchHit("假候选", "https://fake.example/1", thumbnail="https://thumb.example/fake.png")]

    async def slow_fn():
        await asyncio.sleep(0.25)
        slow_finished.set()
        return []

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fake_fetch)
        results = await engines.search_engines(
            [_StubEngine("fast", "Fast", fast_fn), _StubEngine("slow", "Slow", slow_fn)],
            engines.SearchImage(query_bytes, "image/png", "query.png"),
            proxy=None, timeout=5, credentials={},
            search_id="testfake", soft_deadline=0.08,
            verify_threshold=0.90, image_fetcher=fetcher,
        )
        assert slow_finished.is_set()
        assert not results[0].unfinished and not results[1].unfinished
        assert results[0].hits[0].confirmed is False
        assert results[0].hits[0].hash_similarity is not None and results[0].hits[0].hash_similarity < 0.90
        lines = delivery.result_lines(results)
        assert lines[0] == "已查完全部引擎，没有找到这张图"
        assert "匹配：疑似" in lines[1]
        assert "已找到" not in "\n".join(lines)

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    assert "stage=verify engine=fast" in caplog.text
    assert "confirmed=false" in caplog.text
    assert "stage=deliver mode=all_completed confirmed=false" in caplog.text


def test_slow_engine_confirmed_in_extension_triggers_immediate_delivery(runtime, caplog):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)

    query_bytes = _make_png("query")
    fake_bytes = _make_png("different")
    very_slow_cancelled = asyncio.Event()

    async def fetch_fn(url: str) -> bytes | None:
        if url == "https://thumb.example/fake.png":
            return fake_bytes
        if url == "https://thumb.example/real.png":
            return query_bytes
        return None

    async def fast_fake():
        return [engines.SearchHit("假候选", "https://fake.example/1", thumbnail="https://thumb.example/fake.png")]

    async def medium_real():
        await asyncio.sleep(0.18)
        return [engines.SearchHit("真来源", "https://real.example/art", thumbnail="https://thumb.example/real.png")]

    async def very_slow():
        try:
            await asyncio.Future()
        finally:
            very_slow_cancelled.set()

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fetch_fn)
        results = await engines.search_engines(
            [
                _StubEngine("fast", "Fast", fast_fake),
                _StubEngine("medium", "Medium", medium_real),
                _StubEngine("veryslow", "VerySlow", very_slow),
            ],
            engines.SearchImage(query_bytes, "image/png", "query.png"),
            proxy=None, timeout=5, credentials={},
            search_id="testext", soft_deadline=0.05,
            verify_threshold=0.90, image_fetcher=fetcher,
        )
        assert not results[0].unfinished and results[0].hits[0].confirmed is False
        assert not results[1].unfinished and results[1].hits[0].confirmed is True
        assert results[1].hits[0].hash_similarity == 1.0
        assert results[2].unfinished and very_slow_cancelled.is_set()
        assert delivery.result_lines(results)[0] == "来源：真来源\nhttps://real.example/art"

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    assert "stage=verify engine=medium hash_sim=1.0000 confirmed=true" in caplog.text
    assert "stage=deliver mode=confirmed_early confirmed=true" in caplog.text


def test_direct_url_and_og_image_fallback_shared_single_download(runtime, monkeypatch):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)
    from aiocqhttp import Event
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

    query_bytes = _make_png("query")
    orig_client = httpx.AsyncClient
    requests_seen = []

    def handler(request):
        requests_seen.append(str(request.url))
        if str(request.url) == "https://cdn.example/direct.png":
            return httpx.Response(200, content=query_bytes, headers={"Content-Type": "image/png"})
        if str(request.url) == "https://site.example/post/42":
            return httpx.Response(
                200,
                text='<html><head><meta property="og:image" content="/media/og.png"></head><body>ok</body></html>',
                headers={"Content-Type": "text/html; charset=utf-8"},
            )
        if str(request.url) == "https://site.example/media/og.png":
            return httpx.Response(200, content=query_bytes, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(verify.httpx, "AsyncClient", lambda **kwargs: orig_client(transport=transport, **kwargs))

    async def direct_engine():
        return [engines.SearchHit("直链图", "https://cdn.example/direct.png", thumbnail=None)]

    async def og_engine():
        return [engines.SearchHit("网页图", "https://site.example/post/42", thumbnail=None)]

    async def scenario():
        fetcher = verify.ImageFetcher(proxy=None)
        results = await engines.search_engines(
            [_StubEngine("direct", "Direct", direct_engine), _StubEngine("og", "OG", og_engine)],
            engines.SearchImage(query_bytes, "image/png", "query.png"),
            proxy=None, timeout=5, credentials={},
            search_id="testog", verify_threshold=0.90, image_fetcher=fetcher,
        )
        assert results[0].hits[0].preview_bytes == query_bytes
        assert results[1].hits[0].preview_bytes == query_bytes
        assert results[0].hits[0].confirmed and results[1].hits[0].confirmed

        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.group_id = "200"
        msg.sender = MessageMember("100", "u")
        msg.message = []
        msg.self_id = "999"
        msg.raw_message = Event.from_payload(
            {"post_type": "message", "message_type": "group", "self_id": 999, "user_id": 100, "group_id": 200}
        )
        bot = SimpleNamespace(call_action=AsyncMock(), send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
        event = AiocqhttpMessageEvent("搜图", msg, PlatformMetadata("aiocqhttp", "", "t"), "200", bot)

        await delivery.send_results(event, results, image_fetcher=fetcher, search_id="testog")
        nodes = bot.call_action.await_args.kwargs["messages"]
        assert nodes[1]["data"]["content"][1]["type"] == "image"
        assert nodes[2]["data"]["content"][1]["type"] == "image"
        assert "图片获取失败" not in nodes[1]["data"]["content"][0]["data"]["text"]
        assert "图片获取失败" not in nodes[2]["data"]["content"][0]["data"]["text"]

        # 验证同图只下载一次（核验与展示共用，无二次请求）
        assert requests_seen.count("https://cdn.example/direct.png") == 1
        assert requests_seen.count("https://site.example/post/42") == 1
        assert requests_seen.count("https://site.example/media/og.png") == 1

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_image_fetch_all_failed_marks_explicitly_on_both_qq_and_text(runtime):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    from aiocqhttp import Event
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

    results = [
        engines.EngineResult(
            SimpleNamespace(id="noimg", name="无图引擎"),
            (engines.SearchHit("候选", "https://broken.invalid/page", thumbnail="https://broken.invalid/t.png"),),
        )
    ]

    async def always_none(_url: str) -> bytes | None:
        return None

    class TextEvent(AstrMessageEvent):
        def __init__(self, msg):
            super().__init__("", msg, PlatformMetadata("test", "", "t"), "100")
            self.sent = []

        async def send(self, message):
            self.sent.append(message.get_plain_text())

    async def scenario():
        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.group_id = "200"
        msg.sender = MessageMember("100", "u")
        msg.message = []
        msg.self_id = "999"
        msg.raw_message = Event.from_payload(
            {"post_type": "message", "message_type": "group", "self_id": 999, "user_id": 100, "group_id": 200}
        )
        bot = SimpleNamespace(call_action=AsyncMock(), send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
        qq_event = AiocqhttpMessageEvent("搜图", msg, PlatformMetadata("aiocqhttp", "", "t"), "200", bot)
        await delivery.send_results(qq_event, results, fetch_image=always_none)
        qq_block = bot.call_action.await_args.kwargs["messages"][1]["data"]["content"][0]["data"]["text"]
        assert "图片获取失败" in qq_block

        text_event = TextEvent(msg)
        await delivery.send_results(text_event, results, fetch_image=always_none)
        assert len(text_event.sent) == 1
        assert "图片获取失败" in text_event.sent[0]
        assert "已查完全部引擎，没有找到这张图" in text_event.sent[0]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_sorting_engine_score_first_then_hash_then_original_order(runtime):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    hit = engines.SearchHit

    # 1) 无分数引擎：按哈希相似度降序，两者皆无保持原序并排在后面
    unscored = engines.EngineResult(
        SimpleNamespace(id="yandex", name="Yandex Images"),
        (
            hit("无分1", "https://a.example"),
            hit("低哈希", "https://b.example", hash_similarity=0.60),
            hit("无分2", "https://c.example"),
            hit("高哈希", "https://d.example", hash_similarity=0.95, confirmed=True),
        ),
    )
    top = delivery._top_hits(unscored)
    assert [h.title for h in top] == ["高哈希", "低哈希", "无分1"]
    block, _ = delivery._engine_block(unscored)
    assert "相似度：95.0%（哈希）" in block

    # 2) 全无分数引擎：保持原序并标注「无分数」
    pure_unscored = engines.EngineResult(
        SimpleNamespace(id="eh", name="E-Hentai"),
        (hit("第一", "https://1.example"), hit("第二", "https://2.example")),
    )
    assert [h.title for h in delivery._top_hits(pure_unscored)] == ["第一", "第二"]
    block2, _ = delivery._engine_block(pure_unscored)
    assert "相似度：无分数" in block2

    # 3) 有自带分数引擎：自带分数优先于哈希相似度
    scored = engines.EngineResult(
        SimpleNamespace(id="sn", name="SauceNAO"),
        (
            hit("引擎低分高哈希", "https://low.example", similarity=0.70, hash_similarity=0.99),
            hit("引擎高分低哈希", "https://high.example", similarity=0.92, hash_similarity=0.50),
        ),
    )
    assert [h.title for h in delivery._top_hits(scored)] == ["引擎高分低哈希", "引擎低分高哈希"]
