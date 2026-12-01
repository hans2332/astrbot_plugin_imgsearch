"""候选图预下载、缓存与双后端视觉核验。"""

import asyncio
import base64
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urljoin

import httpx
import numpy as np
from astrbot.api import logger
from bs4 import BeautifulSoup
from PIL import Image as PillowImage
from PIL import ImageOps

from .candidate_http import CandidateDestinationError, stream_candidate
from .clients.common import is_image_file_url, is_media_file_url, web_url
from .engines import SearchHit

FETCH_TIMEOUT_SECONDS = 10
API_TIMEOUT_SECONDS = 15
LOCAL_MODEL_RETRY_SECONDS = 1
MAX_PREVIEW_BYTES = 2_000_000
MAX_HTML_BYTES = 262_144

_IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
_IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)
_DEFAULT_API_URL = "https://dashscope.aliyuncs.com/api/v1/services/embeddings/multimodal-embedding/multimodal-embedding"

FetchImageFn = Callable[[str], Awaitable[bytes | None]]
CandidateScore = tuple[float, str, str]


def extract_og_image(html_text: str, base_url: str) -> str:
    """从网页 HTML 中提取 og:image 或 twitter:image 地址。"""
    soup = BeautifulSoup(html_text, "html.parser")
    for attrs in (
        {"property": "og:image"},
        {"name": "og:image"},
        {"property": "og:image:secure_url"},
        {"property": "twitter:image"},
        {"name": "twitter:image"},
    ):
        tag = soup.find("meta", attrs=attrs)
        if tag is not None:
            raw = tag.get("content")
            if isinstance(raw, str) and raw.strip():
                resolved = web_url(urljoin(base_url, raw.strip()))
                if resolved:
                    return resolved
    return ""


def _l2_normalize(vec: np.ndarray) -> list[float]:
    norm = float(np.linalg.norm(vec))
    if norm > 0:
        vec = vec / norm
    return vec.astype(np.float32).tolist()


def _cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b) or not a:
        raise ValueError("embedding_dimension_mismatch")
    return float(np.dot(np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32)))


def _downscale_for_verify(data: bytes, max_side: int = 512) -> bytes:
    """发送核验后端前将图片等比压到长边 <= 512 像素。"""
    try:
        with PillowImage.open(BytesIO(data)) as raw:
            img = ImageOps.exif_transpose(raw).convert("RGB")
            w, h = img.size
            if max(w, h) <= max_side:
                return data
            if w >= h:
                nw, nh = max_side, max(1, round(h * max_side / w))
            else:
                nw, nh = max(1, round(w * max_side / h)), max_side
            resized = img.resize((nw, nh), PillowImage.Resampling.LANCZOS)
            buf = BytesIO()
            resized.save(buf, format="JPEG", quality=90)
            return buf.getvalue()
    except Exception:
        return data


