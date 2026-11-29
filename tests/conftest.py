"""使用隔离的 AstrBot 数据目录，并阻止测试访问网络。"""

import asyncio
import logging
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest


@pytest.fixture(scope="session", autouse=True)
def offline_runtime(tmp_path_factory):
    def offline(*args, **kwargs):
        pytest.fail("离线测试尝试访问网络")

    root = tmp_path_factory.mktemp("astrbot")
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("ASTRBOT_ROOT", str(root))
        patch.syspath_prepend(str(root))
        patch.setattr(socket, "getaddrinfo", offline)
        patch.setattr(socket.socket, "connect", offline)
        patch.setattr(socket.socket, "connect_ex", offline)
        yield root


@pytest.fixture(scope="session")
def runtime(offline_runtime):
    from astrbot.api import AstrBotConfig
    from astrbot.api.star import Context
    from astrbot.core.star import star_manager
    from astrbot.core.star.star import star_map

    plugin_name = "astrbot_plugin_imgsearch"
    module_path = f"data.plugins.{plugin_name}.main"
    install_dir = offline_runtime / "data" / "plugins" / plugin_name
    install_dir.parent.mkdir(parents=True, exist_ok=True)
    install_dir.symlink_to(Path(__file__).resolve().parents[1], target_is_directory=True)
    config_dir = offline_runtime / "data" / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    config = AstrBotConfig(config_path=str(config_dir / "test.json"), schema={})
    context = Context(
        event_queue=asyncio.Queue(), config=config, db=None,
        provider_manager=SimpleNamespace(llm_tools=star_manager.llm_tools),
        platform_manager=None, conversation_manager=None, message_history_manager=None,
        persona_manager=None, astrbot_config_mgr=None, knowledge_base_manager=None,
        cron_manager=None,
    )
    manager = star_manager.PluginManager(context, config)
    # 本地依赖已经安装，偏好及指令同步与本插件的装载无关。
    root_handlers = logging.root.handlers[:]
    try:
        with (
            patch.object(star_manager, "sp", SimpleNamespace(global_get=AsyncMock(
                side_effect=lambda key, default: default
            ))),
            patch.object(star_manager, "sync_command_configs", new_callable=AsyncMock),
        ):
            assert asyncio.run(manager.load(specified_dir_name=plugin_name)) == (True, None)
    finally:
        logging.root.handlers[:] = root_handlers
    instance = star_map[module_path].star_cls
    tool = next(tool for tool in context.provider_manager.llm_tools.func_list if tool.name == "multi_engine_image_search")
    return instance, tool
