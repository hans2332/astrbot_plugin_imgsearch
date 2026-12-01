"""离线覆盖请求预算、向量核验和展示的失败路径。"""

import asyncio
from importlib import import_module
from time import monotonic
from types import SimpleNamespace

import pytest

from test_core import adapters, fake_engines, plain_text, plugin, sample  # noqa: F401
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
                if any(image not in {query, gray} for image in images):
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


@pytest.mark.parametrize("case", [
    "count", "duplicate", "missing", "bool_index", "out_of_range",
    "dimension", "nan", "inf", "zero", "non_numeric",
])
def test_t06_api_rejects_invalid_embedding_response(runtime, monkeypatch, case):
    import json
    import httpx

    verify = import_module(VERIFY_MOD)
    rows = [{"index": 0, "embedding": [3, 4]}, {"index": 1, "embedding": [4, 3]}]
    if case == "count":
        rows.pop()
    elif case == "missing":
        rows[1].pop("index")
    elif case in {"duplicate", "bool_index", "out_of_range"}:
        rows[1]["index"] = {"duplicate": 0, "bool_index": True, "out_of_range": 2}[case]
    else:
        rows[1]["embedding"] = {
            "dimension": [1, 0, 0], "nan": [float("nan"), 0],
            "inf": [float("inf"), 0], "zero": [0, 0], "non_numeric": ["1", 0],
        }[case]

    transport = httpx.MockTransport(lambda request: httpx.Response(
        200, content=json.dumps({"output": {"embeddings": rows}}),
    ))
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: client(transport=transport, **opts))
    backend = verify.ApiEmbeddingBackend("fixture", "https://embedding.invalid/api", "")
    image = _make_png("query")
    with pytest.raises(ValueError):
        asyncio.run(backend.embed_batch([image, image]))


def test_t06_api_converts_webp_restores_order_and_rejects_dimension_change(runtime, monkeypatch):
    import base64
    import json
    from io import BytesIO

    import httpx
    from PIL import Image

    verify = import_module(VERIFY_MOD)
    input_image = BytesIO()
    Image.new("RGB", (8, 8), "red").save(input_image, format="WEBP")
    webp = input_image.getvalue()
    sent = []

    def response(request):
        contents = json.loads(request.content)["input"]["contents"]
        sent.extend(item["image"] for item in contents)
        rows = [{"index": 1, "embedding": [0, 4]}, {"index": 0, "embedding": [3, 0]}]
        if len(contents) == 1:
            rows = [{"index": 0, "embedding": [1, 0, 0]}]
        return httpx.Response(200, json={"output": {"embeddings": rows}})

    client = httpx.AsyncClient
    transport = httpx.MockTransport(response)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: client(transport=transport, **opts))
    backend = verify.ApiEmbeddingBackend("fixture", "https://embedding.invalid/api", "")

    async def scenario():
        assert await backend.embed_batch([webp, _make_png("query")]) == [[1.0, 0.0], [0.0, 1.0]]
        mime, b64 = sent[0].split(",", 1)
        assert mime in {"data:image/jpeg;base64", "data:image/png;base64"}
        with Image.open(BytesIO(base64.b64decode(b64))) as converted:
            assert converted.format in {"PNG", "JPEG"}
            assert converted.size == (8, 8)
        with pytest.raises(ValueError):
            await backend.embed_batch([webp])

    asyncio.run(scenario())


def test_t06_dimension_mismatch_uses_fallback_instead_of_zero_score(runtime, monkeypatch):
    import httpx

    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)
    vectors = iter(([1, 0], [1, 0, 0]))
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"output": {"embeddings": [
        {"index": 0, "embedding": next(vectors)},
    ]}}))
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **opts: client(transport=transport, **opts))
    image = _make_png("query")

    async def fetch(url):
        return image

    class Local:
        name = "local-fixture"

        async def embed_batch(self, batch):
            return [[1.0, 0.0] for _ in batch]

    async def scenario():
        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(api_key="fixture", api_url="https://embedding.invalid/api"),
            verify.ImageFetcher(fetch_fn=fetch), image, local_backend=Local(),
        )
        hit, = await verifier.verify_hits("fixture", [
            engines.SearchHit("候选", "", thumbnail="https://thumb.invalid/hit"),
        ])
        assert (hit.verify_status, hit.verify_score, hit.verify_backend) == ("confirmed", 1.0, "local-fixture")

    asyncio.run(scenario())


