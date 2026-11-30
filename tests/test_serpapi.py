"""按官方反向搜图接口的响应结构离线验证 SerpApi。"""

import asyncio
import importlib
import json
from pathlib import Path

import httpx
import pytest

from engine_fixtures import IMAGE

MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.engines"
FIXTURES = Path(__file__).parent / "fixtures" / "engines" / "serpapi.json"
API_KEY = "fixture-serpapi-secret"
PHOTO_URL = "https://multimedia.nt.qq.com.cn/download?file=fixture&token=fixture-image"


@pytest.fixture
def serpapi_search(runtime, monkeypatch):
    instance, _ = runtime
    module = importlib.import_module(MODULE)
    engine = instance.engines.get("serpapi")
    fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
    client_class = httpx.AsyncClient

    def run(scenario, *, url=PHOTO_URL, key=API_KEY, status=200):
        requests = []

        def mock(request):
            requests.append(request)
            assert request.method == "GET" and request.content == b""
            assert request.url.copy_with(query=None) == "https://serpapi.com/search.json"
            assert dict(request.url.params) == {
                "engine": "google_reverse_image", "image_url": url, "api_key": key,
            }
            assert "cookie" not in request.headers
            if scenario == "redirect":
                return httpx.Response(302, headers={"Location": "https://external.example/"})
            return httpx.Response(status, json=fixtures[scenario])

        monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
            transport=httpx.MockTransport(mock), **options
        ))
        result, = asyncio.run(module.search_engines(
            [engine], module.SearchImage(IMAGE, "image/png", "fixture.png", image_url=url),
            proxy=None, timeout=1, credentials={"serpapi": {"api_key": key}},
        ))
        return result, len(requests)

    return run


@pytest.mark.parametrize("scenario", ["traditional", "visual"])
def test_first_serpapi_hit_is_a_candidate(serpapi_search, scenario):
    result, count = serpapi_search(scenario)
    assert count == 1 and result.error is None
    assert [hit.url for hit in result.hits] == [
        "https://first.example/article", "https://second.example/article",
    ]
    assert result.hits[0].title == "第一个网页"
    assert result.hits[0].thumbnail == "https://first.example/thumb.png"
    assert all(not hit.verified_source and hit.similarity is None for hit in result.hits)


@pytest.mark.parametrize("scenario", ["empty", "empty_error"])
def test_serpapi_confirmed_no_match(serpapi_search, scenario):
    result, count = serpapi_search(scenario)
    assert count == 1 and result.error is None and result.hits == ()


@pytest.mark.parametrize(("scenario", "status", "failure"), [
    ("credentials", 401, "CREDENTIALS"),
    ("quota", 429, "RATE_LIMIT"),
    ("invalid_image", 400, "IMAGE_URL"),
    ("invalid_image", 200, "IMAGE_URL"),
    ("captcha", 200, "CAPTCHA"),
    ("upstream_blocked", 403, "ACCESS"),
    ("broken", 200, "RESPONSE"),
    ("unavailable", 503, "UNAVAILABLE"),
    ("redirect", 302, "ACCESS"),
])
def test_serpapi_failure_stays_distinct(serpapi_search, scenario, status, failure, caplog):
    result, count = serpapi_search(scenario, status=status)
    reason = importlib.import_module(MODULE).EngineFailure[failure].value
    assert count == 1 and result.error == reason and result.hits == ()
    assert reason in caplog.text and API_KEY not in caplog.text and PHOTO_URL not in caplog.text
    assert f"last_http={status}" in caplog.text
    if scenario == "invalid_image":
        assert "upstream=error=Could not access the image_url." in caplog.text


@pytest.mark.parametrize(("options", "failure"), [
    ({"key": ""}, "CREDENTIALS"),
    ({"url": None}, "IMAGE_URL"),
    ({"url": "file:///tmp/photo.png"}, "IMAGE_URL"),
])
def test_serpapi_rejects_missing_key_or_unusable_url_without_request(serpapi_search, options, failure):
    result, count = serpapi_search("visual", **options)
    assert count == 0 and result.error == importlib.import_module(MODULE).EngineFailure[failure].value


IMGBB_KEY = "fixture-imgbb-secret"


def test_serpapi_uploads_to_imgbb_when_no_public_url(runtime, monkeypatch):
    import base64
    from urllib.parse import parse_qs

    instance, _ = runtime
    module = importlib.import_module(MODULE)
    engine = instance.engines.get("serpapi")
    fixtures = json.loads(FIXTURES.read_text(encoding="utf-8"))
    hosted = "https://i.ibb.co/fixture/fixture.png"
    calls = []
    client_class = httpx.AsyncClient

    def mock(request):
        calls.append((request.method, request.url.host))
        if request.url.host == "api.imgbb.com":
            assert request.method == "POST" and request.url.params["key"] == IMGBB_KEY
            form = parse_qs(request.content.decode())
            assert form["image"] == [base64.b64encode(IMAGE).decode()]
            assert form["expiration"] == ["3600"]
            return httpx.Response(200, json={
                "data": {"url": hosted}, "success": True, "status": 200,
            })
        assert request.url.host == "serpapi.com"
        assert request.url.params["image_url"] == hosted
        return httpx.Response(200, json=fixtures["visual"])

    def failing(request):
        calls.append((request.method, request.url.host))
        return httpx.Response(400, json={"success": False, "status": 400})

    image = module.SearchImage(IMAGE, "image/png", "fixture.png")
    credentials = {"serpapi": {"api_key": API_KEY}}
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: client_class(
        transport=httpx.MockTransport(mock), **opts
    ))
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1, credentials=credentials,
        image_host=True, image_host_key=IMGBB_KEY,
    ))
    assert result.error is None and result.hits
    assert calls == [("POST", "api.imgbb.com"), ("GET", "serpapi.com")]

    calls.clear()
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: client_class(
        transport=httpx.MockTransport(failing), **opts
    ))
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1, credentials=credentials,
        image_host=True, image_host_key=IMGBB_KEY,
    ))
    assert result.error == module.EngineFailure.IMAGE_URL.value
    assert calls == [("POST", "api.imgbb.com")]

    # 没填 imgbb key 时不发出任何请求，直接报图片地址不可用。
    calls.clear()
    result, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1,
        credentials={"serpapi": {"api_key": API_KEY}}, image_host=True,
    ))
    assert result.error == module.EngineFailure.IMAGE_URL.value
    assert calls == []
