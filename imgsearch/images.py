"""从消息附件独立读取参考图和实际待搜图，并校验 dHash。"""

import asyncio
from time import monotonic
import base64
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import url2pathname

import httpx
from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.message_components import File, Image, Reply
from PIL import Image as PillowImage
from PIL import ImageOps

from .diagnostics import log_stage
from .engines import SearchImage

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
IMAGE_READ_TIMEOUT = 10
IMAGE_FILE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".avif"})
IMAGE_FILE_MIME_TYPES = frozenset({
    "image/jpeg", "image/jpg", "image/png", "image/webp", "image/gif", "image/bmp", "image/avif",
})


class ImageError(Exception):
    pass


@dataclass(frozen=True)
class Attachment:
    reference: str
    candidate: str
    content: bytes | None = None
    from_file: bool = False


def _is_image_file(part: File) -> bool:
    for attr in ("mime", "mime_type", "media_type", "content_type"):
        value = getattr(part, attr, "")
        if isinstance(value, str) and value.split(";", 1)[0].strip().casefold() in IMAGE_FILE_MIME_TYPES:
            return True
    name = getattr(part, "name", "") or ""
    raw_file = getattr(part, "file_", "") or ""
    url = getattr(part, "url", "") or ""
    candidates = [name]
    if raw_file:
        candidates.append(urlsplit(raw_file).path if raw_file.startswith(("http://", "https://", "file://")) else raw_file)
    if url:
        candidates.append(urlsplit(url).path)
    for item in candidates:
        suffix = Path(item).suffix.casefold()
        if suffix in IMAGE_FILE_EXTENSIONS:
            return True
    return False


def _is_readable_ref(value: str) -> bool:
    if not value:
        return False
    if value.startswith(("https://", "http://", "base64://", "data:", "file://")):
        return True
    return Path(value).is_absolute()


def _file_attachment(part: File) -> Attachment | None:
    if not _is_image_file(part):
        return None
    # 不能直接读取 part.file 属性，否则在异步上下文中会触发同步下载警告。
    url = getattr(part, "url", "") or ""
    raw_file = getattr(part, "file_", "") or ""
    readable_file = raw_file if _is_readable_ref(raw_file) else ""
    reference = url or readable_file
    candidate = readable_file or reference
    if not reference and not candidate:
        return None
    return Attachment(reference, candidate, from_file=True)


def _find_media_part(parts) -> Image | File | None:
    image = next((part for part in parts if isinstance(part, Image)), None)
    if image is not None:
        return image
    return next((part for part in parts if isinstance(part, File) and _is_image_file(part)), None)


def find_attachment(event: AstrMessageEvent) -> Attachment | None:
    messages = event.get_messages()
    part = _find_media_part(messages)
    if part is None:
        part = next(
            (
                found
                for reply in messages if isinstance(reply, Reply)
                if (found := _find_media_part(reply.chain or [])) is not None
            ),
            None,
        )
    if part is None:
        return None
    if isinstance(part, File):
        return _file_attachment(part)

    # OneBot 的 file 可能只是文件 ID。存在下载 URL 时仅采用明确的可读替代来源。
    file = part.file or ""
    readable_file = _is_readable_ref(file)
    reference = part.url or (file if readable_file else part.path or file)
    candidate = part.path or (file if readable_file else reference)
    return Attachment(reference, candidate)


def _read_local(value: str) -> bytes:
    if value.startswith(("base64://", "data:")):
        encoded = value.partition(",")[2] if value.startswith("data:") else value[9:]
        if len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
            raise ValueError("图片过大")
        return base64.b64decode(encoded, validate=True)
    path = Path(url2pathname(urlsplit(value).path)) if value.startswith("file://") else Path(value)
    if not path.is_file():
        raise ValueError("图片文件不可用")
    with path.open("rb") as stream:
        return stream.read(MAX_IMAGE_BYTES + 1)


async def _read_image(value: str) -> bytes:
    if not value:
        raise ValueError("图片引用为空")
    async with asyncio.timeout(IMAGE_READ_TIMEOUT):
        if not value.startswith(("http://", "https://")):
            return await asyncio.to_thread(_read_local, value)
        async with httpx.AsyncClient(follow_redirects=True, trust_env=False) as client:
            async with client.stream("GET", value) as response:
                response.raise_for_status()
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_IMAGE_BYTES:
                        raise ValueError("图片过大")
                return bytes(content)


