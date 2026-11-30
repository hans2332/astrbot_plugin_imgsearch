"""解析失败结构特征脱敏诊断与 Yandex / E-Hentai 解析器修复测试。"""

import asyncio
import importlib

import httpx
import pytest


ENGINES_MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.engines"
DIAGNOSTICS_MODULE = "data.plugins.astrbot_plugin_imgsearch.imgsearch.diagnostics"
IMAGE = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


_ORIG_ASYNC_CLIENT = httpx.AsyncClient


def _patch_transport(monkeypatch, handler):
    module = importlib.import_module(ENGINES_MODULE)
    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: _ORIG_ASYNC_CLIENT(transport=transport, **kwargs))
    return module


def test_parse_failure_detail_records_structure_and_not_blocked_without_markers(runtime):
    engines = importlib.import_module(ENGINES_MODULE)
    diagnostics = importlib.import_module(DIAGNOSTICS_MODULE)

    resp = httpx.Response(
        200,
        headers={"Content-Type": "text/html; charset=utf-8"},
        text="<html><head><title>Yandex Images Search</title></head><body><div class='unknown'></div></body></html>",
        request=httpx.Request("GET", "https://yandex.com/images/search?rpt=imageview"),
    )
    exc = engines.EngineError(engines.EngineFailure.RESPONSE, branch="result_page_sites")
    detail = diagnostics.failure_detail(exc, resp, ["super-secret"])
    assert "last_http=200" in detail
    assert "ct=text/html" in detail
    assert "title=Yandex Images Search" in detail
    assert "markers=none" in detail
    assert "kind=parse" in detail
    assert "kind=blocked" not in detail
    assert "branch=result_page_sites" in detail


@pytest.mark.parametrize(
    ("status", "url", "html", "expected_marker"),
    [
        (
            200,
            "https://yandex.com/images/search",
            "<html><head><title>Are you not a robot?</title></head><body><div class='CheckboxCaptcha'></div></body></html>",
            "captcha",
        ),
        (
            200,
            "https://e-hentai.org/home.php",
            "<html><head><title>Login</title></head><body><form><input type='password'></form></body></html>",
            "login",
        ),
        (
            403,
            "https://yandex.com/images/search",
            "<html><head><title>Forbidden</title></head><body>Access Denied</body></html>",
            "denied",
        ),
    ],
)
def test_parse_failure_detail_classifies_blocked_only_on_explicit_markers(
    runtime, status, url, html, expected_marker
):
    engines = importlib.import_module(ENGINES_MODULE)
    diagnostics = importlib.import_module(DIAGNOSTICS_MODULE)

    resp = httpx.Response(
        status,
        headers={"Content-Type": "text/html; charset=utf-8"},
        text=html,
        request=httpx.Request("GET", url),
    )
    exc = engines.EngineError(engines.EngineFailure.RESPONSE, branch="result_page_sites")
    detail = diagnostics.failure_detail(exc, resp, [])
    assert f"markers={expected_marker}" in detail
    assert "kind=blocked" in detail


def test_parse_failure_detail_redacts_secrets_and_urls_in_title_without_losing_fields(runtime):
    engines = importlib.import_module(ENGINES_MODULE)
    diagnostics = importlib.import_module(DIAGNOSTICS_MODULE)

    resp = httpx.Response(
        200,
        headers={"Content-Type": "text/html"},
        text="<html><head><title>Page https://secret.invalid/x api_key=my-secret-val</title></head><body>ok</body></html>",
        request=httpx.Request("GET", "https://yandex.com/images/search"),
    )
    exc = engines.EngineError(engines.EngineFailure.RESPONSE, branch="result_page_sites")
    detail = diagnostics.failure_detail(exc, resp, ["my-secret-val"])
    assert "my-secret-val" not in detail
    assert "https://secret.invalid" not in detail
    assert "markers=none" in detail
    assert "kind=parse" in detail
    assert "branch=result_page_sites" in detail


def test_parse_failure_detail_handles_json_response(runtime):
    engines = importlib.import_module(ENGINES_MODULE)
    diagnostics = importlib.import_module(DIAGNOSTICS_MODULE)

    resp = httpx.Response(
        200,
        headers={"Content-Type": "application/json"},
        json={"blocks": []},
        request=httpx.Request("POST", "https://yandex.com/images/search"),
    )
    exc = engines.EngineError(engines.EngineFailure.RESPONSE, detail="upload_json: missing result link", branch="upload_json_link")
    detail = diagnostics.failure_detail(exc, resp, [])
    assert "last_http=200" in detail
    assert "ct=application/json" in detail
    assert "title=-" in detail
    assert "markers=none" in detail
    assert "kind=parse" in detail
    assert "branch=upload_json_link" in detail


