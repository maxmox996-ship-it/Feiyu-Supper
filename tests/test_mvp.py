import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import httpx

from feiyu.config import WS_PATH, Runtime
from feiyu.main import create_app


ADMIN = "local-test-admin-token"
ONEBOT = "local-test-onebot-token"
BOT_ID = 10001
USER_ID = 10002
GROUP = 11110
OTHER_GROUP = 22220
WRITE = {"X-Feiyu-Request": "1"}
ONEBOT_HEADERS = {
    "Authorization": f"Bearer {ONEBOT}",
    "X-Self-ID": str(BOT_ID),
    "X-Client-Role": "Universal",
}


def event(message_id, text, *, group=None, mention=False, user=USER_ID, role="member"):
    segments = [{"type": "text", "data": {"text": text}}]
    if mention:
        segments.insert(0, {"type": "at", "data": {"qq": str(BOT_ID)}})
    return {
        "post_type": "message", "message_type": "group" if group else "private",
        "message_id": message_id, "user_id": user, "self_id": BOT_ID,
        "group_id": group, "message": segments, "sender": {"role": role},
    }


class MVPTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "test.sqlite3"
        self.requests = []
        self.runtime = Runtime(ADMIN, ONEBOT, "provider-test-key", self.database, action_timeout=0.4)

    def fake_model(self, request):
        self.assertEqual(request.url.path, "/v1/chat/completions")
        self.assertEqual(request.headers["authorization"], "Bearer provider-test-key")
        body = json.loads(request.content)
        self.requests.append(body)
        prompt = body["messages"][-1]["content"]
        if prompt == "模型超时":
            raise httpx.ReadTimeout("internal info", request=request)
        reply = f"收到：{prompt}"
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    def client(self):
        app = create_app(self.runtime, httpx.MockTransport(self.fake_model))
        return TestClient(app)

    def login(self, client):
        response = client.post("/api/login", json={"token": ADMIN}, headers=WRITE)
        self.assertEqual(response.status_code, 200)
        self.assertIn("HttpOnly", response.headers["set-cookie"])

    def configure(self, client):
        self.login(client)
        settings = client.get("/api/overview").json()["settings"]
        settings.update(
            model_base_url="https://example.test/v1/",
            model_name="mvp-test",
            group_ids=[str(GROUP), str(OTHER_GROUP)],
        )
        response = client.put("/api/settings", json=settings, headers=WRITE)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["model_base_url"], "https://example.test/v1")

    def send_and_ack(self, socket, payload, *, expected, failed=False):
        if payload is not None:
            socket.send_json(payload)
        action = socket.receive_json()
        self.assertEqual(
            action["params"]["message"],
            [{"type": "text", "data": {"text": expected}}],
        )
        if payload is not None:
            is_group = payload["message_type"] == "group"
            self.assertEqual(action["action"], "send_group_msg" if is_group else "send_private_msg")
            key = "group_id" if is_group else "user_id"
            self.assertEqual(action["params"][key], payload[key])
        socket.send_json({
            "echo": action["echo"],
            "status": "failed" if failed else "ok",
            "retcode": 1200 if failed else 0,
            "data": {"message_id": 888},
        })

    def wait_overview(self, client, predicate):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            state = client.get("/api/overview").json()
            if predicate(state):
                return state
            time.sleep(0.01)
        self.fail("Overview did not reach the expected state")

    def test_auth_and_model_trial(self):
        with self.client() as client:
            self.assertEqual(client.get("/").status_code, 200)
            self.assertEqual(client.get("/healthz").json(), {"ok": True})
            self.assertEqual(client.get("/api/overview").status_code, 401)
            self.assertEqual(client.post("/api/login", json={"token": ADMIN}).status_code, 403)
            self.assertEqual(client.post("/api/login", json={"token": "wrong"}, headers=WRITE).status_code, 401)
            self.configure(client)
            trial = client.post("/api/model/test", json={"prompt": "你好"}, headers=WRITE)
            self.assertEqual(trial.json()["reply"], "收到：你好")
            overview = client.get("/api/overview").json()
            self.assertTrue(overview["model_key_set"])
            self.assertTrue(overview["trial"]["ok"])
            self.assertNotIn("provider-test-key", json.dumps(overview))
            self.assertEqual(client.post("/api/logout", headers=WRITE).status_code, 200)
            self.assertEqual(client.get("/api/overview").status_code, 401)

    def test_websocket_auth_disconnect_and_reconnect(self):
        with self.client() as client:
            self.login(client)
            for headers in ({}, {**ONEBOT_HEADERS, "X-Client-Role": "Event"}):
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(WS_PATH, headers=headers):
                        self.fail("Unexpected OneBot connection")
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                with self.assertRaises(WebSocketDisconnect):
                    with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS):
                        self.fail("Unexpected second OneBot connection")
                self.send_and_ack(socket, event(1, "/ping"), expected="pong · 肥鱼 Super 在线")
                overview = self.wait_overview(client, lambda data: data["connection"]["last_delivery"])
                self.assertEqual(overview["connection"]["bot_id"], str(BOT_ID))
                self.assertTrue(overview["connection"]["last_delivery"]["ok"])
            self.wait_overview(client, lambda data: not data["connection"]["connected"])
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.send_and_ack(socket, event(2, "/ping"), expected="pong · 肥鱼 Super 在线")
                self.wait_overview(client, lambda data: data["connection"]["last_delivery"])
            self.assertEqual(self.requests, [])

    def test_context_group_trigger_and_persistence(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                socket.send_json(event(1, "私聊第一句"))
                # Queue a follow-up before the first send acknowledgement.
                socket.send_json(event(2, "私聊追问"))
                self.send_and_ack(socket, None, expected="收到：私聊第一句")
                self.send_and_ack(socket, None, expected="收到：私聊追问")
                self.assertEqual(
                    [m["content"] for m in self.requests[-1]["messages"][1:]],
                    ["私聊第一句", "收到：私聊第一句", "私聊追问"],
                )
                for ignored in (
                    event(3, "群里闲聊", group=GROUP),
                    event(4, "未开放的群", group=33330, mention=True),
                    event(5, "机器人自己的话", user=BOT_ID),
                    event(2, "重复投递"),
                ):
                    socket.send_json(ignored)
                self.send_and_ack(
                    socket, event(6, "另一个好友", user=10003), expected="收到：另一个好友",
                )
                self.assertEqual(len(self.requests[-1]["messages"]), 2)
                cq_event = event(7, "", group=GROUP)
                cq_event["message"] = f"[CQ:at,qq={BOT_ID}]  群一问题"
                self.send_and_ack(socket, cq_event, expected="收到：群一问题")
                self.send_and_ack(
                    socket, event(8, "群二问题", group=OTHER_GROUP, mention=True),
                    expected="收到：群二问题",
                )
                self.assertEqual(len(self.requests[-1]["messages"]), 2)
                self.send_and_ack(
                    socket, event(9, "群一追问", group=GROUP, mention=True),
                    expected="收到：群一追问",
                )
                self.assertIn("群一问题", [m["content"] for m in self.requests[-1]["messages"]])
                self.assertEqual(len(self.requests), 6)
                self.send_and_ack(
                    socket, event(10, "/reset", group=GROUP, mention=True),
                    expected="群主或管理员可清理本群对话。",
                )
                self.send_and_ack(
                    socket, event(11, "/reset", group=GROUP, mention=True, role="admin"),
                    expected="已清理当前对话。",
                )
                self.send_and_ack(
                    socket, event(12, "群一新问题", group=GROUP, mention=True),
                    expected="收到：群一新问题",
                )
                self.assertEqual(len(self.requests[-1]["messages"]), 2)
                self.send_and_ack(socket, event(13, "/ping"), expected="pong · 肥鱼 Super 在线")

        with self.client() as client:
            self.login(client)
            settings = client.get("/api/overview").json()["settings"]
            self.assertEqual(settings["model_name"], "mvp-test")
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.send_and_ack(socket, event(14, "重启之后"), expected="收到：重启之后")
                self.assertEqual(
                    [m["content"] for m in self.requests[-1]["messages"][1:]],
                    ["私聊第一句", "收到：私聊第一句", "私聊追问", "收到：私聊追问", "重启之后"],
                )

    def test_send_failure_and_model_timeout_are_reported(self):
        with self.client() as client:
            self.configure(client)
            with client.websocket_connect(WS_PATH, headers=ONEBOT_HEADERS) as socket:
                self.send_and_ack(socket, event(1, "发不出"), expected="收到：发不出", failed=True)
                overview = self.wait_overview(
                    client, lambda data: (data["connection"]["last_delivery"] or {}).get("ok") is False,
                )
                self.assertIn("返回码 1200", overview["connection"]["last_delivery"]["detail"])
                self.send_and_ack(socket, event(2, "再试"), expected="收到：再试")
                self.assertEqual(len(self.requests[-1]["messages"]), 2)
                self.send_and_ack(socket, event(3, "模型超时"), expected="暂时无法生成回复，请稍后重试。")
                logs = client.get("/api/overview").json()["events"]
                self.assertIn("模型请求超时", [entry["detail"] for entry in logs])
                self.assertNotIn("internal info", json.dumps(logs))
