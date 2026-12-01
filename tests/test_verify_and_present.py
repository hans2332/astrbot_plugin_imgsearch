"""P10：双后端核验、前 K 名候选核验、两段式裁剪、引擎内/间排序、结论三态、同一性校验与总预算测试。"""

import asyncio
import importlib
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
from PIL import Image as PillowImage


PLUGIN = "astrbot_plugin_imgsearch"
ENGINES_MOD = f"data.plugins.{PLUGIN}.imgsearch.engines"
DELIVERY_MOD = f"data.plugins.{PLUGIN}.imgsearch.delivery"
VERIFY_MOD = f"data.plugins.{PLUGIN}.imgsearch.verify"
IMAGES_MOD = f"data.plugins.{PLUGIN}.imgsearch.images"


def _make_png(tag: str) -> bytes:
    img = PillowImage.new("RGB", (40, 40), color=(30, 30, 30))
    if tag == "query":
        for y in range(15, 25):
            for x in range(40):
                img.putpixel((x, y), (240, 10, 10))
    elif tag == "crop_match":
        # 中心像 query，外围不同（模拟裁剪/加边框，全图落灰区、3 视角裁剪命中）
        for y in range(15, 25):
            for x in range(10, 30):
                img.putpixel((x, y), (240, 10, 10))
    else:
        for x in range(15, 25):
            for y in range(40):
                img.putpixel((x, y), (10, 240, 10))
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class _StubEngine:
    def __init__(self, eid: str, name: str, fn, *, url_capable: bool = False):
        self.id = eid
        self.name = name
        self._fn = fn
        self.supports_url_search = url_capable

    async def search(self, image, client, credentials, options=None):
        return await self._fn(image)


class _StubBackend:
    def __init__(self, name: str, fn, *, enabled: bool = True):
        self.name = name
        self.enabled = enabled
        self._fn = fn
        self.calls = 0

    async def embed_batch(self, images: list[bytes]) -> list[list[float]]:
        self.calls += 1
        return [self._fn(data, len(images)) for data in images]


