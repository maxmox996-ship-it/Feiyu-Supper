import asyncio
from dataclasses import dataclass

import httpx

from .config import Settings
from .media import Media


EMOJI_HINT = (
    "回复里可以偶尔带上 [表情:微笑]、[表情:呲牙] 这类 QQ 表情标记（每次最多一个），"
    "用来表达情绪，不要滥用。"
)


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

    async def _complete(self, settings: Settings, messages) -> str:
        try:
            async with asyncio.timeout(self.timeout):
                response = await self.client.post(
                    f"{settings.model_base_url}/chat/completions",
                    headers=self._headers(),
                    json={"model": settings.model_name, "messages": messages, "stream": False},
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

    async def _complete_text(self, settings: Settings, messages) -> str:
        try:
            return await self._complete(settings, messages)
        except _UnsupportedMedia as exc:
            raise ModelError(f"模型服务返回 HTTP {exc.status}") from None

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
