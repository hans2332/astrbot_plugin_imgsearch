"""结果呈现与确定性触发的离线回归。"""

import asyncio
from importlib import import_module
from types import SimpleNamespace

import pytest

from test_core import adapters, node_texts  # noqa: F401
from test_verify_and_present import DELIVERY_MOD, ENGINES_MOD


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (("empty", "empty"), "已查完全部引擎，没有找到这张图"),
        (("empty", "error"), "已完成搜索的引擎暂无确认匹配，另有 1 个引擎未给出可用结果。"),
        (("empty", "unfinished"), "已完成搜索的引擎暂无确认匹配，另有 1 个引擎未给出可用结果。"),
        (("error", "unfinished"), "本轮未能完成搜索。"),
        (("unverifiable",), "已查完全部引擎，没有找到这张图\n部分候选未能完成图像核验。"),
        (
            ("unverifiable", "error", "unfinished"),
            "已完成搜索的引擎暂无确认匹配，另有 2 个引擎未给出可用结果。\n部分候选未能完成图像核验。",
        ),
    ],
    ids=["empty", "error", "unfinished", "all-failed", "unverifiable", "partial-unverifiable"],
)
def test_t11_qq_summary_reports_search_coverage(runtime, adapters, states, expected):
    engines = import_module(ENGINES_MOD)
    delivery = import_module(DELIVERY_MOD)
    results = []
    for index, state in enumerate(states):
        engine = SimpleNamespace(id=f"engine-{index}", name=f"引擎 {index}")
        params = {
            "empty": {},
            "error": {"error": "搜索超时"},
            "unfinished": {"unfinished": True},
            "unverifiable": {"hits": (engines.SearchHit("候选", "", verify_status="unverifiable"),)},
        }[state]
        results.append(engines.EngineResult(engine, **params))
    event = adapters("搜图")
    asyncio.run(delivery.send_results(event, results))
    summary, *nodes = node_texts(event)
    assert summary == expected
    for result, state in zip(results, states):
        node = next(node for node in nodes if node.startswith(result.engine.name + "\n"))
        assert {
            "empty": "无匹配",
            "error": "失败：搜索超时",
            "unfinished": "本轮未完成（达到搜索截止时间）",
            "unverifiable": "匹配：未能核验",
        }[state] in node