def _classify_bytes(data: bytes) -> str:
    # 通过中心像素特征区分全图、裁剪图与其他图
    with PillowImage.open(BytesIO(data)) as raw:
        rgb = raw.convert("RGB")
        w, h = rgb.size
        c = rgb.getpixel((w // 2, h // 2))
        edge = rgb.getpixel((0, h // 2))
    if c[0] > 180 and edge[0] > 180:
        return "full_match"
    if c[0] > 180:
        return "center_match"
    return "other"


def test_top_k_confirms_second_candidate_reorders_inline_image_and_summarizes(runtime, caplog):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)
    from aiocqhttp import Event
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

    query_bytes = _make_png("query")
    wrong_bytes = _make_png("other")
    slow_cancelled = asyncio.Event()

    async def fetch_fn(url: str) -> bytes | None:
        if url == "https://thumb.example/wrong.png":
            return wrong_bytes
        if url == "https://thumb.example/right.png":
            return query_bytes
        return None

    # 向量映射：full_match -> [1, 0], other -> [0, 1]
    def embed_fn(data: bytes, _batch_len: int) -> list[float]:
        return [1.0, 0.0] if _classify_bytes(data) == "full_match" else [0.0, 1.0]

    api_backend = _StubBackend("api:tongyi-embedding-vision-flash", embed_fn)

    async def sn_fn(_img):
        return [
            engines.SearchHit("错误第1名", "https://wrong.example/1", 0.91, thumbnail="https://thumb.example/wrong.png"),
            engines.SearchHit(
                "正确第2名",
                "https://www.pixiv.net/artworks/88888",
                0.82,
                thumbnail="https://thumb.example/right.png",
                work="星夜幻梦",
                author="画师甲",
                character="角色乙",
            ),
            engines.SearchHit("第3名", "https://other.example/3", 0.70, thumbnail="https://thumb.example/wrong.png"),
        ]

    async def slow_fn(_img):
        try:
            await asyncio.Future()
        finally:
            slow_cancelled.set()

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fetch_fn)
        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(api_key="k", top_k=3),
            fetcher,
            query_bytes,
            api_backend=api_backend,
        )
        results = await engines.search_engines(
            [
                _StubEngine("saucenao", "SauceNAO", sn_fn),
                _StubEngine("slow", "SlowEngine", slow_fn),
            ],
            engines.SearchImage(query_bytes, "image/png", "query.png"),
            proxy=None, timeout=5, credentials={},
            search_id="p10topk", soft_deadline=0.05, verifier=verifier,
        )
        assert slow_cancelled.is_set()
        assert results[1].unfinished
        # 第 2 名被确认为 confirmed
        assert results[0].hits[0].confirmed is False
        assert results[0].hits[1].confirmed is True

        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.group_id = "200"
        msg.sender = MessageMember("100", "u")
        msg.message = []
        msg.self_id = "999"
        msg.raw_message = Event.from_payload(
            {"post_type": "message", "message_type": "group", "self_id": 999, "user_id": 100, "group_id": 200}
        )
        bot = SimpleNamespace(call_action=AsyncMock(), send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
        event = AiocqhttpMessageEvent("搜图", msg, PlatformMetadata("aiocqhttp", "", "t"), "200", bot)
        await delivery.send_results(event, results, image_fetcher=fetcher, search_id="p10topk")

        nodes = bot.call_action.await_args.kwargs["messages"]
        # 结论节点包含元数据总结
        summary = nodes[0]["data"]["content"][0]["data"]["text"]
        assert "已确认来源：SauceNAO（www.pixiv.net）" in summary
        assert "作品：星夜幻梦" in summary
        assert "作者/画师：画师甲" in summary
        assert "角色：角色乙" in summary
        assert "来源：https://www.pixiv.net/artworks/88888" in summary

        # 引擎区块内：第 2 名重排至第 1 位，且图片紧跟第一条链接之后、在其余链接之前
        sn_content = nodes[1]["data"]["content"]
        assert sn_content[0]["type"] == "text"
        assert "https://www.pixiv.net/artworks/88888" in sn_content[0]["data"]["text"]
        assert "核验分 100.0%" in sn_content[0]["data"]["text"]
        assert sn_content[1]["type"] == "image"
        assert sn_content[2]["type"] == "text"
        assert "https://wrong.example/1" in sn_content[2]["data"]["text"]

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    assert "stage=verify engine=saucenao rank=2 backend=api:tongyi-embedding-vision-flash" in caplog.text
    assert "verdict=confirmed" in caplog.text
    assert "stage=deliver mode=confirmed_early confirmed=true" in caplog.text


def test_two_stage_gray_to_confirmed_and_api_fallback_to_local(runtime, caplog):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)

    query_bytes = _make_png("query")
    crop_bytes = _make_png("crop_match")

    async def fetch_fn(url: str) -> bytes | None:
        return crop_bytes if url == "https://thumb.example/crop.png" else None

    class _FailingApi:
        name = "api:tongyi-embedding-vision-flash"
        enabled = True

        async def embed_batch(self, _images):
            raise TimeoutError("api timeout")

    # 本地模型模拟：全图落入灰区 (cos([1, 0], [0.82, 0.57]) = 0.82 in [0.78, 0.88))，
    # 而 3 视角裁出中心区域时达到 full_match ([1, 0]) -> 1.0 >= 0.88 -> confirmed!
    def local_embed(data: bytes, batch_len: int) -> list[float]:
        kind = _classify_bytes(data)
        if kind == "full_match":
            return [1.0, 0.0]
        if kind == "center_match":
            return [0.82, (1.0 - 0.82 * 0.82) ** 0.5]
        return [0.0, 1.0]

    local_backend = _StubBackend("local", local_embed)

    async def yandex_fn(_img):
        return [engines.SearchHit("裁剪候选", "https://crop.example/1", thumbnail="https://thumb.example/crop.png")]

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fetch_fn)
        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(api_key="k", top_k=3),
            fetcher,
            query_bytes,
            api_backend=_FailingApi(),
            local_backend=local_backend,
        )
        results = await engines.search_engines(
            [_StubEngine("yandex", "Yandex Images", yandex_fn)],
            engines.SearchImage(query_bytes, "image/png", "query.png"),
            proxy=None, timeout=5, credentials={},
            search_id="p10gray", verifier=verifier,
        )
        hit = results[0].hits[0]
        assert hit.confirmed is True
        assert hit.verify_backend == "local"
        assert hit.verify_tier == "multi"
        assert hit.verify_score >= 0.88
        lines = delivery.result_lines(results)
        assert lines[0].startswith("已确认来源：Yandex Images（crop.example）")

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    assert "stage=verify_fallback engine=yandex from=api:tongyi-embedding-vision-flash to=local" in caplog.text
    assert "backend=local" in caplog.text and "tier=multi verdict=confirmed" in caplog.text


