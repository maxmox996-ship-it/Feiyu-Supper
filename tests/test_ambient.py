import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from fastapi.testclient import TestClient
import httpx
from pydantic import ValidationError

from feiyu.ambient import AmbientGroupChat, looks_like_question
from feiyu.config import Runtime, Settings, WS_PATH
from feiyu.main import create_app
from feiyu.model import ChatModel, ModelError, clean_interjection
from feiyu.persona import Persona
from feiyu.store import Store


ADMIN = "local-test-admin-token"
ONEBOT = "local-test-onebot-token"
GROUP = "11110"
BOT_ID = 10001
WRITE = {"X-Feiyu-Request": "1"}


def settings_for(**overrides) -> Settings:
    base = dict(
        model_base_url="https://example.test/v1",
        model_name="ambient-test",
        group_ids=[GROUP],
        proactive_cooldown_minutes=1,
        proactive_min_messages=4,
        proactive_chance=0.5,
        proactive_max_per_hour=3,
    )
    base.update(overrides)
    return Settings(**base)


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0):
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float):
        self.now += seconds


class FixedRng:
    def __init__(self, value: float):
        self.value = value

    def random(self) -> float:
        return self.value


class FakeModel:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    async def interject(self, settings, transcript):
        self.calls.append(transcript)
        answer = self.answers.pop(0) if self.answers else None
        if isinstance(answer, Exception):
            raise answer
        return answer


class AmbientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name) / "ambient.sqlite3")
        self.store.initialize()
        self.store.save_settings(settings_for())
        self.persona = Persona(self.store)
        self.clock = FakeClock()
        self.sent = []
        self.model = FakeModel("大家多喝水呀")
        self.ambient = self.build()

    async def asyncTearDown(self):
        self.ambient.shutdown()

    async def send(self, group_id, text):
        self.sent.append((group_id, text))

    def build(self, *, rng: float = 0.0, connected=None, **kwargs) -> AmbientGroupChat:
        options = dict(debounce=0.01, judge_cooldown=60.0, clock=self.clock)
        options.update(kwargs)
        return AmbientGroupChat(
            self.store, self.model, self.persona, self.send,
            is_connected=(lambda: True) if connected is None else connected,
            rng=FixedRng(rng), **options,
        )

    def feed(self, ambient, count=4, text="今天好热", group=GROUP, user="20002", name="北风"):
        for index in range(count):
            ambient.observe(group, user, name, f"{text}{index + 1}")

    async def test_observes_group_chat_only_when_enabled(self):
        self.ambient.observe(GROUP, "20002", "北风", "今天好热")
        self.ambient.observe("99999", "20002", "北风", "别的群")
        self.ambient.observe(GROUP, "20002", "北风", "/ping")
        rows = self.store.group_messages(GROUP)
        self.assertEqual([row["text"] for row in rows], ["今天好热"])
        self.assertEqual(rows[0]["name"], "北风")
        self.assertEqual(rows[0]["kind"], "chat")
        self.assertEqual(self.store.group_messages("99999"), [])

        self.store.save_settings(settings_for(proactive_enabled=False))
        self.ambient.observe(GROUP, "20002", "北风", "关闭后的话")
        self.assertEqual(len(self.store.group_messages(GROUP)), 1)

    async def test_interjects_only_after_enough_messages_and_cooldown(self):
        self.feed(self.ambient, 3)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        self.assertEqual(self.model.calls, [])

        self.ambient.note_reply(GROUP, "我在呢")
        self.assertEqual(self.store.group_pending(GROUP), [])
        before = self.persona.score()
        self.feed(self.ambient, 4)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        self.clock.advance(59)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        self.assertEqual(self.model.calls, [])
        self.assertEqual(self.persona.score(), before)

        self.clock.advance(1)
        self.assertTrue(await self.ambient.evaluate(GROUP))
        self.assertEqual(self.sent, [(GROUP, "大家多喝水呀")])
        self.assertEqual(len(self.model.calls), 1)
        transcript = self.model.calls[0]
        self.assertIn("北风：今天好热1", transcript)
        self.assertIn("肥鱼（你）：我在呢", transcript)
        rows = self.store.group_messages(GROUP)
        self.assertEqual(rows[-1]["kind"], "proactive")
        self.assertEqual(rows[-1]["text"], "大家多喝水呀")
        self.assertEqual(self.persona.score(), before + 1)
        logs = [row["detail"] for row in self.store.activity()]
        self.assertIn("群聊主动冒泡 · 看了 4 条消息后接了一句", logs)

        self.feed(self.ambient, 4)
        self.clock.advance(30)
        self.assertFalse(await self.ambient.evaluate(GROUP))

    async def test_silence_and_judge_cooldown(self):
        self.model.answers = [None, "终于开口了"]
        self.feed(self.ambient, 4)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(self.sent, [])

        self.feed(self.ambient, 4)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        self.assertEqual(len(self.model.calls), 1)

        self.clock.advance(60)
        self.assertTrue(await self.ambient.evaluate(GROUP))
        self.assertEqual(self.sent, [(GROUP, "终于开口了")])

    async def test_hourly_cap(self):
        self.store.save_settings(settings_for(proactive_max_per_hour=2, proactive_min_messages=2))
        self.model.answers = ["第一句", "第二句", "第三句"]
        for expected in ("第一句", "第二句"):
            self.feed(self.ambient, 2)
            self.assertTrue(await self.ambient.evaluate(GROUP))
            self.assertEqual(self.sent[-1], (GROUP, expected))
            self.clock.advance(61)
        self.feed(self.ambient, 2)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        self.assertEqual(len(self.model.calls), 2)

        self.clock.advance(3600)
        self.assertTrue(await self.ambient.evaluate(GROUP))
        self.assertEqual(self.sent[-1], (GROUP, "第三句"))

    async def test_chance_gate_and_question_boost(self):
        self.model.answers = ["好问题"]
        ambient = self.build(rng=0.5)
        self.addCleanup(ambient.shutdown)
        self.feed(ambient, 4, text="今天好热")
        self.assertFalse(await ambient.evaluate(GROUP))
        self.assertEqual(self.model.calls, [])

        self.feed(ambient, 1, text="晚上吃啥？")
        self.assertTrue(await ambient.evaluate(GROUP))
        self.assertEqual(len(self.model.calls), 1)

    async def test_disconnected_bot_skips_evaluation(self):
        offline = self.build(connected=lambda: False)
        self.addCleanup(offline.shutdown)
        self.feed(offline, 4)
        self.assertFalse(await offline.evaluate(GROUP))
        self.assertEqual(self.model.calls, [])

    async def test_model_error_and_send_failure_are_logged(self):
        self.model.answers = [ModelError("模型服务返回 HTTP 500"), "我来了", "我来了"]
        self.feed(self.ambient, 4)
        self.assertFalse(await self.ambient.evaluate(GROUP))
        logs = [row["detail"] for row in self.store.activity()]
        self.assertIn("群聊冒泡判断失败 · 模型服务返回 HTTP 500", logs)
        self.assertEqual(self.sent, [])

        self.clock.advance(61)
        original = self.ambient.send

        async def broken(group_id, text):
            raise RuntimeError("NapCat 已断开")

        self.ambient.send = broken
        before = self.persona.score()
        self.assertFalse(await self.ambient.evaluate(GROUP))
        logs = [row["detail"] for row in self.store.activity()]
        self.assertIn("群聊冒泡发送失败 · NapCat 已断开", logs)
        self.assertEqual(self.store.group_messages(GROUP)[-1]["kind"], "chat")
        self.assertEqual(self.persona.score(), before)

        self.ambient.send = original
        self.clock.advance(61)
        self.assertTrue(await self.ambient.evaluate(GROUP))
        self.assertEqual(self.sent, [(GROUP, "我来了")])

    async def test_observe_debounces_and_addressed_message_cancels_check(self):
        ambient = self.build(debounce=0.02)
        self.addCleanup(ambient.shutdown)
        self.model.answers = ["自动接话", "不该自动发"]
        self.feed(ambient, 4)
        ambient.observe(GROUP, "20002", "北风", "最后一句")
        await asyncio.sleep(0.08)
        self.assertEqual(self.sent, [(GROUP, "自动接话")])
        self.assertEqual(len(self.model.calls), 1)

        self.feed(ambient, 4)
        ambient.observe(GROUP, "20002", "北风", "在吗", addressed=True)
        await asyncio.sleep(0.08)
        self.assertEqual(len(self.model.calls), 1)
        self.assertEqual(len(self.sent), 1)


