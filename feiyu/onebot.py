import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import re
import time
from uuid import uuid4

from fastapi import WebSocket, WebSocketDisconnect

from .config import Settings
from .model import ChatModel, ModelError
from .store import Store


CQ_CODE = re.compile(r"\[CQ:([a-zA-Z0-9_]+)((?:,[^\]\r\n]*)?)\]")
MAX_QUEUED = 32
MAX_TEXT = 4000


def account_id(value) -> str | None:
    if isinstance(value, (int, str)) and not isinstance(value, bool):
        value = str(value)
        if 1 <= len(value) <= 20 and value.isascii() and value.isdecimal() and value[0] != "0":
            return value
    return None


@dataclass(frozen=True)
class Message:
    bot_id: str
    sender_id: str
    group_id: str | None
    message_id: str | None
    text: str
    may_reset: bool

    @property
    def session_key(self):
        if self.group_id:
            return f"{self.bot_id}:group:{self.group_id}"
        return f"{self.bot_id}:private:{self.sender_id}"


def extract_text(payload, bot_id: str) -> tuple[str, bool]:
    parts = []
    mentioned = False
    if isinstance(payload, list):
        for segment in payload:
            if not isinstance(segment, dict) or not isinstance(segment.get("data"), dict):
                continue
            data = segment["data"]
            if segment.get("type") == "text" and isinstance(data.get("text"), str):
                parts.append(data["text"])
            elif segment.get("type") == "at" and account_id(data.get("qq")) == bot_id:
                mentioned = True
        return "".join(parts).strip(), mentioned

    if isinstance(payload, str):
        last = 0
        for match in CQ_CODE.finditer(payload):
            parts.append(payload[last:match.start()])
            fields = dict(part.split("=", 1) for part in match[2].split(",") if "=" in part)
            if match[1] == "at" and fields.get("qq") == bot_id:
                mentioned = True
            last = match.end()
        parts.append(payload[last:])
        text = "".join(parts).replace("&#91;", "[").replace("&#93;", "]").replace("&amp;", "&")
        return text.strip(), mentioned
    return "", False


def parse_message(event: dict, bot_id: str, settings: Settings) -> Message | None:
    if event.get("post_type") != "message":
        return None
    kind = event.get("message_type")
    if kind not in ("private", "group"):
        return None
    sender_id = account_id(event.get("user_id"))
    if not sender_id or sender_id == bot_id:
        return None

    payload = event.get("message")
    if payload is None:
        payload = event.get("raw_message")
    text, mentioned = extract_text(payload, bot_id)
    if not text:
        return None
    group_id = None
    if kind == "group":
        group_id = account_id(event.get("group_id"))
        if group_id is None or group_id not in settings.group_ids or not mentioned:
            return None
    elif not settings.private_enabled:
        return None

    sender = event.get("sender")
    role = sender.get("role") if isinstance(sender, dict) else None
    message_id = event.get("message_id")
    if type(message_id) not in (int, str):
        message_id = None
    return Message(
        bot_id, sender_id, group_id, str(message_id) if message_id is not None else None,
        text, not group_id or role in ("owner", "admin"),
    )


class ActionError(Exception):
    """A OneBot send failure safe to show in the console."""


class OneBotConnection:
    def __init__(self, socket: WebSocket, bot_id: str | None, timeout: float):
        self.socket = socket
        self.bot_id = bot_id
        self.timeout = timeout
        self.pending = {}
        self.closed = False
        self.last_delivery: dict | None = None

    async def send_text(self, message: Message, text: str):
        action, field, target = (
            ("send_group_msg", "group_id", message.group_id) if message.group_id
            else ("send_private_msg", "user_id", message.sender_id)
        )
        echo = uuid4().hex
        result = asyncio.get_running_loop().create_future()
        self.pending[echo] = result
        try:
            if self.closed:
                raise ActionError("NapCat 已断开")
            async with asyncio.timeout(self.timeout):
                await self.socket.send_json({
                    "action": action,
                    "params": {
                        field: int(target),
                        "message": [{"type": "text", "data": {"text": text}}],
                    },
                    "echo": echo,
                })
                response = await result
            if response.get("status") != "ok" or response.get("retcode") != 0:
                code = response.get("retcode")
                detail = f"（返回码 {code}）" if type(code) is int else ""
                raise ActionError(f"NapCat 拒绝发送回复{detail}")
            self.last_delivery = {"ok": True, "at": time.time()}
        except TimeoutError:
            raise ActionError("等待 NapCat 确认发送超时") from None
        except (OSError, RuntimeError, WebSocketDisconnect):
            raise ActionError("NapCat 已断开") from None
        finally:
            self.pending.pop(echo, None)

    def resolve(self, event: dict):
        echo = event.get("echo")
        future = self.pending.get(echo) if isinstance(echo, str) else None
        if future is not None and not future.done():
            future.set_result(event)