def test_conclusion_gray_state_and_unverifiable_and_inter_engine_ordering(runtime):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)

    query_bytes = _make_png("query")
    gray_bytes = _make_png("other")

    async def fetch_fn(url: str) -> bytes | None:
        return gray_bytes if url == "https://thumb.example/gray.png" else None

    # query 及裁剪视角返回 [1.0, 0.0]，候选返回 [0.83, ...] -> 落入灰区 [0.78, 0.88)
    local_backend = _StubBackend(
        "local",
        lambda data, _n: [1.0, 0.0] if _classify_bytes(data) == "full_match"
        else [0.83, (1.0 - 0.83 * 0.83) ** 0.5],
    )

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fetch_fn)
        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(api_key="", top_k=3),
            fetcher,
            query_bytes,
            local_backend=local_backend,
        )
        gray_hits = await verifier.verify_hits(
            "yandex",
            [engines.SearchHit("灰区候选", "https://gray.example/1", thumbnail="https://thumb.example/gray.png")],
            search_id="p10g",
        )
        unverif_hits = await verifier.verify_hits(
            "animetrace",
            [engines.SearchHit("无法下载图", "", work="作品X", character="角色Y")],
            search_id="p10g",
        )
        results = [
            engines.EngineResult(SimpleNamespace(id="err", name="FailedEng"), error="搜索超时"),
            engines.EngineResult(SimpleNamespace(id="empty", name="EmptyEng"), hits=()),
            engines.EngineResult(SimpleNamespace(id="at", name="AnimeTrace"), hits=tuple(unverif_hits)),
            engines.EngineResult(SimpleNamespace(id="yx", name="Yandex Images"), hits=tuple(gray_hits)),
        ]
        lines = delivery.result_lines(results)
        # 结论为灰区三态之一 + 明确标注部分候选未能核验
        assert lines[0].startswith("找到高度疑似结果，可能为裁剪或改图版本")
        assert "https://gray.example/1" in lines[0]
        assert "部分候选未能完成图像核验。" in lines[0]
        # 区块排序：Yandex (有核验分) > 已完成无分 (EmptyEng/AnimeTrace) > FailedEng (失败)
        assert lines[1].startswith("Yandex Images\n")
        assert lines[4].startswith("FailedEng\n失败：搜索超时")
        assert "匹配：未能核验" in "\n".join(lines)

        # 全无灰区且存在未能核验：结论为没找到 + 未能核验提示
        no_gray = [
            engines.EngineResult(SimpleNamespace(id="at", name="AnimeTrace"), hits=tuple(unverif_hits)),
        ]
        lines2 = delivery.result_lines(no_gray)
        assert lines2[0] == "已查完全部引擎，没有找到这张图\n部分候选未能完成图像核验。"

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_identity_check_with_local_model_and_unavailable_passthrough(runtime, tmp_path, caplog):
    images_mod = importlib.import_module(IMAGES_MOD)
    verify_mod = importlib.import_module(VERIFY_MOD)

    q_file = tmp_path / "ref.png"
    recomp_file = tmp_path / "recomp.jpg"
    other_file = tmp_path / "other.png"

    q_bytes = _make_png("query")
    q_file.write_bytes(q_bytes)
    with PillowImage.open(BytesIO(q_bytes)) as raw:
        buf = BytesIO()
        raw.convert("RGB").save(buf, format="JPEG", quality=80)
        recomp_file.write_bytes(buf.getvalue())
    other_file.write_bytes(_make_png("other"))

    local_backend = _StubBackend(
        "local",
        lambda data, _n: [1.0, 0.0] if _classify_bytes(data) == "full_match" else [0.0, 1.0],
    )
    verifier_ok = verify_mod.CandidateVerifier(
        verify_mod.VerifyConfig(), verify_mod.ImageFetcher(), local_backend=local_backend,
    )

    async def scenario():
        att_ok = images_mod.Attachment(str(q_file), str(recomp_file))
        ref_vec = await images_mod.reference_embedding(att_ok, verifier_ok, "id1")
        img = await images_mod.verified_image(att_ok, ref_vec, 0.90, verifier_ok, "id1")
        assert img.content == recomp_file.read_bytes()

        att_bad = images_mod.Attachment(str(q_file), str(other_file))
        try:
            await images_mod.verified_image(att_bad, ref_vec, 0.90, verifier_ok, "id2")
            raise AssertionError("expected ImageError for mismatched image")
        except images_mod.ImageError as exc:
            assert "不一致" in str(exc)

        # 本地模型不可用时放行并记日志
        broken_local = verify_mod.LocalDINOv2Backend("/nonexistent/dinov2-small.onnx")
        verifier_missing = verify_mod.CandidateVerifier(
            verify_mod.VerifyConfig(), verify_mod.ImageFetcher(), local_backend=broken_local,
        )
        ref_none = await images_mod.reference_embedding(att_bad, verifier_missing, "id3")
        assert ref_none is None
        passed = await images_mod.verified_image(att_bad, ref_none, 0.90, verifier_missing, "id3")
        assert passed.content == other_file.read_bytes()

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    assert "stage=identity_check" in caplog.text and "outcome=skipped_unavailable" in caplog.text


