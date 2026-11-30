"""使用手写的官方响应形状样本，覆盖请求构造与公共调度入口。"""

import asyncio
import importlib
import json
from pathlib import Path

import httpx
import pytest

from engine_fixtures import IMAGE, check_upload

FIXTURES = Path(__file__).parent / "fixtures" / "engines"
MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.engines"
CREDENTIALS = {
    "saucenao": {"api_key": "fixture-sauce"},
    "tracemoe": {"api_key": "fixture-trace"},
    "ehentai": {
        "ipb_member_id": "123", "ipb_pass_hash": "fixture-hash", "igneous": "fixture-igneous",
    },
}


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
        dynamic_upload = self.scenario == "dynamic_empty" and request.method == "POST"
        upload_host = "upld.e-hentai.org" if dynamic_upload else "e-hentai.org"
        assert request.url.host == upload_host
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
            result_url = "https://e-hentai.org/?f_shash=" + "a" * 40 + "&fs_similar=on"
            return httpx.Response(303, headers={"Location": result_url})
        assert request.method == "GET" and path == "/"
        if not request.url.params:
            return self.html("dynamic_landing" if self.scenario == "dynamic_empty" else "landing")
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
    names = ["saucenao", "tracemoe", "iqdb", "animetrace", "ehentai"]
    assert [engine.id for engine in instance.engines.enabled({})][:len(names)] == names
    assert [engine.id for engine in instance.engines.enabled(instance.config["engine_enabled"])] == [
        "saucenao", "tracemoe", "iqdb",
    ]


@pytest.mark.parametrize(("engine_id", "title", "url", "score", "verified"), [
    ("saucenao", "测试插画", "https://www.pixiv.net/en/artworks/1234", 0.9525, True),
    ("tracemoe", "测试动画 · 第 3 集 · 00:01:05", "https://anilist.co/anime/1234", 0.97, True),
    ("iqdb", "IQDB 匹配 · danbooru.donmai.us", "https://danbooru.donmai.us/posts/123", 0.91, False),
    ("animetrace", "测试作品 · 角色甲", "", None, False),
    ("ehentai", "测试画廊", "https://e-hentai.org/g/100/abcdef1234/", None, False),
])
def test_search_hit(runtime, monkeypatch, engine_id, title, url, score, verified):
    result, requests = run_search(runtime, monkeypatch, engine_id, "hit")
    assert result.error is None
    first = result.hits[0]
    assert (first.title, first.url, first.similarity, first.verified_source) == (title, url, score, verified)
    assert all(not hit.verified_source for hit in result.hits[1:])
    assert [request.method for request in requests].count("POST") == 1
    if engine_id in {"saucenao", "tracemoe", "iqdb"}:
        assert first.thumbnail


@pytest.mark.parametrize("engine_id", ["saucenao", "tracemoe", "iqdb", "animetrace", "ehentai"])
def test_no_match(runtime, monkeypatch, engine_id):
    result, requests = run_search(runtime, monkeypatch, engine_id, "empty")
    assert requests and result.hits == () and result.error is None


def test_ehentai_dynamic_upload_returns_confirmed_no_match(runtime, monkeypatch):
    result, requests = run_search(runtime, monkeypatch, "ehentai", "dynamic_empty")
    assert result.error is None and not result.hits
    assert [request.method for request in requests] == ["GET", "GET", "POST", "GET"]


@pytest.mark.parametrize(("engine_id", "scenario", "reason"), [
    ("saucenao", "invalid", "CREDENTIALS"),
    ("saucenao", "quota", "RATE_LIMIT"),
    ("saucenao", "quota_http", "RATE_LIMIT"),
    ("saucenao", "broken", "RESPONSE"),
    ("tracemoe", "invalid", "CREDENTIALS"),
    ("tracemoe", "quota", "RATE_LIMIT"),
    ("tracemoe", "broken", "RESPONSE"),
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
    if engine_id == "ehentai" and scenario == "invalid":
        assert all(request.method == "GET" for request in requests)
    assert result.error in caplog.text
    assert all(value not in caplog.text for value in ("fixture-hash", "fixture-sauce"))


@pytest.mark.parametrize("engine_id", ["saucenao", "ehentai"])
def test_missing_credentials_avoids_network(runtime, monkeypatch, engine_id):
    module = importlib.import_module(MODULE)
    result, requests = run_search(runtime, monkeypatch, engine_id, "hit", {})
    assert not requests
    assert result.error == module.EngineFailure.CREDENTIALS.value


@pytest.mark.parametrize(("engine_id", "credentials"), [
    ("tracemoe", {}),
    ("ehentai", {"ipb_member_id": "123", "ipb_pass_hash": "fixture-hash"}),
])
def test_optional_credentials(runtime, monkeypatch, engine_id, credentials):
    result, requests = run_search(runtime, monkeypatch, engine_id, "hit", credentials)
    assert requests and result.hits and result.error is None


def test_tracemoe_cut_borders_option(runtime, monkeypatch):
    instance, _ = runtime
    engine = instance.engines.get("tracemoe")
    module = importlib.import_module(MODULE)
    pages = json.loads((FIXTURES / "tracemoe.json").read_text(encoding="utf-8"))
    seen = []
    client_class = httpx.AsyncClient

    def handler(request):
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=pages["hit"])

    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **options: client_class(transport=httpx.MockTransport(handler), **options),
    )
    image = module.SearchImage(IMAGE, "image/png", "fixture.png")
    plain, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1, credentials={"tracemoe": {}},
    ))
    cut, = asyncio.run(module.search_engines(
        [engine], image, proxy=None, timeout=1, credentials={"tracemoe": {}},
        engine_options={"tracemoe": {"cut_borders": True}},
    ))
    assert seen == [{"anilistInfo": ""}, {"anilistInfo": "", "cutBorders": ""}]
    assert plain.error is None and cut.error is None and cut.hits


