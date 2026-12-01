"""用真实客户端和 OneBot 序列化验证出处页与媒体地址的边界。"""

import asyncio
from dataclasses import replace
from importlib import import_module

import httpx
import pytest
from aiocqhttp.exceptions import ActionFailed

from test_core import PLUGIN, adapters, node_texts, plain_text, sample  # noqa: F401


@pytest.mark.parametrize(
    ("case", "engine_id", "expected", "hidden"),
    [
        (
            "pixiv", "saucenao", "https://www.pixiv.net/artworks/93058774",
            "https://i.pximg.net/img-original/img/2021/09/27/18/24/30/93058774_p0.jpg",
        ),
        ("page", "saucenao", "https://work.invalid/post/123", "https://cdn.invalid/file.jpg"),
        ("metadata", "saucenao", "https://work.invalid/post/123", "https://cdn.invalid/file.jpg"),
        ("file", "saucenao", "来源站：cdn.invalid", "https://cdn.invalid/file.jpg"),
        ("svg", "serpapi", "来源站：cdn.invalid", "https://cdn.invalid/file.svg"),
        ("cdn", "serpapi", "来源站：images.steamusercontent.com", "https://images.steamusercontent.com/ugc/123/ABC/"),
        ("opaque", "serpapi", "来源站：cdn.invalid", "https://cdn.invalid/resource/123"),
        ("video", "tracemoe", "测试动画 · 第 3 集 · 00:01:05", "https://preview.invalid/clip.mp4"),
        ("character", "animetrace", "作品甲 · 角色乙", "animetrace.com"),
    ],
)
def test_t03_sources_across_qq_and_text_fallback(
    case, engine_id, expected, hidden, runtime, adapters, monkeypatch,
):
    plugin, _ = runtime
    engines = import_module(f"data.plugins.{PLUGIN}.imgsearch.engines")
    delivery = import_module(f"data.plugins.{PLUGIN}.imgsearch.delivery")
    verify = import_module(f"data.plugins.{PLUGIN}.imgsearch.verify")
    query_bytes = sample()
    get_image = []

    if engine_id == "saucenao":
        links = [hidden, expected] if case in {"page", "metadata"} else [hidden]
        author = f"画师甲 {hidden}" if case == "metadata" else "画师甲"
        data = {"title": "测试作品", "member_name": author, "ext_urls": links}
        payload = {"header": {"status": 0}, "results": [
            {"header": {"similarity": "98.0"}, "data": data},
        ]}
    elif engine_id == "serpapi":
        payload = {"search_metadata": {"status": "Success"},
                   "image_results": [{"title": "测试作品", "link": hidden}]}
    elif engine_id == "tracemoe":
        payload = {"error": "", "result": [
            {"similarity": 0.97, "filename": "测试动画", "episode": 3,
             "at": 65, "video": hidden},
        ]}
    else:
        payload = {"code": 200, "data": [
            {"character": [{"work": "作品甲", "character": "角色乙"}]},
        ]}

    def response(request):
        if request.url.host in {
            "saucenao.com", "serpapi.com", "api.trace.moe", "api.animetrace.com",
        }:
            return httpx.Response(200, json=payload)
        logical = str(request.url.copy_with(host=request.headers["host"]))
        get_image.append(logical)
        if case == "opaque" and logical == hidden:
            return httpx.Response(200, content=query_bytes, headers={"Content-Type": "image/png"})
        return httpx.Response(404)

    transport = httpx.MockTransport(response)
    original_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: original_client(transport=transport, **opts))

    async def scenario():
        async def public_dns(_host, port, **_options):
            return [(2, 1, 6, "", ("1.1.1.1", port))]

        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", public_dns)
        engine = plugin.engines.get(engine_id)
        fetcher = verify.ImageFetcher()
        result, = await engines.search_engines(
            [engine], engines.SearchImage(query_bytes, "image/png", "query.png", "https://query.invalid/input.png"),
            proxy=None, timeout=2, credentials={engine_id: {"api_key": "fixture"}},
        )
        assert result.error is None
        hit, = result.hits
        # 固定其余样本的视觉结论，单独验证出处渲染，也可直接在基线上运行。
        if case not in {"video", "character"}:
            result = replace(result, hits=(replace(hit, verify_status="confirmed"),))

        event = adapters("搜图")
        await delivery.send_results(event, [result], image_fetcher=fetcher)
        summary, node = node_texts(event)

        fallback = adapters("搜图")
        fallback.bot.call_action.side_effect = ActionFailed({"retcode": 1404})
        await delivery.send_results(fallback, [result], image_fetcher=fetcher)
        ordinary = plain_text(fallback.bot.send_group_msg)
        assert expected in node
        assert expected in ordinary
        if case not in {"video", "character"}:
            assert expected in summary
        else:
            assert "已确认来源" not in summary
        for output in (summary, node, ordinary):
            assert hidden not in output
        if case == "metadata":
            assert "作者/画师：画师甲" in summary
        if case in {"video", "character"}:
            assert "http://" not in ordinary and "https://" not in ordinary
        if case == "opaque":
            assert get_image == [hidden]

    asyncio.run(asyncio.wait_for(scenario(), timeout=5))


def test_t03_yandex_prefers_page_and_preserves_distinct_media_only_results(runtime):
    from bs4 import BeautifulSoup

    yandex = import_module(f"data.plugins.{PLUGIN}.imgsearch.clients.yandex")
    delivery = import_module(f"data.plugins.{PLUGIN}.imgsearch.delivery")
    engines = import_module(f"data.plugins.{PLUGIN}.imgsearch.engines")
    cdn = "https://images.steamusercontent.com/ugc/12/ABC/"
    page = "https://work.invalid/post/123"
    svg_a = "https://cdn.invalid/file-a.svg"
    svg_b = "https://cdn.invalid/file-b.svg"
    html = BeautifulSoup(
        f'<div class="CbirSites-Item"><a href="{cdn}">预览</a><a href="{page}">出处</a></div>'
        f'<div class="CbirSites-Item"><a href="{svg_a}">同名图片</a></div>'
        f'<div class="CbirSites-Item"><a href="{svg_b}">同名图片</a></div>',
        "html.parser",
    )
    hits = yandex._parse_sites(html, "https://yandex.com/images/search")
    assert hits[0].url == page
    assert len(hits) == 3
    summary, node = delivery.result_lines([engines.EngineResult(yandex.YandexImages(), tuple(hits))])
    assert page in node
    assert node.count("来源站：cdn.invalid") == 2
    for media in (cdn, svg_a, svg_b):
        assert media not in summary and media not in node