def test_engine_timeout_is_total_budget_across_retries(runtime):
    engines = importlib.import_module(ENGINES_MOD)

    class SlowRetryEngine:
        id = "slowretry"
        name = "SlowRetry"
        supports_url_search = True
        attempts = 0

        async def search(self, image, client, credentials, options=None):
            self.attempts += 1
            await asyncio.sleep(0.18)
            raise httpx.ConnectError("simulated fail after 180ms")

    async def scenario():
        eng = SlowRetryEngine()
        # 总预算 0.25s：第 1 次尝试耗 0.18s 后重试第 2 次（0.18s），必须在 0.25s 总预算处截断！
        res, = await engines.search_engines(
            [eng],
            engines.SearchImage(_make_png("query"), "image/png", "q.png", image_url="https://i.ibb.co/x/q.png"),
            proxy=None, timeout=0.25, credentials={}, search_id="p10budget",
        )
        assert res.error == "搜索超时"
        assert eng.attempts == 2

    asyncio.run(asyncio.wait_for(scenario(), timeout=2))


def test_verify_downscales_to_512_and_display_uses_full_size_chain_with_fallback_log(runtime, caplog):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)

    # 构造 1000x800 大图，核验前必须压到长边 <= 512
    big_img = PillowImage.new("RGB", (1000, 800), color=(40, 120, 200))
    big_buf = BytesIO()
    big_img.save(big_buf, format="JPEG", quality=90)
    big_bytes = big_buf.getvalue()

    thumb_bytes = _make_png("query")
    seen_embed_sizes = []

    def embed_fn(data: bytes, _n: int) -> list[float]:
        with PillowImage.open(BytesIO(data)) as raw:
            seen_embed_sizes.append(raw.size)
        return [1.0, 0.0]

    local_backend = _StubBackend("local", embed_fn)

    async def fetch_fn(url: str) -> bytes | None:
        if url == "https://thumb.example/small.jpg":
            return thumb_bytes
        if url == "https://cdn.example/original.jpg":
            return big_bytes
        return None

    async def og_fn(page_url: str) -> bytes | None:
        if page_url == "https://site.example/with-og":
            return big_bytes
        return None

    async def scenario():
        fetcher = verify.ImageFetcher(fetch_fn=fetch_fn, fetch_og_fn=og_fn)
        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(api_key="", top_k=3),
            fetcher,
            big_bytes,
            local_backend=local_backend,
        )
        # 1) 验证核验前压到 <= 512，且 preview_bytes 不被核验字节填充
        verified = await verifier.verify_hits(
            "yx",
            [engines.SearchHit("大图候选", "https://site.example/with-og", thumbnail="https://thumb.example/small.jpg")],
            search_id="p10split",
        )
        assert verified[0].preview_bytes is None
        assert all(max(w, h) <= 512 for w, h in seen_embed_sizes)

        # 2) 验证展示取图优先 og:image 大图（而非缩略图），且无大图时才回退缩略图并记日志
        fallback_hit = engines.SearchHit(
            "仅缩略图", "https://site.example/no-og", thumbnail="https://thumb.example/small.jpg"
        )
        results = [
            engines.EngineResult(SimpleNamespace(id="og", name="OGEng"), (verified[0],)),
            engines.EngineResult(SimpleNamespace(id="fb", name="FBEneg"), (fallback_hit,)),
        ]
        ordered = delivery.order_results(results)
        tops = [delivery._engine_block_parts(r)[2] for r in ordered]
        imgs = await delivery._resolve_images(
            ordered, tops, fetch_image=None, image_fetcher=fetcher, search_id="p10split",
        )
        assert imgs[0] == big_bytes
        assert imgs[1] == thumb_bytes

    caplog.clear()
    with caplog.at_level("INFO"):
        asyncio.run(asyncio.wait_for(scenario(), timeout=3))
    assert "stage=display_image engine=fb source=thumbnail_fallback" in caplog.text
    assert "stage=display_image engine=og source=thumbnail_fallback" not in caplog.text


