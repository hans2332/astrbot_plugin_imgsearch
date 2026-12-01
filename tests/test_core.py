"""使用 AstrBot 真实加载器与消息类型，模拟模型、OneBot 和引擎。"""

import asyncio
import importlib
import sys
from importlib.metadata import version
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image as PillowImage

PLUGIN = "astrbot_plugin_imgsearch"
MODULE = f"data.plugins.{PLUGIN}.main"
TOOL = "multi_engine_image_search"


@pytest.fixture
def plugin(runtime, monkeypatch):
    instance, _ = runtime
    settings = {
        "engine_aliases": {"alpha": ["甲"], "beta": ["乙"]},
        "engine_enabled": {"alpha": True, "beta": True, "disabled": False},
        "default_engines": ["alpha", "beta", "disabled"],
    }
    for key, value in settings.items():
        monkeypatch.setitem(instance.config, key, value)
    engine_module = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.engines")
    main_module = importlib.import_module(MODULE)
    verify_module = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.verify")
    monkeypatch.setattr(instance, "engines", engine_module.EngineRegistry())
    monkeypatch.setattr(
        main_module, "ImageFetcher",
        lambda proxy=None: verify_module.ImageFetcher(proxy=proxy, fetch_fn=AsyncMock(return_value=None)),
    )

    async def _stub_local_embed(self, images):
        vecs = []
        for data in images:
            with PillowImage.open(BytesIO(data)) as raw:
                px = list(raw.convert("L").resize((4, 1), PillowImage.Resampling.BILINEAR).getdata())
            diff = float(px[-1] - px[0])
            norm = (diff * diff + 1.0) ** 0.5
            vecs.append([diff / norm, 1.0 / norm])
        return vecs

    monkeypatch.setattr(verify_module.LocalDINOv2Backend, "embed_batch", _stub_local_embed)
    yield instance
    asyncio.run(instance.terminate())


@pytest.fixture
def adapters(monkeypatch):
    from aiocqhttp import Event
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent
    from astrbot.core.utils.metrics import Metric

    monkeypatch.setattr(Metric, "upload", AsyncMock())

    class TextEvent(AstrMessageEvent):
        async def send(self, message):
            self.sent.append(message.get_plain_text())

    def make(text, *parts, sender="100", group="200", onebot=True):
        message = AstrBotMessage()
        message.type = MessageType.GROUP_MESSAGE if group else MessageType.FRIEND_MESSAGE
        message.group_id = group
        message.sender = MessageMember(sender, "测试用户")
        message.message = list(parts)
        message.self_id = "999"
        message.raw_message = Event.from_payload(
            {"post_type": "message", "message_type": "group" if group else "private",
             "self_id": 999, "user_id": int(sender), "group_id": int(group) if group else None}
        )
        metadata = PlatformMetadata("aiocqhttp" if onebot else "test", "", "test-instance")
        if not onebot:
            event = TextEvent(text, message, metadata, group or sender)
            event.sent = []
            return event
        bot = SimpleNamespace(call_action=AsyncMock(), send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
        return AiocqhttpMessageEvent(text, message, metadata, group or sender, bot)

    return make


def sample(rows=None, *, size=(9, 8), format="PNG"):
    image = PillowImage.new("L", (9, 8))
    image.putdata([pixel for row in (rows or [[200 - x * 20 for x in range(9)]] * 8) for pixel in row])
    out = BytesIO()
    image.resize(size).save(out, format, quality=85)
    return out.getvalue()


def test_t01_visual_rejection_waits_for_real_match(plugin, adapters, monkeypatch, caplog):
    from astrbot.api.message_components import Image

    engines = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.engines")
    verify = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.verify")
    main = importlib.import_module(MODULE)
    query = sample()
    wrong = sample([[x * 20 for x in range(9)]] * 8)
    completion = []
    first_scored = asyncio.Event()
    wrong_thumb = "https://thumb.invalid/wrong.jpg"
    right_thumb = "https://thumb.invalid/right.jpg"

    async def fetch(url):
        return {wrong_thumb: wrong, right_thumb: query}.get(url)

    async def embed(self, images):
        vectors = [[1.0, 0.0] if data == query else [0.0, 1.0] for data in images]
        if wrong in images:
            first_scored.set()
        return vectors

    class Alpha:
        id = name = "alpha"

        async def search(self, image, client, credentials, options=None):
            completion.append(self.id)
            return [engines.SearchHit("错误作品", "https://wrong.invalid/post", 0.98,
                                      thumbnail=wrong_thumb, verified_source=True)]

    class Beta:
        id = name = "beta"

        async def search(self, image, client, credentials, options=None):
            await first_scored.wait()
            await asyncio.sleep(0.15)
            completion.append(self.id)
            return [engines.SearchHit("正确作品", "https://right.invalid/post", thumbnail=right_thumb)]

    monkeypatch.setattr(main, "ImageFetcher", lambda proxy=None: verify.ImageFetcher(fetch_fn=fetch))
    monkeypatch.setattr(verify.LocalDINOv2Backend, "embed_batch", embed)
    monkeypatch.setitem(plugin.config, "search_soft_deadline_seconds", 0.05)
    for engine in (Alpha, Beta):
        plugin.engines.register(engine)

    event = adapters("这张图出自哪里", Image.fromBytes(query))
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(plugin.on_image_search_message(event), timeout=3))

    summary, *nodes = node_texts(event)
    assert completion == ["alpha", "beta"], (summary, nodes)
    assert "来源：https://right.invalid/post" in summary
    assert "匹配：核验未通过" in next(node for node in nodes if node.startswith("alpha\n"))
    assert "匹配：画面匹配" in next(node for node in nodes if node.startswith("beta\n"))
    assert "score=0.0000 tier=full verdict=no meta=true" in caplog.text