def _inspect(content: bytes) -> tuple[int, str, str]:
    if not 0 < len(content) <= MAX_IMAGE_BYTES:
        raise ValueError("图片内容大小不受支持")
    with PillowImage.open(BytesIO(content)) as image:
        if image.width * image.height > MAX_IMAGE_PIXELS:
            raise ValueError("图片像素过多")
        image_format = image.format
        media_type = PillowImage.MIME.get(image_format)
        if not media_type or not media_type.startswith("image/"):
            raise ValueError("图片格式不受支持")
        pixels = list(ImageOps.exif_transpose(image).convert("L").resize(
            (9, 8), PillowImage.Resampling.LANCZOS
        ).getdata())
    fingerprint = 0
    for y in range(8):
        for x in range(8):
            index = y * 9 + x
            fingerprint = (fingerprint << 1) | (pixels[index] > pixels[index + 1])
    return fingerprint, media_type, image_format.lower()


def dhash_similarity(reference: int, candidate: int) -> float:
    return 1 - (reference ^ candidate).bit_count() / 64


async def compute_dhash(content: bytes) -> int | None:
    try:
        fingerprint, _, _ = await asyncio.to_thread(_inspect, content)
        return fingerprint
    except (OSError, ValueError, PillowImage.DecompressionBombError):
        return None


async def inspect_image(content: bytes, label: str) -> tuple[SearchImage, int]:
    try:
        fingerprint, media_type, extension = await asyncio.to_thread(_inspect, content)
    except (OSError, ValueError, PillowImage.DecompressionBombError) as exc:
        logger.warning("%s解码失败（%s）", label, type(exc).__name__)
        raise ImageError(f"无法读取或解码{label}，请重新发送图片。") from None
    return SearchImage(content, media_type, f"image.{extension}"), fingerprint


async def _load(
    value: str, label: str, search_id: str, stage: str, cached: bytes | None = None
) -> tuple[SearchImage, int]:
    started = monotonic()
    if cached is not None:
        content = cached
        log_stage(search_id, f"{stage}_read", started)
    else:
        try:
            content = await _read_image(value)
        except (OSError, ValueError, TimeoutError, httpx.HTTPError) as exc:
            log_stage(search_id, f"{stage}_read", started, "failed")
            logger.warning("%s读取失败（%s）", label, type(exc).__name__)
            raise ImageError(f"无法读取或解码{label}，请重新发送图片。") from None
        except asyncio.CancelledError:
            log_stage(search_id, f"{stage}_read", started, "cancelled")
            raise
        log_stage(search_id, f"{stage}_read", started)
    started = monotonic()
    outcome = "failed"
    try:
        result = await inspect_image(content, label)
        outcome = "ok"
        return result
    finally:
        log_stage(search_id, f"{stage}_decode_hash", started, outcome)


async def cache_file_attachment(attachment: Attachment) -> Attachment | None:
    """下载并校验 File 组件中的图片字节，供会话上下文缓存；失败时返回 None。"""
    sources = list(dict.fromkeys(source for source in (attachment.candidate, attachment.reference) if source))
    if not sources:
        return None
    last_exc: Exception | None = None
    for source in sources:
        try:
            content = await _read_image(source)
            await inspect_image(content, "文件图片")
            return replace(attachment, content=content)
        except (ImageError, OSError, ValueError, TimeoutError, httpx.HTTPError) as exc:
            last_exc = exc
    logger.warning("文件图片缓存失败（%s）", type(last_exc).__name__ if last_exc else "Unknown")
    return None


async def reference_hash(attachment: Attachment, search_id: str = "") -> int:
    started = monotonic()
    try:
        _, fingerprint = await _load(attachment.reference, "参考图片", search_id, "reference", attachment.content)
        return fingerprint
    finally:
        log_stage(search_id, "reference_task", started, "finished")


async def verified_image(attachment: Attachment, reference: int, threshold: float, search_id: str = "") -> SearchImage:
    image, candidate = await _load(attachment.candidate, "待搜索图片", search_id, "candidate", attachment.content)
    started = monotonic()
    similarity = 1 - (reference ^ candidate).bit_count() / 64
    log_stage(search_id, "identity_check", started, "ok" if similarity >= threshold else "mismatch")
    if similarity < threshold:
        raise ImageError(
            f"待搜索图片与参考图片不一致（{similarity:.1%}，阈值 {threshold:.1%}），请重新发送图片。"
        )
    # 待搜图为本地文件时，也可使用已与它比对过的附件地址；File 组件的临时下载链不直接交给引擎。
    image_url = None if attachment.from_file else next(
        (value for value in (attachment.candidate, attachment.reference)
         if value.startswith(("https://", "http://"))),
        None,
    )
    return replace(image, image_url=image_url) if image_url else image
