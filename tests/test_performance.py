"""搜图开销、缓存生命周期和候选下载边界的离线回归。"""

import asyncio
import sys
from types import SimpleNamespace
from typing import get_type_hints
from unittest.mock import AsyncMock

import numpy as np
import pytest

from test_core import MODULE, adapters, fake_engines, plugin, sample  # noqa: F401
from test_verify_and_present import ENGINES_MOD, VERIFY_MOD, _make_png
from importlib import import_module


def test_t19_qq_uses_shared_candidate_fetcher(adapters, fake_engines, monkeypatch, plugin):
    from astrbot.api.message_components import Image

    main = import_module(MODULE)
    delivery = AsyncMock()
    monkeypatch.setattr(main, "send_results", delivery)
    asyncio.run(plugin.on_image_search_message(adapters("搜图 alpha", Image.fromBytes(sample()))))
    delivery.assert_awaited_once()
    options = delivery.await_args.kwargs
    assert isinstance(options["image_fetcher"], import_module(VERIFY_MOD).ImageFetcher)
    assert "fetch_image" not in options


def test_t19_reference_tasks_are_typed_as_optional_vectors(runtime):
    main = import_module(MODULE)
    pending_hints = get_type_hints(main.PendingImage)
    search_hints = get_type_hints(main.ImgSearchPlugin._search)
    assert (pending_hints["reference"], search_hints["reference"]) == (
        asyncio.Task[list[float] | None],
        asyncio.Task[list[float] | None] | None,
    )


def test_t16_reuses_onnx_across_selection_path_changes_and_unload(runtime, adapters, tmp_path, monkeypatch):
    from astrbot.api.message_components import Image

    loaded, _ = runtime
    main = import_module(MODULE)
    model_a = tmp_path / "a.onnx"
    model_b = tmp_path / "b.onnx"
    model_a.touch()
    model_b.touch()
    instance = type(loaded)(loaded.context, {"verify_local_model_path": str(model_a)})
    constructions = []

    class Session:
        def __init__(self, path, **kwargs):
            constructions.append(path)
            self.vector = [1.0, 0.0] if path == str(model_a) else [0.0, 1.0]

        def get_inputs(self):
            return [SimpleNamespace(name="pixels")]

        def run(self, _outputs, inputs):
            return [np.tile(self.vector, (len(inputs["pixels"]), 1))]

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=Session))
    monkeypatch.setattr(main, "search_engines", AsyncMock(return_value=[]))
    monkeypatch.setattr(main, "send_results", AsyncMock())

    async def scenario():
        await instance.on_image_search_message(adapters("搜图", Image.fromBytes(sample())))
        await instance.on_image_search_message(adapters("TraceMoe"))
        print(f"T16 two_step_session_constructions={len(constructions)}")
        assert constructions == [str(model_a)]

        # 等待选引擎时切换模型，参考图和待搜图要使用同一新模型。
        await instance.on_image_search_message(adapters("搜图", Image.fromBytes(sample())))
        instance.config["verify_local_model_path"] = str(model_b)
        await instance.on_image_search_message(adapters("TraceMoe"))
        assert constructions == [str(model_a), str(model_b)]
        assert main.send_results.await_count == 2
        await instance.terminate()
        await instance.on_image_search_message(adapters("搜图 TraceMoe", Image.fromBytes(sample())))
        assert constructions == [str(model_a), str(model_b), str(model_b)]

    asyncio.run(scenario())


def test_t16_onnx_can_retry_after_a_failed_load(runtime, tmp_path, monkeypatch):
    verify = import_module(VERIFY_MOD)
    path = tmp_path / "late.onnx"
    now = [1.0]
    constructions = []

    class Session:
        def __init__(self, path, **kwargs):
            constructions.append(path)

        def get_inputs(self):
            return [SimpleNamespace(name="pixels")]

        def run(self, _outputs, inputs):
            return [np.tile([1.0, 0.0], (len(inputs["pixels"]), 1))]

    monkeypatch.setitem(sys.modules, "onnxruntime", SimpleNamespace(InferenceSession=Session))
    monkeypatch.setattr(verify, "monotonic", lambda: now[0])
    backend = verify.LocalDINOv2Backend(str(path))

    async def scenario():
        with pytest.raises(RuntimeError, match="local_model_unavailable"):
            await backend.embed_batch([sample()])
        path.touch()
        now[0] += 2
        jobs = await asyncio.gather(*(backend.embed_batch([sample()]) for _ in range(2)))
        assert jobs == [[[1.0, 0.0]]] * 2
        assert constructions == [str(path)]

    asyncio.run(scenario())


