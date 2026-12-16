import asyncio
import base64
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fastapi.testclient import TestClient
import httpx

from feiyu.config import Runtime, Settings
from feiyu.events import EventHub, event_stream
from feiyu.main import create_app
from feiyu.store import Store


ADMIN = "local-test-admin-token"
ONEBOT = "local-test-onebot-token"
API = "local-test-open-api-token"
WRITE = {"X-Feiyu-Request": "1"}
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)
WEBM_BYTES = b"\x1aE\xdf\xa3" + b"fake-webm-audio"


def data_url(mime, payload):
    return f"data:{mime};base64,{base64.b64encode(payload).decode()}"


def bearer(token=API):
    return {"Authorization": f"Bearer {token}"}


class PlatformApiTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.requests = []
        self.media_requests = []
        self.transcriptions = []
        self.runtime = Runtime(
            ADMIN, ONEBOT, "provider-test-key", self.database,
            api_token=API, action_timeout=0.4, media_timeout=0.4,
        )

    def fake_model(self, request):
        if request.url.path.endswith("/audio/transcriptions"):
            self.transcriptions.append(request)
            return httpx.Response(200, json={"text": "今天天气怎么样"})
        body = json.loads(request.content)
        self.requests.append(body)
        content = body["messages"][-1]["content"]
        if isinstance(content, list):
            return httpx.Response(200, json={"choices": [{"message": {"content": "看到图片啦[表情:微笑]"}}]})
        return httpx.Response(200, json={"choices": [{"message": {"content": f"回声：{content}"}}]})

    def fake_media(self, request):
        self.media_requests.append(str(request.url))
        if request.url.path == "/cat.png":
            return httpx.Response(200, content=PNG_BYTES, headers={"content-type": "image/png"})
        return httpx.Response(404)

    def client(self):
        self.app = create_app(
            self.runtime,
            httpx.MockTransport(self.fake_model),
            httpx.MockTransport(self.fake_media),
        )
        return TestClient(self.app)

    def configure(self, client, **extra):
        self.assertEqual(client.post("/api/login", json={"token": ADMIN}, headers=WRITE).status_code, 200)
        settings = client.get("/api/overview").json()["settings"]
        settings.update(model_base_url="https://example.test/v1", model_name="platform-test", **extra)
        self.assertEqual(client.put("/api/settings", json=settings, headers=WRITE).status_code, 200)

    def post_message(self, client, payload):
        return client.post("/api/v1/messages", json=payload, headers=bearer())

    def test_api_is_disabled_without_token(self):
        runtime = Runtime(ADMIN, ONEBOT, "provider-test-key", self.database, action_timeout=0.4)
        with TestClient(create_app(runtime)) as client:
            meta = client.get("/api/v1/meta")
            self.assertEqual(meta.status_code, 503)
            self.assertIn("FEIYU_API_TOKEN", meta.json()["detail"])
            message = client.post("/api/v1/messages", json={"user_id": "u1", "text": "你好"})
            self.assertEqual(message.status_code, 503)

    def test_api_token_must_be_strong_and_distinct(self):
        with self.assertRaises(RuntimeError):
            Runtime(ADMIN, ONEBOT, "key", self.database, api_token="short").validate()
        with self.assertRaises(RuntimeError):
            Runtime(ADMIN, ONEBOT, "key", self.database, api_token=ADMIN).validate()
        with self.assertRaises(RuntimeError):
            Runtime(ADMIN, ONEBOT, "key", self.database, api_token=ONEBOT).validate()
        Runtime(ADMIN, ONEBOT, "key", self.database, api_token=API).validate()

    def test_open_api_requires_bearer_token(self):
        with self.client() as client:
            self.configure(client)
            for path in ("/api/v1/meta", "/api/v1/persona", "/api/v1/sessions", "/api/v1/events"):
                missing = client.get(path)
                self.assertEqual(missing.status_code, 401, path)
                self.assertEqual(missing.headers.get("www-authenticate"), "Bearer")
                self.assertEqual(client.get(path, headers=bearer("wrong-token-0000000000")).status_code, 401)
            self.assertEqual(client.get("/api/v1/meta", headers=bearer()).status_code, 200)

    def test_unified_endpoint_replies_and_isolates_platform_sessions(self):
        with self.client() as client:
            self.configure(client)
            first = self.post_message(client, {"platform": "dingtalk", "user_id": "alice", "text": "你好"})
            self.assertEqual(first.status_code, 200)
            data = first.json()
            self.assertEqual(data["reply"], "回声：你好")
            self.assertEqual(data["session"], "api:dingtalk:private:alice")
            self.assertEqual(data["platform"], "dingtalk")
            self.assertEqual(data["mood"], 65)

            self.post_message(client, {"platform": "dingtalk", "user_id": "alice", "text": "第二句"})
            self.assertEqual(
                [message["content"] for message in self.requests[-1]["messages"][1:]],
                ["你好", "回声：你好", "第二句"],
            )

            other = self.post_message(client, {"platform": "wecom", "user_id": "alice", "text": "来自企微"})
            self.assertEqual(other.json()["session"], "api:wecom:private:alice")
            self.assertEqual(len(self.requests[-1]["messages"]), 2)

            group = self.post_message(client, {"platform": "dingtalk", "group_id": "g-1", "user_id": "bob", "text": "大家好"})
            self.assertEqual(group.json()["session"], "api:dingtalk:group:g-1")
            self.post_message(client, {"platform": "dingtalk", "group_id": "g-1", "user_id": "carol", "text": "在"})
            self.assertEqual(len(self.requests[-1]["messages"]), 4)

            custom = self.post_message(client, {"platform": "dingtalk", "session_id": "room.42@x", "text": "hi"})
            self.assertEqual(custom.json()["session"], "api:dingtalk:private:room.42@x")

            default = self.post_message(client, {"user_id": "dave", "text": "嗨"})
            self.assertEqual(default.json()["session"], "api:generic:private:dave")

            persona = client.get("/api/v1/persona", headers=bearer()).json()
            self.assertEqual(persona["mood"]["score"], 83)
            self.assertEqual(persona["mood"]["last_change"]["reason"], "开放接口")
            self.assertEqual(persona["memory"]["sessions"], 5)

            events = client.get("/api/v1/events?limit=5", headers=bearer()).json()["events"]
            self.assertEqual(len(events), 5)
            self.assertEqual(events[0]["source"], "api")
            self.assertEqual(events[0]["detail"], "平台 generic 对话已回复")
            self.assertIn("平台 dingtalk 对话已回复", [event["detail"] for event in events])

            sessions = client.get("/api/v1/sessions", headers=bearer()).json()["sessions"]
            summary = {row["session"]: row for row in sessions}
            self.assertEqual(summary["api:dingtalk:private:alice"]["turns"], 2)
            self.assertEqual(summary["api:dingtalk:private:alice"]["platform"], "api:dingtalk")
            self.assertEqual(summary["api:dingtalk:private:alice"]["scope"], "private")
            self.assertEqual(summary["api:dingtalk:private:alice"]["target"], "alice")
            self.assertEqual(summary["api:dingtalk:group:g-1"]["scope"], "group")
            self.assertIsNotNone(summary["api:dingtalk:private:alice"]["last_at"])

            reset = client.post(
                "/api/v1/sessions/reset", json={"session": "api:dingtalk:private:alice"}, headers=bearer(),
            )
            self.assertEqual(reset.status_code, 200)
            self.assertEqual(reset.json()["removed"], 2)
            self.post_message(client, {"platform": "dingtalk", "user_id": "alice", "text": "重新开始"})
            self.assertEqual(len(self.requests[-1]["messages"]), 2)
            sessions = client.get("/api/v1/sessions", headers=bearer()).json()["sessions"]
            summary = {row["session"]: row for row in sessions}
            self.assertEqual(summary["api:dingtalk:private:alice"]["turns"], 1)

    def test_unified_endpoint_handles_images_and_audio(self):
        with self.client() as client:
            self.configure(client, audio_model="whisper-1")
            response = self.post_message(client, {
                "platform": "slack", "user_id": "u1", "text": "看图",
                "images": [data_url("image/png", PNG_BYTES)],
            })
            self.assertEqual(response.status_code, 200)
            result = response.json()
            self.assertTrue(result["multimodal"])
            self.assertFalse(result["fallback"])
            content = self.requests[-1]["messages"][-1]["content"]
            self.assertEqual(content[0], {"type": "text", "text": "看图 [图片]"})
            self.assertEqual(content[1]["type"], "image_url")
            self.assertTrue(content[1]["image_url"]["url"].startswith("data:image/png;base64,"))

            remote = self.post_message(client, {
                "platform": "slack", "user_id": "u1", "images": ["https://media.test/cat.png"],
            })
            self.assertEqual(remote.status_code, 200)
            self.assertEqual(self.media_requests, ["https://media.test/cat.png"])
            remote_content = self.requests[-1]["messages"][-1]["content"]
            self.assertEqual(remote_content[0], {"type": "text", "text": "[图片]"})
            self.assertEqual(remote_content[1]["type"], "image_url")

            audio = self.post_message(client, {
                "platform": "slack", "user_id": "u1", "audio": data_url("audio/webm", WEBM_BYTES),
            })
            self.assertEqual(audio.status_code, 200)
            self.assertEqual(audio.json()["transcript"], "今天天气怎么样")
            self.assertEqual(self.requests[-1]["messages"][-1]["content"], "[语音内容：今天天气怎么样]")
            self.assertEqual(len(self.transcriptions), 1)

    def test_unified_endpoint_validates_input(self):
        with self.client() as client:
            missing_identity = self.post_message(client, {"text": "你好"})
            self.assertEqual(missing_identity.status_code, 422)
            self.assertIn("session_id", missing_identity.json()["detail"])
            bad_platform = self.post_message(client, {"platform": "Ding Talk!", "user_id": "u1", "text": "你好"})
            self.assertEqual(bad_platform.status_code, 422)
            self.assertIn("platform", bad_platform.json()["detail"])
            self.assertEqual(self.post_message(client, {"user_id": "bad id", "text": "你好"}).status_code, 422)
            self.assertEqual(self.post_message(client, {"user_id": "u1", "text": ""}).status_code, 400)
            self.assertEqual(self.post_message(client, {"user_id": "u1", "text": "x" * 4001}).status_code, 422)
            too_many = self.post_message(client, {
                "user_id": "u1", "images": [data_url("image/png", PNG_BYTES)] * 5,
            })
            self.assertEqual(too_many.status_code, 422)
            bad_image = self.post_message(client, {"user_id": "u1", "images": ["data:text/plain;base64,aGVsbG8="]})
            self.assertEqual(bad_image.status_code, 400)
            self.assertIn("图片无效", bad_image.json()["detail"])
            self.assertEqual(self.requests, [])

    def test_unconfigured_model_is_reported_clearly(self):
        with self.client() as client:
            self.configure(client)
            settings = client.get("/api/overview").json()["settings"]
            settings.update(model_base_url="", model_name="")
            self.assertEqual(client.put("/api/settings", json=settings, headers=WRITE).status_code, 200)
            response = self.post_message(client, {"user_id": "u1", "text": "你好"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("模型", response.json()["detail"])

    def test_meta_and_overview_expose_channels_and_realtime(self):
        with self.client() as client:
            self.configure(client)
            meta = client.get("/api/v1/meta", headers=bearer()).json()
            self.assertEqual(meta["name"], "肥鱼 Super")
            channels = {channel["id"]: channel for channel in meta["channels"]}
            self.assertEqual(set(channels), {"qq", "web", "api"})
            self.assertFalse(channels["qq"]["connected"])
            self.assertTrue(channels["web"]["connected"])
            self.assertTrue(channels["api"]["connected"])
            self.assertTrue(meta["model_ready"])
            self.assertFalse(meta["audio_enabled"])
            self.assertEqual(meta["realtime"]["stream"], "/api/v1/stream")
            self.assertEqual(meta["sessions"], 0)
            self.assertEqual(meta["persona"]["mood"], 62)

            overview = client.get("/api/overview").json()
            self.assertTrue(overview["api_enabled"])
            self.assertEqual([channel["id"] for channel in overview["channels"]], ["qq", "web", "api"])
            self.assertIn("revision", overview["realtime"])

    def test_stream_endpoint_requires_admin_session_or_bearer(self):
        with self.client() as client:
            self.assertEqual(client.get("/api/v1/stream").status_code, 401)
            self.assertEqual(client.get("/api/v1/stream", headers=bearer("wrong-token-0000000000")).status_code, 401)
            self.assertEqual(client.get("/api/v1/stream", headers={"Authorization": "Basic abc"}).status_code, 401)

    def test_console_changes_notify_the_event_hub(self):
        with self.client() as client:
            self.configure(client)
            hub = self.app.state.hub
            before = hub.revision
            self.assertEqual(client.post("/api/chat", json={"prompt": "你好"}, headers=WRITE).status_code, 200)
            self.assertGreaterEqual(hub.revision, before + 3)
            self.assertEqual(hub.listeners, 0)

    def test_event_hub_publishes_and_bounds_queues(self):
        async def scenario():
            hub = EventHub(queue_size=2)
            queue = hub.subscribe()
            self.assertEqual(hub.listeners, 1)
            hub.notify("log")
            hub.notify("memory")
            hub.notify("mood")
            self.assertEqual(hub.revision, 3)
            self.assertEqual(queue.qsize(), 2)
            first = queue.get_nowait()
            second = queue.get_nowait()
            self.assertEqual((first["revision"], second["revision"]), (2, 3))
            self.assertEqual(second["kind"], "mood")
            hub.unsubscribe(queue)

            stream = event_stream(hub, keepalive=0.01)
            ready = await anext(stream)
            self.assertIn("event: ready", ready)
            self.assertEqual(hub.listeners, 1)
            hub.notify("persona")
            update = await anext(stream)
            self.assertIn("event: update", update)
            self.assertIn('"kind":"persona"', update)
            await stream.aclose()
            self.assertEqual(hub.listeners, 0)

        asyncio.run(scenario())

    def test_store_notifies_on_every_change(self):
        kinds = []
        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "notify.sqlite3", notify=kinds.append)
            store.initialize()
            store.save_persona(60, "2026-01-01T00:00:00+00:00")
            store.log_mood(60, 3, "测试", "2026-01-01T00:00:00+00:00")
            store.remember("web:console", "问", "答", 8)
            store.save_settings(Settings())
            self.assertEqual(store.reset("web:console"), 1)
            store.log("system", "info", "测试")
        self.assertEqual(kinds, ["persona", "mood", "memory", "settings", "memory", "log"])

        def broken(_kind):
            raise RuntimeError("listener failed")

        with TemporaryDirectory() as directory:
            store = Store(Path(directory) / "broken.sqlite3", notify=broken)
            store.initialize()
            store.log("system", "info", "监听器出错也不影响写入")
            self.assertEqual(store.activity()[0]["detail"], "监听器出错也不影响写入")


if __name__ == "__main__":
    unittest.main()
