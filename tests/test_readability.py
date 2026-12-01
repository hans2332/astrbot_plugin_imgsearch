"""结果呈现与确定性触发的离线回归。"""

import asyncio
from importlib import import_module
from types import SimpleNamespace

import pytest

from test_core import adapters, fake_engines, node_texts, plugin, sample  # noqa: F401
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


def test_t12_qq_summary_first_node_and_display_image_agree(runtime, adapters):
    from base64 import b64decode


    engines = import_module(ENGINES_MOD)
    delivery = import_module(DELIVERY_MOD)
    local_image, wrong_image, right_image = (sample(size=(side, side)) for side in (8, 12, 16))
    local = engines.EngineResult(SimpleNamespace(id="local", name="本地否决"), (
        engines.SearchHit("否决作品", "https://local.invalid/post", verify_status="no",
                          verify_score=0.77, verify_backend="local", preview_bytes=local_image),
    ))
    api = engines.EngineResult(SimpleNamespace(id="api", name="API 确认"), (
        engines.SearchHit("同引擎另一候选", "https://api.invalid/wrong", verify_status="no",
                          verify_score=0.64, verify_backend="api:fixture", preview_bytes=wrong_image),
        engines.SearchHit("确认作品", "https://api.invalid/right", verify_status="confirmed",
                          verify_score=0.68, verify_backend="api:fixture", preview_bytes=right_image),
    ))

    event = adapters("搜图")
    asyncio.run(delivery.send_results(event, [local, api]))
    summary, first, second = node_texts(event)
    assert "来源：https://api.invalid/right" in summary
    assert first.startswith("API 确认\n确认作品\nhttps://api.invalid/right")
    assert second.startswith("本地否决\n否决作品\nhttps://local.invalid/post")
    nodes = event.bot.call_action.await_args.kwargs["messages"]
    images = [
        b64decode(node["data"]["content"][1]["data"]["file"].removeprefix("base64://"))
        for node in nodes[1:]
    ]
    assert images == [right_image, local_image]


@pytest.mark.parametrize(("verdict", "api_low", "api_high", "local_score"), [
    ("confirmed", 0.68, 0.80, 0.99),
    ("gray", 0.58, 0.65, 0.85),
])
def test_t12_scores_only_compare_within_the_same_backend_and_verdict(
    runtime, verdict, api_low, api_high, local_score,
):
    engines = import_module(ENGINES_MOD)
    delivery = import_module(DELIVERY_MOD)

    def result(engine_id, backend, score):
        hit = engines.SearchHit(engine_id, f"https://source.invalid/{engine_id}",
                                verify_status=verdict, verify_backend=backend, verify_score=score)
        return engines.EngineResult(SimpleNamespace(id=engine_id, name=engine_id), (hit,))

    lines = delivery.result_lines([
        result("api-low", "api:fixture", api_low),
        result("local", "local", local_score),
        result("api-high", "api:fixture", api_high),
        result("api-tie", "api:fixture", api_high),
    ])
    assert "来源：https://source.invalid/api-high" in lines[0]
    assert [line.splitlines()[0] for line in lines[1:]] == ["api-high", "local", "api-tie", "api-low"]


@pytest.mark.parametrize(("question", "should_search"), [
    pytest.param("这条新闻的消息来源可靠吗", False, id="unrelated-news-source"),
    pytest.param("这句话的出处有人核对吗？", False, id="unrelated-quote-source"),
    pytest.param("这张图出自哪里", True, id="ask-image-origin"),
    pytest.param("求原图画师", True, id="ask-artist"),
    pytest.param("出处？", True, id="short-source"),
    pytest.param("这图谁画的？", True, id="short-artist"),
    pytest.param("用 alpha 查出处", True, id="named-image-engine"),
])
def test_t13_context_source_questions_dont_capture_unrelated_chat(
    plugin, adapters, fake_engines, question, should_search,
):
    from astrbot.api.message_components import Image

    async def scenario():
        data = sample()
        await plugin.observe_image_context(adapters("", Image.fromBytes(data)))
        event = adapters(question)
        accepted = plugin.accepts(event)
        await plugin.on_image_search_message(event)
        assert event.is_stopped() is should_search
        assert accepted is should_search
        calls = fake_engines[1]
        if should_search:
            node_texts(event)
            assert calls == ([("alpha", data)] if "alpha" in question else [("alpha", data), ("beta", data)])
        else:
            assert calls == []
            event.bot.send_group_msg.assert_not_awaited()
            event.bot.call_action.assert_not_awaited()

    asyncio.run(scenario())
