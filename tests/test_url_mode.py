"""图床直达：只上传一次、支持链接的引擎走 URL、失败回退直传。"""

import asyncio
import base64
import importlib
import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx

from engine_fixtures import IMAGE

MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.engines"
FIXTURES = Path(__file__).parent / "fixtures" / "engines"
HOSTED = "https://i.ibb.co/fixture/fixture.png"
SOURCE_URL = "https://cdn.example/pic.png"
IMGBB_KEY = "fixture-imgbb-secret"


def patch_transport(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        transport=httpx.MockTransport(handler), **options
    ))


class StubEngine:
    """记录每次收到的图片链接，按需在链接模式下报错。"""

    def __init__(self, engine_id, *, url_capable, fail_on_url=False, slow=False):
        self.id = engine_id
        self.name = engine_id
        self.supports_url_search = url_capable
        self.requires_image_url = False
        self.fail_on_url = fail_on_url
        self.slow = slow
        self.seen_urls = []

    async def search(self, image, client, credentials, options=None):
        module = importlib.import_module(MODULE)
        self.seen_urls.append(image.image_url)
        if self.slow:
            await asyncio.sleep(5)
        if self.fail_on_url and image.image_url:
            raise module.EngineError(module.EngineFailure.IMAGE)
        return [module.SearchHit("命中", "https://example.com/post")]


def imgbb_handler(calls):
    def handler(request):
        calls.append(request.url.host)
        assert request.url.host == "api.imgbb.com"
        form = parse_qs(request.content.decode())
        assert form["image"] == [base64.b64encode(IMAGE).decode()]
        assert form["expiration"] == ["3600"]
        return httpx.Response(200, json={"data": {"url": HOSTED}, "success": True, "status": 200})
    return handler


def test_hosted_once_and_shared_with_url_engines(runtime, monkeypatch):
    module = importlib.import_module(MODULE)
    url_engine = StubEngine("urlstub", url_capable=True)
    upload_engine = StubEngine("uploadstub", url_capable=False)
    calls = []
    patch_transport(monkeypatch, imgbb_handler(calls))
    results = asyncio.run(module.search_engines(
        [url_engine, upload_engine],
        module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1,
        credentials={"serpapi": {"imgbb_api_key": IMGBB_KEY}},
        image_host=True,
    ))
    assert calls == ["api.imgbb.com"]  # 两个引擎只触发一次图床上传
    assert url_engine.seen_urls == [HOSTED]
    # 不支持链接的引擎忽略链接、照旧上传文件内容（客户端自行决定）。
    assert upload_engine.seen_urls == [HOSTED]
    assert all(result.error is None and result.hits for result in results)


def test_no_hosting_without_key_or_when_disabled(runtime, monkeypatch):
    module = importlib.import_module(MODULE)
    calls = []
    patch_transport(monkeypatch, imgbb_handler(calls))
    image = module.SearchImage(IMAGE, "image/png", "fixture.png")
    for credentials, enabled in (({"serpapi": {"imgbb_api_key": IMGBB_KEY}}, False), ({}, True)):
        engine = StubEngine("urlstub", url_capable=True)
        result, = asyncio.run(module.search_engines(
            [engine], image, proxy=None, timeout=1,
            credentials=credentials, image_host=enabled,
        ))
        assert result.error is None and engine.seen_urls == [None]
    assert calls == []


def test_existing_public_url_skips_hosting(runtime, monkeypatch):
    module = importlib.import_module(MODULE)
    calls = []
    patch_transport(monkeypatch, imgbb_handler(calls))
    engine = StubEngine("urlstub", url_capable=True)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1,
        credentials={"serpapi": {"imgbb_api_key": IMGBB_KEY}}, image_host=True,
    ))
    assert result.error is None and engine.seen_urls == [SOURCE_URL] and calls == []


