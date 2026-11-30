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
from astrbot.api.message_components import Image, Reply
from PIL import Image as PillowImage
from PIL import ImageOps

from .diagnostics import log_stage
from .engines import SearchImage

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
IMAGE_READ_TIMEOUT = 10


class ImageError(Exception):
    pass


@dataclass(frozen=True)
class Attachment:
    reference: str
    candidate: str


def find_attachment(event: AstrMessageEvent) -> Attachment | None:
    messages = event.get_messages()
    image = next((part for part in messages if isinstance(part, Image)), None)
    if image is None:
        image = next(
            (
                part
                for reply in messages if isinstance(reply, Reply)
                for part in (reply.chain or []) if isinstance(part, Image)
            ),
            None,
        )
    if image is None:
        return None

    # OneBot 的 file 可能只是文件 ID。存在下载 URL 时仅采用明确的可读替代来源。
    file = image.file or ""
    readable_file = file.startswith(("https://", "http://", "base64://", "data:", "file://"))
    if file and not readable_file:
        readable_file = Path(file).is_absolute()
    reference = image.url or (file if readable_file else image.path or file)
    candidate = image.path or (file if readable_file else reference)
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


async def inspect_image(content: bytes, label: str) -> tuple[SearchImage, int]:
    try:
        fingerprint, media_type, extension = await asyncio.to_thread(_inspect, content)
    except (OSError, ValueError, PillowImage.DecompressionBombError) as exc:
        logger.warning("%s解码失败（%s）", label, type(exc).__name__)
        raise ImageError(f"无法读取或解码{label}，请重新发送图片。") from None
    return SearchImage(content, media_type, f"image.{extension}"), fingerprint


async def _load(value: str, label: str, search_id: str, stage: str) -> tuple[SearchImage, int]:
    started = monotonic()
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


async def reference_hash(attachment: Attachment, search_id: str = "") -> int:
    started = monotonic()
    try:
        _, fingerprint = await _load(attachment.reference, "参考图片", search_id, "reference")
        return fingerprint
    finally:
        log_stage(search_id, "reference_task", started, "finished")


async def verified_image(attachment: Attachment, reference: int, threshold: float, search_id: str = "") -> SearchImage:
    image, candidate = await _load(attachment.candidate, "待搜索图片", search_id, "candidate")
    started = monotonic()
    similarity = 1 - (reference ^ candidate).bit_count() / 64
    log_stage(search_id, "identity_check", started, "ok" if similarity >= threshold else "mismatch")
    if similarity < threshold:
        raise ImageError(
            f"待搜索图片与参考图片不一致（{similarity:.1%}，阈值 {threshold:.1%}），请重新发送图片。"
        )
    # 待搜图为本地文件时，也可使用已与它比对过的附件地址。
    image_url = next(
        (value for value in (attachment.candidate, attachment.reference)
         if value.startswith(("https://", "http://"))),
        None,
    )
    return replace(image, image_url=image_url) if image_url else image
