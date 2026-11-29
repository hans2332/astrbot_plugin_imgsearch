"""使用手写的官方响应形状样本，覆盖请求构造与公共调度入口。"""

import asyncio
import importlib
import json
from email.parser import BytesParser
from email.policy import default
from pathlib import Path

import httpx
import pytest

FIXTURES = Path(__file__).parent / "fixtures" / "engines"
MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.engines"
CREDENTIALS = {
    "saucenao": {"api_key": "fixture-sauce"},
    "tracemoe": {"api_key": "fixture-trace"},
    "ascii2d": {"_session_id": "fixture-session", "cf_clearance": "fixture-clearance"},
    "ehentai": {
        "ipb_member_id": "123", "ipb_pass_hash": "fixture-hash", "igneous": "fixture-igneous",
    },
}
IMAGE = b"fixture image bytes"


def multipart(request):
    assert request.method == "POST"
    content_type = request.headers["content-type"]
    assert content_type.startswith("multipart/form-data;")
    message = BytesParser(policy=default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
    )
    fields = {}
    for part in message.iter_parts():
        key = part.get_param("name", header="content-disposition")
        fields.setdefault(key, []).append((part.get_filename(), part.get_content_type(), part.get_payload(decode=True)))
    return fields


def check_upload(request, file_field, extras=()):
    fields = multipart(request)
    assert fields.pop(file_field) == [("fixture.png", "image/png", IMAGE)]
    assert set(fields) == {key for key, _ in extras}
    for key, expected in extras:
        assert [value.decode() for _, _, value in fields[key]] == expected


class EngineScenario:
    def __init__(self, engine_id, scenario, credentials):
        self.engine_id = engine_id
        self.scenario = scenario
        self.credentials = credentials
        self.pages = json.loads((FIXTURES / f"{engine_id}.json").read_text(encoding="utf-8"))
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        return getattr(self, self.engine_id)(request)

    def api(self, statuses):
        return httpx.Response(statuses.get(self.scenario, 200), json=self.pages[self.scenario])

    def html(self, name, status=200, headers=None):
        return httpx.Response(status, text=self.pages[name], headers=headers)

    def check_cookies(self, request):
        cookies = dict(field.strip().split("=", 1) for field in request.headers.get("cookie", "").split(";") if field.strip())
        assert cookies == self.credentials

    def saucenao(self, request):
        assert request.url.host == "saucenao.com" and request.url.path == "/search.php"
        assert dict(request.url.params) == {
            "api_key": "fixture-sauce", "db": "999", "numres": "6", "output_type": "2",
        }
        check_upload(request, "file")
        return self.api({"invalid": 403, "quota_http": 429})

    def tracemoe(self, request):
        assert request.url.host == "api.trace.moe" and request.url.path == "/search"
        assert dict(request.url.params) == {"anilistInfo": ""}
        assert request.headers.get("x-trace-key") == self.credentials.get("api_key")
        check_upload(request, "image")
        return self.api({"invalid": 403, "quota": 402})

    def animetrace(self, request):
        assert str(request.url) == "https://api.animetrace.com/v1/search"
        assert "cookie" not in request.headers
        check_upload(request, "file")
        return self.api({"maintenance": 403})

    def ascii2d(self, request):
        assert request.url.host == "ascii2d.net"
        self.check_cookies(request)
        if request.url.path == "/":
            assert request.method == "GET"
            return self.html("landing")
        if request.url.path == "/search/file":
            assert request.headers["origin"] == "https://ascii2d.net"
            assert request.headers["referer"] == "https://ascii2d.net"
            check_upload(request, "file", [("authenticity_token", ["fixture-csrf"]), ("commit", ["検索"])])
            if self.scenario == "expired":
                return self.html("expired", 422)
            if self.scenario == "blocked":
                return self.html("blocked", 403, {"cf-mitigated": "challenge"})
            if self.scenario == "foreign":
                return httpx.Response(303, headers={"Location": "https://untrusted.invalid/results"})
            return httpx.Response(302, headers={"Location": "/search/color/fixture"})
        assert request.method == "GET" and request.url.path == "/search/color/fixture"
        return self.html(self.scenario)

    def iqdb(self, request):
        assert request.url.host == "iqdb.org" and "cookie" not in request.headers
        if request.url.path == "/":
            assert request.method == "GET"
            return self.html("landing")
        assert request.url.path == "/index.php"
        check_upload(request, "file", [("service[]", ["1", "2"]), ("url", [""])])
        if self.scenario == "botcheck":
            return httpx.Response(302, headers={"Location": "/?botcheck=failed"})
        return self.html(self.scenario)

    def ehentai(self, request):
        assert request.url.host == "e-hentai.org"
        self.check_cookies(request)
        path = request.url.path
        if path == "/home.php":
            assert request.method == "GET"
            if self.scenario == "invalid":
                return httpx.Response(302, headers={"Location": "/bounce_login.php?b=d&bt=1-1"})
            return self.html("home")
        if path == "/bounce_login.php":
            assert request.method == "GET"
            return self.html("invalid")
        if path == "/image_lookup.php":
            check_upload(request, "sfile", [("fs_similar", ["on"]), ("f_sfile", ["File Search"])])
            if self.scenario == "quota":
                return self.html("quota")
            return httpx.Response(303, headers={"Location": "/?f_shash=" + "a" * 40 + "&fs_similar=on"})
        assert request.method == "GET" and path == "/"
        if not request.url.params:
            return self.html("landing")
        assert request.url.params["f_shash"] == "a" * 40
        return self.html(self.scenario)