class CleaningTests(unittest.IsolatedAsyncioTestCase):
    def test_clean_interjection(self):
        for silent in ("[沉默]", "  [沉默]  ", "沉默", "（沉默）", "", "  "):
            self.assertIsNone(clean_interjection(silent), silent)
        self.assertEqual(clean_interjection("“大家说得对”"), "大家说得对")
        self.assertEqual(clean_interjection("肥鱼：哈哈[表情:呲牙]"), "哈哈[表情:呲牙]")
        self.assertEqual(clean_interjection("第一句\n第二句"), "第一句")
        long = clean_interjection("啊" * 200)
        self.assertEqual(len(long), 121)
        self.assertTrue(long.endswith("…"))

    def test_looks_like_question(self):
        self.assertTrue(looks_like_question("晚上吃啥？"))
        self.assertTrue(looks_like_question("这个怎么弄"))
        self.assertFalse(looks_like_question("今天天气不错"))

    def test_legacy_settings_get_proactive_defaults(self):
        settings = Settings.model_validate({
            "model_base_url": "https://example.test/v1",
            "model_name": "old-model",
            "system_prompt": "旧提示词",
            "private_enabled": True,
            "group_ids": [],
            "history_turns": 8,
        })
        self.assertTrue(settings.proactive_enabled)
        self.assertEqual(settings.proactive_cooldown_minutes, 10)
        self.assertEqual(settings.proactive_min_messages, 4)
        self.assertEqual(settings.proactive_chance, 0.35)
        self.assertEqual(settings.proactive_max_per_hour, 3)
        with self.assertRaises(ValidationError):
            Settings(proactive_chance=2)
        with self.assertRaises(ValidationError):
            Settings(proactive_min_messages=1)

    async def test_interject_request_and_silence(self):
        requests = []
        answers = ["[沉默]", "“接一句”"]

        def handler(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={"choices": [{"message": {"content": answers.pop(0)}}]})

        transcript = "[12:01] 北风：今晚吃啥\n[12:01] 剑来：火锅吧"
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            model = ChatModel(client, "key", 5.0)
            self.assertIsNone(await model.interject(settings_for(), transcript))
            self.assertEqual(await model.interject(settings_for(), transcript), "接一句")

        self.assertEqual(len(requests), 2)
        body = requests[0]
        self.assertEqual(body["model"], "ambient-test")
        self.assertEqual(body["temperature"], 0.8)
        self.assertEqual([m["role"] for m in body["messages"]], ["system", "user"])
        self.assertIn(transcript, body["messages"][1]["content"])
        self.assertIn("[沉默]", body["messages"][0]["content"])


def group_event(message_id, text, *, user=20002, nickname="北风", card="", group=GROUP, mention=False):
    segments = []
    if mention:
        segments.append({"type": "at", "data": {"qq": str(BOT_ID)}})
    segments.append({"type": "text", "data": {"text": text}})
    return {
        "post_type": "message", "message_type": "group", "message_id": message_id,
        "user_id": user, "self_id": BOT_ID, "group_id": group, "message": segments,
        "sender": {"role": "member", "nickname": nickname, "card": card},
    }


class GroupWatchIntegrationTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "ambient.sqlite3"
        self.requests = []
        self.runtime = Runtime(ADMIN, ONEBOT, "provider-test-key", self.database, action_timeout=0.4)

    def fake_model(self, request):
        body = json.loads(request.content)
        self.requests.append(body)
        prompt = body["messages"][-1]["content"]
        return httpx.Response(200, json={"choices": [{"message": {"content": f"回复：{prompt}"}}]})

    def test_group_chatter_is_observed_while_at_reply_stays_the_same(self):
        app = create_app(self.runtime, httpx.MockTransport(self.fake_model))
        headers = {"Authorization": f"Bearer {ONEBOT}", "X-Self-ID": str(BOT_ID), "X-Client-Role": "Universal"}
        with TestClient(app) as client:
            self.assertEqual(client.post("/api/login", json={"token": ADMIN}, headers=WRITE).status_code, 200)
            settings = client.get("/api/overview").json()["settings"]
            settings.update(model_base_url="https://example.test/v1", model_name="ambient-test", group_ids=[GROUP])
            self.assertEqual(client.put("/api/settings", json=settings, headers=WRITE).status_code, 200)
            overview = client.get("/api/overview").json()
            self.assertTrue(overview["ambient"]["enabled"])
            self.assertEqual(overview["ambient"]["watching"], 1)

            with client.websocket_connect(WS_PATH, headers=headers) as socket:
                socket.send_json(group_event(1, "今天好热", nickname="北风"))
                socket.send_json(group_event(2, "不想上班", nickname="剑来"))
                socket.send_json(group_event(3, "讲个笑话", mention=True, card="北风"))
                action = socket.receive_json()
                self.assertEqual(action["action"], "send_group_msg")
                self.assertEqual(action["params"]["group_id"], int(GROUP))
                self.assertIn("讲个笑话", json.dumps(action["params"]["message"], ensure_ascii=False))
                socket.send_json({"echo": action["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 99}})

                deadline = time.monotonic() + 2
                rows = []
                while time.monotonic() < deadline:
                    rows = app.state.store.group_messages(GROUP)
                    if len(rows) >= 4:
                        break
                    time.sleep(0.01)
                self.assertEqual([row["kind"] for row in rows], ["chat", "chat", "chat", "reply"])
                self.assertEqual([row["name"] for row in rows[:2]], ["北风", "剑来"])
                self.assertEqual(rows[2]["text"], "讲个笑话")
                self.assertTrue(rows[3]["text"].startswith("回复："))
                self.assertEqual(len(self.requests), 1)
                self.assertEqual(app.state.store.group_pending(GROUP), [])
                self.assertEqual(app.state.store.memory_stats()["turns"], 1)


if __name__ == "__main__":
    unittest.main()