def test_delivery_never_outputs_file_urls_and_handles_empty_url_cleanly(runtime):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    from aiocqhttp import Event
    from astrbot.api.event import AstrMessageEvent
    from astrbot.api.platform import AstrBotMessage, MessageMember, MessageType, PlatformMetadata
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent

    file_url = "https://cdn.donmai.us/original/12/34/secret_file.jpg?v=2"
    results = [
        engines.EngineResult(
            SimpleNamespace(id="sn", name="SauceNAO"),
            (
                engines.SearchHit(
                    "命中作品",
                    file_url,
                    0.96,
                    verified_source=True,
                    confirmed=True,
                    verify_score=0.95,
                    verify_status="confirmed",
                ),
                engines.SearchHit("空链次条", "", 0.80, verify_score=0.70, verify_status="no"),
            ),
        )
    ]

    class TextEvent(AstrMessageEvent):
        def __init__(self, msg):
            super().__init__("", msg, PlatformMetadata("test", "", "t"), "100")
            self.sent = []

        async def send(self, message):
            self.sent.append(message.get_plain_text())

    async def scenario():
        msg = AstrBotMessage()
        msg.type = MessageType.GROUP_MESSAGE
        msg.group_id = "200"
        msg.sender = MessageMember("100", "u")
        msg.message = []
        msg.self_id = "999"
        msg.raw_message = Event.from_payload(
            {"post_type": "message", "message_type": "group", "self_id": 999, "user_id": 100, "group_id": 200}
        )
        bot = SimpleNamespace(call_action=AsyncMock(), send_group_msg=AsyncMock(), send_private_msg=AsyncMock())
        qq_event = AiocqhttpMessageEvent("搜图", msg, PlatformMetadata("aiocqhttp", "", "t"), "200", bot)
        await delivery.send_results(qq_event, results)
        nodes = bot.call_action.await_args.kwargs["messages"]
        qq_summary = nodes[0]["data"]["content"][0]["data"]["text"]
        qq_block = nodes[1]["data"]["content"][0]["data"]["text"]

        assert file_url not in qq_summary
        assert file_url not in qq_block
        assert "来源站：cdn.donmai.us" in qq_summary
        assert "来源站：cdn.donmai.us" in qq_block
        assert "\n\n" not in qq_block  # 无空链接行

        text_event = TextEvent(msg)
        await delivery.send_results(text_event, results)
        assert len(text_event.sent) == 1
        assert file_url not in text_event.sent[0]
        assert "来源站：cdn.donmai.us" in text_event.sent[0]
        assert "空链次条（核验分 70.0%）" in text_event.sent[0]

    asyncio.run(asyncio.wait_for(scenario(), timeout=3))


