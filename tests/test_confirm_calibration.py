"""P15 标定默认值与实测分数的离线重放。"""

import asyncio
import json
from importlib import import_module
from pathlib import Path

import pytest

from test_confirm_strict import StubBackend
from test_verify_and_present import ENGINES_MOD, VERIFY_MOD, _make_png

ROOT = Path(__file__).resolve().parents[1]
FIELDS = {
    "verify_api_confirmed_threshold": ("api_confirmed", 0.87),
    "verify_api_gray_threshold": ("api_gray", 0.55),
    "verify_local_confirmed_threshold": ("local_confirmed", 0.87),
    "verify_local_gray_threshold": ("local_gray", 0.65),
}


def test_p15_schema_and_runtime_use_calibrated_thresholds_and_respect_overrides(runtime):
    instance, _ = runtime
    verify = import_module(VERIFY_MOD)
    plugin = type(instance)(instance.context, {})
    schema = json.loads((ROOT / "_conf_schema.json").read_text())

    assert {
        name: (schema[name]["default"], getattr(plugin._verify_config(), field),
               getattr(verify.VerifyConfig(), field))
        for name, (field, _) in FIELDS.items()
    } == {name: (value,) * 3 for name, (_, value) in FIELDS.items()}

    overrides = dict(zip(FIELDS, (0.93, 0.62, 0.91, 0.71), strict=True))
    plugin.config.update(overrides)
    assert {name: getattr(plugin._verify_config(), field) for name, (field, _) in FIELDS.items()} == overrides


@pytest.mark.parametrize(("case", "expected"), [
    ("hard", "gray"),
    ("hard_api_only", "gray"),
    ("incident_api_score", "gray"),
    ("original", "confirmed"),
    ("repost", "confirmed"),
    ("center60", "confirmed"),
])
def test_p15_replays_calibration_scores_with_runtime_defaults(runtime, case, expected):
    instance, _ = runtime
    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)
    query, candidate = _make_png("query"), _make_png("other")
    config = type(instance)(instance.context, {})._verify_config()

    if case == "incident_api_score":
        # 历史误确认的 API 分数，配一个会确认的本地替身，验证 API 确认线。
        pair = {"api": {"full": 0.8620, "multi": 0.8620}, "local": {"full": 0.95, "multi": 0.95}}
    else:
        rows = json.loads((ROOT / "docs/p15-calibration/scores.json").read_text())["pairs"]
        pair = next(row for row in rows if row["left"]["file"].startswith("105417916") and (
            (case.startswith("hard") and row["right"]["file"] == "zerochan-2383821.jpg")
            or (row["class"] == "positive" and row["variant"] == case)
        ))

    def backend(name, available=True):
        model = StubBackend(name, candidate, pair[name]["full"] if available else None, multi=pair[name]["multi"])
        model.candidate_crops = set(verify._three_views(candidate)[1:])
        return model

    async def fetch(_url):
        return candidate

    verifier = verify.CandidateVerifier(
        config, verify.ImageFetcher(fetch_fn=fetch), query, api_backend=backend("api"),
        local_backend=backend("local", available=case != "hard_api_only"),
    )
    hit, = asyncio.run(verifier.verify_hits("calibration", [
        engines.SearchHit(case, "", thumbnail="https://thumb.invalid/replay", verified_source=True)
    ]))
    assert hit.verify_status == expected
    assert engines.is_confirmed(hit) == (expected == "confirmed")