def test_url_failure_falls_back_to_upload(runtime, monkeypatch):
    module = importlib.import_module(MODULE)
    engine = StubEngine("flaky", url_capable=True, fail_on_url=True)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1, credentials={},
    ))
    assert engine.seen_urls == [SOURCE_URL, None]  # 先链接、失败后直传
    assert result.error is None and result.hits


def test_timeout_does_not_retry(runtime, monkeypatch):
    module = importlib.import_module(MODULE)
    engine = StubEngine("slow", url_capable=True, slow=True)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=0.2, credentials={},
    ))
    assert result.error == "搜索超时" and engine.seen_urls == [SOURCE_URL]


def run_engine(runtime, monkeypatch, engine_id, handler, credentials, options=None):
    instance, _ = runtime
    engine = instance.engines.get(engine_id)
    module = importlib.import_module(MODULE)
    patch_transport(monkeypatch, handler)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1,
        credentials=credentials, engine_options=options,
    ))
    return result


def load_pages(engine_id):
    return json.loads((FIXTURES / f"{engine_id}.json").read_text(encoding="utf-8"))


def test_saucenao_searches_by_url(runtime, monkeypatch):
    pages = load_pages("saucenao")

    def handler(request):
        assert request.url.host == "saucenao.com" and request.method == "POST"
        assert request.content == b""  # 没有 multipart 上传
        assert dict(request.url.params) == {
            "api_key": "fixture-sauce", "db": "999", "numres": "6",
            "output_type": "2", "url": SOURCE_URL,
        }
        return httpx.Response(200, json=pages["hit"])

    result = run_engine(runtime, monkeypatch, "saucenao", handler, {"saucenao": {"api_key": "fixture-sauce"}})
    assert result.error is None
    assert result.hits[0].url == "https://www.pixiv.net/en/artworks/1234"
    assert result.hits[0].verified_source is True


def test_tracemoe_searches_by_url_with_cut_borders(runtime, monkeypatch):
    pages = load_pages("tracemoe")

    def handler(request):
        assert request.url.host == "api.trace.moe" and request.method == "GET"
        assert dict(request.url.params) == {
            "anilistInfo": "", "cutBorders": "", "url": SOURCE_URL,
        }
        assert request.headers.get("x-trace-key") == "fixture-trace"
        return httpx.Response(200, json=pages["hit"])

    result = run_engine(
        runtime, monkeypatch, "tracemoe", handler,
        {"tracemoe": {"api_key": "fixture-trace"}},
        options={"tracemoe": {"cut_borders": True}},
    )
    assert result.error is None
    assert result.hits[0].url == "https://anilist.co/anime/1234"


def test_animetrace_searches_by_url(runtime, monkeypatch):
    pages = load_pages("animetrace")

    def handler(request):
        assert str(request.url) == "https://api.animetrace.com/v1/search"
        assert request.method == "POST"
        assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        assert parse_qs(request.content.decode()) == {"url": [SOURCE_URL]}
        return httpx.Response(200, json=pages["hit"])

    result = run_engine(runtime, monkeypatch, "animetrace", handler, {"animetrace": {}})
    assert result.error is None and result.hits[0].title == "测试作品 · 角色甲"


def test_iqdb_searches_by_url(runtime, monkeypatch):
    pages = load_pages("iqdb")

    def handler(request):
        assert request.url.host == "iqdb.org"
        if request.url.path == "/":
            assert request.method == "GET"
            return httpx.Response(200, text=pages["landing"])
        assert request.url.path == "/index.php" and request.method == "POST"
        assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        form = parse_qs(request.content.decode())
        assert form["url"] == [SOURCE_URL] and form["service[]"] == ["1", "2"]
        return httpx.Response(200, text=pages["hit"])

    result = run_engine(runtime, monkeypatch, "iqdb", handler, {"iqdb": {}})
    assert result.error is None
    assert result.hits[0].url == "https://danbooru.donmai.us/posts/123"
