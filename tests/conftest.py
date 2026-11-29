"""使用隔离的 AstrBot 数据目录，并阻止测试访问网络。"""

import socket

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
