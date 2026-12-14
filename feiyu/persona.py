from datetime import datetime, timezone

from .store import Store


DEFAULT_MOOD = 62
MOOD_FLOOR = 12
MOOD_CEILING = 98
REPLY_GAIN = 3
DECAY_HOURS = 3
ACTIVE_WINDOW = 10 * 60
TODAY_WINDOW = 24 * 60 * 60

LEVELS = (
    (80, "神采奕奕"),
    (60, "平静"),
    (40, "有点安静"),
    (20, "没什么精神"),
    (0, "在打盹"),
)


def mood_label(score: int) -> str:
    for threshold, label in LEVELS:
        if score >= threshold:
            return label
    return LEVELS[-1][1]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def local_day_start() -> str:
    start = datetime.now().astimezone().replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds")


class Persona:
    """Derives a small, explainable persona state from what the bot has actually done."""

    def __init__(self, store: Store):
        self.store = store

    def _stored(self) -> tuple[int, datetime]:
        state = self.store.persona_state()
        if not state:
            return DEFAULT_MOOD, _now()
        updated = _parse(state["updated_at"]) or _now()
        return int(state["mood"]), updated

    def score(self) -> int:
        mood, updated = self._stored()
        idle_hours = max(0.0, (_now() - updated).total_seconds() / 3600)
        return max(MOOD_FLOOR, min(MOOD_CEILING, mood - int(idle_hours // DECAY_HOURS)))

    def react(self, gain: int = REPLY_GAIN):
        mood, _ = self._stored()
        self.store.save_persona(
            max(MOOD_FLOOR, min(MOOD_CEILING, mood + gain)),
            _now().isoformat(timespec="seconds"),
        )

    def _activity(self, last_at: str | None, connected: bool) -> str:
        if not last_at:
            return "还没聊过"
        moment = _parse(last_at)
        if moment is None:
            return "还没聊过"
        idle = max(0.0, (_now() - moment).total_seconds())
        if idle <= ACTIVE_WINDOW:
            return "正在聊天"
        if idle <= TODAY_WINDOW:
            return "安静待机" if connected else "独自待着"
        return "休息中"

    def snapshot(self, connected: bool = False) -> dict:
        score = self.score()
        memory = self.store.memory_stats()
        last_at = self.store.last_turn_at()
        return {
            "mood": {"score": score, "max": 100, "label": mood_label(score)},
            "memory": {
                "turns": memory["turns"],
                "sessions": memory["sessions"],
                "today": self.store.turns_since(local_day_start()),
            },
            "activity": {
                "state": self._activity(last_at, connected),
                "last_turn_at": last_at,
                "connected": connected,
            },
        }
