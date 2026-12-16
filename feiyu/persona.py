from datetime import datetime, timedelta, timezone

from .store import Store


DEFAULT_MOOD = 62
MOOD_FLOOR = 12
MOOD_CEILING = 98
REPLY_GAIN = 3
DECAY_HOURS = 3
ACTIVE_WINDOW = 10 * 60
HISTORY_WINDOW = 24 * 60 * 60
HISTORY_LIMIT = 48

LEVELS = (
    (80, "神采奕奕"),
    (60, "平静"),
    (40, "有点安静"),
    (20, "没什么精神"),
    (0, "在打盹"),
)

# Cumulative remembered turns needed to reach each stage of familiarity.
BOND_TIERS = (
    (0, "初次见面"),
    (5, "有点面熟"),
    (20, "渐渐熟络"),
    (50, "老朋友"),
    (100, "形影不离"),
)


def mood_label(score: int) -> str:
    for threshold, label in LEVELS:
        if score >= threshold:
            return label
    return LEVELS[-1][1]


def bond_state(turns: int) -> dict:
    index = 0
    for position, (needed, _) in enumerate(BOND_TIERS):
        if turns >= needed:
            index = position
    label = BOND_TIERS[index][1]
    if index + 1 < len(BOND_TIERS):
        next_needed, next_label = BOND_TIERS[index + 1]
        start = BOND_TIERS[index][0]
        progress = (turns - start) / (next_needed - start)
        remaining = next_needed - turns
    else:
        next_label, remaining, progress = None, 0, 1.0
    return {
        "label": label,
        "level": index + 1,
        "levels": len(BOND_TIERS),
        "turns": turns,
        "score": round(max(0.0, min(1.0, progress)) * 100),
        "max": 100,
        "next": next_label,
        "remaining": remaining,
    }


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


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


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

    def _settle(self) -> tuple[int, datetime]:
        """Materialise the idle decay that has come due, so every change leaves a trace."""
        mood, updated = self._stored()
        idle_hours = max(0.0, (_now() - updated).total_seconds() / 3600)
        steps = int(idle_hours // DECAY_HOURS)
        if steps <= 0:
            return mood, updated
        moved = updated + timedelta(hours=steps * DECAY_HOURS)
        at = _iso(moved)
        loss = min(steps, max(0, mood - MOOD_FLOOR))
        mood -= loss
        self.store.save_persona(mood, at)
        if loss:
            self.store.log_mood(mood, -loss, f"闲置 {steps * DECAY_HOURS:g} 小时", at)
        return mood, moved

    def score(self) -> int:
        return self._settle()[0]

    def react(self, gain: int = REPLY_GAIN, reason: str = "回复"):
        mood, _ = self._settle()
        settled = max(MOOD_FLOOR, min(MOOD_CEILING, mood + gain))
        now = _now()
        at = _iso(now)
        self.store.save_persona(settled, at)
        if settled != mood:
            self.store.log_mood(settled, settled - mood, reason, at)
        return settled

    def _activity(self, last_at: str | None, connected: bool) -> str:
        if not last_at:
            return "还没聊过"
        moment = _parse(last_at)
        if moment is None:
            return "还没聊过"
        idle = max(0.0, (_now() - moment).total_seconds())
        if idle <= ACTIVE_WINDOW:
            return "正在聊天"
        if idle <= HISTORY_WINDOW:
            return "安静待机" if connected else "独自待着"
        return "休息中"

    def snapshot(self, connected: bool = False) -> dict:
        mood, updated = self._settle()
        now = _now()
        memory = self.store.memory_stats()
        last_at = self.store.last_turn_at()
        since = _iso(now - timedelta(seconds=HISTORY_WINDOW))
        history = self.store.mood_history(since)[-HISTORY_LIMIT:]
        next_decay = _iso(updated + timedelta(hours=DECAY_HOURS)) if mood > MOOD_FLOOR else None
        return {
            "mood": {
                "score": mood,
                "max": 100,
                "label": mood_label(mood),
                "trend_24h": sum(row["delta"] for row in history),
                "history": history,
                "last_change": history[-1] if history else None,
                "next_decay_at": next_decay,
            },
            "bond": bond_state(memory["turns"]),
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
