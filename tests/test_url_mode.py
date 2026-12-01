"""图床直达：只上传一次、支持链接的引擎走 URL、失败回退直传。"""

import asyncio
import base64
import importlib
import json
import logging
import re
from pathlib import Path
from unittest.mock import ANY, AsyncMock
from urllib.parse import parse_qs

import httpx
import pytest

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
        self.seen_images = []

    @property
    def seen_urls(self):
        return [image.image_url for image in self.seen_images]

    async def search(self, image, client, credentials, options=None):
        module = importlib.import_module(MODULE)
        self.seen_images.append(image)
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
        credentials={}, image_host=True, image_host_key=IMGBB_KEY,
    ))
    assert calls == ["api.imgbb.com"]  # 两个引擎只触发一次图床上传
    assert url_engine.seen_urls == [HOSTED]
    # 文件型引擎直接收到原图，独立于图床链接。
    assert upload_engine.seen_urls == [None]
    assert all(result.error is None and result.hits for result in results)


@pytest.mark.parametrize("source_url", [
    SOURCE_URL,
    "http://cdn.example/pic.png?signature=test",
    "https://i.ibb.co.example/pic.png",
    "https://[invalid",
])
def test_existing_source_url_is_rehosted_once(runtime, monkeypatch, source_url):
    module = importlib.import_module(MODULE)
    upload = AsyncMock(return_value=HOSTED)
    monkeypatch.setattr(module, "upload_imgbb", upload)
    engines = [StubEngine("first", url_capable=True), StubEngine("second", url_capable=True)]
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=source_url)
    results = asyncio.run(module.search_engines(
        engines, image, proxy=None, timeout=1,
        credentials={}, image_host=True, image_host_key=IMGBB_KEY,
    ))
    upload.assert_awaited_once_with(IMAGE, ANY, IMGBB_KEY)
    assert all(engine.seen_urls == [HOSTED] for engine in engines)
    assert all(result.error is None and result.hits for result in results)


@pytest.mark.parametrize(("url", "content", "enabled", "key", "url_capable"), [
    pytest.param(HOSTED, IMAGE, True, IMGBB_KEY, True, id="already-hosted"),
    pytest.param(SOURCE_URL, IMAGE, False, IMGBB_KEY, True, id="disabled"),
    pytest.param(SOURCE_URL, IMAGE, True, "", True, id="no-key"),
    pytest.param(SOURCE_URL, IMAGE, True, IMGBB_KEY, False, id="file-only"),
    pytest.param(SOURCE_URL, b"", True, IMGBB_KEY, True, id="empty-content"),
])
def test_skips_upload_and_keeps_original(runtime, monkeypatch, url, content, enabled, key, url_capable):
    module = importlib.import_module(MODULE)
    upload = AsyncMock(return_value=HOSTED)
    monkeypatch.setattr(module, "upload_imgbb", upload)
    engine = StubEngine("stub", url_capable=url_capable)
    image = module.SearchImage(content, "image/png", "fixture.png", image_url=url)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1,
        credentials={}, image_host=enabled, image_host_key=key,
    ))
    upload.assert_not_called()
    assert engine.seen_images == [image]
    assert result.error is None and result.hits


@pytest.mark.parametrize("error", [None, RuntimeError("upload failed")], ids=["empty-url", "exception"])
def test_failed_upload_keeps_original(runtime, monkeypatch, error):
    module = importlib.import_module(MODULE)
    upload = AsyncMock(return_value="", side_effect=error)
    monkeypatch.setattr(module, "upload_imgbb", upload)
    engine = StubEngine("urlstub", url_capable=True)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1,
        credentials={}, image_host=True, image_host_key=IMGBB_KEY,
    ))
    upload.assert_awaited_once_with(IMAGE, ANY, IMGBB_KEY)
    assert engine.seen_images == [image]
    assert result.error is None and result.hits


def test_url_failure_falls_back_to_upload(runtime, caplog):
    module = importlib.import_module(MODULE)
    caplog.set_level(logging.INFO, logger=module.logger.name)
    engine = StubEngine("flaky", url_capable=True, fail_on_url=True)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1, credentials={},
    ))
    assert engine.seen_urls == [SOURCE_URL, None]  # 先链接、失败后直传
    assert result.error is None and result.hits
    messages = [record.getMessage() for record in caplog.records if "engine=flaky" in record.getMessage()]
    assert len(messages) == 3
    assert len({message.split()[1] for message in messages}) == 1
    assert re.search(r"attempt=1 mode=url source=original elapsed_ms=\d+ hits=0 reason=", messages[0])
    assert re.search(r"attempt=2 mode=file source=none elapsed_ms=\d+ hits=1", messages[1])
    assert re.search(r"final=ok attempts=2 elapsed_ms=\d+ hits=1", messages[2])


