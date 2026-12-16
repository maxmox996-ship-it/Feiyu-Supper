import asyncio
import base64
import binascii
from dataclasses import dataclass
import re
from urllib.parse import urlsplit

import httpx


MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_AUDIO_BYTES = 10 * 1024 * 1024
MAX_WEB_IMAGES = 4
MAX_MODEL_IMAGES = 4

IMAGE_TYPES = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/gif": "gif",
    "image/webp": "webp",
}
AUDIO_TYPES = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "audio/ogg": "ogg",
    "audio/webm": "webm",
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "audio/flac": "flac",
}
TRANSCRIBE_TYPES = {"mp3", "wav", "ogg", "webm", "m4a", "flac", "mp4"}
DATA_URL = re.compile(
    r"^data:([a-zA-Z0-9.+-]+/[a-zA-Z0-9.+-]+)(?:;[^;,]*)*;base64,([A-Za-z0-9+/=\s]+)$"
)


class MediaError(Exception):
    """A media problem safe to show in the console."""


@dataclass(frozen=True)
class Media:
    data: bytes
    mime: str

    @property
    def extension(self) -> str:
        return (IMAGE_TYPES.get(self.mime) or AUDIO_TYPES.get(self.mime) or "bin")


def _normalize_mime(value: str | None) -> str:
    return (value or "").split(";", 1)[0].strip().lower()


def _sniff(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"ID3") or data[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2"):
        return "audio/mpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data.startswith(b"OggS"):
        return "audio/ogg"
    if data.startswith(b"\x1aE\xdf\xa3"):
        return "audio/webm"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "audio/mp4"
    if data.startswith(b"fLaC"):
        return "audio/flac"
    return ""


class MediaFetcher:
    def __init__(self, client: httpx.AsyncClient, timeout: float = 10.0):
        self.client = client
        self.timeout = timeout

    def inspect(self, data: bytes, header: str | None, kind: str) -> Media:
        limit = MAX_IMAGE_BYTES if kind == "image" else MAX_AUDIO_BYTES
        if len(data) > limit:
            raise MediaError("附件过大")
        if not data:
            raise MediaError("附件内容为空")
        table = IMAGE_TYPES if kind == "image" else AUDIO_TYPES
        mime = _normalize_mime(header)
        if mime not in table:
            mime = _sniff(data)
        if mime not in table:
            raise MediaError("不支持的图片格式" if kind == "image" else "不支持的语音格式")
        if kind == "audio" and table[mime] not in TRANSCRIBE_TYPES:
            raise MediaError("不支持的语音格式")
        return Media(data, mime)

    async def fetch(self, url: str, kind: str) -> Media:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise MediaError("附件地址无效")
        limit = MAX_IMAGE_BYTES if kind == "image" else MAX_AUDIO_BYTES
        try:
            async with asyncio.timeout(self.timeout):
                async with self.client.stream("GET", url) as response:
                    if response.status_code >= 400:
                        raise MediaError("附件下载失败")
                    buffer = bytearray()
                    async for chunk in response.aiter_bytes():
                        buffer.extend(chunk)
                        if len(buffer) > limit:
                            raise MediaError("附件过大")
                    header = response.headers.get("content-type")
        except (httpx.TimeoutException, TimeoutError):
            raise MediaError("附件下载超时") from None
        except (httpx.HTTPError, OSError):
            raise MediaError("附件下载失败") from None
        return self.inspect(bytes(buffer), header, kind)

    def decode_bytes(self, data: bytes, header: str | None, kind: str) -> Media:
        return self.inspect(data, header, kind)


def decode_data_url(value: str, kind: str) -> Media:
    """Decode a browser `data:image/...;base64,...` or `data:audio/...;base64,...` payload."""
    if not isinstance(value, str) or len(value) > MAX_AUDIO_BYTES * 3 // 2:
        raise MediaError("附件过大")
    match = DATA_URL.match(value.strip())
    if not match:
        raise MediaError("附件数据无效")
    header, payload = match.group(1), match.group(2)
    try:
        data = base64.b64decode("".join(payload.split()), validate=True)
    except (binascii.Error, ValueError):
        raise MediaError("附件数据无效") from None
    table = IMAGE_TYPES if kind == "image" else AUDIO_TYPES
    limit = MAX_IMAGE_BYTES if kind == "image" else MAX_AUDIO_BYTES
    if len(data) > limit:
        raise MediaError("附件过大")
    mime = _normalize_mime(header)
    if mime not in table:
        mime = _sniff(data)
    if mime not in table:
        raise MediaError("不支持的图片格式" if kind == "image" else "不支持的语音格式")
    if kind == "audio" and table[mime] not in TRANSCRIBE_TYPES:
        raise MediaError("不支持的语音格式")
    return Media(data, mime)


async def load_media(fetcher: MediaFetcher, attachment, kind: str) -> Media:
    """Load media from a OneBot attachment (http URL, or base64:// inline payload)."""
    if attachment.url:
        return await fetcher.fetch(attachment.url, kind)
    file_value = attachment.file or ""
    if file_value.startswith(("http://", "https://")):
        return await fetcher.fetch(file_value, kind)
    if file_value.startswith("base64://"):
        raw = file_value[len("base64://"):]
        limit = MAX_IMAGE_BYTES if kind == "image" else MAX_AUDIO_BYTES
        if len(raw) > limit * 3 // 2 + 1024:
            raise MediaError("附件过大")
        try:
            data = base64.b64decode("".join(raw.split()), validate=True)
        except (binascii.Error, ValueError):
            raise MediaError("附件数据无效") from None
        return fetcher.decode_bytes(data, None, kind)
    raise MediaError("附件缺少下载地址")


def image_part(media: Media) -> dict:
    encoded = base64.b64encode(media.data).decode("ascii")
    return {"type": "image_url", "image_url": {"url": f"data:{media.mime};base64,{encoded}"}}


def audio_filename(media: Media) -> str:
    return f"voice.{media.extension}"
