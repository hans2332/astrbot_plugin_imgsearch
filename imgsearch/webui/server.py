"""独立 WebUI 服务和受会话保护的管理接口。"""

import asyncio
import json
import time
from pathlib import Path

from aiohttp import web
from astrbot.api import AstrBotConfig, logger

from ..engines import EngineRegistry, SearchImage, search_engines
from ..images import MAX_IMAGE_BYTES, ImageError, inspect_image
from .auth import COOKIE, SESSION_AGE, LoginState, hash_password, password_matches
from .settings import ConfigError, engine_patch, global_patch, public_state

STATIC = Path(__file__).with_name("static")
LOGIN_PATH = "/api/login"
COOKIE_PATH = "/api"
REQUEST_HEADER = "X-Imgsearch-Request"
MAX_JSON_BYTES = 64 * 1024
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; "
    "object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, retry_after: int = 0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


async def json_body(request: web.Request) -> dict:
    if request.content_type != "application/json":
        raise ApiError("请提交 JSON 请求。", 415)
    if request.content_length is not None and request.content_length > MAX_JSON_BYTES:
        raise ApiError("配置请求内容过大。", 413)
    raw = await request.read()
    if len(raw) > MAX_JSON_BYTES:
        raise ApiError("配置请求内容过大。", 413)
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        raise ApiError("请求内容不是有效的 JSON。") from None
    if not isinstance(value, dict):
        raise ApiError("请求内容应为 JSON 对象。")
    return value