class OneBot:
    def __init__(self, store: Store, model: ChatModel, timeout: float):
        self.store = store
        self.model = model
        self.timeout = timeout
        self.connection: OneBotConnection | None = None
        self.seen = OrderedDict()
        self.last_event_at: float | None = None
        self.connected_at: float | None = None
        self.lanes: dict[str, asyncio.Task] = {}

    def status(self) -> dict:
        return {
            "connected": self.connection is not None and not self.connection.closed,
            "bot_id": self.connection.bot_id if self.connection else None,
            "connected_at": self.connected_at,
            "last_event_at": self.last_event_at,
            "last_delivery": self.connection.last_delivery if self.connection else None,
        }

    def is_duplicate(self, message: Message) -> bool:
        if message.message_id is None:
            return False
        now = time.monotonic()
        while self.seen and (next(iter(self.seen.values())) < now - 600):
            self.seen.popitem(last=False)
        key = (message.session_key, message.message_id)
        if key in self.seen:
            return True
        if len(self.seen) >= 2048:
            self.seen.popitem(last=False)
        self.seen[key] = now
        return False

    async def serve(self, socket: WebSocket):
        if self.connection is not None:
            await socket.close(code=1008)
            return
        connection = OneBotConnection(socket, account_id(socket.headers.get("x-self-id")), self.timeout)
        self.connection = connection
        tasks: set[asyncio.Task] = set()
        accepted = False
        try:
            await socket.accept()
            accepted = True
            self.connected_at = time.time()
            self.last_event_at = None
            self.store.log("onebot", "info", "NapCat 反向 WebSocket 已连接")
            while True:
                frame = await socket.receive()
                if frame["type"] == "websocket.disconnect":
                    break
                try:
                    payload = frame.get("text")
                    event = json.loads(payload if payload is not None else frame.get("bytes"))
                except (ValueError, TypeError):
                    self.store.log("onebot", "warning", "收到无效 JSON 事件")
                    continue
                if not isinstance(event, dict):
                    continue
                if "echo" in event and "post_type" not in event:
                    connection.resolve(event)
                    continue
                event_bot_id = account_id(event.get("self_id"))
                if not connection.bot_id:
                    connection.bot_id = event_bot_id
                if not connection.bot_id or (event_bot_id and event_bot_id != connection.bot_id):
                    continue
                self.last_event_at = time.time()
                if event.get("post_type") != "message":
                    continue
                settings = self.store.load_settings()
                message = parse_message(event, connection.bot_id, settings)
                if not message:
                    continue
                if len(tasks) >= MAX_QUEUED:
                    self.store.log("onebot", "warning", "处理队列已满，跳过一条消息")
                    continue
                if self.is_duplicate(message):
                    continue
                key = message.session_key
                task = asyncio.create_task(
                    self.handle_after(self.lanes.get(key), connection, message, settings)
                )
                self.lanes[key] = task
                tasks.add(task)

                def completed(done, session_key=key):
                    tasks.discard(done)
                    if self.lanes.get(session_key) is done:
                        del self.lanes[session_key]

                task.add_done_callback(completed)
        except WebSocketDisconnect:
            pass
        finally:
            connection.closed = True
            pending = tuple(tasks)
            for task in pending:
                task.cancel()
            try:
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            finally:
                self.connection = None
                if accepted:
                    self.store.log("onebot", "warning", "NapCat 反向 WebSocket 已断开")

    async def handle_after(self, previous, connection, message, settings):
        if previous:
            await previous
        try:
            await self.handle(connection, message, settings)
        except ActionError as exc:
            connection.last_delivery = {"ok": False, "detail": str(exc), "at": time.time()}
            self.store.log("onebot", "error", str(exc))
        except Exception:
            self.store.log("system", "error", "处理 QQ 消息失败，请检查服务和数据目录")

    async def handle(self, connection, message, settings):
        if message.text == "/ping":
            await connection.send_text(message, "pong · 肥鱼 Super 在线")
            self.store.log("onebot", "info", "QQ 消息收发测试成功")
            return
        if message.text == "/reset":
            if not message.may_reset:
                await connection.send_text(message, "群主或管理员可清理本群对话。")
                return
            self.store.reset(message.session_key)
            await connection.send_text(message, "已清理当前对话。")
            self.store.log("system", "info", "已清理一个 QQ 会话")
            return
        if len(message.text) > MAX_TEXT:
            await connection.send_text(message, f"请将消息缩短到 {MAX_TEXT} 字以内后重试。")
            return
        history = self.store.history(message.session_key, settings.history_turns)
        try:
            reply = await self.model.reply(settings, message.text, history)
        except ModelError as exc:
            self.store.log("model", "error", str(exc))
            await connection.send_text(message, "暂时无法生成回复，请稍后重试。")
            return
        if len(reply) > MAX_TEXT:
            suffix = "\n…（回复过长，已截断）"
            reply = reply[:MAX_TEXT - len(suffix)] + suffix
        await connection.send_text(message, reply)
        self.store.remember(message.session_key, message.text, reply, settings.history_turns)
        self.store.log("onebot", "info", "已发送群聊回复" if message.group_id else "已发送私聊回复")