def test_timeout_does_not_retry(runtime, caplog):
    module = importlib.import_module(MODULE)
    caplog.set_level(logging.INFO, logger=module.logger.name)
    engine = StubEngine("slow", url_capable=True, slow=True)
    image = module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=SOURCE_URL)
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=0.2, credentials={},
    ))
    assert result.error == "搜索超时" and engine.seen_urls == [SOURCE_URL]
    assert "TimeoutError" in caplog.text
    assert re.search(r"engine=slow final=failed attempts=1 elapsed_ms=\d+ hits=0", caplog.text)


def test_no_match_logs_zero_results(runtime, caplog):
    module = importlib.import_module(MODULE)
    caplog.set_level(logging.INFO, logger=module.logger.name)
    engine = StubEngine("empty", url_capable=False)
    engine.search = AsyncMock(return_value=[])
    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={},
    ))
    assert result.error is None
    assert re.search(r"engine=empty final=ok attempts=1 elapsed_ms=\d+ hits=0", caplog.text)


@pytest.mark.parametrize("sensitive", [
    "https://user:pass@cdn.example/private?sig=hidden%20suffix",
    "https%3A%2F%2Fcdn.example%2Fprivate%3Fsig%3Dhidden",
    "Authorization: Bearer hidden",
    "Cookie: sid=hidden; second=other",
    "Cookie=" + "x" * 40 + "; second=other",
    '{"api_key": "hidden"}',
    "Bearer hidden",
    "data:image/png;base64,hidden",
    "configured-secret",
])
def test_error_detail_is_redacted(runtime, sensitive):
    diagnostics = importlib.import_module(MODULE.rsplit(".", 1)[0] + ".diagnostics")
    detail = diagnostics.failure_detail(
        ValueError("rejected\n" + sensitive), None, ["configured-secret"],
    )
    assert "ValueError: rejected" in detail
    assert not any(word in detail for word in ("hidden", "suffix", "private", "other", "configured-secret", "\n"))


def test_later_request_error_does_not_log_previous_response(runtime, monkeypatch, caplog):
    module = importlib.import_module(MODULE)

    def handler(request):
        if request.url.path == "/landing":
            return httpx.Response(200, json={"message": "previous page"})
        raise httpx.ReadError("peer reset: Cookie=sid=hidden", request=request)

    class MultiStep(StubEngine):
        async def search(self, image, client, credentials, options=None):
            await client.get("https://example.com/landing")
            await client.get("https://example.com/result")

    patch_transport(monkeypatch, handler)
    result, = asyncio.run(module.search_engines(
        [MultiStep("multi", url_capable=False)], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={},
    ))
    assert result.error and "ReadError: peer reset" in caplog.text
    assert all(value not in caplog.text for value in ("last_http=200", "previous page", "hidden"))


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

def test_deadline_delivers_candidates_and_reaps_late_engine(runtime):
    module = importlib.import_module(MODULE)

    async def scenario():
        fast = StubEngine("fast", url_capable=False)
        slow = StubEngine("slow", url_capable=False)
        cancelled = asyncio.Event()

        async def fast_search(*args):
            return [module.SearchHit("确认候选", "https://result.example", verify_status="confirmed")]

        async def slow_search(*args):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        fast.search = fast_search
        slow.search = slow_search
        results = await module.search_engines(
            [slow, fast], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=5, credentials={}, soft_deadline=0.2,
        )
        assert results[0].unfinished and results[1].hits and cancelled.is_set()

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_grace_returns_as_soon_as_candidate_arrives(runtime):
    module = importlib.import_module(MODULE)

    async def scenario():
        fast = StubEngine("fast", url_capable=False)
        slow = StubEngine("slow", url_capable=False, slow=True)

        async def grace_search(*args):
            await asyncio.sleep(0.2)
            return [module.SearchHit("确认候选", "https://result.example", verify_status="confirmed")]

        fast.search = grace_search
        results = await module.search_engines(
            [fast, slow], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=10, credentials={}, soft_deadline=0.05,
        )
        assert results[0].hits and results[1].unfinished

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_soft_deadline_starts_after_imgbb_upload(runtime, monkeypatch):
    module = importlib.import_module(MODULE)

    async def slow_upload(content, client, api_key):
        await asyncio.sleep(0.25)
        return "https://i.ibb.co/fixture/sample.png"

    monkeypatch.setattr(module, "upload_imgbb", slow_upload)

    async def scenario():
        fast = StubEngine("fast", url_capable=True)
        medium = StubEngine("medium", url_capable=True)

        async def medium_search(*args):
            await asyncio.sleep(0.15)
            return [module.SearchHit("慢引擎候选", "https://medium.example")]

        medium.search = medium_search
        results = await module.search_engines(
            [fast, medium], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=5, credentials={}, image_host=True, image_host_key="fixture-key",
            soft_deadline=0.25,
        )
        assert results[0].hits and not results[0].unfinished
        assert results[1].hits and not results[1].unfinished

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_lens_uses_public_url_without_claiming_verified_source(runtime, monkeypatch):
    def handler(request):
        assert dict(request.url.params) == {
            "engine": "google_lens", "url": SOURCE_URL, "api_key": "fixture",
            "type": "all", "hl": "zh-cn",
        }
        return httpx.Response(200, json={
            "search_metadata": {"status": "Success"},
            "visual_matches": [
                {"title": "候选", "link": "https://result.example", "exact_matches": True},
            ],
        })

    result = run_engine(
        runtime, monkeypatch, "serpapi", handler,
        {"serpapi": {"api_key": "fixture"}}, {"serpapi": {"lens": True}},
    )
    hit, = result.hits
    assert hit.match_basis and hit.match_level == "unverified" and not hit.verified_source