@pytest.mark.parametrize(("raw", "expected"), [
    (
        "https://i.pximg.net/img-original/img/2021/09/27/18/24/30/93058774_p0.jpg",
        "https://www.pixiv.net/artworks/93058774",
    ),
    (
        "https://i.pximg.net/img-master/img/2021/09/27/18/24/30/93058774_p3_master1200.png",
        "https://www.pixiv.net/artworks/93058774",
    ),
    (
        "https://i.pximg.net/user-profile/img/2021/09/27/18/24/30/93058774.jpg",
        "",
    ),
])
def test_saucenao_pximg_artwork_url(runtime, raw, expected):
    saucenao_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.clients.saucenao")
    assert saucenao_mod._pximg_artwork_url(raw) == expected


def test_saucenao_danbooru_pximg_source_restores_pixiv_and_hides_bare_url_title(runtime, monkeypatch):
    instance, _ = runtime
    engine = instance.engines.get("saucenao")
    module = importlib.import_module(MODULE)

    def handler(_request):
        return httpx.Response(200, json={
            "header": {"status": 0, "minimum_similarity": 50},
            "results": [
                {
                    "header": {
                        "similarity": "94.50",
                        "index_name": "Index #9: Danbooru",
                        "thumbnail": "https://saucenao.com/thumb.jpg",
                    },
                    "data": {
                        "ext_urls": ["https://danbooru.donmai.us/posts/4800001"],
                        "source": "https://i.pximg.net/img-original/img/2021/09/27/18/24/30/93058774_p0.jpg",
                        "material": "https://x.com/example/status/123",
                        "creator": "画师A",
                    },
                }
            ],
        })

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        transport=httpx.MockTransport(handler), **options
    ))

    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={"saucenao": {"api_key": "fixture"}},
    ))
    assert result.error is None
    hit = result.hits[0]
    assert hit.url == "https://www.pixiv.net/artworks/93058774"
    assert not hit.title.startswith("http")
    assert hit.title == "Index #9: Danbooru"
    assert hit.work == ""
    assert hit.verified_source is False


@pytest.mark.parametrize(("url", "expected"), [
    ("https://cdn.donmai.us/original/ab/cd/sample.jpg?download=1", True),
    ("https://example.com/img.PNG?size=large", True),
    ("https://example.com/anim.avif#v1", True),
    ("https://i.pximg.net/img-original/img/2021/09/27/18/24/30/93058774_p0", True),
    ("https://images-ng.pixai.art/images/stillThumb/57a4ee1a-a48f-49e1-9fb8-62a05b0df543", True),
    ("https://images.steamusercontent.com/ugc/123456789/ABCDEF/", True),
    ("https://steamuserimages-a.akamaihd.net/ugc/987654321/FEDCBA/", True),
    ("https://www.pixiv.net/artworks/93058774", False),
    ("https://www.pixai.art/artwork/123", False),
    ("https://danbooru.donmai.us/posts/4800001?q=image.jpg", False),
])
def test_is_image_file_url_predicate(runtime, url, expected):
    common_mod = importlib.import_module("data.plugins.astrbot_plugin_imgsearch.imgsearch.clients.common")
    assert common_mod.is_image_file_url(url) is expected


def test_saucenao_skips_file_urls_and_sets_empty_when_only_file_urls_exist(runtime, monkeypatch):
    instance, _ = runtime
    engine = instance.engines.get("saucenao")
    module = importlib.import_module(MODULE)

    def handler(_request):
        return httpx.Response(200, json={
            "header": {"status": 0, "minimum_similarity": 50},
            "results": [
                {
                    "header": {"similarity": "92.00", "index_name": "Index #9: Danbooru"},
                    "data": {
                        "title": "页面兜底图",
                        "ext_urls": [
                            "https://cdn.donmai.us/original/12/34/file.png?v=1",
                            "https://danbooru.donmai.us/posts/999999",
                        ],
                    },
                },
                {
                    "header": {"similarity": "88.00", "index_name": "Index #9: Danbooru"},
                    "data": {
                        "title": "纯文件链图",
                        "ext_urls": ["https://cdn.example/only_file.jpg"],
                        "source": "https://cdn.example/source_file.webp?x=1",
                    },
                },
            ],
        })

    client_class = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        transport=httpx.MockTransport(handler), **options
    ))

    result, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=1, credentials={"saucenao": {"api_key": "fixture"}},
    ))
    assert result.error is None
    assert result.hits[0].url == "https://danbooru.donmai.us/posts/999999"
    assert result.hits[1].url == ""