class WebUI:
    def __init__(self, config: AstrBotConfig, engines: EngineRegistry):
        self.config = config
        self.engines = engines
        self.auth = LoginState()
        self.runner: web.AppRunner | None = None
        self.binding: tuple[str, int] | None = None

    def _password(self) -> str:
        return self.config.get("webui", {}).get("initial_password", "")

    def _state(self) -> dict:
        return public_state(self.config, self.engines, self.binding)

    async def start(self) -> None:
        if self.runner is not None:
            return
        options = self.config.get("webui", {})
        if not options.get("enabled", False):
            return
        password = self._password()
        if not isinstance(password, str) or not password.strip():
            logger.warning("WebUI 未启动，请先在 AstrBot 插件配置中设置 WebUI 初始访问密码")
            return

        host, port = options.get("host", "127.0.0.1"), options.get("port", 8765)
        runner = web.AppRunner(self.application(), access_log=None, shutdown_timeout=5)
        try:
            await runner.setup()
            await web.TCPSite(runner, host, port).start()
        except (OSError, ValueError, TypeError) as exc:
            await runner.cleanup()
            logger.warning("WebUI 监听启动失败（%s），请检查监听地址和端口", type(exc).__name__)
            return
        self.runner = runner
        self.binding = (host, port or runner.addresses[0][1])
        logger.info("WebUI 已启动，监听 %s 端口 %s", *self.binding)

    async def stop(self) -> None:
        if self.runner is not None:
            runner, self.runner = self.runner, None
            await runner.cleanup()
        self.binding = None
        self.auth = LoginState()

    def application(self) -> web.Application:
        app = web.Application(middlewares=[self._guard], client_max_size=MAX_IMAGE_BYTES + 1)
        app.on_response_prepare.append(self._add_headers)
        app.router.add_get("/", self._index)
        for name in ("styles.css", "app.js"):
            app.router.add_get(f"/{name}", self._asset)
        app.router.add_post(LOGIN_PATH, self._login)
        app.router.add_post("/api/logout", self._logout)
        app.router.add_get("/api/state", self._get_state)
        app.router.add_patch("/api/config", self._save_global)
        app.router.add_patch("/api/engines/{engine_id}", self._save_engine)
        app.router.add_post("/api/engines/{engine_id}/test", self._test_engine)
        app.router.add_post("/api/password", self._change_password)
        return app

    @staticmethod
    async def _add_headers(request: web.Request, response: web.StreamResponse) -> None:
        response.headers.update(SECURITY_HEADERS)

    @web.middleware
    async def _guard(self, request: web.Request, handler):
        try:
            if request.path.startswith("/api/"):
                if request.method not in {"GET", "HEAD"} and request.headers.get(REQUEST_HEADER) != "1":
                    raise ApiError("请求来自不受信任的页面。", 403)
                login = request.path == LOGIN_PATH and request.method == "POST"
                if not login and not self.auth.valid(request.cookies.get(COOKIE, "")):
                    raise ApiError("会话已失效，请重新登录。", 401)
            return await handler(request)
        except ConfigError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except ApiError as exc:
            payload = {"error": str(exc)}
            headers = {}
            if exc.retry_after:
                payload["retry_after"] = exc.retry_after
                headers["Retry-After"] = str(exc.retry_after)
            return web.json_response(payload, status=exc.status, headers=headers)

    @staticmethod
    async def _index(request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / "index.html")

    @staticmethod
    async def _asset(request: web.Request) -> web.FileResponse:
        return web.FileResponse(STATIC / request.path.removeprefix("/"))

    @staticmethod
    def _set_cookie(response: web.Response, request: web.Request, token: str, age: int) -> None:
        response.set_cookie(
            COOKIE, token, path=COOKIE_PATH, httponly=True, samesite="Strict",
            secure=request.secure, max_age=age,
        )

    def _set_session(self, response: web.Response, request: web.Request) -> None:
        self._set_cookie(response, request, self.auth.issue(request.remote or ""), SESSION_AGE)

    async def _authenticate(self, supplied: str, address: str) -> None:
        if cooldown := self.auth.wait(address):
            raise ApiError("尝试次数过多，请稍后再试。", 429, cooldown)
        stored = self._password()
        try:
            valid = stored and await asyncio.to_thread(password_matches, supplied, stored)
        except UnicodeError:
            valid = False
        if valid and stored == self._password():
            return
        if cooldown := self.auth.failure(address):
            raise ApiError("尝试次数过多，请稍后再试。", 429, cooldown)
        raise ApiError("密码不正确。", 401)

    async def _login(self, request: web.Request) -> web.Response:
        payload = await json_body(request)
        password = payload.get("password")
        if not isinstance(password, str):
            raise ApiError("请输入管理密码。")
        async with self.auth.lock:
            await self._authenticate(password, request.remote or "")
            self.auth.sessions.pop(request.cookies.get(COOKIE, ""), None)
            response = web.json_response(self._state())
            self._set_session(response, request)
            return response

    async def _logout(self, request: web.Request) -> web.Response:
        self.auth.sessions.pop(request.cookies.get(COOKIE, ""), None)
        response = web.json_response({})
        self._set_cookie(response, request, "", 0)
        return response

    async def _get_state(self, request: web.Request) -> web.Response:
        return web.json_response(self._state())

    def _persist(self, patch: dict) -> None:
        changes = {key: value for key, value in patch.items() if self.config.get(key) != value}
        if not changes:
            return
        previous = {key: self.config[key] for key in changes if key in self.config}
        try:
            # AstrBot 原子替换配置文件。保持同步，避免搜图读到尚未持久化的值。
            self.config.save_config(changes)
        except (OSError, ValueError, TypeError) as exc:
            for key in changes:
                if key in previous:
                    self.config[key] = previous[key]
                else:
                    self.config.pop(key, None)
            logger.warning("WebUI 配置保存失败（%s）", type(exc).__name__)
            raise ApiError("配置保存失败，请检查日志和数据目录权限。", 500) from None

    async def _save_global(self, request: web.Request) -> web.Response:
        payload = await json_body(request)
        patch, restart = global_patch(self.config, self.engines, payload)
        self._persist(patch)
        state = self._state()
        pending = state["binding"] is None or state["binding"] != state["config"]["webui"]
        return web.json_response({**state, "restart_required": restart and pending})

    async def _save_engine(self, request: web.Request) -> web.Response:
        engine_id = request.match_info["engine_id"]
        if self.engines.get(engine_id) is None:
            raise ApiError("未知搜图引擎。", 404)
        patch = engine_patch(self.config, self.engines, engine_id, await json_body(request))
        self._persist(patch)
        return web.json_response(self._state())

    async def _change_password(self, request: web.Request) -> web.Response:
        payload = await json_body(request)
        old, new = payload.get("old_password"), payload.get("new_password")
        if not isinstance(old, str) or not isinstance(new, str) or not new.strip():
            raise ApiError("请输入旧密码和非空的新密码。")
        token = request.cookies.get(COOKIE, "")
        async with self.auth.lock:
            if not self.auth.valid(token):
                raise ApiError("会话已失效，请重新登录。", 401)
            await self._authenticate(old, request.remote or "")
            try:
                stored = await asyncio.to_thread(hash_password, new)
            except UnicodeError:
                raise ApiError("新密码包含无法保存的字符。") from None
            if not self.auth.valid(token):
                raise ApiError("会话已失效，请重新登录。", 401)
            self._persist({"webui": {**self.config["webui"], "initial_password": stored}})
            self.auth.sessions.clear()
            response = web.json_response({})
            self._set_session(response, request)
            return response

    async def _test_engine(self, request: web.Request) -> web.Response:
        engine = self.engines.get(request.match_info["engine_id"])
        if engine is None:
            raise ApiError("未知搜图引擎。", 404)
        start = time.monotonic()
        success = False
        try:
            if getattr(engine, "requires_image_url", False):
                payload = await json_body(request)
                url = payload.get("image_url")
                if not isinstance(url, str) or not url.strip():
                    raise ApiError("请填写可公开访问的测试图片 URL。")
                # URL 由引擎检查并转交 SerpApi，WebUI 不下载该地址。
                image = SearchImage(b"", "", "", image_url=url)
            else:
                content = await request.read()
                image, _ = await inspect_image(content, "测试图片")
        except web.HTTPRequestEntityTooLarge:
            summary = "测试图片不能超过 20 MiB。"
        except ImageError as exc:
            summary = str(exc)
        else:
            result, = await search_engines(
                [engine], image,
                proxy=self.config.get("proxy", "").strip() or None,
                timeout=self.config.get("engine_timeout_seconds", 25),
                credentials=self.config.get("credentials", {}),
                engine_options={
                    "tracemoe": {"cut_borders": bool(self.config.get("tracemoe_cut_borders", True))},
                    "serpapi": {"lens": bool(self.config.get("serpapi_lens_trial", False))},
                },
                image_host=bool(self.config.get("image_host_enabled", True)),
                image_host_key=str(self.config.get("imgbb_api_key", "") or ""),
            )
            success = result.error is None
            summary = result.error or (
                "搜索完成，找到候选。" if result.hits else "搜索完成，未找到匹配。"
            )
        elapsed = round((time.monotonic() - start) * 1000)
        return web.json_response({
            "status": "success" if success else "failure", "elapsed_ms": elapsed, "summary": summary,
        })