def test_t16_gray_refinement_embeds_only_crops_and_keeps_score(runtime):
    verify = import_module(VERIFY_MOD)
    engines = import_module(ENGINES_MOD)
    query, candidate = _make_png("query"), _make_png("other")
    query_views = verify._three_views(query)
    candidate_views = verify._three_views(candidate)
    vector_map = {
        query_views[0]: [1.0, 0.0], candidate_views[0]: [0.6, 0.8],
        query_views[1]: [0.0, 1.0], candidate_views[1]: [0.28, 0.96],
        query_views[2]: [-1.0, 0.0], candidate_views[2]: [1.0, 0.0],
    }
    calls = []

    class Backend:
        name = "fixture"

        async def embed_batch(self, values):
            calls.append(values)
            return [vector_map[value] for value in values]

    async def fetch(_url):
        return candidate

    verifier = verify.CandidateVerifier(
        verify.VerifyConfig(), verify.ImageFetcher(fetch_fn=fetch), query, api_backend=Backend(),
    )
    hit, = asyncio.run(verifier.verify_hits("alpha", [
        engines.SearchHit("候选", "", thumbnail="https://thumb.invalid/a"),
    ]))
    # 中心 50% 和查询全图相同，full×crop 交叉比较仍须保留。
    assert (hit.verify_status, hit.verify_tier, hit.verify_score) == ("confirmed", "multi", 1.0)
    print(f"T16 gray_embedding_items={sum(map(len, calls))}")
    assert calls == [[query], [candidate], query_views[1:], candidate_views[1:]]


def test_t17_split_turn_chooses_latest_arrival_not_latest_download(
    plugin, adapters, fake_engines, monkeypatch,
):
    from dataclasses import replace
    from astrbot.api.message_components import File

    first, second = sample(), sample(size=(16, 16))

    async def scenario():
        older_started = asyncio.Event()
        finish_older = asyncio.Event()

        async def resolve(_event, attachment):
            if attachment.reference.endswith("older.png"):
                older_started.set()
                await finish_older.wait()
                data = first
            else:
                data = second
            return replace(attachment, content=data, reference_content=data)

        monkeypatch.setattr(plugin, "_resolve_attachment", resolve)
        older = adapters("", File(name="older.png", url="https://qq.invalid/older.png"))
        newer = adapters("", File(name="newer.png", url="https://qq.invalid/newer.png"))
        task = asyncio.create_task(plugin.observe_image_context(older))
        await older_started.wait()
        await plugin.observe_image_context(newer)
        finish_older.set()
        await task
        await plugin.on_image_search_message(adapters("用 alpha 查这张图的出处"))
        assert fake_engines[1] == [("alpha", second)]

    asyncio.run(scenario())


def test_t17_global_snapshot_budget_accounts_for_shared_and_independent_bytes(runtime, monkeypatch):
    context = import_module(MODULE.rsplit(".", 1)[0] + ".imgsearch.context")
    images = import_module(MODULE.rsplit(".", 1)[0] + ".imgsearch.images")
    monkeypatch.setattr(context, "MAX_CONTEXT_FILE_BYTES", 7, raising=False)
    store = context.ImageContext()

    def record(origin, sender, attachment, now, **limits):
        limits = {"max_images": 20, "ttl_seconds": 0, "max_sessions": 2, **limits}
        store.record(origin, sender, attachment, now=now, **limits)

    shared = b"aaa"
    record("g1", "100", images.Attachment("one", "one", shared, True, shared), 1)
    record("g2", "101", images.Attachment("url", "url"), 2)
    record("g2", "100", images.Attachment("two", "other", b"bbb", True, b"ccc"), 3)
    assert store.latest("g1", "100", now=4, ttl_seconds=0) is None
    assert store.latest("g2", "101", now=4, ttl_seconds=0).attachment.reference == "url"
    assert store.latest("g2", "100", now=4, ttl_seconds=0).attachment.reference == "two"
    assert store.cached_bytes == 6
    assert store.latest("g2", "100", now=5, ttl_seconds=1) is None
    assert store.cached_bytes == 0
    record("g1", "100", images.Attachment("one", "one", shared, True, shared), 6)
    assert store.cached_bytes == 3
    store.clear()
    assert store.cached_bytes == 0


