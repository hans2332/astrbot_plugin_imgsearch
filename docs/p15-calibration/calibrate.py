"""P15 标定。复用运行时图像预处理和两个向量后端，保存逐对分数。"""

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import random
import re
import sys
from collections import Counter
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image, ImageOps

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from imgsearch.verify import (  # noqa: E402
    ApiEmbeddingBackend,
    LocalDINOv2Backend,
    VerifyConfig,
    _cosine,
    _downscale_for_verify,
    _three_views,
)

VARIANTS = ("center70", "center50", "offset60", "resize50-jpeg70", "center70-jpeg70",
            "center60", "center40", "original")
OLD_LINES = {"api": (0.67, 0.58), "local": (0.88, 0.78)}


def make_variant(raw, variant):
    if variant == "original":
        return raw
    with Image.open(BytesIO(raw)) as image:
        view = ImageOps.exif_transpose(image).convert("RGB")
    w, h = view.size
    crop = re.match(r"(center|offset)(\d+)", variant)
    if crop:
        mode, amount = crop.groups()
        width, height = int(w * int(amount) / 100), int(h * int(amount) / 100)
        xf, yf = (0.5, 0.5) if mode == "center" else (0.15, 0.85)
        x, y = int((w - width) * xf), int((h - height) * yf)
        view = view.crop((x, y, x + width, y + height))
    if variant.startswith("resize50"):
        view = view.resize((w // 2, h // 2), Image.Resampling.LANCZOS)
    dest = BytesIO()
    view.save(dest, "JPEG", quality=70 if variant.endswith("jpeg70") else 95)
    return dest.getvalue()


def dataset(pool, assets, manifest):
    paths = {p.name: p for p in sorted(pool.glob("*.jpg"))}
    if len(paths) != 25:
        raise ValueError("需要原 P10 图池的 25 张 JPG")
    original = [{"file": f, "source": f"https://www.pixiv.net/artworks/{f.split('_', 1)[0]}"}
                for f in paths]
    records = []

    def add(category, variant, left, right, character=None):
        pair = {"class": category, "variant": variant, "left": left, "right": right}
        if character:
            pair["character"] = character
        records.append(pair)

    for image in original:
        for variant in VARIANTS:
            add("positive", variant, {**image, "transform": variant}, image)
    for left, right in itertools.combinations(original, 2):
        add("easy", "original", left, right)
    rng = random.Random(42)
    for image in original:
        for other in rng.sample([other for other in original if other != image], 3):
            add("easy", "center70", {**image, "transform": "center70"}, other)
    for pair in manifest["reposts"]:
        add("positive", "repost", pair["left"], pair["right"])
    for pair in manifest["hard"]:
        add("hard", "original", pair["left"], pair["right"], pair["character"])
    if len(manifest["hard"]) < 20:
        raise ValueError("需要至少 20 对硬反例")

    views, digests = {}, {}
    for pair in records:
        for side in (pair["left"], pair["right"]):
            filename = side["file"]
            variant = side.get("transform", "original")
            if (filename, variant) in views:
                continue
            raw = paths.get(filename, assets / filename).read_bytes()
            digests[filename] = hashlib.sha256(raw).hexdigest()
            views[filename, variant] = _three_views(_downscale_for_verify(make_variant(raw, variant)))
    return records, views, digests


async def measure(backend, views, batch, *, attempts=None):
    unique_inputs = list(dict.fromkeys(itertools.chain.from_iterable(views.values())))
    groups = [unique_inputs[i:i + batch] for i in range(0, len(unique_inputs), batch)]
    gate = asyncio.Semaphore(3 if attempts is not None else 1)
    processed = 0

    async def run(number, group):
        nonlocal processed
        async with gate:
            retry_limit = 3 if attempts is not None else 1
            for retry in range(retry_limit):
                if attempts is not None:
                    attempts["requests"] += 1
                try:
                    vectors = await backend.embed_batch(group)
                    break
                except (TimeoutError, httpx.TransportError):
                    if retry + 1 == retry_limit:
                        raise
                    print(f"百炼批次 {number} 暂时失败，重试", flush=True)
                    await asyncio.sleep(retry + 1)
            processed += 1
            if processed % 20 == 0 or processed == len(groups):
                print(f"{backend.name} 已处理 {processed}/{len(groups)} 批视角图", flush=True)
            return vectors

    tasks = [asyncio.create_task(run(n, group)) for n, group in enumerate(groups, 1)]
    try:
        embeddings = await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    indexed = dict(zip(unique_inputs, itertools.chain.from_iterable(embeddings), strict=True))
    vectors = {key: [indexed[image] for image in images] for key, images in views.items()}
    return vectors, {"images": len(unique_inputs), "batches": (len(unique_inputs) + batch - 1) // batch}


async def measure_api(backend, views, batch):
    usage = Counter()
    client_class = httpx.AsyncClient

    async def count(response):
        await response.aread()
        if response.is_success:
            for key, value in response.json().get("usage", {}).items():
                if type(value) is int:
                    usage[key] += value

    # 沿用实际 API 请求和响应验证，只增加用量统计。
    def metered_client(**kwargs):
        return client_class(**kwargs, event_hooks={"response": [count]})

    attempts = Counter()
    with patch("httpx.AsyncClient", metered_client), patch("imgsearch.verify.API_TIMEOUT_SECONDS", 35):
        vectors, stats = await measure(backend, views, batch, attempts=attempts)
    return vectors, {**stats, "requests": attempts["requests"], "usage": dict(usage)}


def score_pairs(records, name, vectors):
    for pair in records:
        vectors_by_side = [vectors[s["file"], s.get("transform", "original")]
                           for s in (pair["left"], pair["right"])]
        left, right = vectors_by_side
        pair[name] = {"full": _cosine(left[0], right[0]),
                      "multi": max(_cosine(a, b) for a in left for b in right)}


def verdict(scores, confirm, gray):
    full = scores["full"]
    if full >= confirm:
        return "confirmed"
    if full < gray:
        return "no"
    return "confirmed" if scores["multi"] >= confirm else "gray"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pool", required=True, type=Path)
    parser.add_argument("--assets", required=True, type=Path)
    parser.add_argument("--manifest", type=Path, default=Path(__file__).with_name("samples.json"))
    parser.add_argument("--model", required=True, type=Path)
    parser.add_argument("--local-config", type=Path, help="仅使用明确授权的本地实例配置")
    parser.add_argument("--local-only", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    api = None
    if not args.local_only:
        key = os.environ.get("DASHSCOPE_API_KEY", "")
        if args.local_config:
            if args.local_config.name != "astrbot_plugin_imgsearch_config.json":
                parser.error("--local-config 需要 AstrBot 本地实例配置文件")
            key = json.loads(args.local_config.read_text())["verify_embedding_api_key"]
        config = VerifyConfig()
        api = ApiEmbeddingBackend(key, config.api_url, config.api_model)
        if not api.enabled:
            parser.error("需要明确授权的本地配置或 DASHSCOPE_API_KEY")

    manifest = json.loads(args.manifest.read_text())
    pairs, views, hashes = dataset(args.pool, args.assets, manifest)
    with args.model.open("rb") as model_file:
        local_stats = {"model_sha256": hashlib.file_digest(model_file, "sha256").hexdigest()}
    try:
        vectors, stats = asyncio.run(measure(LocalDINOv2Backend(str(args.model)), views, 8))
        score_pairs(pairs, "local", vectors)
        local_stats.update(stats)
        result = {"date": date.today().isoformat(), "images_sha256": hashes, "local": local_stats}
        if api:
            vectors, stats = asyncio.run(measure_api(api, views, 6))
            score_pairs(pairs, "api", vectors)
            result["api"] = {"model": VerifyConfig().api_model, **stats}
        result["pairs"] = pairs
        args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        # 外部失败输出固定字段，避免把请求头或载荷写入记录。
        status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
        parser.exit(1, f"标定中止: {type(exc).__name__}, status={status}\n")


if __name__ == "__main__":
    main()
