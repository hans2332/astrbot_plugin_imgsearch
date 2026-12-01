"""AstrBot 配置、管理路由和监听生命周期的离线验收。"""

import asyncio
import importlib
import json
import socket
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from aiohttp.test_utils import make_mocked_request
from PIL import Image

from test_core import adapters  # noqa: F401

PLUGIN = "data.plugins.astrbot_plugin_imgsearch"
PASSWORD = "fixture 初始密码"
COOKIE = "imgsearch_session"
AUTH_HEADER = "X-Imgsearch-Request"
MISSING = object()


class ApiClient:
    def __init__(self, ui, address="127.0.0.1"):
        self.app = ui.application()
        self.app.freeze()
        self.address = address
        self.cookie = ""

    async def send(self, method, path, data=MISSING, *, csrf=True):
        headers = {}
        if self.cookie:
            headers["Cookie"] = f"{COOKIE}={self.cookie}"
        if csrf:
            headers[AUTH_HEADER] = "1"
        if data is MISSING:
            raw = b""
        elif isinstance(data, bytes):
            raw = data
            headers["Content-Type"] = "application/octet-stream"
        else:
            raw = json.dumps(data).encode()
            headers["Content-Type"] = "application/json"

        transport = Mock()
        transport.get_extra_info.side_effect = lambda key, default=None: (
            (self.address, 12345) if key == "peername" else default
        )
        request = make_mocked_request(method, path, headers, transport=transport)
        request._read_bytes = raw
        response = await self.app._handle(request)
        if COOKIE in response.cookies:
            self.cookie = response.cookies[COOKIE].value
        return response, json.loads(response.body)

    async def login(self, password=PASSWORD):
        return await self.send("POST", "/api/login", {"password": password})

    async def ok(self, method, path, data=MISSING):
        response, payload = await self.send(method, path, data)
        assert response.status == 200, payload
        return payload


@pytest.fixture
def plugin(runtime, tmp_path):
    from astrbot.api import AstrBotConfig

    loaded, _ = runtime
    config = AstrBotConfig(config_path=str(tmp_path / "imgsearch.json"), schema=loaded.config.schema)
    config.save_config({"webui": {**config["webui"], "initial_password": PASSWORD}})
    return type(loaded)(loaded.context, config)


def saved(plugin):
    from pathlib import Path

    return json.loads(Path(plugin.config.config_path).read_text(encoding="utf-8-sig"))


def engine_state(data, engine_id):
    return next(engine for engine in data["engines"] if engine["id"] == engine_id)


def image_bytes():
    output = BytesIO()
    Image.new("RGB", (16, 16), "#478366").save(output, format="PNG")
    return output.getvalue()


def test_no_listener_when_disabled_or_password_empty(plugin, monkeypatch, caplog):
    module = importlib.import_module(PLUGIN + ".imgsearch.webui.server")
    listener = Mock()
    monkeypatch.setattr(module.web, "TCPSite", listener)

    async def scenario():
        await plugin.initialize()
        listener.assert_not_called()
        plugin.config["webui"].update(enabled=True, initial_password="  ")
        await plugin.initialize()
        listener.assert_not_called()
        assert plugin.webui.runner is None
        event = SimpleNamespace(
            get_sender_id=lambda: "sender", get_self_id=lambda: "bot",
            get_message_str=lambda: "搜图",
        )
        assert plugin.accepts(event)
        await plugin.terminate()

    asyncio.run(scenario())
    assert "WebUI 未启动，请先在 AstrBot 插件配置中设置 WebUI 初始访问密码" in caplog.text