@pytest.fixture
def fake_engines(plugin):
    module = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.engines")
    calls = []

    class Alpha:
        id = "alpha"
        name = "Alpha 图片"

        async def search(self, image, client, credentials, options=None):
            calls.append((self.id, image.content))
            return [
                module.SearchHit("来源 A", "https://alpha.invalid/a", 0.96, verified_source=True),
                module.SearchHit("次条结果", "https://alpha.invalid/b", 0.50),
            ]

    class Beta:
        id = "beta"
        name = "Beta 图片"

        async def search(self, image, client, credentials, options=None):
            calls.append((self.id, image.content))
            return [module.SearchHit("候选 B", "https://beta.invalid/a")]

    class Disabled(Beta):
        id = "disabled"
        name = "已停用引擎"

    for engine in (Alpha, Beta, Disabled):
        plugin.engines.register(engine)
    return module, calls


def node_texts(event, group=True):
    action = event.bot.call_action
    action.assert_awaited_once()
    assert action.await_args.args == (("send_group_forward_msg" if group else "send_private_forward_msg"),)
    payload = action.await_args.kwargs
    assert payload["self_id"] == 999
    assert payload["group_id" if group else "user_id"] == ("200" if group else "100")
    nodes = payload["messages"]
    assert all(node["type"] == "node" and node["data"]["user_id"] == "999" for node in nodes)
    return [node["data"]["content"][0]["data"]["text"] for node in nodes]


def plain_text(mock):
    return mock.await_args.kwargs["message"][0]["data"]["text"]


def test_load_and_register(runtime):
    instance, tool = runtime
    assert sys.version_info[:2] == (3, 12)
    assert version("astrbot") == "4.29.4"
    assert type(instance).__name__ == "ImgSearchPlugin"
    assert tool.active and tool.handler.args == (instance,)
    assert "默认组合" in tool.description
    assert instance.config["engine_timeout_seconds"] == 25
    assert instance.config["session_timeout_seconds"] == 120
    assert instance.config["identity_threshold"] == 0.90
    assert len(instance.config["engine_enabled"]) == len(instance.config["engine_aliases"]) == 7
    assert instance.config["image_context_enabled"] is True
    assert instance.config["image_context_max_images"] == 20
    assert instance.config["tracemoe_cut_borders"] is True
    assert instance.config["image_host_enabled"] is True
    assert instance.config["webui"]["initial_password"] == ""
    assert set(instance.config["credentials"]["ehentai"]) == {"ipb_member_id", "ipb_pass_hash", "igneous"}


def test_serpapi_receives_only_verified_qq_image_urls(runtime, adapters, monkeypatch, tmp_path):
    from astrbot.api.message_components import Image, Reply

    instance, _ = runtime
    verify_module = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.verify")

    async def _stub_embed(self, images):
        vecs = []
        for data in images:
            with PillowImage.open(BytesIO(data)) as raw:
                px = list(raw.convert("L").resize((4, 1), PillowImage.Resampling.BILINEAR).getdata())
            diff = float(px[-1] - px[0])
            norm = (diff * diff + 1.0) ** 0.5
            vecs.append([diff / norm, 1.0 / norm])
        return vecs

    monkeypatch.setattr(verify_module.LocalDINOv2Backend, "embed_batch", _stub_embed)
    monkeypatch.setitem(instance.config, "engine_enabled", {"serpapi": True})
    monkeypatch.setitem(instance.config, "credentials", {"serpapi": {"api_key": "fixture-key"}})
    url = "https://multimedia.nt.qq.com.cn/download?file=image&token=fixture"
    image = sample()
    local = tmp_path / "image.png"
    local.write_bytes(image)
    other = tmp_path / "other.png"
    other.write_bytes(sample([[x * 20 for x in range(9)]] * 8))
    searches = []
    client_class = httpx.AsyncClient

    async def resolve(_loop, host, port, **_kwargs):
        assert host == "result.example"
        return [(0, 0, 0, "", ("93.184.215.14", port))]

    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolve)

    def mock(request):
        if request.url == url:
            return httpx.Response(200, content=image)
        if request.headers["host"] == "result.example":
            return httpx.Response(404)
        assert request.url.host == "serpapi.com"
        searches.append(request.url.params["image_url"])
        return httpx.Response(200, json={
            "image_results": [{"title": "候选网页", "link": "https://result.example/page"}],
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        transport=httpx.MockTransport(mock), **options
    ))

    async def scenario():
        group = adapters("搜图 SerpApi", Image("onebot-file-id", url=url))
        await instance.on_image_search_message(group)
        assert "候选网页" in node_texts(group)[1]
        private = adapters(
            "搜图 serpapi",
            Reply(id=42, chain=[Image("onebot-file-id", url=url, path=str(local))]),
            group=None,
        )
        await instance.on_image_search_message(private)
        assert "候选网页" in node_texts(private, group=False)[1]
        assert searches == [url, url]

        mismatch = adapters("搜图 SerpApi", Image("onebot-file-id", url=url, path=str(other)))
        await instance.on_image_search_message(mismatch)
        assert "不一致" in plain_text(mismatch.bot.send_group_msg)
        assert searches == [url, url]

    asyncio.run(scenario())