@pytest.mark.parametrize("case", [
    "public-cdn", "blocked-literal", "blocked-dns", "blocked-redirect",
    "blocked-og", "proxy", "proxy-blocked-target", "qq-input", "cdn-cookie",
])
def test_t18_candidate_network_boundary_isolated_from_qq_input(runtime, monkeypatch, case, caplog):
    import httpx

    verify = import_module(VERIFY_MOD)
    images = import_module(MODULE.rsplit(".", 1)[0] + ".imgsearch.images")
    public_ip = "1.1.1.1"  # 只进入 MockTransport，不建立真实连接。
    proxy = "http://127.0.0.1:8888" if case.startswith("proxy") else None
    image = sample()
    requested = []
    clients = []
    dns_calls = []

    async def dns(host, port, **kwargs):
        dns_calls.append(host)
        address = "10.0.0.8" if host == "private.invalid" else public_ip
        return [(2, 1, 6, "", (address, port))]

    def respond(request):
        host = request.headers["host"]
        requested.append((host, request.url.host, request.extensions.get("sni_hostname")))
        if request.url.path == "/redirect":
            target = "https://cdn.invalid/picture.png" if case == "public-cdn" else "http://127.0.0.1/local.png"
            return httpx.Response(302, headers={"Location": target})
        if request.url.path == "/cookie-redirect":
            return httpx.Response(302, headers={"Location": "/cookie.png", "Set-Cookie": "fixture=1; Path=/"})
        if request.url.path == "/cookie.png":
            assert request.headers.get("cookie") == "fixture=1"
        if request.url.path == "/page":
            return httpx.Response(200, headers={"Content-Type": "text/html"}, text=(
                '<meta property="og:image" content="https://private.invalid/inside.png">'
            ))
        return httpx.Response(200, headers={"Content-Type": "image/png"}, content=image)

    original = httpx.AsyncClient
    transport = httpx.MockTransport(respond)

    def client(**kwargs):
        clients.append(kwargs.pop("proxy", None))
        return original(transport=transport, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)

    async def scenario():
        monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", dns)
        fetcher = verify.ImageFetcher(proxy=proxy)
        if case in {"public-cdn", "blocked-redirect"}:
            data = await fetcher.fetch_image("https://source.invalid/redirect")
        elif case == "blocked-og":
            data = await fetcher.fetch_og_image("https://source.invalid/page")
        elif case == "blocked-dns":
            data = await fetcher.fetch_image("https://private.invalid/inside.png")
        elif case == "cdn-cookie":
            data = await fetcher.fetch_image("https://source.invalid/cookie-redirect")
        elif case == "proxy":
            data = await fetcher.fetch_image("https://source.invalid/image.png")
        elif case == "qq-input":
            data = await images._read_image("http://127.0.0.1/qq-image.png")
        else:
            data = await fetcher.fetch_image("http://127.0.0.1/local.png")

        if case == "public-cdn":
            assert data == image
            assert requested == [("source.invalid", public_ip, "source.invalid"), ("cdn.invalid", public_ip, "cdn.invalid")]
            assert dns_calls == ["source.invalid", "cdn.invalid"]
        elif case == "cdn-cookie":
            assert data == image and len(requested) == 2
        elif case in {"proxy", "qq-input"}:
            assert data == image and len(requested) == 1
            assert clients == [proxy] and dns_calls == []
        else:
            assert data is None
            assert [host for host, *_ in requested] == (
                ["source.invalid"] if case in {"blocked-redirect", "blocked-og"} else []
            )
            assert "stage=candidate_destination" in caplog.text
            assert "127.0.0.1" not in caplog.text and "private.invalid" not in caplog.text

    with caplog.at_level("INFO"):
        asyncio.run(scenario())