@pytest.mark.parametrize("reason", ["RATE_LIMIT", "CREDENTIALS", "CAPTCHA", "IMAGE_URL", "connect"])
def test_t14_file_fallback_only_for_recoverable_url_failures(runtime, reason):
    module = importlib.import_module(MODULE)
    engine = StubEngine("retry", url_capable=True)

    async def search(image, *_args):
        engine.seen_images.append(image)
        if image.image_url:
            if reason == "connect":
                raise httpx.ConnectError("connection reset")
            raise module.EngineError(module.EngineFailure[reason])
        return []

    engine.search = search
    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "q.png", image_url=SOURCE_URL),
        proxy=None, timeout=1, credentials={},
    ))
    if reason in {"IMAGE_URL", "connect"}:
        assert engine.seen_urls == [SOURCE_URL, None]
        assert result.error is None
    else:
        assert engine.seen_urls == [SOURCE_URL]
        assert result.error == module.EngineFailure[reason].value


def test_t15_file_engines_overlap_one_upload_and_reduce_round_time(runtime, monkeypatch):
    from time import monotonic

    module = importlib.import_module(MODULE)
    timeline = []

    async def slow_upload(*_args):
        timeline.append("upload-start")
        await asyncio.sleep(0.22)
        timeline.append("upload-end")
        return HOSTED

    async def scenario():
        async def file_search(image, *_args):
            timeline.append("file-start")
            await asyncio.sleep(0.18)
            return []

        async def link_search(image, *_args):
            assert image.image_url == HOSTED
            timeline.append("link-start")
            return []

        file_engine = StubEngine("file", url_capable=False)
        first = StubEngine("link-one", url_capable=True)
        second = StubEngine("link-two", url_capable=True)
        file_engine.search = file_search
        first.search = second.search = link_search
        started = monotonic()
        results = await module.search_engines(
            [file_engine, first, second], module.SearchImage(IMAGE, "image/png", "q.png"),
            proxy=None, timeout=2, credentials={}, image_host=True, image_host_key="fixture",
        )
        print(f"T15 round_ms={(monotonic() - started) * 1000:.1f}")
        assert all(not result.error for result in results)
        assert timeline.count("upload-start") == 1
        assert timeline.index("file-start") < timeline.index("upload-end")
        assert timeline.index("upload-end") < timeline.index("link-start")
        assert timeline.count("link-start") == 2

    monkeypatch.setattr(module, "upload_imgbb", slow_upload)
    asyncio.run(scenario())


def test_t15_search_cancellation_reaps_upload_and_file_engine(runtime, monkeypatch):
    module = importlib.import_module(MODULE)

    async def scenario():
        await_upload = asyncio.Event()
        cleaned = []

        async def upload(*_args):
            await_upload.set()
            try:
                await asyncio.Future()
            finally:
                cleaned.append("upload")

        async def file_search(*_args):
            try:
                await asyncio.Future()
            finally:
                cleaned.append("file")

        file_engine = StubEngine("file", url_capable=False)
        file_engine.search = file_search
        monkeypatch.setattr(module, "upload_imgbb", upload)
        task = asyncio.create_task(module.search_engines(
            [file_engine, StubEngine("url", url_capable=True)],
            module.SearchImage(IMAGE, "image/png", "q.png"), proxy=None,
            timeout=2, credentials={}, image_host=True, image_host_key="fixture",
            soft_deadline=0.2,
        ))
        await await_upload.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert sorted(cleaned) == ["file", "upload"]

    asyncio.run(scenario())