def run_search(runtime, monkeypatch, engine_id, scenario, credentials=None):
    instance, _ = runtime
    engine = instance.engines.get(engine_id)
    assert engine and engine.id == engine_id
    module = importlib.import_module(MODULE)
    credentials = CREDENTIALS.get(engine_id, {}) if credentials is None else credentials
    stub = EngineScenario(engine_id, scenario, credentials)
    client_class = httpx.AsyncClient

    def make_client(**options):
        return client_class(transport=httpx.MockTransport(stub), **options)

    monkeypatch.setattr(httpx, "AsyncClient", make_client)
    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={engine_id: credentials},
    ))
    return result, stub.requests


def test_registered_engines_use_the_existing_switches(runtime):
    instance, _ = runtime
    names = ["saucenao", "tracemoe", "ascii2d", "iqdb", "animetrace", "ehentai"]
    assert [engine.id for engine in instance.engines.enabled({})] == names
    assert [engine.id for engine in instance.engines.enabled(instance.config["engine_enabled"])] == [
        "saucenao", "tracemoe", "iqdb",
    ]


@pytest.mark.parametrize(("engine_id", "title", "url", "score", "verified"), [
    ("saucenao", "测试插画", "https://www.pixiv.net/en/artworks/1234", 0.9525, True),
    ("tracemoe", "测试动画 · 第 3 集 · 00:01:05", "https://anilist.co/anime/1234", 0.97, True),
    ("ascii2d", "测试插画", "https://www.pixiv.net/artworks/2345", None, False),
    ("iqdb", "IQDB 匹配 · danbooru.donmai.us", "https://danbooru.donmai.us/posts/123", 0.91, False),
    ("animetrace", "测试作品 · 角色甲", "https://www.animetrace.com/", None, False),
    ("ehentai", "测试画廊", "https://e-hentai.org/g/100/abcdef1234/", None, False),
])
def test_search_hit(runtime, monkeypatch, engine_id, title, url, score, verified):
    result, requests = run_search(runtime, monkeypatch, engine_id, "hit")
    assert result.error is None
    first = result.hits[0]
    assert (first.title, first.url, first.similarity, first.verified_source) == (title, url, score, verified)
    assert all(not hit.verified_source for hit in result.hits[1:])
    assert [request.method for request in requests].count("POST") == 1
    if engine_id in {"saucenao", "tracemoe", "ascii2d", "iqdb"}:
        assert first.thumbnail


@pytest.mark.parametrize("engine_id", ["saucenao", "tracemoe", "ascii2d", "iqdb", "animetrace", "ehentai"])
def test_no_match(runtime, monkeypatch, engine_id):
    result, requests = run_search(runtime, monkeypatch, engine_id, "empty")
    assert requests and result.hits == () and result.error is None


@pytest.mark.parametrize(("engine_id", "scenario", "reason"), [
    ("saucenao", "invalid", "CREDENTIALS"),
    ("saucenao", "quota", "RATE_LIMIT"),
    ("saucenao", "quota_http", "RATE_LIMIT"),
    ("saucenao", "broken", "RESPONSE"),
    ("tracemoe", "invalid", "CREDENTIALS"),
    ("tracemoe", "quota", "RATE_LIMIT"),
    ("tracemoe", "broken", "RESPONSE"),
    ("ascii2d", "expired", "SESSION"),
    ("ascii2d", "blocked", "ACCESS"),
    ("ascii2d", "foreign", "ACCESS"),
    ("ascii2d", "broken", "RESPONSE"),
    ("iqdb", "invalid_image", "IMAGE"),
    ("iqdb", "blocked", "ACCESS"),
    ("iqdb", "botcheck", "ACCESS"),
    ("iqdb", "broken", "RESPONSE"),
    ("animetrace", "quota", "RATE_LIMIT"),
    ("animetrace", "maintenance", "UNAVAILABLE"),
    ("animetrace", "invalid_image", "IMAGE"),
    ("animetrace", "broken", "RESPONSE"),
    ("ehentai", "invalid", "CREDENTIALS"),
    ("ehentai", "quota", "RATE_LIMIT"),
    ("ehentai", "broken", "RESPONSE"),
])
def test_engine_failure_is_not_no_match(runtime, monkeypatch, engine_id, scenario, reason, caplog):
    module = importlib.import_module(MODULE)
    result, requests = run_search(runtime, monkeypatch, engine_id, scenario)
    assert requests
    assert result.hits == () and result.error == module.EngineFailure[reason].value
    if scenario == "foreign":
        assert len(requests) == 2
    if engine_id == "ehentai" and scenario == "invalid":
        assert all(request.method == "GET" for request in requests)
    assert result.error in caplog.text
    assert all(value not in caplog.text for value in ("fixture-hash", "fixture-sauce", "fixture-session"))


@pytest.mark.parametrize("engine_id", ["saucenao", "ascii2d", "ehentai"])
def test_missing_credentials_avoids_network(runtime, monkeypatch, engine_id):
    module = importlib.import_module(MODULE)
    result, requests = run_search(runtime, monkeypatch, engine_id, "hit", {})
    assert not requests
    assert result.error == module.EngineFailure.CREDENTIALS.value


@pytest.mark.parametrize(("engine_id", "credentials"), [
    ("tracemoe", {}),
    ("ascii2d", {"_session_id": "fixture-session"}),
    ("ehentai", {"ipb_member_id": "123", "ipb_pass_hash": "fixture-hash"}),
])
def test_optional_credentials(runtime, monkeypatch, engine_id, credentials):
    result, requests = run_search(runtime, monkeypatch, engine_id, "hit", credentials)
    assert requests and result.hits and result.error is None
