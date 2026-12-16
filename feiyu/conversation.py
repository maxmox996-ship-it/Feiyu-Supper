from dataclasses import dataclass
import time
from urllib.parse import urlsplit

from .config import Settings
from .media import (
    MAX_MODEL_IMAGES,
    MAX_WEB_IMAGES,
    Media,
    MediaError,
    MediaFetcher,
    audio_filename,
    decode_data_url,
    image_part,
)
from .model import ChatModel, ModelError
from .persona import Persona
from .store import Store


MAX_TEXT = 4000


class InputError(Exception):
    """A user-facing problem with a submitted message, safe to return as HTTP 400."""


@dataclass(frozen=True)
class ReplyResult:
    session_key: str
    text: str
    elapsed_ms: int
    multimodal: bool = False
    fallback: bool = False
    transcript: str = ""


class Conversation:
    """Channel-independent pipeline: media -> transcript -> model -> memory -> persona."""

    def __init__(self, store: Store, model: ChatModel, persona: Persona, media: MediaFetcher):
        self.store = store
        self.model = model
        self.persona = persona
        self.media = media

    async def _load(self, value: str, kind: str) -> Media:
        if not isinstance(value, str) or not value.strip():
            raise MediaError("附件数据无效")
        value = value.strip()
        if value.startswith("data:"):
            return decode_data_url(value, kind)
        parts = urlsplit(value)
        if parts.scheme in ("http", "https") and parts.hostname:
            return await self.media.fetch(value, kind)
        raise MediaError("附件地址无效")

    async def send(
        self,
        session_key: str,
        text: str = "",
        *,
        images=(),
        audio: str | None = None,
        settings: Settings | None = None,
        reason: str = "回复",
        source: str = "web",
        label: str = "对话",
    ) -> ReplyResult:
        settings = settings or self.store.load_settings()
        prompt = (text or "").strip()
        values = list(images)
        if not prompt and not values and audio is None:
            raise InputError("请输入消息")
        if len(values) > MAX_WEB_IMAGES:
            raise InputError(f"一次最多发送 {MAX_WEB_IMAGES} 张图片")

        parts: list[dict] = []
        markers: list[str] = []
        for value in values:
            try:
                media = await self._load(value, "image")
            except MediaError as exc:
                raise InputError(f"图片无效：{exc}") from None
            if settings.vision_enabled and len(parts) < MAX_MODEL_IMAGES:
                parts.append(image_part(media))
            markers.append("[图片]")

        transcript = ""
        if audio is not None:
            try:
                media = await self._load(audio, "audio")
            except MediaError as exc:
                raise InputError(f"语音无效：{exc}") from None
            if not settings.audio_model:
                raise InputError("请先在「模型与消息」中填写语音转写模型")
            try:
                transcript = await self.model.transcribe(settings, media, audio_filename(media))
            except ModelError as exc:
                self.store.log("model", "error", f"{label}语音转写失败 · {exc}")
                raise
            markers.append(f"[语音内容：{transcript}]")

        display = " ".join(part for part in (prompt, *markers) if part)
        if len(display) > MAX_TEXT:
            raise InputError(f"消息与附件说明请控制在 {MAX_TEXT} 字以内")

        history = self.store.history(session_key, settings.history_turns)
        started = time.monotonic()
        try:
            result = await self.model.reply(settings, display, history, media=parts or None)
        except ModelError as exc:
            self.store.log("model", "error", f"{label}失败 · {exc}")
            raise
        self.store.remember(session_key, display, result.text, settings.history_turns)
        self.persona.react(reason=reason)
        if result.fallback:
            self.store.log("model", "warning", "模型不支持图片输入，已回退为文字标记")
        detail = f"{label}已回复"
        if result.media_used:
            detail += " · 图片理解"
        if transcript:
            detail += " · 语音转写"
        self.store.log(source, "info", detail)
        return ReplyResult(
            session_key=session_key,
            text=result.text,
            elapsed_ms=round((time.monotonic() - started) * 1000),
            multimodal=result.media_used,
            fallback=result.fallback,
            transcript=transcript,
        )
