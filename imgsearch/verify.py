"""候选图预下载（带 URL 去重缓存与 og:image 兜底）及同图 dHash 核验。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import replace
from time import monotonic
from urllib.parse import urljoin, urlsplit

import httpx
from astrbot.api import logger
from bs4 import BeautifulSoup

from .clients.common import web_url
from .images import compute_dhash, dhash_similarity

FETCH_TIMEOUT_SECONDS = 10
MAX_PREVIEW_BYTES = 2_000_000
MAX_HTML_BYTES = 262_144
DIRECT_IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif")

FetchImageFn = Callable[[str], Awaitable[bytes | None]]


def is_direct_image_url(url: str | None) -> bool:
    if not isinstance(url, str) or not url.startswith(("http://", "https://")):
        return False
    path = urlsplit(url).path.casefold()
    return path.endswith(DIRECT_IMAGE_SUFFIXES)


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
        self._inflight: dict[str, asyncio.Task[bytes | None]] = {}

    async def fetch_image(self, url: str) -> bytes | None:
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            return None
        if url in self._cache:
            return self._cache[url]
        if url in self._inflight:
            return await self._inflight[url]
        task = asyncio.create_task(self._download_image(url))
        self._inflight[url] = task
        try:
            data = await task
            self._cache[url] = data
            return data
        finally:
            self._inflight.pop(url, None)

    async def _download_image(self, url: str) -> bytes | None:
        if self._fetch_fn is not None:
            try:
                data = await self._fetch_fn(url)
                return data if data and 0 < len(data) <= MAX_PREVIEW_BYTES else None
            except Exception:
                return None
        try:
            async with asyncio.timeout(FETCH_TIMEOUT_SECONDS):
                async with httpx.AsyncClient(
                    proxy=self.proxy, timeout=None, trust_env=False, follow_redirects=True,
                ) as client:
                    async with client.stream("GET", url) as response:
                        if response.status_code != 200:
                            return None
                        if not response.headers.get("content-type", "").casefold().startswith("image/"):
                            return None
                        buf = bytearray()
                        async for chunk in response.aiter_bytes():
                            buf.extend(chunk)
                            if len(buf) > MAX_PREVIEW_BYTES:
                                return None
                        return bytes(buf) if buf else None
        except Exception:
            return None

    async def fetch_og_image(self, page_url: str) -> bytes | None:
        if not isinstance(page_url, str) or not page_url.startswith(("http://", "https://")):
            return None
        key = f"og:{page_url}"
        if key in self._cache:
            return self._cache[key]
        if key in self._inflight:
            return await self._inflight[key]
        task = asyncio.create_task(self._download_og_image(page_url))
        self._inflight[key] = task
        try:
            data = await task
            self._cache[key] = data
            return data
        finally:
            self._inflight.pop(key, None)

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
                async with httpx.AsyncClient(
                    proxy=self.proxy, timeout=None, trust_env=False, follow_redirects=True,
                ) as client:
                    async with client.stream("GET", page_url) as response:
                        if response.status_code != 200:
                            return None
                        ct = response.headers.get("content-type", "").casefold()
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
        except Exception:
            return None
        og_url = extract_og_image(html_text, final_url)
        if not og_url:
            return None
        return await self.fetch_image(og_url)

    async def fetch_hit_image(self, hit, *, prefer_original: bool) -> bytes | None:
        """按优先级获取候选图字节：prefer_original=True 用于核验（原图优先），False 用于展示兜底。"""
        if getattr(hit, "preview_bytes", None):
            return hit.preview_bytes
        direct = getattr(hit, "image_url", None) or (hit.url if is_direct_image_url(hit.url) else None)
        thumb = getattr(hit, "thumbnail", None)
        order = (direct, thumb) if prefer_original else (thumb, direct)
        for url in dict.fromkeys(u for u in order if u):
            data = await self.fetch_image(url)
            if data:
                return data
        if hit.url and hit.url.startswith(("http://", "https://")) and not is_direct_image_url(hit.url):
            return await self.fetch_og_image(hit.url)
        return None


async def verify_hit(
    hit,
    *,
    query_hash: int | None,
    threshold: float,
    fetcher: ImageFetcher,
    search_id: str,
    engine_id: str,
):
    """对单条候选做同图 dHash 核验并缓存下载字节；保留已有元信息核验结果。"""
    started = monotonic()
    meta_ok = bool(hit.verified_source)
    data = await fetcher.fetch_hit_image(hit, prefer_original=True)
    hash_sim: float | None = None
    if data and query_hash is not None:
        cand_hash = await compute_dhash(data)
        if cand_hash is not None:
            hash_sim = dhash_similarity(query_hash, cand_hash)
    hash_ok = hash_sim is not None and hash_sim >= threshold
    confirmed = meta_ok or hash_ok

    if confirmed:
        if hash_ok and not meta_ok:
            match_level = "exact"
            match_basis = f"哈希核验 {hash_sim:.1%}"
        elif meta_ok and hash_ok:
            match_level = "exact"
            match_basis = f"{hit.match_basis} / 哈希 {hash_sim:.1%}" if hit.match_basis else f"哈希核验 {hash_sim:.1%}"
        else:
            match_level = hit.match_level if hit.match_level != "unverified" else "exact"
            match_basis = hit.match_basis
    else:
        match_level = "suspected"
        if hash_sim is not None:
            match_basis = f"哈希 {hash_sim:.1%}"
        else:
            match_basis = hit.match_basis

    logger.info(
        "搜图 %s stage=verify engine=%s hash_sim=%s confirmed=%s meta=%s image=%s elapsed_ms=%.0f",
        search_id,
        engine_id,
        f"{hash_sim:.4f}" if hash_sim is not None else "none",
        "true" if confirmed else "false",
        "true" if meta_ok else "false",
        "ok" if data else "none",
        (monotonic() - started) * 1000,
    )
    return replace(
        hit,
        hash_similarity=hash_sim,
        confirmed=confirmed,
        preview_bytes=data,
        match_level=match_level,
        match_basis=match_basis,
    )