def test_match_label_four_verdict_tiers_and_animetrace_no_url(runtime):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)

    h_confirmed = engines.SearchHit("图A", "https://a.example/1", verify_score=0.92, verify_status="confirmed", confirmed=True)
    h_gray = engines.SearchHit("图B", "https://b.example/1", verify_score=0.82, verify_status="gray")
    h_no = engines.SearchHit("图C", "https://c.example/1", verify_score=0.11, verify_status="no")
    h_unverif = engines.SearchHit("作品Z · 角色W", "", verify_status="unverifiable")

    assert delivery._match_label(h_confirmed) == "匹配：画面匹配"
    assert delivery._match_label(h_gray) == "匹配：疑似"
    assert delivery._match_label(h_no) == "匹配：核验未通过"
    assert delivery._match_label(h_unverif) == "匹配：未能核验"

    lines = delivery.result_lines([
        engines.EngineResult(SimpleNamespace(id="yx", name="Yandex Images"), (h_no,)),
        engines.EngineResult(SimpleNamespace(id="at", name="AnimeTrace"), (h_unverif,)),
    ])
    assert lines[0] == "已查完全部引擎，没有找到这张图\n部分候选未能完成图像核验。"
    assert "匹配：核验未通过" in lines[1]
    assert "animetrace.com" not in lines[2]
    assert "作品Z · 角色W" in lines[2]
    assert "匹配：未能核验" in lines[2]


def test_t01_source_evidence_cannot_confirm_unverifiable_or_unchecked_hits(runtime):
    engines = importlib.import_module(ENGINES_MOD)
    delivery = importlib.import_module(DELIVERY_MOD)
    verify = importlib.import_module(VERIFY_MOD)

    async def scenario():
        query = _make_png("query")

        async def fetch(url):
            return query

        verifier = verify.CandidateVerifier(
            verify.VerifyConfig(top_k=3), verify.ImageFetcher(fetch_fn=fetch), query,
            api_backend=_StubBackend("fixture", lambda *_: [1.0, 0.0]),
        )
        source = "来源证据"
        hits = [
            engines.SearchHit("仅引擎证据", "", verified_source=True, match_basis=source),
            engines.SearchHit("两种证据一致", "", thumbnail="https://thumb.invalid/match.png",
                              verified_source=True, match_basis=source),
            engines.SearchHit("无候选图", ""),
            engines.SearchHit("第四名", "", 0.99, verified_source=True, match_basis=source),
        ]
        checked = await verifier.verify_hits("fixture", hits)
        assert [engines.is_confirmed(hit) for hit in checked] == [False, True, False, False]
        assert [hit.verified_source for hit in checked] == [True, True, False, True]
        for index in (0, 3):
            assert delivery._match_label(checked[index]).startswith("匹配：未能核验")
        assert delivery._match_label(checked[1]).startswith("匹配：画面匹配")

    asyncio.run(scenario())
