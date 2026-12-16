import base64
import json
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient
import httpx

from feiyu.config import WS_PATH, Runtime
from feiyu.main import create_app
from feiyu.media import MediaError, decode_data_url
from feiyu.message import parse_content, render_markers, reply_segments


ADMIN = "local-test-admin-token"
ONEBOT = "local-test-onebot-token"
BOT_ID = 10001
USER_ID = 10002
GROUP = 11110
WRITE = {"X-Feiyu-Request": "1"}
ONEBOT_HEADERS = {
    "Authorization": f"Bearer {ONEBOT}",
    "X-Self-ID": str(BOT_ID),
    "X-Client-Role": "Universal",
}
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
WEBM_BYTES = b"\x1aE\xdf\xa3" + b"fake-webm-audio"


def data_url(mime, payload):
    return f"data:{mime};base64,{base64.b64encode(payload).decode()}"


def text(value):
    return {"type": "text", "data": {"text": value}}


def image(url="https://media.test/cat.png"):
    return {"type": "image", "data": {"file": "cat.png", "url": url}}


def face(face_id="14"):
    return {"type": "face", "data": {"id": str(face_id)}}


def record(url="https://media.test/voice.webm"):
    return {"type": "record", "data": {"file": "voice.webm", "url": url}}


def event(message_id, message, *, group=None, user=USER_ID, role="member"):
    return {
        "post_type": "message", "message_type": "group" if group else "private",
        "message_id": message_id, "user_id": user, "self_id": BOT_ID,
        "group_id": group, "message": message, "sender": {"role": role},
    }


class MultimodalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.requests = []
        self.transcriptions = []
        self.media_requests = []
        self.vision_supported = True
        self.media_files = {
            "/cat.png": (PNG_BYTES, "image/png"),
            "/voice.webm": (WEBM_BYTES, "audio/webm"),
        }
        self.media_status = 200
        self.transcript = "今天天气怎么样"
        self.runtime = Runtime(
            ADMIN, ONEBOT, "provider-test-key", self.database,
            action_timeout=0.4, media_timeout=0.4,
        )

    def fake_model(self, request):
        if request.url.path.endswith("/audio/transcriptions"):
            self.transcriptions.append(request)
            return httpx.Response(200, json={"text": self.transcript})
        body = json.loads(request.content)
        self.requests.append(body)
        content = body["messages"][-1]["content"]
        if isinstance(content, list):
            if not self.vision_supported:
                return httpx.Response(400, json={"error": {"message": "unknown variant image_url"}})
            return httpx.Response(200, json={"choices": [{"message": {"content": "看到图片啦[表情:微笑]"}}]})
        if "今天天气怎么样" in content:
            return httpx.Response(200, json={"choices": [{"message": {"content": "我听到啦"}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": f"回声：{content}"}}]})

    def fake_media(self, request):
        self.media_requests.append(str(request.url))
        if self.media_status != 200:
            return httpx.Response(self.media_status)
        path = request.url.path
        if path not in self.media_files:
            return httpx.Response(404)
        payload, mime = self.media_files[path]
        return httpx.Response(200, content=payload, headers={"content-type": mime})

    def client(self):
        app = create_app(
            self.runtime,
            httpx.MockTransport(self.fake_model),
            httpx.MockTransport(self.fake_media),
        )
        return TestClient(app)

    def login(self, client):
        response = client.post("/api/login", json={"token": ADMIN}, headers=WRITE)
        self.assertEqual(response.status_code, 200)

    def configure(self, client, **extra):
        self.login(client)
        settings = client.get("/api/overview").json()["settings"]
        settings.update(model_base_url="https://example.test/v1", model_name="vision-test", **extra)
        self.assertEqual(client.put("/api/settings", json=settings, headers=WRITE).status_code, 200)

    def exchange(self, socket, payload, segments):
        socket.send_json(payload)
        action = socket.receive_json()
        self.assertEqual(action["params"]["message"], segments)
        socket.send_json({"echo": action["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 1}})
        return action

    def test_qq_image_is_sent_to_vision_model(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(
                    socket,
                    event(1, [text("看这个"), image()]),
                    [
                        {"type": "text", "data": {"text": "看到图片啦"}},
                        {"type": "face", "data": {"id": "14"}},
                    ],
                )
            content = self.requests[-1]["messages"][-1]["content"]
            self.assertIsInstance(content, list)
            self.assertEqual(content[0], {"type": "text", "text": "看这个 [图片]"})
            self.assertEqual(content[1]["type"], "image_url")
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))
            self.assertEqual(self.media_requests, ["https://media.test/cat.png"])
            logs = client.get("/api/overview").json()["events"]
            self.assertIn("已发送私聊回复 · 图片理解", [entry["detail"] for entry in logs])

    def test_vision_fallback_remembers_model_and_uses_markers(self):
        self.vision_supported = False
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(socket, event(1, [text("这是什么"), image()]), [
                    {"type": "text", "data": {"text": "回声：这是什么 [图片]"}},
                ])
                self.assertEqual(len(self.requests), 2)
                self.assertIsInstance(self.requests[0]["messages"][-1]["content"], list)
                self.assertEqual(self.requests[1]["messages"][-1]["content"], "这是什么 [图片]")
                self.exchange(socket, event(2, [text("再看"), image()]), [
                    {"type": "text", "data": {"text": "回声：再看 [图片]"}},
                ])
                self.assertEqual(len(self.requests), 3)
                self.assertEqual(self.requests[2]["messages"][-1]["content"], "再看 [图片]")
            logs = client.get("/api/overview").json()["events"]
            self.assertIn("模型不支持图片输入，已回退为文字标记", [entry["detail"] for entry in logs])

    def test_qq_face_name_and_voice_are_understood(self):
        with self.client() as client:
            self.configure(client, audio_model="whisper-1")
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                action = self.exchange(
                    socket,
                    event(1, [face(14), record()]),
                    [{"type": "text", "data": {"text": "我听到啦"}}],
                )
                self.assertEqual(action["action"], "send_private_msg")
            self.assertEqual(len(self.transcriptions), 1)
            multipart = self.transcriptions[0]
            self.assertTrue(multipart.headers["content-type"].startswith("multipart/form-data; boundary="))
            self.assertIn(b'name="model"', multipart.content)
            self.assertIn(b"whisper-1", multipart.content)
            self.assertIn(b'filename="voice.webm"', multipart.content)
            logs = client.get("/api/overview").json()["events"]
            self.assertIn("已发送私聊回复 · 语音转写", [entry["detail"] for entry in logs])

    def test_voice_failure_keeps_marker_and_logs_warning(self):
        with self.client() as client:
            self.configure(client, audio_model="whisper-1")
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(socket, event(1, [record("https://media.test/missing.webm")]), [
                    {"type": "text", "data": {"text": "回声：[语音]"}},
                ])
            logs = client.get("/api/overview").json()["events"]
            self.assertIn("语音未能转写：附件下载失败", [entry["detail"] for entry in logs])

    def test_web_chat_accepts_image_and_audio(self):
        with self.client() as client:
            self.configure(client, audio_model="whisper-1")
            response = client.post(
                "/api/chat",
                json={"prompt": "看看这个", "images": [data_url("image/png", PNG_BYTES)]},
                headers=WRITE,
            )
            self.assertEqual(response.status_code, 200)
            result = response.json()
            self.assertEqual(result["reply"], "看到图片啦[表情:微笑]")
            self.assertTrue(result["multimodal"])
            self.assertFalse(result["fallback"])
            content = self.requests[-1]["messages"][-1]["content"]
            self.assertEqual(content[0], {"type": "text", "text": "看看这个 [图片]"})
            self.assertEqual(content[1]["type"], "image_url")

            history = client.get("/api/chat").json()["turns"]
            self.assertEqual(history[-1]["question"], "看看这个 [图片]")

            audio_response = client.post(
                "/api/chat",
                json={"prompt": "", "audio": data_url("audio/webm", WEBM_BYTES)},
                headers=WRITE,
            )
            self.assertEqual(audio_response.status_code, 200)
            audio_result = audio_response.json()
            self.assertEqual(audio_result["transcript"], "今天天气怎么样")
            self.assertEqual(self.requests[-1]["messages"][-1]["content"], "[语音内容：今天天气怎么样]")
            self.assertEqual(len(self.transcriptions), 1)

            history = client.get("/api/chat").json()["turns"]
            self.assertEqual(history[-1]["question"], "[语音内容：今天天气怎么样]")

    def test_web_chat_rejects_bad_uploads_and_missing_audio_model(self):
        with self.client() as client:
            self.configure(client)
            self.assertEqual(client.post("/api/chat", json={"prompt": ""}, headers=WRITE).status_code, 400)
            bad_image = client.post(
                "/api/chat",
                json={"prompt": "看看", "images": ["data:text/plain;base64,aGVsbG8="]},
                headers=WRITE,
            )
            self.assertEqual(bad_image.status_code, 400)
            self.assertIn("图片无效", bad_image.json()["detail"])
            too_many = client.post(
                "/api/chat",
                json={"prompt": "看看", "images": [data_url("image/png", PNG_BYTES)] * 5},
                headers=WRITE,
            )
            self.assertEqual(too_many.status_code, 422)
            audio_without_model = client.post(
                "/api/chat",
                json={"prompt": "", "audio": data_url("audio/webm", WEBM_BYTES)},
                headers=WRITE,
            )
            self.assertEqual(audio_without_model.status_code, 400)
            self.assertIn("语音转写模型", audio_without_model.json()["detail"])
            self.assertEqual(self.requests, [])

    def test_image_download_failure_falls_back_to_marker(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(socket, event(1, [text("看"), image("https://media.test/missing.png")]), [
                    {"type": "text", "data": {"text": "回声：看 [图片]"}},
                ])
            logs = client.get("/api/overview").json()["events"]
            self.assertIn("图片未能送入模型：附件下载失败", [entry["detail"] for entry in logs])

    def test_webp_image_detected_from_content(self):
        self.media_files["/cat.png"] = (b"RIFF\x00\x00\x00\x00WEBPfake", "application/octet-stream")
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(socket, event(1, [image()]), [
                    {"type": "text", "data": {"text": "看到图片啦"}},
                    {"type": "face", "data": {"id": "14"}},
                ])
            content = self.requests[-1]["messages"][-1]["content"]
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/webp;base64,"))

    def test_legacy_face_and_sticker_markers(self):
        parsed = parse_content([
            {"type": "face", "data": {"id": "14"}},
            {"type": "mface", "data": {"summary": "[狗头]", "url": "https://media.test/doge.gif"}},
            {"type": "face", "data": {"id": "999"}},
        ], str(BOT_ID))
        self.assertEqual(render_markers(parsed.attachments), "[表情:微笑] [表情包:狗头] [表情]")
        self.assertEqual(parsed.attachments[0].detail, "微笑")
        self.assertEqual(parsed.attachments[1].detail, "狗头")
        cq = parse_content(
            f"[CQ:at,qq={BOT_ID}] [CQ:image,file=a.jpg,url=https://media.test/a.jpg?a=1&#44;b=2] hi",
            str(BOT_ID),
        )
        self.assertTrue(cq.mentioned)
        self.assertEqual(cq.text, "hi")
        self.assertEqual(cq.attachments[0].url, "https://media.test/a.jpg?a=1,b=2")

    def test_reply_segments_mixed_text_and_faces(self):
        self.assertEqual(
            reply_segments("你好[表情:微笑]呀[表情:不存在]"),
            [
                {"type": "text", "data": {"text": "你好"}},
                {"type": "face", "data": {"id": "14"}},
                {"type": "text", "data": {"text": "呀[表情:不存在]"}},
            ],
        )
        self.assertEqual(
            reply_segments("纯文本"),
            [{"type": "text", "data": {"text": "纯文本"}}],
        )

    def test_decode_data_url_rejects_trailing_garbage_and_oversize(self):
        with self.assertRaises(MediaError):
            decode_data_url("data:image/png;base64,not base64!!", "image")
        with self.assertRaises(MediaError):
            decode_data_url(data_url("audio/amr", b"#!AMR\n" + WEBM_BYTES), "audio")


class LegacyMigrationSmokeTests(unittest.TestCase):
    def test_old_settings_load_with_multimodal_defaults(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE settings (id INTEGER PRIMARY KEY CHECK (id = 1), value TEXT NOT NULL);
                """)
                db.execute(
                    "INSERT INTO settings VALUES (1, ?)",
                    (json.dumps({
                        "model_base_url": "https://example.test/v1",
                        "model_name": "old-model",
                        "system_prompt": "旧提示词",
                        "private_enabled": True,
                        "group_ids": [],
                        "history_turns": 8,
                    }),),
                )
            from feiyu.store import Store
            store = Store(path)
            store.initialize()
            settings = store.load_settings()
            self.assertTrue(settings.vision_enabled)
            self.assertEqual(settings.audio_model, "")


if __name__ == "__main__":
    unittest.main()
