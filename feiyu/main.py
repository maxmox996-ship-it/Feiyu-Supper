from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import hmac
from pathlib import Path
import time

from fastapi import Depends, FastAPI, HTTPException, Request, Response, WebSocket
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field

from .config import BOT_NAME, VERSION, WS_PATH, Runtime, Settings
from .media import (
    MAX_WEB_IMAGES,
    MediaError,
    MediaFetcher,
    audio_filename,
    decode_data_url,
    image_part,
)
from .model import ChatModel, ModelError
from .onebot import MAX_TEXT, OneBot
from .persona import Persona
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
        store = Store(runtime.database)
        store.initialize()
        store.log("system", "info", "肥鱼 Super 服务已启动")
        async with httpx.AsyncClient(transport=model_transport, follow_redirects=False) as client, \
                httpx.AsyncClient(transport=media_transport, follow_redirects=True) as media_client:
            model = ChatModel(client, runtime.model_api_key, runtime.model_timeout)
            persona = Persona(store)
            media = MediaFetcher(media_client, runtime.media_timeout)
            app.state.store = store
            app.state.model = model
            app.state.persona = persona
            app.state.media = media
            app.state.onebot = OneBot(store, model, runtime.action_timeout, persona, media)
            app.state.trial = None
            yield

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
        }
        message = first.get("msg", "").removeprefix("Value error, ")
        detail = f"{labels[field]}：{message}" if field in labels else "提交的数据格式无效"
        return JSONResponse({"detail": detail}, status_code=422)

    def require_admin(request: Request):
        cookie = request.cookies.get(COOKIE_NAME, "")
        expires, separator, signature = cookie.partition(".")
        if (
            separator and expires.isascii() and expires.isdecimal() and len(expires) <= 12
            and int(expires) > time.time()
            and matches(signature, session_signature(runtime.admin_token, expires))
        ):
            return
        raise HTTPException(401, "请输入管理 Token")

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
        return JSONResponse({
            "version": VERSION,
            "connection": connection,
            "settings": store.load_settings().model_dump(),
            "model_key_set": bool(runtime.model_api_key),
            "trial": request.app.state.trial,
            "persona": request.app.state.persona.snapshot(connection["connected"]),
            "events": store.activity(),
            "ws_path": WS_PATH,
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
        prompt = body.prompt.strip()
        if not prompt and not body.images and body.audio is None:
            raise HTTPException(400, "请输入消息")
        store = request.app.state.store
        settings = store.load_settings()
        parts = []
        markers = []
        for image in body.images:
            try:
                media = decode_data_url(image, "image")
            except MediaError as exc:
                raise HTTPException(400, f"图片无效：{exc}") from None
            if settings.vision_enabled:
                parts.append(image_part(media))
            markers.append("[图片]")
        transcript = ""
        if body.audio is not None:
            try:
                audio = decode_data_url(body.audio, "audio")
            except MediaError as exc:
                raise HTTPException(400, f"语音无效：{exc}") from None
            if not settings.audio_model:
                raise HTTPException(400, "请先在「模型与消息」中填写语音转写模型")
            try:
                transcript = await request.app.state.model.transcribe(settings, audio, audio_filename(audio))
            except ModelError as exc:
                store.log("model", "error", f"网页语音转写失败 · {exc}")
                raise HTTPException(502 if settings.model_ready else 400, str(exc)) from None
            markers.append(f"[语音内容：{transcript}]")
        display = " ".join(part for part in (prompt, *markers) if part)
        if len(display) > MAX_TEXT:
            raise HTTPException(400, f"消息与附件说明请控制在 {MAX_TEXT} 字以内")
        history = store.history(WEB_SESSION, settings.history_turns)
        started = time.monotonic()
        try:
            result = await request.app.state.model.reply(settings, display, history, media=parts or None)
        except ModelError as exc:
            store.log("model", "error", f"网页对话失败 · {exc}")
            raise HTTPException(502 if settings.model_ready else 400, str(exc)) from None
        store.remember(WEB_SESSION, display, result.text, settings.history_turns)
        request.app.state.persona.react(reason="网页聊天")
        if result.fallback:
            store.log("model", "warning", "模型不支持图片输入，已回退为文字标记")
        detail = "网页对话已回复"
        if result.media_used:
            detail += " · 图片理解"
        if transcript:
            detail += " · 语音转写"
        store.log("web", "info", detail)
        return {
            "reply": result.text,
            "elapsed_ms": round((time.monotonic() - started) * 1000),
            "multimodal": result.media_used,
            "fallback": result.fallback,
            "transcript": transcript,
        }

    @app.post("/api/chat/reset", dependencies=[Depends(require_admin), Depends(mutation_header)])
    async def chat_reset(request: Request):
        store = request.app.state.store
        store.reset(WEB_SESSION)
        store.log("web", "info", "已清空网页对话")
        return {"ok": True}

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
