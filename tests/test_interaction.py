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
from feiyu.store import Store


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


def text(value):
    return {"type": "text", "data": {"text": value}}


def image(name="a.jpg"):
    return {"type": "image", "data": {"file": name, "url": f"https://example.test/{name}"}}


def face():
    return {"type": "face", "data": {"id": "999"}}


def at_bot():
    return {"type": "at", "data": {"qq": str(BOT_ID)}}


def event(message_id, message, *, group=None, user=USER_ID, role="member"):
    return {
        "post_type": "message", "message_type": "group" if group else "private",
        "message_id": message_id, "user_id": user, "self_id": BOT_ID,
        "group_id": group, "message": message, "sender": {"role": role},
    }


class InteractionTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.requests = []
        self.runtime = Runtime(ADMIN, ONEBOT, "provider-test-key", self.database, action_timeout=0.4)

    def fake_model(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        prompt = body["messages"][-1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": f"回声：{prompt}"}}]})

    def client(self):
        return TestClient(create_app(self.runtime, httpx.MockTransport(self.fake_model)))

    def login(self, client):
        response = client.post("/api/login", json={"token": ADMIN}, headers=WRITE)
        self.assertEqual(response.status_code, 200)

    def configure(self, client):
        self.login(client)
        settings = client.get("/api/overview").json()["settings"]
        settings.update(
            model_base_url="https://example.test/v1",
            model_name="mvp-test",
            group_ids=[str(GROUP)],
        )
        self.assertEqual(client.put("/api/settings", json=settings, headers=WRITE).status_code, 200)

    def exchange(self, socket, payload, expected):
        socket.send_json(payload)
        action = socket.receive_json()
        self.assertEqual(action["params"]["message"], [{"type": "text", "data": {"text": expected}}])
        socket.send_json({"echo": action["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 1}})

    def test_attachments_become_markers_for_the_model(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(
                    socket,
                    event(1, [text("看这个"), image(), face()]),
                    "回声：看这个 [图片] [表情]",
                )
                self.assertEqual(self.requests[-1]["messages"][-1]["content"], "看这个 [图片] [表情]")
                self.exchange(socket, event(2, [image("b.png"), image("c.png")]), "回声：[图片×2]")
                cq = event(3, "")
                cq["message"] = f"[CQ:at,qq={BOT_ID}] [CQ:image,file=x.jpg] 帮我看看"
                cq["message_type"] = "group"
                cq["group_id"] = GROUP
                self.exchange(socket, cq, "回声：帮我看看 [图片]")
                self.assertEqual(len(self.requests), 3)

    def test_image_only_group_message_still_needs_a_mention(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                socket.send_json(event(1, [image()], group=GROUP))
                self.exchange(socket, event(2, [text("在吗")]), "回声：在吗")
                self.assertEqual(len(self.requests), 1)

    def test_web_chat_keeps_its_own_context_and_raises_mood(self):
        with self.client() as client:
            self.configure(client)
            persona = client.get("/api/persona").json()
            self.assertEqual(persona["mood"]["score"], 62)
            self.assertEqual(persona["memory"], {"turns": 0, "sessions": 0, "today": 0})
            self.assertEqual(persona["activity"]["state"], "还没聊过")

            first = client.post("/api/chat", json={"prompt": "你好"}, headers=WRITE)
            self.assertEqual(first.json()["reply"], "回声：你好")
            self.assertEqual(len(self.requests[-1]["messages"]), 2)

            second = client.post("/api/chat", json={"prompt": "第二句"}, headers=WRITE)
            self.assertEqual(second.status_code, 200)
            self.assertEqual(
                [message["content"] for message in self.requests[-1]["messages"][1:]],
                ["你好", "回声：你好", "第二句"],
            )

            persona = client.get("/api/persona").json()
            self.assertEqual(persona["mood"]["score"], 68)
            self.assertEqual(persona["memory"]["turns"], 2)
            self.assertEqual(persona["memory"]["today"], 2)
            self.assertEqual(persona["memory"]["sessions"], 1)
            self.assertEqual(persona["activity"]["state"], "正在聊天")
            self.assertEqual(persona["mood"]["last_change"]["reason"], "网页聊天")
            self.assertEqual(persona["mood"]["trend_24h"], 6)
            self.assertEqual(persona["bond"]["turns"], 2)

            history = client.get("/api/chat").json()
            self.assertEqual([turn["question"] for turn in history["turns"]], ["你好", "第二句"])

            self.assertEqual(client.post("/api/chat/reset", headers=WRITE).status_code, 200)
            self.assertEqual(client.get("/api/chat").json()["turns"], [])
            client.post("/api/chat", json={"prompt": "重新开始"}, headers=WRITE)
            self.assertEqual(len(self.requests[-1]["messages"]), 2)

    def test_web_chat_requires_admin_and_write_header(self):
        with self.client() as client:
            self.assertEqual(client.get("/api/chat").status_code, 401)
            self.assertEqual(client.post("/api/chat", json={"prompt": "你好"}).status_code, 401)
            self.login(client)
            self.assertEqual(client.post("/api/chat", json={"prompt": "你好"}).status_code, 403)
            self.assertEqual(client.post("/api/chat", json={"prompt": "  "}, headers=WRITE).status_code, 400)

    def test_qq_reply_also_raises_mood(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.exchange(socket, event(1, "在吗"), "回声：在吗")
            persona = client.get("/api/persona").json()
            self.assertEqual(persona["mood"]["score"], 65)
            self.assertEqual(persona["mood"]["last_change"]["reason"], "QQ 回复")
            self.assertEqual(persona["memory"]["turns"], 1)

    def test_legacy_database_gains_turn_timestamps(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "legacy.sqlite3"
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""
                    CREATE TABLE turns (
                        id INTEGER PRIMARY KEY,
                        session_key TEXT NOT NULL,
                        question TEXT NOT NULL,
                        reply TEXT NOT NULL
                    );
                    INSERT INTO turns (session_key, question, reply) VALUES ('old', '问', '答');
                """)
            store = Store(path)
            store.initialize()
            self.assertEqual(store.memory_stats(), {"turns": 1, "sessions": 1})
            self.assertIsNone(store.last_turn_at())
            store.remember("old", "新问", "新答", 8)
            self.assertIsNotNone(store.last_turn_at())


if __name__ == "__main__":
    unittest.main()