def test_t07_query_outage_is_shared_only_within_round(runtime):
    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)
    image = _make_png("query")

    async def fetch(url):
        return image

    class Api:
        name = "fixture-api"
        calls = 0
        unavailable = True

        async def embed_batch(self, images):
            self.calls += 1
            if self.unavailable:
                await asyncio.sleep(0.02)
                raise TimeoutError("API is down")
            return [[1.0, 0.0] for _ in images]

    class Local:
        name = "fixture-local"

        async def embed_batch(self, images):
            return [[1.0, 0.0] for _ in images]

    async def scenario():
        api = Api()

        def new_round():
            return verify.CandidateVerifier(
                verify.VerifyConfig(), verify.ImageFetcher(fetch_fn=fetch), image,
                api_backend=api, local_backend=Local(),
            )

        hits = [engines.SearchHit("候选", "", thumbnail="https://thumb.invalid/shared")]
        down = new_round()
        results = await asyncio.gather(*(down.verify_hits(name, hits) for name in ("one", "two", "three")))
        assert api.calls == 1
        assert [rows[0].verify_backend for rows in results] == ["fixture-local"] * 3

        api.unavailable = False
        up = new_round()
        hit, = await up.verify_hits("one", hits)
        assert (api.calls, hit.verify_backend, hit.verify_status) == (3, "fixture-api", "confirmed")

    asyncio.run(scenario())


def test_t07_bad_candidate_does_not_disable_api_for_other_engines(runtime):
    import httpx

    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)
    query = _make_png("query")
    bad = _make_png("other")

    async def fetch(url):
        return bad if url.endswith("bad") else query

    class Api:
        name = "fixture-api"

        async def embed_batch(self, images):
            if bad in images:
                request = httpx.Request("POST", "https://embedding.invalid/api")
                response = httpx.Response(400, request=request)
                response.raise_for_status()
            return [[1.0, 0.0] for _ in images]

    class Local:
        name = "fixture-local"

        async def embed_batch(self, images):
            return [[0.0, 1.0] for _ in images]

    async def scenario():
        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(), verify.ImageFetcher(fetch_fn=fetch), query,
            api_backend=Api(), local_backend=Local(),
        )
        for label, backend in (("bad", "fixture-local"), ("good", "fixture-api")):
            hit, = await verifier.verify_hits(label, [
                engines.SearchHit(label, "", thumbnail=f"https://thumb.invalid/{label}"),
            ])
            assert hit.verify_backend == backend

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["slow_page", "large_image", "failed_download", "text_only"])
def test_t08_display_keeps_thumbnail_and_distinguishes_absence(runtime, adapters, monkeypatch, case):
    from base64 import b64decode

    from test_verify_and_present import DELIVERY_MOD

    engines = import_module(ENGINES_MOD)
    verify = import_module(VERIFY_MOD)
    delivery = import_module(DELIVERY_MOD)
    thumbnail = _make_png("query")
    large = _make_png("other")
    url = "https://source.invalid/work"
    thumb = "https://thumb.invalid/work.png"
    original_wait = asyncio.wait

    async def bounded_wait(tasks, *, timeout, **kwargs):
        return await original_wait(tasks, timeout=min(timeout, 0.035), **kwargs)

    monkeypatch.setattr(delivery.asyncio, "wait", bounded_wait)

    async def fetch(image_url):
        if case != "failed_download" and image_url == thumb:
            return thumbnail
        return None

    async def fetch_page(page):
        if case == "slow_page":
            await asyncio.Future()
        return large if case == "large_image" else None

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fetch, fetch_og_fn=fetch_page)
        if case == "text_only":
            engine = SimpleNamespace(id="animetrace", name="AnimeTrace")
            hit = engines.SearchHit("角色识别", "")
        else:
            engine = SimpleNamespace(id="fixture", name="Fixture")
            hit = engines.SearchHit("候选", url, thumbnail=thumb)
            if case in {"slow_page", "large_image"}:
                assert await fetcher.fetch_verify_image(hit) == thumbnail

        event = adapters("搜图")
        await delivery.send_results(event, [engines.EngineResult(engine, (hit,))], image_fetcher=fetcher)
        nodes = event.bot.call_action.await_args.kwargs["messages"]
        content = nodes[1]["data"]["content"]
        note = content[0]["data"]["text"]
        if case in {"slow_page", "large_image"}:
            assert len(content) == 2, "大图超时时必须交付已缓存的缩略图"
            encoded = content[1]["data"]["file"].removeprefix("base64://")
            assert b64decode(encoded) == (thumbnail if case == "slow_page" else large)
            assert "图片获取失败" not in note
        else:
            assert len(content) == 1
            expected = "引擎未提供展示图" if case == "text_only" else "图片获取失败"
            assert expected in note
            assert ("图片获取失败" in note) == (case == "failed_download")

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


async def _call_tool(runtime, event):
    _, tool = runtime
    return [reply async for reply in tool.handler(event)]