def test_group_interleaving_and_private_keyword(plugin, adapters, fake_engines):
    from astrbot.api.message_components import Image
    from astrbot.core.star.star_handler import star_handlers_registry

    first, second = sample(), sample(size=(18, 16))
    _, calls = fake_engines
    handler = next(
        handler for handler in star_handlers_registry.get_handlers_by_module_name(MODULE)
        if handler.handler_name == "on_image_search_message"
    )

    async def send(event):
        assert all(gate.filter(event, None) for gate in handler.event_filters)
        await handler.handler(event)
        assert event.is_stopped()

    async def scenario():
        unrelated = adapters("日常聊天")
        assert not any(gate.filter(unrelated, None) for gate in handler.event_filters)
        natural = adapters("搜图一下可以吗", Image.fromBytes(first))
        assert not any(gate.filter(natural, None) for gate in handler.event_filters)
        a = adapters("以图搜图", Image.fromBytes(first))
        b = adapters("搜图", Image.fromBytes(second), sender="101")
        await asyncio.gather(send(a), send(b))
        assert "请选择搜图引擎" in plain_text(a.bot.send_group_msg)
        assert "请选择搜图引擎" in plain_text(b.bot.send_group_msg)
        assert not plugin.accepts(adapters("甲", group="201"))
        assert not plugin.accepts(adapters("甲", sender="102"))
        assert not plugin.accepts(adapters("甲", group=None))

        b_choice = adapters("Beta 图片", sender="101")
        a_choice = adapters("甲")
        await send(b_choice)
        await send(a_choice)
        assert node_texts(b_choice)[1].startswith("Beta 图片\n候选 B")
        assert node_texts(a_choice) == [
            "已查完全部引擎，没有找到这张图\n部分候选未能完成图像核验。",
            "Alpha 图片\n来源 A\nhttps://alpha.invalid/a\n相似度：96.0%\n匹配：未能核验\n引擎未提供展示图\nhttps://alpha.invalid/b（50.0%）\n匹配：未能核验",
        ]

        private = adapters("搜图 alpha", Image.fromBytes(second), group=None)
        await send(private)
        assert node_texts(private, group=False)[0].startswith("已查完全部引擎")
        assert calls == [("beta", second), ("alpha", first), ("alpha", second)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_delivery_shows_top_hit_image_and_up_to_three_hits(plugin, adapters):
    from types import SimpleNamespace

    engines_module = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.engines")
    delivery = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.delivery")
    hit = engines_module.SearchHit
    results = [
        engines_module.EngineResult(
            SimpleNamespace(id="stub", name="引擎甲"),
            (
                hit("低分", "https://low.invalid", 0.50, "https://thumb.invalid/low.png"),
                hit("最高", "https://top.invalid", 0.99, "https://thumb.invalid/top.png",
                    verify_status="confirmed"),
                hit("中分", "https://mid.invalid", 0.70),
                hit("无分", "https://none.invalid"),
            ),
        ),
        engines_module.EngineResult(
            SimpleNamespace(id="bad", name="引擎乙"), error="搜索超时",
        ),
        engines_module.EngineResult(
            SimpleNamespace(id="nothumb", name="引擎丙"),
            (hit("图拉不到", "https://gone.invalid", 0.80, "https://thumb.invalid/gone.png"),),
        ),
    ]

    async def fetch_image(url):
        return sample() if url == "https://thumb.invalid/top.png" else None

    async def scenario():
        event = adapters("搜图")
        await delivery.send_results(event, results, fetch_image=fetch_image)
        nodes = event.bot.call_action.await_args.kwargs["messages"]
        assert nodes[0]["data"]["content"][0]["data"]["text"] == (
            "已确认来源：引擎甲（top.invalid）\n作品：最高\n来源：https://top.invalid"
        )
        content = nodes[1]["data"]["content"]
        assert content[0]["data"]["text"] == (
            "引擎甲\n最高\nhttps://top.invalid\n相似度：99.0%\n匹配：画面匹配"
        )
        assert content[1]["type"] == "image"
        assert content[1]["data"]["file"].startswith("base64://")
        assert content[2]["data"]["text"] == (
            "https://mid.invalid（70.0%）\n匹配：未能核验\nhttps://low.invalid（50.0%）\n匹配：未能核验"
        )
        assert len(nodes[2]["data"]["content"]) == 1
        assert nodes[2]["data"]["content"][0]["data"]["text"].startswith("引擎丙\n图拉不到")
        assert "图片获取失败" in nodes[2]["data"]["content"][0]["data"]["text"]
        assert len(nodes[3]["data"]["content"]) == 1
        assert nodes[3]["data"]["content"][0]["data"]["text"] == "引擎乙\n失败：搜索超时"

    asyncio.run(scenario())


def test_reply_and_image_plus_engine_without_trigger(plugin, adapters, fake_engines):
    from astrbot.api.message_components import Image, Reply

    _, calls = fake_engines
    image = sample()

    async def scenario():
        reply = adapters("搜图 alpha", Reply(id="42", chain=[Image.fromBytes(image)]))
        direct = adapters("乙", Image.fromBytes(image))
        await plugin.on_image_search_message(reply)
        await plugin.on_image_search_message(direct)
        node_texts(reply)
        node_texts(direct)
        assert calls == [("alpha", image), ("beta", image)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_session_expiry(plugin, adapters, fake_engines, monkeypatch):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    monkeypatch.setitem(plugin.config, "session_timeout_seconds", 0.04)

    async def scenario():
        start = adapters("搜图", Image.fromBytes(sample()))
        await plugin.on_image_search_message(start)
        loop = asyncio.get_running_loop()
        expired = asyncio.Event()
        loop.call_later(0.04, expired.set)
        await expired.wait()
        choose = adapters("甲")
        assert plugin.sessions.get(plugin._key(choose)) is None
        await plugin.on_image_search_message(choose)
        assert "过期" in plain_text(choose.bot.send_group_msg)
        assert not calls
        cleaned = asyncio.Event()
        loop.call_later(0.04, cleaned.set)
        await cleaned.wait()
        assert not plugin.accepts(adapters("甲"))

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize(("kind", "matches"), [
    ("原图", True), ("重编码", True), ("错图", False), ("参考图缺失", False), ("解码失败", False),
])
def test_image_identity(kind, matches, plugin, adapters, fake_engines, tmp_path):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    reference = tmp_path / "reference.png"
    candidate = tmp_path / "candidate.img"
    reference.write_bytes(sample())
    content = sample()
    if kind == "重编码":
        content = sample(size=(72, 64), format="JPEG")
    elif kind == "错图":
        content = sample([[20 + x * 20 for x in range(9)]] * 8)
    elif kind == "参考图缺失":
        reference.unlink()
    elif kind == "解码失败":
        content = b"broken image"
    candidate.write_bytes(content)
    image = Image(file=reference.as_uri(), path=str(candidate))
    event = adapters("搜图 alpha", image)
    asyncio.run(plugin.on_image_search_message(event))
    if matches:
        assert calls == [("alpha", content)]
        node_texts(event)
    else:
        assert calls == []
        event.bot.call_action.assert_not_awaited()
        assert "请重新发送图片" in plain_text(event.bot.send_group_msg)


def test_reference_stays_bound_to_initial_message(plugin, adapters, fake_engines, tmp_path):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    image = tmp_path / "original.png"
    image.write_bytes(sample())

    async def scenario():
        await plugin.on_image_search_message(adapters("搜图", Image.fromFileSystem(image)))
        image.write_bytes(sample([[20 + x * 20 for x in range(9)]] * 8))
        choice = adapters("甲")
        await plugin.on_image_search_message(choice)
        assert "不一致" in plain_text(choice.bot.send_group_msg)
        assert not calls

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_onebot_url_image_reads_reference_and_candidate_separately(
    plugin, adapters, fake_engines, monkeypatch
):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    reference = sample()
    candidate = sample(size=(72, 64), format="JPEG")
    responses = iter((reference, candidate))
    gets = []
    original_client = httpx.AsyncClient
    url = "https://onebot.invalid/image"

    def response(request):
        assert request.method == "GET" and str(request.url) == url
        gets.append(request)
        return httpx.Response(200, content=next(responses))

    def client(**options):
        return original_client(transport=httpx.MockTransport(response), **options)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    event = adapters("搜图 alpha", Image(file="opaque-onebot-image-id", url=url))
    asyncio.run(asyncio.wait_for(plugin.on_image_search_message(event), timeout=5))
    assert len(gets) == 2
    assert calls == [("alpha", candidate)]
    node_texts(event)


def test_llm_tool_defaults_named_toggle_and_single_delivery(runtime, plugin, adapters, fake_engines, monkeypatch):
    from astrbot.api import ToolSet
    from astrbot.api.message_components import Image, Reply
    from astrbot.api.provider import ProviderRequest
    from astrbot.core.agent.run_context import ContextWrapper
    from astrbot.core.astr_agent_context import AstrAgentContext
    from astrbot.core.astr_agent_tool_exec import FunctionToolExecutor

    _, tool = runtime
    _, calls = fake_engines
    data = sample()

    async def scenario():
        tools = ToolSet(tools=[tool])
        req = ProviderRequest(func_tool=tools)
        default = adapters("这张图出自哪里", Image.fromBytes(data))
        await plugin.configure_tool_for_request(default, req)
        assert req.func_tool.get_tool(TOOL) is tool
        run_context = ContextWrapper(context=AstrAgentContext(context=plugin.context, event=default))
        assert [result async for result in FunctionToolExecutor.execute(tool, run_context)] == [None]
        assert default.is_stopped()
        assert [line.split("\n")[0] for line in node_texts(default)] == [
            "已查完全部引擎，没有找到这张图", "Alpha 图片", "Beta 图片",
        ]
        assert [result async for result in tool.handler(default)] == ["这条消息已由搜图插件处理。"]
        default.bot.call_action.assert_awaited_once()

        named = adapters("用乙找一下出处", Reply(id=42, chain=[Image.fromBytes(data)]), group=None)
        assert [result async for result in tool.handler(named)] == [None]
        assert node_texts(named, group=False)[1].startswith("Beta 图片")
        disabled_engine = adapters("用 disabled 找图", Image.fromBytes(data))
        assert [result async for result in tool.handler(disabled_engine)] == [None]
        assert "均未启用" in plain_text(disabled_engine.bot.send_group_msg)
        assert calls == [("alpha", data), ("beta", data), ("beta", data)]

        no_image = ProviderRequest(func_tool=tools)
        no_image_event = adapters("没有图片")
        await plugin.configure_tool_for_request(no_image_event, no_image)
        assert no_image.func_tool.get_tool(TOOL) is tool
        assert [result async for result in tool.handler(no_image_event)] == [
            "请发送图片，或引用一条图片消息。"
        ]

        monkeypatch.setitem(plugin.config, "llm_tool_enabled", False)
        off = adapters("这张图出自哪里", Image.fromBytes(data))
        req_off = ProviderRequest(func_tool=tools)
        await plugin.configure_tool_for_request(off, req_off)
        assert req_off.func_tool.get_tool(TOOL) is None
        assert tools.get_tool(TOOL) is tool
        assert [result async for result in tool.handler(off)] == ["以图搜图工具已关闭。"]
        off.bot.call_action.assert_not_awaited()
        assert len(calls) == 3

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_llm_tool_stays_registered_without_attachment_or_context(
    plugin, adapters, runtime, fake_engines
):
    from astrbot.api import ToolSet
    from astrbot.api.provider import ProviderRequest

    _, tool = runtime
    _, calls = fake_engines

    async def scenario():
        tools = ToolSet(tools=[tool])
        req = ProviderRequest(func_tool=tools)
        event = adapters("帮我找一下刚才那张图的出处")
        await plugin.configure_tool_for_request(event, req)
        assert req.func_tool.get_tool(TOOL) is tool
        assert [result async for result in tool.handler(event)] == [
            "请发送图片，或引用一条图片消息。"
        ]
        event.bot.call_action.assert_not_awaited()
        assert not calls

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("hit", [False, True])
def test_concurrency_timeout_and_safe_logging(
    hit, plugin, adapters, runtime, fake_engines, monkeypatch, caplog
):
    from astrbot.api.message_components import Image

    module, _ = fake_engines
    _, tool = runtime
    plugin.engines = module.EngineRegistry()
    monkeypatch.setitem(plugin.config, "engine_timeout_seconds", 0.1)
    monkeypatch.setitem(plugin.config, "default_engines", ["slow", "fast", "error"])

    async def scenario():
        started = asyncio.Event()
        concurrent = asyncio.Event()

        class Slow:
            id = name = "slow"

            async def search(self, image, client, credentials, options=None):
                started.set()
                await asyncio.Event().wait()

        class Fast:
            id = name = "fast"

            async def search(self, image, client, credentials, options=None):
                await started.wait()
                concurrent.set()
                if hit:
                    return [module.SearchHit("来源", "https://fast.invalid", verified_source=True)]
                return []

        class Error:
            id = name = "error"

            async def search(self, image, client, credentials, options=None):
                await concurrent.wait()
                raise RuntimeError("cookie=secret-value")

        for engine in (Slow, Fast, Error):
            plugin.engines.register(engine)
        event = adapters("查找出处", Image.fromBytes(sample()))
        assert [result async for result in tool.handler(event)] == [None]
        summary = "已完成搜索的引擎暂无确认匹配，另有 2 个引擎未给出可用结果。"
        if hit:
            summary += "\n部分候选未能完成图像核验。"
        fast_node = (
            "fast\n来源\nhttps://fast.invalid\n相似度：无分数\n匹配：未能核验\n引擎未提供展示图"
            if hit else "fast\n无匹配"
        )
        expected = [summary, fast_node, "slow\n失败：搜索超时", "error\n失败：搜索失败（RuntimeError）"] if hit else [
            summary, fast_node, "slow\n失败：搜索超时", "error\n失败：搜索失败（RuntimeError）",
        ]
        assert node_texts(event) == expected
        assert concurrent.is_set()

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))
    assert "搜索超时" in caplog.text and "RuntimeError" in caplog.text
    assert "secret-value" not in caplog.text


