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
ENGINES = ("tineye", "yandex", "baidu", "sogou", "so360")
HOSTS = {
    "tineye": "tineye.com",
    "yandex": "yandex.com",
    "baidu": "graph.baidu.com",
    "sogou": "pic.sogou.com",
    "so360": "st.so.com",
}


class WebScenario:
    def __init__(self, engine_id, scenario):
        self.engine_id = engine_id
        self.scenario = scenario
        self.fixture = json.loads((FIXTURES / f"{engine_id}.json").read_text(encoding="utf-8"))
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        assert request.url.host == HOSTS[self.engine_id] and request.url.scheme == "https"
        assert "cookie" not in request.headers
        return getattr(self, self.engine_id)(request)

    @staticmethod
    def redirect(url):
        return httpx.Response(303, headers={"Location": url})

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

    def tineye(self, request):
        if request.url.path == "/search":
            assert request.headers["referer"] == "https://tineye.com/"
            check_upload(request, "image")
            if self.scenario == "ajax_fallback":
                return self.answer("Method not allowed", 405)
            return self.redirect(self.fixture["result_path"])
        if request.method == "POST":
            assert self.scenario == "ajax_fallback" and request.url.path == "/api/v1/result_json/"
            check_upload(request, "image")
            return self.answer(self.fixture["hit"])
        if request.url.path == self.fixture["result_path"]:
            if self.scenario in {"hit", "empty", "broken"}:
                return self.answer(self.fixture["broken" if self.scenario == "broken" else "shell"])
            return self.result()
        assert request.url.path == "/api/v1/result_json/"
        assert dict(request.url.params) == {
            "hash": self.fixture["result_path"].split("/")[-1],
            "order": "desc",
            "sort": "score",
        }
        return self.result()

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
        if self.scenario in {"hit", "apphost_fallback"}:
            key = "hit" if request.url.params.get("tab") == "sites" else "tabs"
            return self.answer(self.fixture[key])
        return self.result()

    def baidu(self, request):
        if request.url.path == "/upload":
            assert request.headers["referer"] == "https://graph.baidu.com/pcpage/index?tpl_from=pc"
            assert dict(request.url.params) == {
                "tn": "pc", "from": "pc", "image_source": "PC_UPLOAD_SEARCH_FILE",
            }
            check_upload(request, "image")
            return self.answer(self.fixture.get("invalid" if self.scenario == "invalid" else "upload"))
        assert request.method == "GET" and request.url.path == "/s"
        assert request.url.params["sign"] == "fixture"
        return self.result()

    def sogou(self, request):
        if request.url.path == "/pic/upload_pic.jsp":
            assert request.headers["referer"] == "https://pic.sogou.com/"
            check_upload(request, "file")
            return self.answer(self.fixture["upload"])
        assert request.method == "GET" and request.url.path == "/ris"
        assert request.url.params["query"] == self.fixture["upload"]
        return self.result()

    def so360(self, request):
        assert request.url.path == "/stu"
        if request.method == "POST":
            assert request.headers["referer"] == "https://st.so.com/"
            assert dict(request.url.params) == {"a": "upload", "srcsp": "st_icon"}
            check_upload(request, "file")
            return self.answer(self.fixture["upload"])
        assert request.method == "GET"
        assert dict(request.url.params) == {
            "a": "list", "imgkey": "t012fixture.jpg", "srcsp": "st_icon", "tp": "imgfile",
        }
        return self.result()


def run_search(runtime, monkeypatch, engine_id, scenario, image=IMAGE):
    instance, _ = runtime
    engine = instance.engines.get(engine_id)
    assert engine and engine.id == engine_id
    module = importlib.import_module(MODULE)
    mock = WebScenario(engine_id, scenario)
    client_class = httpx.AsyncClient

    def make_client(**options):
        assert not options["trust_env"]
        return client_class(transport=httpx.MockTransport(mock), **options)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(image, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={},
    ))
    return result, mock.requests


@pytest.mark.parametrize("engine", ENGINES)
def test_upload_and_first_candidate(runtime, monkeypatch, engine):
    result, requests = run_search(runtime, monkeypatch, engine, "hit")
    assert result.error is None
    assert [hit.url for hit in result.hits] == [
        "https://first.example/article", "https://second.example/article",
    ]
    assert result.hits[0].title == ("first.example" if engine == "tineye" else "第一个网页")
    assert result.hits[0].thumbnail == "https://first.example/thumb.png"
    assert result.hits[0].similarity == (0.945 if engine == "tineye" else None)
    assert all(not hit.verified_source for hit in result.hits)
    assert [request.method for request in requests].count("POST") == 1
    assert requests[-1].method == "GET"


@pytest.mark.parametrize("engine", ENGINES)
def test_confirmed_empty_result(runtime, monkeypatch, engine):
    result, requests = run_search(runtime, monkeypatch, engine, "empty")
    assert requests and result.hits == ()
    assert result.error is None


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(("scenario", "reason"), [
    ("captcha", "CAPTCHA"), ("blocked", "ACCESS"), ("session", "SESSION"), ("broken", "RESPONSE"),
])
def test_web_failure_stays_distinct(runtime, monkeypatch, engine, scenario, reason, caplog):
    module = importlib.import_module(MODULE)
    result, requests = run_search(runtime, monkeypatch, engine, scenario)
    assert requests and result.hits == ()
    assert result.error == module.EngineFailure[reason].value
    assert result.error in caplog.text


@pytest.mark.parametrize(("engine", "scenario"), [
    ("tineye", "ajax_fallback"), ("yandex", "apphost_fallback"),
])
def test_browser_upload_route_fallback(runtime, monkeypatch, engine, scenario):
    result, requests = run_search(runtime, monkeypatch, engine, scenario)
    assert result.hits and result.error is None
    assert [request.method for request in requests].count("POST") == 2


@pytest.mark.parametrize(("engine", "reason"), [
    ("baidu", "RESPONSE"), ("sogou", "RESPONSE"), ("so360", "IMAGE"),
])
def test_engine_rejection_is_not_empty(runtime, monkeypatch, engine, reason):
    module = importlib.import_module(MODULE)
    result, _ = run_search(runtime, monkeypatch, engine, "invalid")
    assert result.error == module.EngineFailure[reason].value


def test_360_oversize_is_not_uploaded(runtime, monkeypatch):
    module = importlib.import_module(MODULE)
    result, requests = run_search(
        runtime, monkeypatch, "so360", "hit", image=b"x" * (2 * 1024 * 1024 + 1),
    )
    assert not requests and result.error == module.EngineFailure.IMAGE.value


def test_second_tier_configuration(runtime):
    instance, _ = runtime
    second_tier = ("tineye", "yandex", "serpapi", "baidu", "sogou", "so360")
    assert [engine.id for engine in instance.engines.enabled({})][-6:] == list(second_tier)
    assert all(not instance.config["engine_enabled"][engine] for engine in second_tier)
    assert set(instance.config["credentials"]).intersection(second_tier) == {"serpapi"}
    assert instance.config["credentials"]["serpapi"] == {"api_key": ""}
    assert instance.engines.get("google_lens") is None
    assert all("google_lens" not in instance.config[key] for key in (
        "credentials", "engine_enabled", "engine_aliases",
    ))
