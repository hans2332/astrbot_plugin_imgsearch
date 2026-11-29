"""从 AstrBot 注册表运行第二梯队客户端，所有请求由本地样本模拟。"""

import asyncio
import importlib
import json
from pathlib import Path

import httpx
import pytest

from engine_fixtures import IMAGE, check_upload

FIXTURES = Path(__file__).parent / "fixtures" / "engines"
MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.engines"
ENGINE_ID = "yandex"


class WebScenario:
    def __init__(self, scenario):
        self.scenario = scenario
        self.fixture = json.loads((FIXTURES / "yandex.json").read_text(encoding="utf-8"))
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        assert request.url.host == "yandex.com" and request.url.scheme == "https"
        assert "cookie" not in request.headers
        return self.yandex(request)

    @staticmethod
    def answer(data, status=200):
        if isinstance(data, (dict, list)):
            return httpx.Response(status, json=data)
        content_type = "text/html" if data.startswith("<") else "text/plain"
        return httpx.Response(status, text=data, headers={"Content-Type": content_type})

    def result(self):
        if self.scenario == "blocked":
            return self.answer("<title>Access denied</title>", 403)
        if self.scenario == "captcha":
            return self.answer("<main><form id='captcha-form'></form></main>", 403)
        if self.scenario == "session":
            return self.answer("<title>Session expired</title>")
        return self.answer(self.fixture[self.scenario])

    def yandex(self, request):
        if request.method == "POST":
            assert request.headers["referer"] == "https://yandex.com/images/"
            check_upload(request, "upfile")
            if request.url.path == "/images-apphost/image-download":
                assert dict(request.url.params) == {"cbir_page": "search"}
                return self.answer(self.fixture["upload_apphost"])
            assert request.url.path == "/images/search"
            assert request.url.params["rpt"] == "imageview"
            assert request.url.params["format"] == "json"
            assert json.loads(request.url.params["request"]) == {
                "blocks": [{"block": "b-page_type_search-by-image__link"}],
            }
            if self.scenario == "apphost_fallback":
                return self.answer("Method not allowed", 405)
            return self.answer(self.fixture["upload"])
        assert request.url.path == "/images/search" and request.url.params["cbir_id"] == "fixture/image"
        if self.scenario in {"hit", "apphost_fallback", "hit_image_first"}:
            if request.url.params.get("tab") == "sites":
                key = "hit_image_first" if self.scenario == "hit_image_first" else "hit"
            else:
                key = "tabs"
            return self.answer(self.fixture[key])
        return self.result()


def run_search(runtime, monkeypatch, scenario):
    instance, _ = runtime
    engine = instance.engines.get(ENGINE_ID)
    assert engine and engine.id == ENGINE_ID
    module = importlib.import_module(MODULE)
    mock = WebScenario(scenario)
    client_class = httpx.AsyncClient

    def make_client(**options):
        assert not options["trust_env"]
        return client_class(transport=httpx.MockTransport(mock), **options)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={},
    ))
    return result, mock.requests


def test_upload_and_first_candidate(runtime, monkeypatch):
    result, requests = run_search(runtime, monkeypatch, "hit")
    assert result.error is None
    assert [hit.url for hit in result.hits] == [
        "https://first.example/article", "https://second.example/article",
    ]
    assert result.hits[0].title == "第一个网页"
    assert result.hits[0].thumbnail == "https://first.example/thumb.png"
    assert result.hits[0].similarity is None
    assert all(not hit.verified_source for hit in result.hits)
    assert [request.method for request in requests].count("POST") == 1
    assert requests[-1].method == "GET"


def test_confirmed_empty_result(runtime, monkeypatch):
    result, requests = run_search(runtime, monkeypatch, "empty")
    assert requests and result.hits == ()
    assert result.error is None


def test_sites_prefer_page_link_over_image_link(runtime, monkeypatch):
    result, _ = run_search(runtime, monkeypatch, "hit_image_first")
    assert result.error is None
    assert [hit.url for hit in result.hits] == [
        "https://first.example/article", "https://second.example/article",
    ]
    assert result.hits[0].title == "第一个网页"
    assert result.hits[0].thumbnail == "https://first.example/thumb.png"


@pytest.mark.parametrize(("scenario", "reason"), [
    ("captcha", "CAPTCHA"), ("blocked", "ACCESS"), ("session", "SESSION"), ("broken", "RESPONSE"),
])
def test_web_failure_stays_distinct(runtime, monkeypatch, scenario, reason, caplog):
    module = importlib.import_module(MODULE)
    result, requests = run_search(runtime, monkeypatch, scenario)
    assert requests and result.hits == ()
    assert result.error == module.EngineFailure[reason].value
    assert result.error in caplog.text


def test_browser_upload_route_fallback(runtime, monkeypatch):
    result, requests = run_search(runtime, monkeypatch, "apphost_fallback")
    assert result.hits and result.error is None
    assert [request.method for request in requests].count("POST") == 2


def test_second_tier_configuration(runtime):
    instance, _ = runtime
    second_tier = ("yandex", "serpapi")
    assert [engine.id for engine in instance.engines.enabled({})][-2:] == list(second_tier)
    assert all(not instance.config["engine_enabled"][engine] for engine in second_tier)
    assert set(instance.config["credentials"]).intersection(second_tier) == {"serpapi"}
    assert instance.config["credentials"]["serpapi"] == {"api_key": ""}
    assert instance.config["imgbb_api_key"] == ""
    for removed in ("google_lens", "tineye", "sogou", "so360", "baidu", "ascii2d"):
        assert instance.engines.get(removed) is None
        assert all(removed not in instance.config[key] for key in (
            "credentials", "engine_enabled", "engine_aliases",
        ))