def test_forward_fallback_and_text_platform(plugin, adapters, fake_engines):
    from aiocqhttp.exceptions import ActionFailed
    from astrbot.api.message_components import Image

    async def scenario():
        image = Image.fromBytes(sample())
        onebot = adapters("搜图 alpha", image)
        onebot.bot.call_action.side_effect = ActionFailed({"retcode": 1404})
        await plugin.on_image_search_message(onebot)
        onebot.bot.call_action.assert_awaited_once()
        fallback = [call.kwargs["message"][0]["data"]["text"] for call in onebot.bot.send_group_msg.await_args_list]
        assert fallback == ["正在搜图…", "\n\n".join(node_texts(onebot))]

        text = adapters("搜图 alpha", image, onebot=False)
        await plugin.on_image_search_message(text)
        assert text.sent == fallback

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_non_qq_text_fallback_merges_multiple_engines_into_one_message(adapters, runtime):
    engines_module = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.engines")
    delivery = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.delivery")

    hit = engines_module.SearchHit
    results = [
        engines_module.EngineResult(
            SimpleNamespace(id="a", name="引擎甲"),
            (hit("图甲", "https://a.invalid", 0.95, verify_status="confirmed"),),
        ),
        engines_module.EngineResult(SimpleNamespace(id="b", name="引擎乙"), error="搜索超时"),
        engines_module.EngineResult(SimpleNamespace(id="c", name="引擎丙"), unfinished=True),
    ]

    async def scenario():
        text_event = adapters("搜图", onebot=False)
        await delivery.send_results(text_event, results)
        assert len(text_event.sent) == 1
        assert text_event.sent[0] == "\n\n".join(
            delivery.result_lines(results, image_failed=[True, False, False])
        )
        assert "已确认来源：引擎甲（a.invalid）" in text_event.sent[0]
        assert "引擎甲" in text_event.sent[0]
        assert "引擎未提供展示图" in text_event.sent[0]
        assert "引擎乙\n失败：搜索超时" in text_event.sent[0]
        assert "引擎丙\n本轮未完成（达到搜索截止时间）" in text_event.sent[0]

    asyncio.run(scenario())