def _three_views(data: bytes) -> list[bytes]:
    """生成全图、中心 70%、中心 50% 三个视角的图片字节。"""
    views = [data]
    try:
        with PillowImage.open(BytesIO(data)) as raw:
            img = ImageOps.exif_transpose(raw).convert("RGB")
            w, h = img.size
            for ratio in (0.7, 0.5):
                cw = max(1, round(w * ratio))
                ch = max(1, round(h * ratio))
                left = max(0, (w - cw) // 2)
                top = max(0, (h - ch) // 2)
                crop = img.crop((left, top, left + cw, top + ch))
                buf = BytesIO()
                crop.save(buf, format="JPEG", quality=92)
                views.append(buf.getvalue())
    except Exception:
        while len(views) < 3:
            views.append(data)
    return views


def _to_data_uri(data: bytes) -> str:
    # 通义视觉旧版模型接受 JPG、PNG、BMP，其他图片转为 JPEG。
    with PillowImage.open(BytesIO(data)) as raw:
        fmt = (raw.format or "").upper()
        if fmt not in {"JPEG", "PNG", "BMP"}:
            img = ImageOps.exif_transpose(raw).convert("RGB")
            buf = BytesIO()
            img.save(buf, format="JPEG", quality=92)
            data = buf.getvalue()
            fmt = "JPEG"
    encoded = base64.b64encode(data).decode("ascii")
    return f"data:image/{fmt.lower()};base64,{encoded}"


@dataclass
class _Download:
    task: asyncio.Task[bytes | None]
    waiters: int = 0


class ImageFetcher:
    """单次搜图会话共用的图片下载器：同一 URL 只下载一次，核验与展示共用字节。"""

    def __init__(
        self,
        proxy: str | None = None,
        *,
        fetch_fn: FetchImageFn | None = None,
        fetch_og_fn: FetchImageFn | None = None,
    ):
        self.proxy = proxy
        self._fetch_fn = fetch_fn
        self._fetch_og_fn = fetch_og_fn
        self._cache: dict[str, bytes | None] = {}
        self._inflight: dict[str, _Download] = {}
        self._media_urls: set[str] = set()
        self._page_images: set[str] = set()

    def cached_thumbnail(self, hit: SearchHit) -> bytes | None:
        return self._cache.get(hit.thumbnail) if hit.thumbnail else None

    def has_page_image(self, url: str) -> bool:
        return url in self._page_images

    def is_media_response(self, url: str) -> bool:
        return url in self._media_urls

    def _record_media_response(self, url: str, response: httpx.Response) -> str:
        content_type = response.headers.get("content-type", "").casefold()
        if content_type.startswith(("image/", "video/")):
            self._media_urls.update((url, str(response.url)))
        return content_type

    async def fetch_image(self, url: str) -> bytes | None:
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None
        return await self._fetch_cached(url, url, self._download_image)

    async def _fetch_cached(self, key: str, url: str, download: FetchImageFn) -> bytes | None:
        if key in self._cache:
            return self._cache[key]
        entry = self._inflight.get(key)
        if entry is None:
            entry = self._inflight[key] = _Download(asyncio.create_task(download(url)))
        entry.waiters += 1
        try:
            data = await asyncio.shield(entry.task)
            self._cache[key] = data
            return data
        finally:
            entry.waiters -= 1
            if not entry.waiters:
                self._inflight.pop(key)
                if not entry.task.done():
                    entry.task.cancel()
                await asyncio.gather(entry.task, return_exceptions=True)

    async def _download_image(self, url: str) -> bytes | None:
        if self._fetch_fn is not None:
            try:
                data = await self._fetch_fn(url)
                return data if data and 0 < len(data) <= MAX_PREVIEW_BYTES else None
            except Exception:
                return None
        try:
            async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
                async with stream_candidate(url, self.proxy) as response:
                    if response.status_code != 200:
                        return None
                    if not self._record_media_response(url, response).startswith("image/"):
                        return None
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) > MAX_PREVIEW_BYTES:
                            return None
                    return bytes(buf) if buf else None
        except CandidateDestinationError as exc:
            logger.info("搜图 stage=candidate_destination outcome=rejected reason=%s", exc)
            return None
        except Exception:
            return None

    async def fetch_og_image(self, page_url: str) -> bytes | None:
        if not isinstance(page_url, str) or not page_url.startswith(("http://", "https://")):
            return None
        return await self._fetch_cached(f"og:{page_url}", page_url, self._download_og_image)

    async def _download_og_image(self, page_url: str) -> bytes | None:
        if self._fetch_og_fn is not None:
            try:
                data = await self._fetch_og_fn(page_url)
                return data if data and 0 < len(data) <= MAX_PREVIEW_BYTES else None
            except Exception:
                return None
        if self._fetch_fn is not None:
            return None
        try:
            async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
                async with stream_candidate(page_url, self.proxy) as response:
                    if response.status_code != 200:
                        return None
                    ct = self._record_media_response(page_url, response)
                    if ct.startswith("image/"):
                        buf = bytearray()
                        async for chunk in response.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > MAX_PREVIEW_BYTES:
                                return None
                        return bytes(buf) if buf else None
                    if "html" not in ct:
                        return None
                    buf = bytearray()
                    async for chunk in response.aiter_bytes():
                        buf.extend(chunk)
                        if len(buf) >= MAX_HTML_BYTES:
                            break
                    html_text = bytes(buf[:MAX_HTML_BYTES]).decode(
                        response.encoding or "utf-8", errors="replace",
                    )
                    final_url = str(response.url)
        except CandidateDestinationError as exc:
            logger.info("搜图 stage=candidate_destination outcome=rejected reason=%s", exc)
            return None
        except Exception:
            return None
        og_url = extract_og_image(html_text, final_url)
        if not og_url:
            return None
        self._page_images.add(page_url)
        return await self.fetch_image(og_url)

    async def fetch_verify_image(self, hit) -> bytes | None:
        """核验取图：只取缩略图级尺寸（缩略图优先，无缩略图时依次试直链与 og:image）。"""
        direct = getattr(hit, "image_url", None) or (hit.url if is_image_file_url(hit.url) else None)
        thumb = getattr(hit, "thumbnail", None)
        for url in dict.fromkeys(u for u in (thumb, direct) if u):
            data = await self.fetch_image(url)
            if data:
                return data
        if hit.url and hit.url.startswith(("http://", "https://")) and not is_media_file_url(hit.url):
            return await self.fetch_og_image(hit.url)
        return None

    async def fetch_display_image(self, hit, *, search_id: str = "", engine_id: str = "") -> bytes | None:
        """展示取图：独立走大图链（原图直链 → 页面 og:image → 缩略图兜底并记日志）。"""
        if getattr(hit, "preview_bytes", None):
            return hit.preview_bytes
        direct = getattr(hit, "image_url", None) or (hit.url if is_image_file_url(hit.url) else None)
        if direct:
            data = await self.fetch_image(direct)
            if data:
                return data
        if hit.url and hit.url.startswith(("http://", "https://")) and not is_media_file_url(hit.url):
            data = await self.fetch_og_image(hit.url)
            if data:
                return data
        thumb = getattr(hit, "thumbnail", None)
        if thumb:
            data = await self.fetch_image(thumb)
            if data:
                logger.info(
                    "搜图 %s stage=display_image engine=%s source=thumbnail_fallback",
                    search_id, engine_id,
                )
                return data
        return None

    async def fetch_hit_image(self, hit, *, prefer_original: bool) -> bytes | None:
        if prefer_original:
            return await self.fetch_verify_image(hit)
        return await self.fetch_display_image(hit)


@dataclass(frozen=True)
class VerifyConfig:
    api_key: str = ""
    api_url: str = _DEFAULT_API_URL
    api_model: str = "tongyi-embedding-vision-flash"
    api_confirmed: float = 0.87
    api_gray: float = 0.55
    local_model_path: str = "models/dinov2-small.onnx"
    local_confirmed: float = 0.87
    local_gray: float = 0.65
    top_k: int = 3
    plugin_data_dir: Path | None = None


def local_model_file(model_path: str, plugin_data_dir: Path | None) -> Path:
    path = Path(model_path)
    if not path.is_absolute():
        path = (plugin_data_dir or Path(__file__).resolve().parent.parent) / path
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return path.absolute()


class LocalDINOv2Backend:
    """本地 ONNX Runtime DINOv2-S 向量后端。"""

    name = "local"

    def __init__(self, model_path: str, plugin_data_dir: Path | None = None):
        self.model_path = local_model_file(model_path, plugin_data_dir)
        self._loaded_model = None
        self._retry_at = 0.0
        self._lock = Lock()

    def _load_sync(self):
        import onnxruntime as ort

        path = self.model_path
        if not path.is_file():
            raise FileNotFoundError(f"model not found: {path.name}")
        session = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
        input_name = session.get_inputs()[0].name
        return session, input_name

    def _load_or_reuse(self):
        # 在工作线程中持锁加载。等待方的 asyncio 任务取消时，其他任务仍能复用加载结果。
        with self._lock:
            if self._loaded_model is not None:
                return self._loaded_model
            if monotonic() < self._retry_at:
                raise RuntimeError("local_model_unavailable")
            try:
                self._loaded_model = self._load_sync()
            except Exception as exc:
                self._retry_at = monotonic() + LOCAL_MODEL_RETRY_SECONDS
                logger.warning("本地 DINOv2 模型不可用（%s）", type(exc).__name__)
                raise RuntimeError("local_model_unavailable") from exc
            return self._loaded_model

    def _infer_sync(self, images: list[bytes]) -> list[list[float]]:
        session, input_name = self._load_or_reuse()
        arrays = []
        for data in images:
            with PillowImage.open(BytesIO(data)) as raw:
                img = ImageOps.exif_transpose(raw).convert("RGB").resize(
                    (224, 224), PillowImage.Resampling.BICUBIC,
                )
            arr = np.asarray(img, dtype=np.float32) / 255.0
            arr = np.transpose(arr, (2, 0, 1))
            arrays.append(arr)
        batch = np.stack(arrays, axis=0)
        batch = (batch - _IMAGENET_MEAN) / _IMAGENET_STD
        output = session.run(None, {input_name: batch})[0]
        if output.ndim == 3:
            vectors = output[:, 0, :]
        else:
            vectors = output
        return [_l2_normalize(vectors[i]) for i in range(len(images))]

    async def embed_batch(self, images: list[bytes]) -> list[list[float]]:
        if not images:
            return []
        return await asyncio.to_thread(self._infer_sync, images)


class ApiEmbeddingBackend:
    """DashScope Multimodal-Embedding 向量 API 后端。"""

    def __init__(self, api_key: str, api_url: str, model: str):
        self._api_key = api_key.strip()
        self._api_url = api_url.strip()
        self._model = model.strip() or "tongyi-embedding-vision-flash"
        self._dimension: int | None = None

    @property
    def name(self) -> str:
        return f"api:{self._model}"

    @property
    def enabled(self) -> bool:
        return bool(self._api_key and self._api_url)

    async def embed_batch(self, images: list[bytes]) -> list[list[float]]:
        if not images:
            return []
        if not self.enabled:
            raise RuntimeError("api_not_configured")
        contents = await asyncio.to_thread(lambda: [{"image": _to_data_uri(data)} for data in images])
        payload = {"model": self._model, "input": {"contents": contents}}
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        async with asyncio.timeout(API_TIMEOUT_SECONDS):
            async with httpx.AsyncClient(timeout=None, trust_env=False) as client:
                response = await client.post(self._api_url, json=payload, headers=headers)
                response.raise_for_status()
                body = response.json()
        output = body.get("output") if isinstance(body, dict) else None
        embeddings = output.get("embeddings") if isinstance(output, dict) else None
        if not isinstance(embeddings, list) or len(embeddings) != len(images):
            raise ValueError("invalid_embedding_count")

        indexed: dict[int, list[float]] = {}
        dimension = self._dimension
        for item in embeddings:
            index = item.get("index") if isinstance(item, dict) else None
            if type(index) is not int or not 0 <= index < len(images) or index in indexed:
                raise ValueError("invalid_embedding_index")
            values = item.get("embedding")
            if not isinstance(values, list) or not values or any(type(x) not in (int, float) for x in values):
                raise ValueError("invalid_embedding_values")
            if dimension is None:
                dimension = len(values)
            if len(values) != dimension:
                raise ValueError("embedding_dimension_mismatch")
            try:
                vector = np.asarray(values, dtype=np.float64)
            except OverflowError:
                raise ValueError("invalid_embedding_values") from None
            if not np.isfinite(vector).all():
                raise ValueError("nonfinite_embedding")
            scale = np.max(np.abs(vector))
            if scale == 0:
                raise ValueError("zero_embedding")
            indexed[index] = _l2_normalize(vector / scale)
        self._dimension = dimension
        return [indexed[index] for index in range(len(images))]


class CandidateVerifier:
    """每轮按后端缓存查询向量，独立打分后合成视觉判定。"""

    def __init__(
        self,
        config: VerifyConfig,
        fetcher: ImageFetcher,
        query_bytes: bytes | None = None,
        *,
        api_backend: object | None = None,
        local_backend: object | None = None,
    ):
        self.config = config
        self.fetcher = fetcher
        self._query_bytes = query_bytes
        self._api = api_backend if api_backend is not None else ApiEmbeddingBackend(
            config.api_key, config.api_url, config.api_model,
        )
        self._local = local_backend if local_backend is not None else LocalDINOv2Backend(
            config.local_model_path, config.plugin_data_dir,
        )
        self._query_full: dict[int, list[float]] = {}
        self._query_multi: dict[int, list[list[float]]] = {}
        self._query_locks: dict[tuple[str, int], asyncio.Lock] = {}
        self._api_unavailable = False

    def _lock_for(self, key: tuple[str, int]) -> asyncio.Lock:
        lock = self._query_locks.get(key)
        if lock is None:
            lock = self._query_locks[key] = asyncio.Lock()
        return lock

    async def embed_local_single(self, data: bytes) -> list[float] | None:
        try:
            vectors = await self._local.embed_batch([data])
            return vectors[0] if vectors else None
        except Exception:
            return None

    async def _embed(self, backend: object, images: list[bytes]) -> list[list[float]]:
        if backend is not self._api:
            return await backend.embed_batch(images)
        if self._api_unavailable:
            raise RuntimeError("api_unavailable_this_round")
        try:
            return await backend.embed_batch(images)
        except (TimeoutError, httpx.TransportError):
            self._api_unavailable = True
            raise
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status in {401, 403, 429} or status >= 500:
                self._api_unavailable = True
            raise

    async def _get_query_full(self, backend: object) -> list[float]:
        key = id(backend)
        async with self._lock_for(("full", key)):
            if key not in self._query_full:
                if not self._query_bytes:
                    raise RuntimeError("missing_query_bytes")
                scaled = await asyncio.to_thread(_downscale_for_verify, self._query_bytes, 512)
                vecs = await self._embed(backend, [scaled])
                self._query_full[key] = vecs[0]
            return self._query_full[key]

    async def _get_query_multi(self, backend: object) -> list[list[float]]:
        full = await self._get_query_full(backend)
        key = id(backend)
        async with self._lock_for(("multi", key)):
            if key not in self._query_multi:
                if not self._query_bytes:
                    raise RuntimeError("missing_query_bytes")
                scaled = await asyncio.to_thread(_downscale_for_verify, self._query_bytes, 512)
                views = await asyncio.to_thread(_three_views, scaled)
                self._query_multi[key] = [full, *await self._embed(backend, views[1:])]
            return self._query_multi[key]

    def _thresholds(self, is_api: bool) -> tuple[float, float]:
        if is_api:
            return self.config.api_confirmed, self.config.api_gray
        return self.config.local_confirmed, self.config.local_gray

    async def _score_with_backend(
        self,
        backend: object,
        is_api: bool,
        cand_images: list[bytes],
        save_full: Callable[[list[CandidateScore]], None],
    ) -> list[CandidateScore]:
        """返回每个候选的 (final_score, tier, verdict)。"""
        confirmed_th, gray_th = self._thresholds(is_api)
        q_full = await self._get_query_full(backend)
        c_fulls = await self._embed(backend, cand_images)

        outcomes: list[CandidateScore] = []
        gray_indices: list[int] = []
        for idx, c_full in enumerate(c_fulls):
            score = _cosine(q_full, c_full)
            if score >= confirmed_th:
                outcomes.append((score, "full", "confirmed"))
            elif score >= gray_th:
                outcomes.append((score, "full", "gray"))
                gray_indices.append(idx)
            else:
                outcomes.append((score, "full", "no"))

        save_full(outcomes)
        if gray_indices:
            q_views = await self._get_query_multi(backend)
            crop_batches = await asyncio.to_thread(
                lambda: [view for idx in gray_indices for view in _three_views(cand_images[idx])[1:]],
            )
            c_view_vecs = await self._embed(backend, crop_batches)
            for pos, idx in enumerate(gray_indices):
                c_views = [c_fulls[idx], *c_view_vecs[pos * 2 : (pos + 1) * 2]]
                best_multi = max(_cosine(qv, cv) for qv in q_views for cv in c_views)
                final_score = max(outcomes[idx][0], best_multi)
                verdict = "confirmed" if final_score >= confirmed_th else "gray"
                outcomes[idx] = (final_score, "multi", verdict)
        return outcomes

    async def verify_hits(
        self,
        engine_id: str,
        hits: Sequence[SearchHit],
        *,
        search_id: str = "",
        on_progress: Callable[[Sequence[SearchHit]], None] | None = None,
    ) -> list[SearchHit]:
        """核验每个引擎的前 K 名候选，缓存下载字节并写 stage=verify 日志。"""
        top_k = max(1, self.config.top_k)
        head = list(hits[:top_k])
        tail = list(hits[top_k:])
        if not head:
            return []

        started = monotonic()
        downloaded = await asyncio.gather(
            *(self.fetcher.fetch_verify_image(hit) for hit in head),
        )
        valid_pairs: list[tuple[int, bytes]] = []
        for idx, data in enumerate(downloaded):
            if data:
                valid_pairs.append((idx, await asyncio.to_thread(_downscale_for_verify, data, 512)))

        backends = {}
        if self._api is not None and not self._api_unavailable and getattr(self._api, "enabled", True):
            backends[True] = self._api
        if self._local is not None:
            backends[False] = self._local
        backend_names = {is_api: getattr(backend, "name", "api" if is_api else "local")
                         for is_api, backend in backends.items()}
        scored: dict[bool, dict[int, CandidateScore]] = {is_api: {} for is_api in backends}
        pending = set(backends)

        def render(*, log: bool = False) -> list[SearchHit]:
            elapsed_ms = (monotonic() - started) * 1000
            updated = []
            for idx, hit in enumerate(head):
                meta_ok = bool(hit.verified_source)
                votes = [(backend_names[is_api], scores[idx])
                         for is_api, scores in scored.items() if idx in scores]
                participants = tuple(name for name, _ in votes)
                missing_vote = any(idx not in scored[is_api] for is_api in pending)
                waiting = False
                if votes:
                    # 保留决定结论的实际分数。同级票优先取 API 分数，避免跨模型混算。
                    used_backend, (score, tier, verdict) = min(
                        votes, key=lambda vote: ("no", "gray", "confirmed").index(vote[1][2]),
                    )
                    waiting = verdict == "confirmed" and missing_vote
                    if waiting:
                        verdict = "gray"
                else:
                    score, tier, verdict = None, "none", "unverifiable"
                    used_backend = "none"

                confirmed = verdict == "confirmed"
                if confirmed:
                    match_level = "exact"
                    match_basis = f"核验 {score:.1%}"
                    if meta_ok and hit.match_basis:
                        match_basis = f"{hit.match_basis} / {match_basis}"
                elif verdict == "gray" and score is not None:
                    match_level = "suspected"
                    match_basis = f"高度疑似 {score:.1%}"
                    if waiting:
                        match_basis += " / 等待另一核验后端"
                    elif tier == "full":
                        match_basis += " / 多视角复核未完成"
                elif verdict == "no" and score is not None:
                    match_level = "suspected"
                    match_basis = f"核验 {score:.1%}"
                else:
                    match_level = "unverifiable"
                    match_basis = hit.match_basis or "未能核验"

                if log:
                    logger.info(
                        "搜图 %s stage=verify engine=%s rank=%d backend=%s score=%s tier=%s verdict=%s meta=%s "
                        "participants=%s votes=%s elapsed_ms=%.0f",
                        search_id,
                        engine_id,
                        idx + 1,
                        used_backend,
                        f"{score:.4f}" if score is not None else "none",
                        tier,
                        verdict,
                        "true" if meta_ok else "false",
                        ",".join(participants) or "none",
                        ",".join(f"{name}:{state}:{view}:{value:.4f}"
                                 for name, (value, view, state) in votes) or "none",
                        elapsed_ms,
                    )
                updated.append(
                    replace(
                        hit,
                        verify_score=score,
                        verify_status=verdict,
                        verify_backend=used_backend,
                        verify_backends=participants,
                        verify_tier=tier,
                        confirmed=confirmed,
                        match_level=match_level,
                        match_basis=match_basis,
                    )
                )
            return updated + tail

        async def score(backend: object, *, is_api: bool) -> None:
            backend_name = backend_names[is_api]
            backend_scores = scored[is_api]

            def save(outcomes: list[CandidateScore]) -> None:
                backend_scores.update((idx, outcome) for (idx, _), outcome in zip(valid_pairs, outcomes))

            def save_full(outcomes: list[CandidateScore]) -> None:
                save(outcomes)
                if on_progress is not None:
                    on_progress(render())

            try:
                save(await self._score_with_backend(
                    backend, is_api, [data for _, data in valid_pairs], save_full,
                ))
            except Exception as exc:
                if backend_scores:
                    logger.warning(
                        "搜图 %s stage=verify_partial engine=%s backend=%s reason=%s",
                        search_id, engine_id, backend_name, type(exc).__name__,
                    )
                elif is_api and False in backends:
                    logger.warning(
                        "搜图 %s stage=verify_fallback engine=%s from=%s to=local reason=%s",
                        search_id, engine_id, backend_name, type(exc).__name__,
                    )
                else:
                    logger.warning(
                        "搜图 %s stage=verify_unavailable engine=%s backend=%s reason=%s",
                        search_id, engine_id, backend_name, type(exc).__name__,
                    )
            pending.remove(is_api)
            if on_progress is not None:
                on_progress(render())

        if valid_pairs and self._query_bytes:
            try:
                async with asyncio.TaskGroup() as group:
                    for is_api, backend in backends.items():
                        group.create_task(score(backend, is_api=is_api))
            except asyncio.CancelledError:
                render(log=True)
                raise
        return render(log=True)
