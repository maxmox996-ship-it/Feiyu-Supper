from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from feiyu.persona import MOOD_CEILING, MOOD_FLOOR, Persona, bond_state
from feiyu.store import Store


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


class PersonaTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = Store(Path(directory.name) / "persona.sqlite3")
        self.store.initialize()
        self.persona = Persona(self.store)
        self.now = datetime.now(timezone.utc)
        self.since = iso(self.now - timedelta(days=30))

    def test_idle_decay_is_settled_once_and_logged(self):
        self.store.save_persona(70, iso(self.now - timedelta(hours=7, minutes=10)))
        self.assertEqual(self.persona.score(), 68)
        history = self.store.mood_history(self.since)
        self.assertEqual(len(history), 1)
        self.assertEqual((history[0]["mood"], history[0]["delta"]), (68, -2))
        self.assertEqual(history[0]["reason"], "闲置 6 小时")

        # 再次读取不会重复扣分，也不会重复记账
        self.assertEqual(self.persona.score(), 68)
        self.assertEqual(len(self.store.mood_history(self.since)), 1)
        # 已结算到整 3 小时，只留下约 1 小时 10 分的零头
        settled = datetime.fromisoformat(self.store.persona_state()["updated_at"])
        leftover = (self.now - settled).total_seconds() / 60
        self.assertAlmostEqual(leftover, 70, delta=1)

    def test_decay_stops_at_floor_and_hides_next_decay(self):
        self.store.save_persona(MOOD_FLOOR, iso(self.now - timedelta(days=5)))
        snapshot = self.persona.snapshot()
        self.assertEqual(snapshot["mood"]["score"], MOOD_FLOOR)
        self.assertEqual(self.store.mood_history(self.since), [])
        self.assertIsNone(snapshot["mood"]["next_decay_at"])

        # 离下限只有 1 点时，长时间闲置只扣到下限，并且只记录真实发生的 1 点
        self.store.save_persona(MOOD_FLOOR + 1, iso(self.now - timedelta(hours=12)))
        self.assertEqual(self.persona.score(), MOOD_FLOOR)
        history = self.store.mood_history(self.since)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["delta"], -1)
        self.assertIsNone(self.persona.snapshot()["mood"]["next_decay_at"])

    def test_react_records_reason_delta_and_respects_ceiling(self):
        self.persona.react(reason="网页聊天")
        self.persona.react(reason="QQ 回复")
        mood = self.persona.snapshot()["mood"]
        self.assertEqual(mood["score"], 68)
        self.assertEqual([row["reason"] for row in mood["history"]], ["网页聊天", "QQ 回复"])
        self.assertEqual(mood["trend_24h"], 6)
        self.assertEqual(mood["last_change"]["delta"], 3)
        self.assertIsNotNone(mood["next_decay_at"])

        self.store.save_persona(MOOD_CEILING - 1, iso(self.now))
        self.assertEqual(self.persona.react(reason="网页聊天"), MOOD_CEILING)
        mood = self.persona.snapshot()["mood"]
        self.assertEqual(mood["history"][-1]["delta"], 1)
        count = len(mood["history"])
        self.assertEqual(self.persona.react(reason="网页聊天"), MOOD_CEILING)
        self.assertEqual(len(self.persona.snapshot()["mood"]["history"]), count)

    def test_bond_follows_remembered_turns(self):
        self.assertEqual(bond_state(0)["label"], "初次见面")
        self.assertEqual(bond_state(0)["next"], "有点面熟")
        self.assertEqual(bond_state(0)["remaining"], 5)
        self.assertEqual(bond_state(3)["score"], 60)
        self.assertEqual(bond_state(5)["label"], "有点面熟")
        self.assertEqual(bond_state(100)["next"], None)
        self.assertEqual(bond_state(100)["score"], 100)

        for _ in range(5):
            self.store.remember("web:console", "问", "答", 8)
        snapshot = self.persona.snapshot()
        self.assertEqual(snapshot["bond"]["label"], "有点面熟")
        self.assertEqual(snapshot["bond"]["remaining"], 15)
        self.assertEqual(snapshot["bond"]["next"], "渐渐熟络")


if __name__ == "__main__":
    unittest.main()