def test_keyword_flow_falls_back_to_context_image(plugin, adapters, fake_engines):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    image = sample()

    async def scenario():
        posted = adapters("随手发一张图", Image.fromBytes(image))
        await plugin.observe_image_context(posted)
        bare = adapters("搜图")
        await plugin.on_image_search_message(bare)
        prompt = plain_text(bare.bot.send_group_msg)
        assert "请选择搜图引擎" in prompt and "最近的一张图片" in prompt
        choice = adapters("甲")
        await plugin.on_image_search_message(choice)
        node_texts(choice)
        assert calls == [("alpha", image)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_named_engine_and_llm_tool_use_context_image(runtime, plugin, adapters, fake_engines):
    from astrbot.api import ToolSet
    from astrbot.api.message_components import Image
    from astrbot.api.provider import ProviderRequest

    _, tool = runtime
    _, calls = fake_engines
    image = sample()

    async def scenario():
        posted = adapters("先发图", Image.fromBytes(image))
        await plugin.observe_image_context(posted)
        direct = adapters("搜图 alpha")
        await plugin.on_image_search_message(direct)
        node_texts(direct)
        assert calls == [("alpha", image)]

        request = ProviderRequest(func_tool=ToolSet(tools=[tool]))
        natural = adapters("这张图出自哪里")
        await plugin.configure_tool_for_request(natural, request)
        assert request.func_tool.get_tool(TOOL) is tool
        assert [result async for result in tool.handler(natural)] == [None]
        node_texts(natural)
        assert calls == [("alpha", image), ("alpha", image), ("beta", image)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_context_disabled_keeps_old_prompts(plugin, adapters, fake_engines, monkeypatch):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    monkeypatch.setitem(plugin.config, "image_context_enabled", False)

    async def scenario():
        posted = adapters("先发图", Image.fromBytes(sample()))
        await plugin.observe_image_context(posted)
        bare = adapters("搜图")
        await plugin.on_image_search_message(bare)
        assert "请同时发送图片" in plain_text(bare.bot.send_group_msg)
        assert not calls

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("proxy", [None, "http://localhost:8080", "socks5://localhost:1080"])
def test_engine_proxy_and_credentials(proxy, plugin, fake_engines, monkeypatch):
    module, _ = fake_engines
    original_client = httpx.AsyncClient
    captured = []

    def client(**options):
        captured.append(options)
        return original_client(**options)

    monkeypatch.setattr(module.httpx, "AsyncClient", client)

    class Engine:
        id = name = "test"

        async def search(self, image, http_client, credentials, options=None):
            assert isinstance(http_client, original_client)
            assert credentials == {"api_key": "test-key"}
            return []

    result = asyncio.run(module.search_engines(
        [Engine()], module.SearchImage(b"test", "image/png", "image.png"),
        proxy=proxy, timeout=1, credentials={"test": {"api_key": "test-key"}},
    ))
    assert captured == [{"proxy": proxy, "timeout": None, "trust_env": False}]
    assert result[0].error is None and result[0].hits == ()


def test_soft_deadline_starts_after_image_preparation(plugin, adapters, runtime, monkeypatch):
    from astrbot.api.message_components import Image

    plugin_main = importlib.import_module(plugin.__class__.__module__)
    engines_mod = importlib.import_module(f"{plugin.__class__.__module__.rsplit('.', 1)[0]}.imgsearch.engines")
    original_verified = plugin_main.verified_image

    async def slow_verified(*args, **kwargs):
        await asyncio.sleep(0.25)
        return await original_verified(*args, **kwargs)

    monkeypatch.setattr(plugin_main, "verified_image", slow_verified)
    monkeypatch.setitem(plugin.config, "search_soft_deadline_seconds", 0.25)

    class DelayedEngine:
        def __init__(self, eid, name, delay):
            self.id = eid
            self.name = name
            self.delay = delay

        async def search(self, image, client, credentials, options=None):
            await asyncio.sleep(self.delay)
            return [engines_mod.SearchHit(f"{self.name} 候选", f"https://{self.id}.example")]

    async def scenario():
        event = adapters("搜图", Image.fromBytes(sample()))
        attachment = plugin_main.find_attachment(event)
        await plugin._search(
            event,
            attachment,
            [DelayedEngine("fast", "Fast", 0.01), DelayedEngine("medium", "Medium", 0.12)],
        )
        texts = node_texts(event)
        assert any("Fast 候选" in text for text in texts)
        assert any("Medium 候选" in text for text in texts)
        assert not any("未完成" in text for text in texts)

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_file_image_cached_on_observe_and_used_by_tool_after_url_expires(
    plugin, adapters, runtime, fake_engines, monkeypatch
):
    from astrbot.api.message_components import File

    _, tool = runtime
    _, calls = fake_engines
    images_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.images")
    orig_client = httpx.AsyncClient
    data = sample()
    downloads = []
    expired = {"flag": False}

    def handler(request):
        downloads.append(str(request.url))
        if expired["flag"]:
            return httpx.Response(404)
        return httpx.Response(200, content=data, headers={"Content-Type": "image/png"})

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        images_mod.httpx, "AsyncClient",
        lambda **kwargs: orig_client(transport=transport, **kwargs),
    )

    async def scenario():
        posted = adapters("", File(name="illust.PNG", url="https://qq-file.invalid/temp/1"))
        await plugin.observe_image_context(posted)
        assert len(downloads) == 1
        cached = plugin._context_latest(posted)
        assert cached is not None and cached.from_file and cached.content == data

        expired["flag"] = True
        ask = adapters("这个出自哪里")
        assert [result async for result in tool.handler(ask)] == [None]
        assert len(downloads) == 1
        assert calls == [("alpha", data), ("beta", data)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("ext", [".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif", ".PNG"])
def test_find_attachment_recognizes_image_file_extensions_and_reply(ext, adapters, runtime, tmp_path):
    from astrbot.api.message_components import File, Reply

    images_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.images")
    local = tmp_path / f"sample{ext}"
    local.write_bytes(sample())

    direct = adapters("", File(name=f"photo{ext}", file=str(local)))
    att = images_mod.find_attachment(direct)
    assert att is not None and att.from_file and att.candidate == str(local)

    replied = adapters("搜图", Reply(id=99, chain=[File(name=f"reply{ext}", url=f"https://qq.invalid/f{ext}")]))
    att2 = images_mod.find_attachment(replied)
    assert att2 is not None and att2.from_file and att2.reference == f"https://qq.invalid/f{ext}"


@pytest.mark.parametrize("filename", ["report.pdf", "notes.txt", "archive.zip", "clip.mp4", "README"])
def test_non_image_file_is_silently_ignored(filename, plugin, adapters, runtime, monkeypatch):
    from astrbot.api.message_components import File

    images_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.images")
    orig_client = httpx.AsyncClient
    downloads = []

    def handler(request):
        downloads.append(str(request.url))
        return httpx.Response(200, content=b"not an image")

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        images_mod.httpx, "AsyncClient",
        lambda **kwargs: orig_client(transport=transport, **kwargs),
    )

    async def scenario():
        event = adapters("", File(name=filename, url=f"https://qq-file.invalid/{filename}"))
        assert images_mod.find_attachment(event) is None
        await plugin.observe_image_context(event)
        assert plugin._context_latest(event) is None
        assert not downloads

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("mode", ["http_error", "bad_bytes", "too_large"])
def test_file_image_download_or_decode_failure_reports_bad_attachment(
    mode, plugin, adapters, runtime, fake_engines, monkeypatch
):
    from astrbot.api.message_components import File

    _, tool = runtime
    _, calls = fake_engines
    images_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.images")
    orig_client = httpx.AsyncClient

    def handler(request):
        if mode == "http_error":
            return httpx.Response(502)
        if mode == "bad_bytes":
            return httpx.Response(200, content=b"not-a-valid-image")
        return httpx.Response(200, content=b"x" * 2048)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        images_mod.httpx, "AsyncClient",
        lambda **kwargs: orig_client(transport=transport, **kwargs),
    )
    if mode == "too_large":
        monkeypatch.setattr(images_mod, "MAX_IMAGE_BYTES", 1024)

    async def scenario():
        event = adapters("这张图出自哪里", File(name="broken.jpg", url="https://qq-file.invalid/broken.jpg"))
        await plugin.observe_image_context(event)
        assert plugin._context_latest(event) is None
        assert [result async for result in tool.handler(event)] == [
            "无法读取或解码待搜索图片，请重新发送图片。"
        ]
        assert not calls

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_direct_trigger_split_turn_and_dedup_window(
    plugin, adapters, runtime, fake_engines, caplog
):
    from astrbot.api.message_components import Image

    _, tool = runtime
    _, calls = fake_engines
    data = sample()

    async def scenario():
        posted = adapters("", Image.fromBytes(data))
        await plugin.observe_image_context(posted)

        ask = adapters("这张图出自哪里")
        assert plugin.accepts(ask)
        await plugin.on_image_search_message(ask)
        assert ask.is_stopped()
        assert node_texts(ask)[0].startswith("已查完全部引擎，没有找到这张图")
        assert calls == [("alpha", data), ("beta", data)]

        # 去重窗口内模型又对同一张图调工具时应直接短路，不重复搜图
        dup = adapters("帮我再查一下出处")
        assert [result async for result in tool.handler(dup)] == [
            "该图已由插件直接发送搜索结果，无需重复搜索。"
        ]
        assert len(calls) == 2

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=5))
    assert "stage=direct_trigger source=context" in caplog.text


