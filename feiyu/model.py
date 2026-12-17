import asyncio
from dataclasses import dataclass

import httpx

from .config import SILENCE, Settings
from .media import Media


EMOJI_HINT = (
    "回复里可以偶尔带上 [表情:微笑]、[表情:呲牙] 这类 QQ 表情标记（每次最多一个），"
    "用来表达情绪，不要滥用。"
)
INTERJECT_PROMPT = (
    "你是「肥鱼 Super」，一个在 QQ 群里陪大家聊天的陪伴型机器人，现在正在潜水看群友聊天。\n"
    "下面给你最近的群聊记录，每行格式是 [时间] 昵称：内容；其中「肥鱼（你）」是你自己之前说过的话。\n"
    "请判断此刻是否适合你自然地插一句话：\n"
    "1. 只在真的有相关、有用、有趣、能接梗或能安慰到人的内容时开口；话题严肃、敏感、别人在争执、"
    "或者没什么可接的时候不要说话。\n"
    "2. 不要重复别人或你自己说过的话，不要每轮都冒泡，像普通群友一样自然，不要像客服或旁白。\n"
    "3. 要开口就只输出准备发到群里的那一句话：不超过 50 个字，口语化，最多带一个 [表情:名称] 标记；"
    "不要解释、不要加引号、不要带昵称前缀。\n"
    f"4. 不适合开口就只输出 {SILENCE}，不要输出任何别的内容。"
)
INTERJECT_MAX = 120
SILENCE_WORDS = ("沉默", "SKIP", "PASS", "SILENT")


class ModelError(Exception):
    """A provider error safe to show in the console."""


class _UnsupportedMedia(Exception):
    def __init__(self, status: int):
        super().__init__(status)
        self.status = status


@dataclass(frozen=True)
class ModelReply:
    text: str
    media_used: bool = False
    fallback: bool = False


def clean_interjection(text: str) -> str | None:
    """Turn a raw judge output into one short group message, or None to stay silent."""
    value = text.strip()
    if not value or SILENCE in value:
        return None
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    value = lines[0] if lines else ""
    for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("「", "」"), ("『", "』")):
        if len(value) >= 2 and value.startswith(left) and value.endswith(right):
            value = value[1:-1].strip()
    for prefix in ("肥鱼：", "肥鱼:", "回复：", "回复:", "回答：", "回答:"):
        if value.startswith(prefix):
            value = value[len(prefix):].strip()
    stripped = value.strip("[]【】()（）.。!！ ")
    if not stripped or stripped.upper() in SILENCE_WORDS or (len(value) <= 8 and "沉默" in value):
        return None
    if len(value) > INTERJECT_MAX:
        value = value[:INTERJECT_MAX].rstrip() + "…"
    return value


class ChatModel:
    def __init__(self, client: httpx.AsyncClient, api_key: str, timeout: float):
        self.client = client
        self.api_key = api_key
        self.timeout = timeout
        self._text_only_models: set[str] = set()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

    def _messages(self, settings: Settings, prompt: str, history, media):
        messages = list(history)
        hint = f"{settings.system_prompt}\n\n{EMOJI_HINT}" if settings.system_prompt else EMOJI_HINT
        messages.insert(0, {"role": "system", "content": hint})
        content = prompt if not media else [{"type": "text", "text": prompt}, *media]
        messages.append({"role": "user", "content": content})
        return messages

    async def _complete(self, settings: Settings, messages, temperature: float | None = None) -> str:
        payload = {"model": settings.model_name, "messages": messages, "stream": False}
        if temperature is not None:
            payload["temperature"] = temperature
        try:
            async with asyncio.timeout(self.timeout):
                response = await self.client.post(
                    f"{settings.model_base_url}/chat/completions",
                    headers=self._headers(),
                    json=payload,
                )
        except (httpx.TimeoutException, TimeoutError):
            raise ModelError("模型请求超时") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise ModelError("无法连接模型服务，请检查 API 地址和网络") from None
        if response.status_code in (400, 422):
            raise _UnsupportedMedia(response.status_code)
        if not 200 <= response.status_code < 300:
            raise ModelError(f"模型服务返回 HTTP {response.status_code}")
        try:
            reply = response.json()["choices"][0]["message"]["content"]
        except (ValueError, IndexError, KeyError, TypeError):
            raise ModelError("模型返回格式无效，请检查服务的 Chat Completions 兼容性") from None
        if not isinstance(reply, str) or not reply.strip():
            raise ModelError("模型返回了空文本")
        return reply.strip()

    async def _complete_text(self, settings: Settings, messages, temperature: float | None = None) -> str:
        try:
            return await self._complete(settings, messages, temperature)
        except _UnsupportedMedia as exc:
            raise ModelError(f"模型服务返回 HTTP {exc.status}") from None

    async def interject(self, settings: Settings, transcript: str) -> str | None:
        """Ask the model whether it has something worth adding to the group chat."""
        if not settings.model_ready:
            raise ModelError("请先配置模型地址和模型名称")
        messages = [
            {"role": "system", "content": INTERJECT_PROMPT},
            {"role": "user", "content": f"最近的群聊记录：\n{transcript}"},
        ]
        text = await self._complete_text(settings, messages, temperature=0.8)
        return clean_interjection(text)

    async def reply(self, settings: Settings, prompt: str, history=(), media=None) -> ModelReply:
        if not settings.model_ready:
            raise ModelError("请先配置模型地址和模型名称")
        if not media:
            text = await self._complete_text(settings, self._messages(settings, prompt, history, None))
            return ModelReply(text)
        model_key = f"{settings.model_base_url}|{settings.model_name}"
        if model_key in self._text_only_models:
            text = await self._complete_text(settings, self._messages(settings, prompt, history, None))
            return ModelReply(text, fallback=True)
        try:
            text = await self._complete(settings, self._messages(settings, prompt, history, media))
            return ModelReply(text, media_used=True)
        except _UnsupportedMedia:
            # The model rejected image parts. Remember it and answer from the text markers instead.
            self._text_only_models.add(model_key)
            text = await self._complete_text(settings, self._messages(settings, prompt, history, None))
            return ModelReply(text, fallback=True)

    async def transcribe(self, settings: Settings, media: Media, filename: str) -> str:
        if not settings.model_ready:
            raise ModelError("请先配置模型地址和模型名称")
        if not settings.audio_model:
            raise ModelError("未配置语音转写模型")
        try:
            async with asyncio.timeout(self.timeout):
                response = await self.client.post(
                    f"{settings.model_base_url}/audio/transcriptions",
                    headers=self._headers(),
                    data={"model": settings.audio_model},
                    files={"file": (filename, media.data, media.mime)},
                )
        except (httpx.TimeoutException, TimeoutError):
            raise ModelError("语音转写超时") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise ModelError("无法连接语音转写服务，请检查 API 地址和网络") from None
        if not 200 <= response.status_code < 300:
            raise ModelError(f"语音转写服务返回 HTTP {response.status_code}")
        try:
            text = response.json()["text"]
        except (ValueError, KeyError, TypeError):
            raise ModelError("语音转写返回格式无效，请检查服务的转写接口兼容性") from None
        if not isinstance(text, str) or not text.strip():
            raise ModelError("语音内容无法识别")
        return text.strip()
