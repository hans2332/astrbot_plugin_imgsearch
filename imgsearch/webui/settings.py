"""WebUI 配置校验及只返回公开字段的投影。"""

import ipaddress
import math
import re
from collections.abc import Mapping
from urllib.parse import urlsplit

import httpx

from ..engines import EngineRegistry, normalize
from .guides import GUIDES, REQUIRED_FIELDS

GLOBAL_KEYS = {
    "trigger_words", "default_engines", "llm_tool_enabled", "session_timeout_seconds",
    "engine_timeout_seconds", "image_similarity_threshold", "proxy", "webui", "imgbb_api_key",
}


class ConfigError(ValueError):
    pass


def fields_for(config: Mapping, engine_id: str) -> dict:
    schema = getattr(config, "schema", None) or {}
    fields = schema.get("credentials", {}).get("items", {}).get(engine_id, {})
    return fields.get("items", {})


def public_state(config: Mapping, registry: EngineRegistry, active_binding: tuple[str, int] | None) -> dict:
    entries = []
    switches = config.get("engine_enabled", {})
    aliases = config.get("engine_aliases", {})
    credentials = config.get("credentials", {})
    for engine in registry.enabled({}):
        configured = credentials.get(engine.id, {})
        definitions = fields_for(config, engine.id)
        flags = {name: bool(configured.get(name)) for name in definitions}
        required = REQUIRED_FIELDS.get(engine.id, ())
        ready = all(flags.get(name, False) for name in required) if required else any(flags.values())
        entries.append({
            "id": engine.id,
            "name": engine.name,
            "enabled": switches.get(engine.id, True),
            "aliases": list(aliases.get(engine.id, [])),
            "requires_image_url": getattr(engine, "requires_image_url", False),
            "credential_state": "ready" if ready else "missing" if definitions else "none",
            "fields": [
                {"key": key, "label": info.get("description", key), "configured": flags[key]}
                for key, info in definitions.items()
            ],
            "guide": GUIDES.get(engine.id),
        })

    webui = config.get("webui", {})
    values = {
        "trigger_words": list(config.get("trigger_words", ["以图搜图", "搜图"])),
        "default_engines": list(config.get("default_engines", ["saucenao", "tracemoe", "iqdb"])),
        "llm_tool_enabled": config.get("llm_tool_enabled", True),
        "session_timeout_seconds": config.get("session_timeout_seconds", 120),
        "engine_timeout_seconds": config.get("engine_timeout_seconds", 25),
        "image_similarity_threshold": config.get("image_similarity_threshold", 0.9),
        "proxy_set": bool(config.get("proxy")),
        "imgbb_api_key_set": bool(config.get("imgbb_api_key")),
        "webui": {"host": webui.get("host", "127.0.0.1"), "port": webui.get("port", 8765)},
    }
    binding = {"host": active_binding[0], "port": active_binding[1]} if active_binding else None
    return {"config": values, "engines": entries, "binding": binding}


def _check_keys(payload: dict, keys: set[str]) -> None:
    if not isinstance(payload, dict) or not payload.keys() <= keys:
        raise ConfigError("请求包含不支持的字段。")


def _text_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip()
        or any(ord(char) < 32 for char in item) for item in value
    ):
        raise ConfigError(f"{label}应为非空文本组成的列表。")
    items = [item.strip() for item in value]
    if len({normalize(item) for item in items}) != len(items):
        raise ConfigError(f"{label}不能重复。")
    return items