def test_direct_trigger_same_message_with_image(
    plugin, adapters, fake_engines, caplog
):
    from astrbot.api.message_components import Image

    _, calls = fake_engines
    data = sample()

    async def scenario():
        msg = adapters("这图谁画的", Image.fromBytes(data))
        assert plugin.accepts(msg)
        await plugin.on_image_search_message(msg)
        assert msg.is_stopped()
        assert node_texts(msg)[0].startswith("已查完全部引擎，没有找到这张图")
        assert calls == [("alpha", data), ("beta", data)]

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=5))
    assert "stage=direct_trigger source=attachment" in caplog.text


def test_direct_trigger_ignores_non_intent_and_no_image(plugin, adapters, fake_engines):
    from astrbot.api.message_components import Image

    _, calls = fake_engines

    async def scenario():
        # 有图但无出处意图：不触发
        chat_with_img = adapters("这张图好好看", Image.fromBytes(sample()))
        await plugin.observe_image_context(chat_with_img)
        assert not plugin.accepts(chat_with_img)
        assert not plugin.accepts(adapters("今天天气真好"))

        # 有意图但既无图也无上下文（新发送者）：不触发
        no_img_intent = adapters("这张图出自哪里", sender="202")
        assert not plugin.accepts(no_img_intent)
        assert not calls

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_direct_trigger_isolates_by_sender(plugin, adapters, fake_engines):
    from astrbot.api.message_components import Image

    _, calls = fake_engines

    async def scenario():
        other_posted = adapters("", Image.fromBytes(sample()), sender="101")
        await plugin.observe_image_context(other_posted)
        # 另一名群成员发问出处，不得串用 101 的图片
        me_ask = adapters("这张图出自哪里", sender="100")
        assert not plugin.accepts(me_ask)
        assert not calls

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_direct_trigger_works_with_file_image_in_context(
    plugin, adapters, fake_engines, monkeypatch
):
    from astrbot.api.message_components import File

    _, calls = fake_engines
    images_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.images")
    orig_client = httpx.AsyncClient
    data = sample()
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, content=data, headers={"Content-Type": "image/png"})
    )
    monkeypatch.setattr(
        images_mod.httpx, "AsyncClient",
        lambda **kwargs: orig_client(transport=transport, **kwargs),
    )

    async def scenario():
        file_msg = adapters("", File(name="art.webp", url="https://qq-file.invalid/art.webp"))
        await plugin.observe_image_context(file_msg)
        ask = adapters("求原图画师")
        assert plugin.accepts(ask)
        await plugin.on_image_search_message(ask)
        assert ask.is_stopped()
        assert node_texts(ask)[0].startswith("已查完全部引擎，没有找到这张图")
        assert calls == [("alpha", data), ("beta", data)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


@pytest.mark.parametrize("entry", ["keyword", "direct", "tool"])
@pytest.mark.parametrize("case", ["mismatch", "reencoded", "broken", "expired", "model_unavailable"])
def test_t02_file_attachment_identity_and_fallback(
    case, entry, plugin, adapters, runtime, fake_engines, monkeypatch, tmp_path, caplog,
):
    from astrbot.api.message_components import File, Image

    _, tool = runtime
    _, calls = fake_engines
    verify = importlib.import_module(f"data.plugins.{PLUGIN}.imgsearch.verify")
    url = "https://qq-file.invalid/temp/photo"
    reference = sample()
    other = sample([[x * 20 for x in range(9)]] * 8)
    candidate = {
        "mismatch": other, "model_unavailable": other, "broken": b"broken",
        "reencoded": sample(size=(20, 16), format="JPEG"), "expired": reference,
    }[case]
    local = tmp_path / "candidate.jpg"
    local.write_bytes(candidate)
    downloads = []
    expired = False
    original_client = httpx.AsyncClient

    def response(request):
        assert str(request.url) == url
        downloads.append(url)
        return httpx.Response(404) if expired else httpx.Response(200, content=reference)

    transport = httpx.MockTransport(response)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: original_client(transport=transport, **opts))
    if case == "model_unavailable":
        monkeypatch.setattr(verify.LocalDINOv2Backend, "embed_batch", AsyncMock(side_effect=RuntimeError))

    async def scenario():
        nonlocal expired
        attachment = File(name="candidate.jpg", url=url, file=str(local))
        if case == "broken":
            await plugin.on_image_search_message(adapters("搜图", Image.fromBytes(reference)))
        if case == "expired":
            await plugin.observe_image_context(adapters("", File(name="candidate.jpg", url=url)))
            expired = True
            parts = []
        else:
            parts = [attachment]

        message = {"keyword": "搜图 alpha", "direct": "用 alpha 查这张图的出处", "tool": "查图 alpha"}[entry]
        event = adapters(message, *parts)
        if entry == "tool":
            replies = [reply async for reply in tool.handler(event)]
            failure = replies[0] or plain_text(event.bot.send_group_msg)
        else:
            await plugin.on_image_search_message(event)
            failure = plain_text(event.bot.send_group_msg)

        if case == "mismatch":
            assert calls == []
            assert "图片不一致" in failure
        elif case == "broken":
            assert calls == []
            assert "无法读取或解码待搜索图片" in failure
            assert plugin.sessions.get(plugin._key(event)) is not None
        else:
            assert calls == [("alpha", candidate)]
        if case != "broken":
            assert downloads == [url]
        if case == "model_unavailable":
            assert "outcome=skipped_unavailable" in caplog.text

    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_t02_new_file_with_reused_reference_does_not_inherit_previous_snapshot(
    plugin, adapters, fake_engines, tmp_path,
):
    from astrbot.api.message_components import File

    _, calls = fake_engines
    path = tmp_path / "reused.png"
    original = sample()
    path.write_bytes(original)

    async def scenario():
        previous = adapters("", File(name=path.name, file=str(path)))
        await plugin.observe_image_context(previous)
        assert plugin._context_latest(previous).content == original

        path.write_bytes(b"broken")
        current = adapters("搜图 alpha", File(name=path.name, file=str(path)))
        await plugin.on_image_search_message(current)
        assert calls == []
        assert "无法读取或解码待搜索图片" in plain_text(current.bot.send_group_msg)

    asyncio.run(scenario())
