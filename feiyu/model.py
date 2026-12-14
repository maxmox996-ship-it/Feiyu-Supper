import asyncio

import httpx

from .config import Settings


class ModelError(Exception):
    """A provider error safe to show in the console."""


class ChatModel:
    def __init__(self, client: httpx.AsyncClient, api_key: str, timeout: float):
        self.client = client
        self.api_key = api_key
        self.timeout = timeout

    async def reply(self, settings: Settings, prompt: str, history=()) -> str:
        if not settings.model_ready:
            raise ModelError("请先配置模型地址和模型名称")
        messages = list(history)
        if settings.system_prompt:
            messages.insert(0, {"role": "system", "content": settings.system_prompt})
        messages.append({"role": "user", "content": prompt})
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}

        try:
            async with asyncio.timeout(self.timeout):
                response = await self.client.post(
                    f"{settings.model_base_url}/chat/completions",
                    headers=headers,
                    json={"model": settings.model_name, "messages": messages, "stream": False},
                )
            response.raise_for_status()
        except (httpx.TimeoutException, TimeoutError):
            raise ModelError("模型请求超时") from None
        except httpx.HTTPStatusError as exc:
            raise ModelError(f"模型服务返回 HTTP {exc.response.status_code}") from None
        except (httpx.RequestError, httpx.InvalidURL):
            raise ModelError("无法连接模型服务，请检查 API 地址和网络") from None

        try:
            reply = response.json()["choices"][0]["message"]["content"]
        except (ValueError, IndexError, KeyError, TypeError):
            raise ModelError("模型返回格式无效，请检查服务的 Chat Completions 兼容性") from None
        if not isinstance(reply, str) or not reply.strip():
            raise ModelError("模型返回了空文本")
        return reply.strip()