def test_yandex_smartcaptcha_and_localized_empty_and_unknown_page_diagnostics(runtime, monkeypatch, caplog):
    instance, _ = runtime
    engine = instance.engines.get("yandex")

    # 1) SmartCaptcha page -> EngineFailure.CAPTCHA
    def captcha_handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"blocks": [{"params": {"cbirId": "123/abc"}}]})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<html><head><title>Are you not a robot?</title></head><body><div class='CheckboxCaptcha'></div></body></html>",
        )

    module = _patch_transport(monkeypatch, captcha_handler)
    res, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=5, credentials={},
    ))
    assert res.error == module.EngineFailure.CAPTCHA.value

    # 2) Traditional Chinese empty page -> empty hits, no error
    def tw_empty_handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"blocks": [{"params": {"cbirId": "123/abc"}}]})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<html><head><title>Yandex Images</title></head><body><h2>找不到相似圖片</h2></body></html>",
        )

    _patch_transport(monkeypatch, tw_empty_handler)
    res, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=5, credentials={},
    ))
    assert res.error is None and res.hits == ()

    # 3) Unknown 200 HTML -> EngineFailure.RESPONSE with structural detail & kind=parse
    def unknown_handler(request):
        if request.method == "POST":
            return httpx.Response(200, json={"blocks": [{"params": {"cbirId": "123/abc"}}]})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<html><head><title>Yandex New Layout</title></head><body><main>changed dom</main></body></html>",
        )

    _patch_transport(monkeypatch, unknown_handler)
    caplog.clear()
    with caplog.at_level("WARNING"):
        res, = asyncio.run(module.search_engines(
            [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=5, credentials={},
        ))
    assert res.error == module.EngineFailure.RESPONSE.value
    assert "last_http=200" in caplog.text
    assert "ct=text/html" in caplog.text
    assert "title=Yandex New Layout" in caplog.text
    assert "markers=none" in caplog.text
    assert "kind=parse" in caplog.text
    assert "branch=result_page_sites" in caplog.text


def test_ehentai_unfiltered_empty_ip_ban_and_unknown_page_diagnostics(runtime, monkeypatch, caplog):
    instance, _ = runtime
    engine = instance.engines.get("ehentai")
    creds = {"ehentai": {"ipb_member_id": "123", "ipb_pass_hash": "abc"}}

    def make_handler(result_html):
        def handler(request):
            if request.url.path == "/home.php":
                return httpx.Response(200, headers={"Content-Type": "text/html"}, text="<html><title>My Home</title></html>")
            if request.url.path == "/" and not request.url.params:
                return httpx.Response(
                    200,
                    headers={"Content-Type": "text/html"},
                    text='<html><body><div id="fsdiv"></div><a onclick="toggle_filesearch_pane()">File Search</a></body></html>',
                )
            if request.method == "POST":
                return httpx.Response(302, headers={"Location": "https://e-hentai.org/?f_shash=deadbeef"})
            return httpx.Response(200, headers={"Content-Type": "text/html; charset=utf-8"}, text=result_html)
        return handler

    # 1) No unfiltered results -> empty hits, no error
    module = _patch_transport(
        monkeypatch,
        make_handler("<html><head><title>E-Hentai</title></head><body><p>No unfiltered results in this page range.</p></body></html>"),
    )
    res, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=5, credentials=creds,
    ))
    assert res.error is None and res.hits == ()

    # 2) IP ban page -> EngineFailure.ACCESS
    _patch_transport(
        monkeypatch,
        make_handler("<html><head><title>Notice</title></head><body>Your IP address has been temporarily banned.</body></html>"),
    )
    res, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=5, credentials=creds,
    ))
    assert res.error == module.EngineFailure.ACCESS.value

    # 3) Unknown 200 HTML -> EngineFailure.RESPONSE with structural detail & branch=result_table
    _patch_transport(
        monkeypatch,
        make_handler("<html><head><title>E-Hentai Unexpected</title></head><body><div>unexpected layout</div></body></html>"),
    )
    caplog.clear()
    with caplog.at_level("WARNING"):
        res, = asyncio.run(module.search_engines(
            [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=5, credentials=creds,
        ))
    assert res.error == module.EngineFailure.RESPONSE.value
    assert "last_http=200" in caplog.text
    assert "ct=text/html" in caplog.text
    assert "title=E-Hentai Unexpected" in caplog.text
    assert "markers=none" in caplog.text
    assert "kind=parse" in caplog.text
    assert "branch=result_table" in caplog.text


_CONSTRUCTION_HTML = (
    "<html><head><title>Yandex</title></head>"
    "<body><h1>The service is under construction</h1></body></html>"
)
_YANDEX_RESULT_HTML = (
    '<html><head><title>Yandex Images</title></head><body>'
    '<div class="CbirSites-Item">'
    '<a href="https://www.pixiv.net/artworks/12345" title="Pixiv Work">Pixiv Work</a>'
    '</div></body></html>'
)


def test_yandex_under_construction_falls_back_to_yandex_ru(runtime, monkeypatch):
    instance, _ = runtime
    engine = instance.engines.get("yandex")
    seen = []

    def handler(request):
        seen.append((request.method, request.url.host, request.url.path, request.headers.get("referer")))
        if request.url.host == "yandex.com":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                text=_CONSTRUCTION_HTML,
            )
        if request.url.host == "yandex.ru" and request.method == "POST":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={"blocks": [{"params": {"cbirId": "999/xyz"}}]},
            )
        if request.url.host == "yandex.ru" and request.method == "GET":
            assert request.url.params.get("cbir_id") == "999/xyz"
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text=_YANDEX_RESULT_HTML,
            )
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    module = _patch_transport(monkeypatch, handler)
    res, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=5, credentials={},
    ))
    assert res.error is None
    assert len(res.hits) == 1
    assert res.hits[0].url == "https://www.pixiv.net/artworks/12345"
    assert seen == [
        ("POST", "yandex.com", "/images/search", "https://yandex.com/images/"),
        ("POST", "yandex.ru", "/images/search", "https://yandex.ru/images/"),
        ("GET", "yandex.ru", "/images/search", "https://yandex.ru/images/"),
    ]


