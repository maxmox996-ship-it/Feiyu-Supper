from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import hmac
from pathlib import Path
import time

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from .ambient import AmbientGroupChat
from .config import BOT_NAME, VERSION, WS_PATH, Runtime, Settings
from .conversation import Conversation, InputError
from .events import EventHub, event_stream
from .media import MAX_WEB_IMAGES, MediaFetcher
from .model import ChatModel, ModelError
from .onebot import MAX_TEXT, OneBot
from .persona import Persona
from .platforms import api_session_key, channel_catalog, describe_session, platform_label, valid_identifier
from .store import Store


STATIC = Path(__file__).parent / "static"
COOKIE_NAME = "feiyu_session"
SESSION_LIFETIME = 12 * 60 * 60
WEB_SESSION = "web:console"


class Login(BaseModel):
    token: str = Field(max_length=1024)


class Trial(BaseModel):
    prompt: str = Field(min_length=1, max_length=MAX_TEXT)


class Chat(BaseModel):
    prompt: str = Field(default="", max_length=MAX_TEXT)
    images: list[str] = Field(default_factory=list, max_length=MAX_WEB_IMAGES)
    audio: str | None = None


class ApiMessage(BaseModel):
    platform: str = Field(default="generic", max_length=24)
    session_id: str | None = Field(default=None, max_length=64)
    user_id: str | None = Field(default=None, max_length=64)
    group_id: str | None = Field(default=None, max_length=64)
    text: str = Field(default="", max_length=MAX_TEXT)
    images: list[str] = Field(default_factory=list, max_length=MAX_WEB_IMAGES)
    audio: str | None = None

    @field_validator("platform")
    @classmethod
    def check_platform(cls, value: str) -> str:
        return platform_label(value)

    @field_validator("session_id", "user_id", "group_id")
    @classmethod
    def check_identity(cls, value: str | None) -> str | None:
        return valid_identifier(value)

    @model_validator(mode="after")
    def require_identity(self):
        if not (self.session_id or self.user_id or self.group_id):
            raise ValueError("请提供 session_id、user_id 或 group_id 以区分会话")
        return self


class SessionReset(BaseModel):
    session: str = Field(min_length=1, max_length=200)


def matches(received: str, expected: str) -> bool:
    return hmac.compare_digest(received.encode(), expected.encode())


def session_signature(token: str, expiration: str) -> str:
    return hmac.new(token.encode(), f"feiyu-session:{expiration}".encode(), hashlib.sha256).hexdigest()


def mutation_header(request: Request):
    if request.headers.get("x-feiyu-request") != "1":
        raise HTTPException(403, "请从控制台发起操作")