def test_auth_cookie_csrf_throttle_expiry_and_logout(plugin, monkeypatch):
    auth = importlib.import_module(PLUGIN + ".imgsearch.webui.auth")
    now = [300.0]
    monkeypatch.setattr(auth, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def scenario():
        client = ApiClient(plugin.webui)
        response, _ = await client.send("GET", "/api/state")
        assert response.status == 401
        response, _ = await client.send("POST", "/api/login", {"password": PASSWORD}, csrf=False)
        assert response.status == 403
        for _ in range(auth.ATTEMPTS - 1):
            response, payload = await client.login("wrong")
            assert response.status == 401 and payload["error"] == "密码不正确。"
        response, payload = await client.login("wrong")
        assert response.status == 429 and payload["retry_after"] == auth.COOLDOWN
        assert response.headers["Retry-After"] == str(auth.COOLDOWN)
        now[0] += 10
        response, payload = await client.login()
        assert response.status == 429 and payload["retry_after"] == auth.COOLDOWN - 10

        other = ApiClient(plugin.webui, address="127.0.0.2")
        response, initial = await other.login()
        assert response.status == 200 and len(initial["engines"]) == 7
        morsel = response.cookies[COOKIE]
        assert morsel["httponly"] and morsel["samesite"] == "Strict" and morsel["path"] == "/api"
        response, _ = await other.send("PATCH", "/api/config", {"llm_tool_enabled": False}, csrf=False)
        assert response.status == 403 and plugin.config["llm_tool_enabled"] is True
        old_token = other.cookie
        response, _ = await other.send("POST", "/api/logout")
        assert response.status == 200
        other.cookie = old_token
        response, _ = await other.send("GET", "/api/state")
        assert response.status == 401

        now[0] += auth.COOLDOWN
        response, _ = await client.login()
        assert response.status == 200
        now[0] += auth.SESSION_AGE + 1
        response, payload = await client.send("GET", "/api/state")
        assert response.status == 401 and "会话已失效" in payload["error"]

    asyncio.run(scenario())


def test_password_change_checks_old_and_revokes_outstanding_sessions(plugin):
    auth = importlib.import_module(PLUGIN + ".imgsearch.webui.auth")

    async def scenario():
        current = ApiClient(plugin.webui)
        other = ApiClient(plugin.webui)
        assert (await current.login())[0].status == (await other.login())[0].status == 200
        wrong, _ = await current.send("POST", "/api/password", {"old_password": "错误", "new_password": "新密码"})
        assert wrong.status == 401
        assert saved(plugin)["webui"]["initial_password"] == PASSWORD
        previous = current.cookie
        await current.ok("POST", "/api/password", {"old_password": PASSWORD, "new_password": "新密码"})
        assert previous != current.cookie
        assert (await other.send("GET", "/api/state"))[0].status == 401
        assert (await current.send("GET", "/api/state"))[0].status == 200
        assert (await other.login())[0].status == 401
        assert (await other.login("新密码"))[0].status == 200
        digest = saved(plugin)["webui"]["initial_password"]
        assert digest.startswith(auth.PASSWORD_PREFIX) and "新密码" not in digest

    asyncio.run(scenario())


def test_credentials_are_write_only_and_can_be_cleared_individually(plugin):
    config = plugin.config
    config.save_config({
        "credentials": {
            **config["credentials"],
            "ehentai": {"ipb_member_id": "private-member", "ipb_pass_hash": "private-hash", "igneous": ""},
        },
        "proxy": "http://private-user:private-proxy@proxy.invalid:8877",
    })

    async def scenario():
        client = ApiClient(plugin.webui)
        _, result = await client.login()
        ehentai = engine_state(result, "ehentai")
        assert ehentai["credential_state"] == "ready"
        assert {field["key"] for field in ehentai["fields"]} == {
            "ipb_member_id", "ipb_pass_hash", "igneous",
        }
        assert engine_state(result, "iqdb")["credential_state"] == "none"
        assert result["config"]["proxy_set"]
        assert all(value not in json.dumps(result, ensure_ascii=False) for value in (
            PASSWORD, "private-user", "private-proxy", "private-member", "private-hash",
        ))

        result = await client.ok("PATCH", "/api/engines/ehentai", {
            "credentials": {"ipb_member_id": "", "ipb_pass_hash": "new-private-hash"},
        })
        assert "new-private-hash" not in json.dumps(result)
        assert saved(plugin)["credentials"]["ehentai"] == {
            "ipb_member_id": "private-member", "ipb_pass_hash": "new-private-hash", "igneous": "",
        }
        result = await client.ok("PATCH", "/api/engines/ehentai", {"clear_credentials": ["ipb_member_id"]})
        fields = {field["key"]: field["configured"] for field in engine_state(result, "ehentai")["fields"]}
        assert fields == {"ipb_member_id": False, "ipb_pass_hash": True, "igneous": False}
        assert engine_state(result, "ehentai")["credential_state"] == "missing"
        assert saved(plugin)["credentials"]["ehentai"]["ipb_member_id"] == ""
        response, _ = await client.send("PATCH", "/api/engines/ehentai", {"credentials": {"extra": "x"}})
        assert response.status == 400

    asyncio.run(scenario())


def test_alias_switch_and_global_config_apply_to_active_plugin(plugin):
    async def scenario():
        client = ApiClient(plugin.webui)
        assert (await client.login())[0].status == 200
        for aliases in ([" iqDB  "], ["Yandex    Images"], ["Straße", "STRASSE"]):
            response, payload = await client.send("PATCH", "/api/engines/ehentai", {"aliases": aliases})
            assert response.status == 400
            assert "冲突" in payload["error"] or "重复" in payload["error"]
        data = await client.ok("PATCH", "/api/engines/ehentai", {"enabled": True, "aliases": ["特征"]})
        assert engine_state(data, "ehentai")["aliases"] == ["特征"]
        assert engine_state(data, "ehentai")["enabled"] is True
        assert [engine.id for engine in plugin._enabled()] == ["saucenao", "tracemoe", "iqdb", "ehentai"]
        assert plugin.engines.names(plugin._aliases())["特征"].id == "ehentai"
        response, _ = await client.send("PATCH", "/api/engines/yandex", {"aliases": ["特征"]})
        assert response.status == 400

        data = await client.ok("PATCH", "/api/config", {
            "trigger_words": ["查图"], "default_engines": ["ehentai", "iqdb"], "llm_tool_enabled": False,
            "session_timeout_seconds": 90, "engine_timeout_seconds": 7, "identity_threshold": 0.88,
            "proxy": "socks5://fixture.invalid:1080",
        })
        assert not data["restart_required"]
        assert not data["config"]["llm_tool_enabled"]
        assert data["config"]["proxy_set"]
        assert data["config"]["default_engines"] == ["ehentai", "iqdb"]
        assert plugin._selection("查图", plugin.engines.names(plugin._aliases())) == ""
        assert plugin._selection("搜图", plugin.engines.names(plugin._aliases())) is None
        assert plugin.config["identity_threshold"] == 0.88
        assert saved(plugin)["proxy"] == "socks5://fixture.invalid:1080"
        data = await client.ok("PATCH", "/api/config", {"proxy": ""})
        assert not data["config"]["proxy_set"] and not data["restart_required"]
        data = await client.ok("PATCH", "/api/config", {"imgbb_api_key": "fixture-imgbb-key"})
        assert data["config"]["imgbb_api_key_set"]
        assert saved(plugin)["imgbb_api_key"] == "fixture-imgbb-key"
        data = await client.ok("PATCH", "/api/config", {"imgbb_api_key": ""})
        assert not data["config"]["imgbb_api_key_set"]

    asyncio.run(scenario())


@pytest.mark.parametrize("payload", [
    {"default_engines": ["unknown"]}, {"llm_tool_enabled": "yes"},
    {"identity_threshold": 2}, {"engine_timeout_seconds": 0},
    {"proxy": "ftp://fixture.invalid"}, {"webui": {"host": "https://example.invalid"}},
    {"webui": {"port": 65536}}, {"webui": {"initial_password": "new"}},
])
def test_global_validation_keeps_existing_config(plugin, payload):
    async def scenario():
        client = ApiClient(plugin.webui)
        assert (await client.login())[0].status == 200
        before = saved(plugin)
        response, _ = await client.send("PATCH", "/api/config", payload)
        assert response.status == 400 and saved(plugin) == before
        assert dict(plugin.config) == before

    asyncio.run(scenario())


def test_persistence_error_restores_live_values(plugin, monkeypatch):
    def fail(config, changes):
        config.update(changes)
        raise OSError("fixture failure")

    monkeypatch.setattr(type(plugin.config), "save_config", fail)

    async def scenario():
        client = ApiClient(plugin.webui)
        assert (await client.login())[0].status == 200
        response, payload = await client.send("PATCH", "/api/config", {"llm_tool_enabled": False})
        assert response.status == 500 and "保存失败" in payload["error"]
        assert plugin.config["llm_tool_enabled"] is True
        assert saved(plugin)["llm_tool_enabled"] is True

    asyncio.run(scenario())


def test_listener_changes_apply_after_restart(plugin):
    # 两个地址均为本机环回。只绑定端口，通过模拟路由提交配置。
    with socket.socket() as sock:
        sock.bind(("127.0.0.2", 0))
        next_port = sock.getsockname()[1]
    plugin.config["webui"].update(enabled=True, host="127.0.0.1", port=0)

    async def scenario():
        await plugin.initialize()
        try:
            assert plugin.webui.runner is not None
            original = plugin.webui.runner.addresses[0]
            assert original[0] == "127.0.0.1"
            old_binding = {"host": original[0], "port": original[1]}
            client = ApiClient(plugin.webui)
            _, state = await client.login()
            assert state["binding"] == old_binding
            for patch in ({"host": "127.0.0.2"}, {"port": next_port}):
                result = await client.ok("PATCH", "/api/config", {"webui": patch})
                assert result["restart_required"] and result["binding"] == old_binding
                assert plugin.webui.runner.addresses[0] == original
            result = await client.ok("PATCH", "/api/config", {"llm_tool_enabled": False})
            assert not result["restart_required"] and result["binding"] == old_binding
        finally:
            await plugin.terminate()

        await plugin.initialize()
        try:
            assert plugin.webui.runner.addresses[0] == ("127.0.0.2", next_port)
            response, _ = await client.send("GET", "/api/state")
            assert response.status == 401
            response, state = await client.login()
            assert response.status == 200 and state["binding"] == state["config"]["webui"]
        finally:
            await plugin.terminate()

    asyncio.run(scenario())


def test_engine_test_shares_dispatch_and_only_returns_summary(plugin):
    module = importlib.import_module(PLUGIN + ".imgsearch.engines")
    calls = []

    class FixtureEngine:
        id = "fixture"
        name = "测试引擎"

        async def search(self, image, client, credentials, options=None):
            calls.append((image, credentials))
            if len(calls) == 2:
                raise module.EngineError(module.EngineFailure.CAPTCHA)
            if len(calls) == 3:
                return []
            return [module.SearchHit(
                "private-title", "https://private.example/result",
                thumbnail="https://private.example/thumbnail", verified_source=True,
            )]

    plugin.engines.register(FixtureEngine)
    plugin.config["credentials"]["fixture"] = {"cookie": "private-token"}

    async def scenario():
        client = ApiClient(plugin.webui)
        response, _ = await client.send("POST", "/api/engines/fixture/test", image_bytes())
        assert response.status == 401 and not calls
        assert (await client.login())[0].status == 200
        data = image_bytes()
        first = await client.ok("POST", "/api/engines/fixture/test", data)
        assert first["status"] == "success"
        assert set(first) == {"status", "elapsed_ms", "summary"}
        assert type(first["elapsed_ms"]) is int and first["elapsed_ms"] >= 0
        assert "private" not in json.dumps(first)
        assert calls[0][0].content == data and calls[0][0].media_type == "image/png"
        assert calls[0][1] == {"cookie": "private-token"}
        blocked = await client.ok("POST", "/api/engines/fixture/test", data)
        assert blocked["status"] == "failure" and blocked["summary"] == module.EngineFailure.CAPTCHA.value
        empty = await client.ok("POST", "/api/engines/fixture/test", data)
        assert empty["status"] == "success" and "未找到匹配" in empty["summary"]
        broken = await client.ok("POST", "/api/engines/fixture/test", b"broken")
        assert broken["status"] == "failure" and "解码" in broken["summary"]
        assert len(calls) == 3

    asyncio.run(scenario())


def test_serpapi_url_test_and_write_only_key(plugin, monkeypatch):
    url = "https://public.example/image.png"
    key = "fixture-private-serpapi-key"
    calls = []
    client_class = httpx.AsyncClient

    def mock(request):
        calls.append(request)
        assert request.url.host == "serpapi.com"
        assert request.url.params["image_url"] == url and request.url.params["api_key"] == key
        return httpx.Response(200, json={
            "image_results": [{"title": "private-title", "link": "https://private.example/result"}],
        })

    monkeypatch.setattr(httpx, "AsyncClient", lambda **options: client_class(
        transport=httpx.MockTransport(mock), **options
    ))

    async def scenario():
        client = ApiClient(plugin.webui)
        path = "/api/engines/serpapi"
        body = {"image_url": url}
        assert (await client.send("POST", path + "/test", body))[0].status == 401
        _, state = await client.login()
        engine = engine_state(state, "serpapi")
        assert engine["requires_image_url"] and engine["credential_state"] == "missing"
        assert not engine_state(state, "iqdb")["requires_image_url"]
        assert all(row["id"] != "google_lens" for row in state["engines"])
        state = await client.ok("PATCH", path, {"credentials": {"api_key": key}})
        assert engine_state(state, "serpapi")["credential_state"] == "ready"
        assert key not in json.dumps(state)
        assert (await client.send("POST", path + "/test", image_bytes()))[0].status == 415
        assert calls == []
        result = await client.ok("POST", path + "/test", body)
        assert result["status"] == "success" and len(calls) == 1
        assert set(result) == {"status", "elapsed_ms", "summary"}
        assert all(value not in json.dumps(result) for value in ("private-title", url, key))

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("stored", "initial_threshold"),
    [
        pytest.param({"image_similarity_threshold": 0.81}, 0.81, id="legacy-only"),
        pytest.param({"identity_threshold": 0.92}, 0.92, id="current-only"),
        pytest.param({"image_similarity_threshold": 0.81, "identity_threshold": 0.90}, 0.90, id="both"),
    ],
)
def test_t10_saved_identity_threshold_is_used_by_next_search(
    stored, initial_threshold, runtime, tmp_path, monkeypatch, adapters,
):
    from unittest.mock import AsyncMock
    from astrbot.api import AstrBotConfig
    from astrbot.api.message_components import Image as AttachmentImage

    loaded, _ = runtime
    path = tmp_path / "migration.json"
    path.write_text(json.dumps({**stored, "webui": {"initial_password": PASSWORD}}), encoding="utf-8")
    config = AstrBotConfig(config_path=str(path), schema=loaded.config.schema)
    instance = type(loaded)(loaded.context, config)
    module = importlib.import_module(PLUGIN + ".main")
    observed = AsyncMock(wraps=module.verified_image)
    monkeypatch.setattr(module, "verified_image", observed)
    monkeypatch.setattr(module, "reference_embedding", AsyncMock(return_value=None))
    monkeypatch.setattr(module, "search_engines", AsyncMock(return_value=[]))
    monkeypatch.setattr(module, "send_results", AsyncMock())

    async def search_uses(value):
        event = adapters("搜图 saucenao", AttachmentImage.fromBytes(image_bytes()))
        await instance.on_image_search_message(event)
        assert observed.await_args.args[2] == value

    async def scenario():
        await instance.initialize()
        await search_uses(initial_threshold)
        assert saved(instance)["identity_threshold"] == initial_threshold

        client = ApiClient(instance.webui)
        _, state = await client.login()
        # 使用被测版本所发布的表单字段，基线可复现写入旧字段后实际搜图取值未变。
        field = "identity_threshold" if "identity_threshold" in state["config"] else "image_similarity_threshold"
        state = await client.ok("PATCH", "/api/config", {field: 0.88})
        assert state["config"][field] == 0.88
        await search_uses(0.88)
        assert field == "identity_threshold"
        assert saved(instance)["identity_threshold"] == 0.88

    asyncio.run(scenario())