def test_yandex_com_healthy_does_not_fallback_to_ru(runtime, monkeypatch):
    instance, _ = runtime
    engine = instance.engines.get("yandex")
    hosts = []

    def handler(request):
        hosts.append(request.url.host)
        if request.method == "POST":
            return httpx.Response(200, json={"blocks": [{"params": {"cbirId": "123/abc"}}]})
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text=_YANDEX_RESULT_HTML,
        )

    module = _patch_transport(monkeypatch, handler)
    res, = asyncio.run(module.search_engines(
        [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
        proxy=None, timeout=5, credentials={},
    ))
    assert res.error is None and len(res.hits) == 1
    assert hosts == ["yandex.com", "yandex.com"]


def test_yandex_both_origins_fail_marks_upstream_construction(runtime, monkeypatch, caplog):
    instance, _ = runtime
    engine = instance.engines.get("yandex")

    # 1) Both .com and .ru return under construction
    def both_construction(request):
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            text=_CONSTRUCTION_HTML,
        )

    module = _patch_transport(monkeypatch, both_construction)
    caplog.clear()
    with caplog.at_level("WARNING"):
        res, = asyncio.run(module.search_engines(
            [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=5, credentials={},
        ))
    assert res.error == module.EngineFailure.UNAVAILABLE.value
    assert "upstream_construction" in caplog.text
    assert "branch=upload_construction" in caplog.text

    # 2) .com under construction, .ru returns SmartCaptcha
    def ru_captcha(request):
        if request.url.host == "yandex.com":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                text=_CONSTRUCTION_HTML,
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "text/html; charset=utf-8"},
            text="<html><head><title>Are you not a robot?</title></head><body><div class='CheckboxCaptcha'></div></body></html>",
        )

    _patch_transport(monkeypatch, ru_captcha)
    caplog.clear()
    with caplog.at_level("WARNING"):
        res, = asyncio.run(module.search_engines(
            [engine], module.SearchImage(IMAGE, "image/png", "fixture.png"),
            proxy=None, timeout=5, credentials={},
        ))
    assert res.error == module.EngineFailure.CAPTCHA.value
    assert "upstream_construction" in caplog.text