def create_app(runtime: Runtime | None = None, model_transport=None, media_transport=None) -> FastAPI:
    runtime = runtime or Runtime.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        runtime.validate()
        hub = EventHub()
        store = Store(runtime.database, notify=hub.notify)
        store.initialize()
        store.log("system", "info", "肥鱼 Super 服务已启动")
        async with httpx.AsyncClient(transport=model_transport, follow_redirects=False) as client, \
                httpx.AsyncClient(transport=media_transport, follow_redirects=True) as media_client:
            model = ChatModel(client, runtime.model_api_key, runtime.model_timeout)
            persona = Persona(store)
            media = MediaFetcher(media_client, runtime.media_timeout)
            conversation = Conversation(store, model, persona, media)
            app.state.hub = hub
            app.state.store = store
            app.state.model = model
            app.state.persona = persona
            app.state.media = media
            app.state.conversation = conversation
            onebot = OneBot(store, model, runtime.action_timeout, persona, media)
            ambient = AmbientGroupChat(
                store, model, persona, onebot.send_group,
                is_connected=lambda: onebot.status()["connected"],
            )
            onebot.ambient = ambient
            app.state.onebot = onebot
            app.state.ambient = ambient
            app.state.trial = None
            try:
                yield
            finally:
                ambient.shutdown()

    app = FastAPI(title=BOT_NAME, version=VERSION, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request: Request, exc: RequestValidationError):
        issues = exc.errors()
        first = issues[0] if issues else {}
        location = first.get("loc", ())
        field = location[1] if len(location) > 1 else ""
        labels = {
            "model_base_url": "模型 API 地址", "model_name": "模型名称",
            "system_prompt": "系统提示词", "history_turns": "保留轮数",
            "group_ids": "群号", "prompt": "试聊消息", "audio_model": "语音转写模型",
            "proactive_enabled": "群聊陪伴开关", "proactive_cooldown_minutes": "冒泡最短间隔",
            "proactive_min_messages": "最少新消息数", "proactive_chance": "开口概率",
            "proactive_max_per_hour": "每小时最多冒泡次数",
            "platform": "平台标识", "session_id": "会话标识", "user_id": "用户标识",
            "group_id": "群标识", "text": "消息内容", "images": "图片", "audio": "语音",
            "session": "会话标识",
        }
        message = first.get("msg", "").removeprefix("Value error, ")
        if field in labels:
            detail = f"{labels[field]}：{message}"
        elif not field and first.get("type") == "value_error" and message:
            detail = message
        else:
            detail = "提交的数据格式无效"
        return JSONResponse({"detail": detail}, status_code=422)

    def admin_cookie_valid(request: Request) -> bool:
        cookie = request.cookies.get(COOKIE_NAME, "")
        expires, separator, signature = cookie.partition(".")
        return bool(
            separator and expires.isascii() and expires.isdecimal() and len(expires) <= 12
            and int(expires) > time.time()
            and matches(signature, session_signature(runtime.admin_token, expires))
        )

    def require_admin(request: Request):
        if admin_cookie_valid(request):
            return
        raise HTTPException(401, "请输入管理 Token")

    def require_api(request: Request):
        if not runtime.api_token:
            raise HTTPException(503, "开放接口未启用，请在环境变量设置 FEIYU_API_TOKEN 后重启服务")
        scheme, separator, token = request.headers.get("authorization", "").partition(" ")
        if not separator or scheme.lower() != "bearer" or not matches(token, runtime.api_token):
            raise HTTPException(401, "开放接口 Token 无效", headers={"WWW-Authenticate": "Bearer"})

    @app.get("/", include_in_schema=False)
    async def dashboard():
        return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/healthz")
    async def health():
        return {"ok": True}

    @app.post("/api/login", dependencies=[Depends(mutation_header)])
    async def login(body: Login, request: Request, response: Response):
        if not matches(body.token, runtime.admin_token):
            raise HTTPException(401, "管理 Token 不正确")
        expires = str(int(time.time()) + SESSION_LIFETIME)
        response.set_cookie(
            COOKIE_NAME, f"{expires}.{session_signature(runtime.admin_token, expires)}",
            max_age=SESSION_LIFETIME, httponly=True, samesite="strict",
            secure=request.url.scheme == "https",
        )
        return {"ok": True}

    @app.post("/api/logout", dependencies=[Depends(mutation_header)])
    async def logout(response: Response):
        response.delete_cookie(COOKIE_NAME)
        return {"ok": True}

    @app.get("/api/overview", dependencies=[Depends(require_admin)])
    async def overview(request: Request):
        store = request.app.state.store
        connection = request.app.state.onebot.status()
        hub = request.app.state.hub
        settings = store.load_settings()
        return JSONResponse({
            "version": VERSION,
            "connection": connection,
            "settings": settings.model_dump(),
            "model_key_set": bool(runtime.model_api_key),
            "trial": request.app.state.trial,
            "persona": request.app.state.persona.snapshot(connection["connected"]),
            "ambient": request.app.state.ambient.status(settings),
            "events": store.activity(),
            "ws_path": WS_PATH,
            "api_enabled": bool(runtime.api_token),
            "channels": channel_catalog(
                qq=connection, api_enabled=bool(runtime.api_token), web_session=WEB_SESSION,
            ),
            "realtime": {"listeners": hub.listeners, "revision": hub.revision},
        }, headers={"Cache-Control": "no-store"})

    @app.get("/api/persona", dependencies=[Depends(require_admin)])
    async def persona_state(request: Request):
        connection = request.app.state.onebot.status()
        return JSONResponse(
            request.app.state.persona.snapshot(connection["connected"]),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/chat", dependencies=[Depends(require_admin)])
    async def chat_history(request: Request):
        store = request.app.state.store
        settings = store.load_settings()
        return JSONResponse({
            "session": WEB_SESSION,
            "turns": store.recent_turns(WEB_SESSION, settings.history_turns),
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/chat", dependencies=[Depends(require_admin), Depends(mutation_header)])
    async def chat(body: Chat, request: Request):
        store = request.app.state.store
        settings = store.load_settings()
        try:
            result = await request.app.state.conversation.send(
                WEB_SESSION, body.prompt, images=body.images, audio=body.audio,
                settings=settings, reason="网页聊天", source="web", label="网页对话",
            )
        except InputError as exc:
            raise HTTPException(400, str(exc)) from None
        except ModelError as exc:
            raise HTTPException(502 if settings.model_ready else 400, str(exc)) from None
        return {
            "reply": result.text,
            "elapsed_ms": result.elapsed_ms,
            "multimodal": result.multimodal,
            "fallback": result.fallback,
            "transcript": result.transcript,
        }

    @app.post("/api/chat/reset", dependencies=[Depends(require_admin), Depends(mutation_header)])
    async def chat_reset(request: Request):
        store = request.app.state.store
        store.reset(WEB_SESSION)
        store.log("web", "info", "已清空网页对话")
        return {"ok": True}

    @app.get("/api/v1/stream")
    async def stream_events(request: Request):
        if not admin_cookie_valid(request):
            if not runtime.api_token:
                raise HTTPException(401, "请先登录控制台")
            scheme, separator, token = request.headers.get("authorization", "").partition(" ")
            if not (separator and scheme.lower() == "bearer" and matches(token, runtime.api_token)):
                raise HTTPException(
                    401, "请先登录控制台或提供开放接口 Token", headers={"WWW-Authenticate": "Bearer"},
                )
        return StreamingResponse(
            event_stream(request.app.state.hub),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/meta", dependencies=[Depends(require_api)])
    async def api_meta(request: Request):
        store = request.app.state.store
        settings = store.load_settings()
        connection = request.app.state.onebot.status()
        persona = request.app.state.persona.snapshot(connection["connected"])
        hub = request.app.state.hub
        return JSONResponse({
            "name": BOT_NAME,
            "version": VERSION,
            "model_ready": settings.model_ready,
            "vision_enabled": settings.vision_enabled,
            "audio_enabled": bool(settings.audio_model),
            "channels": channel_catalog(
                qq=connection, api_enabled=bool(runtime.api_token), web_session=WEB_SESSION,
            ),
            "persona": {
                "mood": persona["mood"]["score"],
                "mood_label": persona["mood"]["label"],
                "trend_24h": persona["mood"]["trend_24h"],
                "bond": persona["bond"]["label"],
                "activity": persona["activity"]["state"],
            },
            "sessions": len(store.sessions_summary(100)),
            "realtime": {"stream": "/api/v1/stream", "listeners": hub.listeners, "revision": hub.revision},
        }, headers={"Cache-Control": "no-store"})

    @app.post("/api/v1/messages", dependencies=[Depends(require_api)])
    async def api_message(body: ApiMessage, request: Request):
        store = request.app.state.store
        settings = store.load_settings()
        key = api_session_key(
            body.platform, user_id=body.user_id, group_id=body.group_id, session_id=body.session_id,
        )
        try:
            result = await request.app.state.conversation.send(
                key, body.text, images=body.images, audio=body.audio,
                settings=settings, reason="开放接口", source="api", label=f"平台 {body.platform} 对话",
            )
        except InputError as exc:
            raise HTTPException(400, str(exc)) from None
        except ModelError as exc:
            raise HTTPException(502 if settings.model_ready else 400, str(exc)) from None
        persona = request.app.state.persona.snapshot(request.app.state.onebot.status()["connected"])
        return {
            "reply": result.text,
            "session": key,
            "platform": body.platform,
            "elapsed_ms": result.elapsed_ms,
            "multimodal": result.multimodal,
            "fallback": result.fallback,
            "transcript": result.transcript,
            "mood": persona["mood"]["score"],
            "mood_label": persona["mood"]["label"],
        }

    @app.get("/api/v1/persona", dependencies=[Depends(require_api)])
    async def api_persona(request: Request):
        connection = request.app.state.onebot.status()
        return JSONResponse(
            request.app.state.persona.snapshot(connection["connected"]),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/api/v1/sessions", dependencies=[Depends(require_api)])
    async def api_sessions(request: Request, limit: int = Query(default=50, ge=1, le=200)):
        rows = request.app.state.store.sessions_summary(limit)
        return {"sessions": [
            {
                **describe_session(row["session_key"]),
                "session": row["session_key"],
                "turns": row["turns"],
                "last_at": row["last_at"],
            }
            for row in rows
        ]}

    @app.post("/api/v1/sessions/reset", dependencies=[Depends(require_api)])
    async def api_reset(body: SessionReset, request: Request):
        session = body.session.strip()
        if not session:
            raise HTTPException(400, "请提供要清理的会话标识")
        removed = request.app.state.store.reset(session)
        detail = describe_session(session)
        request.app.state.store.log("api", "info", f"开放接口清理了一个会话（{detail['platform']} / {detail['scope']}）")
        return {"ok": True, "session": session, "removed": removed}

    @app.get("/api/v1/events", dependencies=[Depends(require_api)])
    async def api_events(request: Request, limit: int = Query(default=20, ge=1, le=100)):
        events = request.app.state.store.activity()[:limit]
        return {"events": events}

    @app.put("/api/settings", dependencies=[Depends(require_admin), Depends(mutation_header)])
    async def update_settings(body: Settings, request: Request):
        store = request.app.state.store
        previous = store.load_settings()
        store.save_settings(body)
        if (
            previous.model_base_url != body.model_base_url
            or previous.model_name != body.model_name
            or previous.system_prompt != body.system_prompt
        ):
            request.app.state.trial = None
        store.log("system", "info", "已保存模型与消息配置")
        return body

    @app.post("/api/model/test", dependencies=[Depends(require_admin), Depends(mutation_header)])
    async def test_model(body: Trial, request: Request):
        prompt = body.prompt.strip()
        if not prompt:
            raise HTTPException(400, "请输入试聊消息")
        store = request.app.state.store
        settings = store.load_settings()
        started = time.monotonic()
        try:
            result = await request.app.state.model.reply(settings, prompt)
        except ModelError as exc:
            store.log("model", "error", f"试聊失败 · {exc}")
            if settings == store.load_settings():
                request.app.state.trial = {"ok": False, "detail": str(exc)}
            raise HTTPException(502 if settings.model_ready else 400, str(exc)) from None
        reply = result.text
        elapsed_ms = round((time.monotonic() - started) * 1000)
        result = {
            "ok": True,
            "elapsed_ms": elapsed_ms,
            "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        if settings == store.load_settings():
            request.app.state.trial = result
        store.log("model", "info", f"试聊成功 · {elapsed_ms} ms")
        return {"reply": reply, **result}

    @app.websocket(WS_PATH)
    async def reverse_websocket(socket: WebSocket):
        header = socket.headers.get("authorization", "")
        scheme, separator, token = header.partition(" ")
        role = socket.headers.get("x-client-role", "Universal")
        if not separator or scheme.lower() != "bearer" or not matches(token, runtime.onebot_token):
            socket.app.state.store.log("onebot", "warning", "已拒绝连接，请检查 OneBot Token")
            await socket.close(code=1008)
            return
        if role.lower() != "universal":
            socket.app.state.store.log("onebot", "warning", "已拒绝连接，请使用通用 WebSocket 客户端")
            await socket.close(code=1008)
            return
        await socket.app.state.onebot.serve(socket)

    return app


app = create_app()
