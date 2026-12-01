"""P15 双后端视觉判定与实际交付回归。"""

import asyncio
from importlib import import_module
from math import sqrt

import pytest

from test_verify_and_present import ENGINES_MOD, VERIFY_MOD, _StubEngine, _make_png


class StubBackend:
    def __init__(self, name, candidate, full, *, multi=None):
        self.name = name
        self.full = full
        self.candidate = candidate
        self.candidate_crops = set()
        self.multi = multi

    async def embed_batch(self, images):
        if self.full is None:
            raise TimeoutError("backend unavailable")
        rows = []
        for image in images:
            if image == self.candidate:
                score = self.full
            elif image in self.candidate_crops:
                score = self.full if self.multi is None else self.multi
            else:
                score = 1.0
            rows.append([score, sqrt(max(0, 1 - score ** 2))])
        return rows


def setup_verifier(verify, api_score, local_score, *, local_multi=None):
    query, candidate = _make_png("query"), _make_png("other")

    async def fetch(_url):
        return candidate

    api = StubBackend("api:stub", candidate, api_score)
    local = StubBackend("local", candidate, local_score, multi=local_multi)
    api.candidate_crops = local.candidate_crops = set(verify._three_views(candidate)[1:])
    config = verify.VerifyConfig(api_confirmed=0.67, api_gray=0.58, local_confirmed=0.88, local_gray=0.78)
    verifier = verify.CandidateVerifier(
        config, verify.ImageFetcher(fetch_fn=fetch), query, api_backend=api, local_backend=local,
    )
    return verifier, query, api, local


@pytest.mark.parametrize(("api", "local", "local_multi", "state", "participants", "tier"), [
    (0.90, 0.83, None, "gray", ("api:stub", "local"), "multi"),
    (0.90, 0.64, None, "no", ("api:stub", "local"), "full"),
    (None, 0.95, None, "confirmed", ("local",), "full"),
    (0.90, 0.95, None, "confirmed", ("api:stub", "local"), "full"),
    (0.90, None, None, "confirmed", ("api:stub",), "full"),
    (0.90, 0.83, 0.91, "confirmed", ("api:stub", "local"), "full"),
    (None, None, None, "unverifiable", (), "none"),
])
def test_p15_combines_only_actual_visual_votes(runtime, caplog, api, local, local_multi, state, participants, tier):
    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)
    verifier, _, _, _ = setup_verifier(verify, api, local, local_multi=local_multi)
    with caplog.at_level("INFO"):
        hit, = asyncio.run(verifier.verify_hits("example", [
            engines.SearchHit("候选", "", thumbnail="https://thumb.invalid/test", verified_source=True)
        ]))

    assert (hit.verify_status, engines.is_confirmed(hit)) == (state, state == "confirmed")
    assert hit.verify_backends == participants
    assert hit.verify_tier == tier
    if local_multi is not None:
        assert "local:confirmed:multi:" in caplog.text
    assert f"participants={','.join(participants) or 'none'}" in caplog.text


def test_p15_unanswered_second_backend_cannot_trigger_early_delivery(runtime):
    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)

    async def scenario():
        verifier, query, api, local = setup_verifier(verify, 0.90, 0.95)
        local_started = asyncio.Event()
        api_scored_candidate = asyncio.Event()
        embed = api.embed_batch

        async def signal_candidate(images):
            result = await embed(images)
            if api.candidate in images:
                api_scored_candidate.set()
            return result

        async def wait_for_budget(_images):
            local_started.set()
            await asyncio.Event().wait()

        api.embed_batch = signal_candidate
        local.embed_batch = wait_for_budget

        async def quick(_image):
            return [engines.SearchHit("候选", "", thumbnail="https://thumb.invalid/test")]

        async def longer(_image):
            await api_scored_candidate.wait()
            await asyncio.sleep(0.05)
            return []

        results = await engines.search_engines(
            [_StubEngine("quick", "quick", quick), _StubEngine("longer", "longer", longer)],
            engines.SearchImage(query, "image/png", "query.png"), proxy=None, credentials={},
            verifier=verifier, soft_deadline=0.02, timeout=0.25,
        )
        candidate, completed = results
        assert not completed.unfinished
        assert local_started.is_set()
        assert candidate.hits[0].verify_status == "gray"
        assert candidate.hits[0].verify_backends == ("api:stub",)
        assert "等待另一核验后端" in candidate.hits[0].match_basis

    asyncio.run(scenario())