def _int(value: object, label: str, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ConfigError(f"{label}应为 {low} 至 {high} 的整数。")
    return value


def _host(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("请输入有效的监听地址。")
    host = value.strip()
    # aiohttp 接受 IPv6 字面量及主机名，地址字段不含端口或 URL。
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host:
        try:
            ipaddress.IPv6Address(host)
        except ValueError:
            raise ConfigError("请输入有效的 IPv6 监听地址。") from None
    elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", host):
        raise ConfigError("请输入有效的监听地址。")
    return host


def _proxy(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("请输入 HTTP 或 SOCKS5 代理地址。")
    proxy = value.strip()
    if not proxy:
        return ""
    try:
        parts = urlsplit(proxy)
        if (
            parts.scheme not in {"http", "https", "socks5", "socks5h"}
            or not parts.hostname or parts.path not in {"", "/"} or parts.query or parts.fragment
            or any(char.isspace() or ord(char) < 32 for char in proxy)
        ):
            raise ValueError
        httpx.Proxy(proxy)
    except (ValueError, httpx.InvalidURL):
        raise ConfigError("请输入有效的 HTTP 或 SOCKS5 代理地址。") from None
    return proxy


def global_patch(config: Mapping, registry: EngineRegistry, payload: dict) -> tuple[dict, bool]:
    _check_keys(payload, GLOBAL_KEYS)
    patch = {}
    restart = False
    for key, value in payload.items():
        if key == "trigger_words":
            patch[key] = _text_list(value, "触发词")
        elif key == "default_engines":
            engines = _text_list(value, "默认引擎")
            if any(registry.get(engine_id) is None for engine_id in engines):
                raise ConfigError("默认组合中包含未知引擎。")
            patch[key] = engines
        elif key == "llm_tool_enabled":
            if type(value) is not bool:
                raise ConfigError("LLM 工具开关应为布尔值。")
            patch[key] = value
        elif key in {"session_timeout_seconds", "engine_timeout_seconds"}:
            patch[key] = _int(value, "超时时间", 1, 2**31 - 1)
        elif key == "image_similarity_threshold":
            if type(value) not in {int, float} or not 0 <= value <= 1 or not math.isfinite(value):
                raise ConfigError("相似度阈值应为 0 至 1 之间的数值。")
            patch[key] = value
        elif key == "proxy":
            patch[key] = _proxy(value)
        elif key == "imgbb_api_key":
            if not isinstance(value, str) or any(ord(char) < 32 for char in value):
                raise ConfigError("imgbb API key 应为单行文本。")
            patch[key] = value.strip()
        elif key == "webui":
            _check_keys(value, {"host", "port"})
            current = config.get("webui", {})
            updated = dict(current)
            if "host" in value:
                updated["host"] = _host(value["host"])
            if "port" in value:
                updated["port"] = _int(value["port"], "监听端口", 1, 65535)
            restart = any(current.get(field) != updated.get(field) for field in value)
            patch[key] = updated
    return patch, restart


def engine_patch(config: Mapping, registry: EngineRegistry, engine_id: str, payload: dict) -> dict:
    _check_keys(payload, {"enabled", "aliases", "credentials", "clear_credentials"})
    patch = {}
    if "enabled" in payload:
        if type(payload["enabled"]) is not bool:
            raise ConfigError("引擎开关应为布尔值。")
        patch["engine_enabled"] = {**config.get("engine_enabled", {}), engine_id: payload["enabled"]}
    if "aliases" in payload:
        aliases = _text_list(payload["aliases"], "别名")
        current = config.get("engine_aliases", {})
        reserved = set(registry.names({}))
        for other, other_aliases in current.items():
            if other != engine_id:
                reserved.update(normalize(alias) for alias in other_aliases)
        if conflict := next((alias for alias in aliases if normalize(alias) in reserved), ""):
            raise ConfigError(f"别名「{conflict}」与现有引擎名称、ID 或别名冲突。")
        patch["engine_aliases"] = {**current, engine_id: aliases}

    values = payload.get("credentials", {})
    clear = payload.get("clear_credentials", [])
    if "credentials" in payload or "clear_credentials" in payload:
        fields = fields_for(config, engine_id)
        _check_keys(values, set(fields))
        if not isinstance(clear, list) or any(not isinstance(key, str) or key not in fields for key in clear):
            raise ConfigError("请选择此引擎的凭据字段。")
        if set(clear).intersection(values):
            raise ConfigError("同一凭据不能同时保存和清除。")
        credentials = config.get("credentials", {})
        updated = dict(credentials.get(engine_id, {}))
        for key, value in values.items():
            if not isinstance(value, str) or any(ord(char) < 32 for char in value):
                raise ConfigError("凭据应为单行文本。")
            if value.strip():
                updated[key] = value.strip()
        for key in clear:
            updated[key] = ""
        if updated != credentials.get(engine_id, {}):
            patch["credentials"] = {**credentials, engine_id: updated}
    return patch