def test_t09_llm_reuses_candidate_read_and_keeps_independent_reference(
    runtime, plugin, adapters, fake_engines, monkeypatch,
):
    from astrbot.api.message_components import Image
    from test_verify_and_present import IMAGES_MOD

    images = import_module(IMAGES_MOD)
    reference = "https://qq.invalid/reference.png"
    candidate = "https://qq.invalid/candidate.png"
    original = sample()
    reencoded = sample(size=(20, 16), format="JPEG")
    reads = []

    async def read(url):
        reads.append(url)
        return {reference: original, candidate: reencoded}[url]

    monkeypatch.setattr(images, "_read_image", read)
    event = adapters("搜图 alpha", Image(file=candidate, url=reference))
    assert asyncio.run(_call_tool(runtime, event)) == [None]
    assert reads.count(reference) == reads.count(candidate) == 1, reads
    assert fake_engines[1] == [("alpha", reencoded)]


@pytest.mark.parametrize("first", ["direct", "tool"])
def test_t09_overlapping_entries_and_delivered_state(
    runtime, plugin, adapters, fake_engines, monkeypatch, first,
):
    from astrbot.api.message_components import Image
    from test_core import MODULE

    main = import_module(MODULE)
    data = sample()
    started = asyncio.Event()
    release = asyncio.Event()
    deliveries = 0

    async def send(*args, **kwargs):
        nonlocal deliveries
        deliveries += 1
        if deliveries == 1:
            started.set()
            await release.wait()

    monkeypatch.setattr(main, "send_results", send)

    def event():
        return adapters("这张图出自哪里 alpha", Image.fromBytes(data))

    async def scenario():
        async def direct():
            duplicate = event()
            await plugin.on_image_search_message(duplicate)
            return [plain_text(duplicate.bot.send_group_msg)]

        async def llm():
            return await _call_tool(runtime, event())

        primary, other = (direct, llm) if first == "direct" else (llm, direct)
        task = asyncio.create_task(primary())
        try:
            await started.wait()
            assert await other() == ["该图正在搜图，请等待搜索结果。"]
            assert deliveries == 1
        finally:
            release.set()
            await task
        assert await llm() == ["该图已由插件直接发送搜索结果，无需重复搜索。"]
        assert fake_engines[1] == [("alpha", data)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


@pytest.mark.parametrize("failure", ["delivery_failure", "cancelled"])
def test_t09_failed_or_cancelled_delivery_allows_retry(
    runtime, plugin, adapters, fake_engines, monkeypatch, failure,
):
    from astrbot.api.message_components import Image
    from test_core import MODULE

    main = import_module(MODULE)
    data = sample()
    started = asyncio.Event()
    deliveries = 0

    async def send(*args, **kwargs):
        nonlocal deliveries
        deliveries += 1
        if deliveries == 1:
            started.set()
            if failure == "cancelled":
                await asyncio.Future()
            raise RuntimeError("fixture send failed")

    monkeypatch.setattr(main, "send_results", send)

    def event():
        return adapters("这张图出自哪里 alpha", Image.fromBytes(data))

    async def scenario():
        task = asyncio.create_task(plugin.on_image_search_message(event()))
        await started.wait()
        if failure == "cancelled":
            task.cancel()
        with pytest.raises(asyncio.CancelledError if failure == "cancelled" else RuntimeError):
            await task
        assert await _call_tool(runtime, event()) == [None]
        assert deliveries == 2
        assert fake_engines[1] == [("alpha", data)] * 2

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_t09_window_starts_at_delivery_and_isolates_sender_session_and_bytes(
    runtime, plugin, adapters, fake_engines, monkeypatch,
):
    from astrbot.api.message_components import Image
    from test_core import MODULE

    main = import_module(MODULE)
    now = 100.0
    monkeypatch.setattr(main, "monotonic", lambda: now)
    data = sample()
    different = sample(size=(12, 12))
    first_delivery = True

    async def send(*args, **kwargs):
        nonlocal now, first_delivery
        if first_delivery:
            now += 40
            first_delivery = False

    monkeypatch.setattr(main, "send_results", send)

    def event(*, image=data, **options):
        return adapters("这张图出自哪里 alpha", Image.fromBytes(image), **options)

    async def scenario():
        nonlocal now
        await plugin.on_image_search_message(event())
        now = 200.0
        assert await _call_tool(runtime, event()) == ["该图已由插件直接发送搜索结果，无需重复搜索。"]
        assert await _call_tool(runtime, event(sender="101")) == [None]
        assert await _call_tool(runtime, event(group="201")) == [None]
        assert await _call_tool(runtime, event(image=different)) == [None]
        now += 0.01
        assert await _call_tool(runtime, event()) == [None]
        assert fake_engines[1] == [("alpha", data)] * 3 + [("alpha", different), ("alpha", data)]

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))
