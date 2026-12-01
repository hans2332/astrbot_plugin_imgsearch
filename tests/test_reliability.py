"""离线覆盖请求预算、向量核验和展示的失败路径。"""

import asyncio
from importlib import import_module
from time import monotonic
from types import SimpleNamespace

import pytest

from test_verify_and_present import ENGINES_MOD, VERIFY_MOD, _make_png, _StubEngine


def test_t04_engine_budget_includes_verification(runtime, caplog):
    engines = import_module(ENGINES_MOD)

    async def scenario():
        hit = engines.SearchHit("候选", "https://source.invalid/work")

        async def search(_image):
            return [hit]

        async def verify(_engine, hits, **kwargs):
            await asyncio.sleep(0.180)
            return hits

        started = monotonic()
        result, = await engines.search_engines(
            [_StubEngine("fast", "Fast", search)],
            engines.SearchImage(b"image", "image/png", "q.png"),
            proxy=None, timeout=0.060, soft_deadline=0.025, credentials={},
            verifier=SimpleNamespace(verify_hits=verify),
        )
        elapsed_ms = (monotonic() - started) * 1000
        print(f"T04 elapsed_ms={elapsed_ms:.1f}")
        assert elapsed_ms < 150, f"60ms budget, elapsed_ms={elapsed_ms:.1f}"
        assert result.hits[0].title == hit.title
        assert result.hits[0].verify_status == "unverifiable"
        assert result.error is None

    with caplog.at_level("INFO"):
        asyncio.run(scenario())
    assert "final=ok" in caplog.text
    assert "stage=verify_complete" in caplog.text and "outcome=timeout" in caplog.text


@pytest.mark.parametrize("method", ["fetch_image", "fetch_og_image"])
def test_t04_cancel_one_waiter_preserves_shared_download(runtime, method):
    verify = import_module(VERIFY_MOD)

    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        image = _make_png("query")
        calls = []

        async def download(url):
            calls.append(url)
            started.set()
            await release.wait()
            return image

        fetcher = verify.ImageFetcher(fetch_fn=download, fetch_og_fn=download)
        fetch = getattr(fetcher, method)
        url = "https://source.invalid/shared"
        first = asyncio.create_task(fetch(url))
        await started.wait()
        second = asyncio.create_task(fetch(url))
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        release.set()
        assert await second == image, "取消一个等待者不应取消另一引擎的下载"
        assert await fetch(url) == image
        assert calls == [url]

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


@pytest.mark.parametrize("failure", ["request_error", "hard_budget"])
def test_t05_gray_refinement_keeps_full_scores(runtime, failure, caplog):
    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)

    async def scenario():
        query = _make_png("query")
        gray = _make_png("other")
        urls = {"https://thumb.invalid/a": query, "https://thumb.invalid/b": gray}

        async def fetch(url):
            return urls[url]

        class Api:
            name = "fixture-api"

            async def embed_batch(self, images):
                if len(images) == 3:
                    if failure == "hard_budget":
                        await asyncio.sleep(0.3)
                    raise TimeoutError("gray refinement")
                return [[1.0, 0.0] if data == query else [0.6, 0.8] for data in images]

        class Local:
            async def embed_batch(self, images):
                raise RuntimeError("local unavailable")

        async def search(_image):
            return [
                engines.SearchHit("确认", "", thumbnail="https://thumb.invalid/a"),
                engines.SearchHit("灰区", "", thumbnail="https://thumb.invalid/b"),
            ]

        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(), verify.ImageFetcher(fetch_fn=fetch), query,
            api_backend=Api(), local_backend=Local(),
        )
        result, = await engines.search_engines(
            [_StubEngine("fixture", "Fixture", search)], engines.SearchImage(query, "image/png", "q.png"),
            proxy=None, timeout=0.15, credentials={}, verifier=verifier,
        )
        confirmed, gray_hit = result.hits
        assert (confirmed.verify_status, confirmed.verify_score) == ("confirmed", 1.0)
        assert gray_hit.verify_status == "gray"
        assert gray_hit.verify_score == pytest.approx(0.60)
        assert confirmed.verify_backend == gray_hit.verify_backend == "fixture-api"
        assert confirmed.verify_tier == gray_hit.verify_tier == "full"
        assert "多视角复核未完成" in gray_hit.match_basis

    with caplog.at_level("INFO"):
        asyncio.run(scenario())
    assert ("outcome=timeout" if failure == "hard_budget" else "stage=verify_partial") in caplog.text
