import asyncio
from datetime import datetime, timezone
import random
import re
import time

from .config import Settings
from .model import ChatModel, ModelError
from .persona import Persona
from .store import Store


QUESTION_HINT = re.compile(r"[?？]|吗|呢|怎么|如何|为什么|为啥|谁|哪|多少|几个|推荐|求|有没有|是不是|能不能|要不要|有人|大家")
TIMER_DEBOUNCE = 5.0
JUDGE_COOLDOWN = 180.0
CHECK_WINDOW = 3600.0
PENDING_WINDOW = 2 * 3600.0
TRANSCRIPT_LIMIT = 20
TEXT_LIMIT = 500
INTERJECT_REASON = "群聊冒泡"


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _epoch(value: str) -> float:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return 0.0
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def looks_like_question(text: str) -> bool:
    return bool(QUESTION_HINT.search(text))


class AmbientGroupChat:
    """Reads whitelisted group chatter and occasionally chips in with a relevant line.

    @-mention replies keep their own path in OneBot. This class only handles passive
    observation and the optional proactive interjection, gated by quiet-period debounce,
    minimum new messages, cooldown after the bot last spoke, a random chance (boosted when
    someone asks a question), a per-hour cap and a model judge that can choose silence.
    """

    def __init__(
        self,
        store: Store,
        model: ChatModel,
        persona: Persona | None,
        send,
        is_connected=lambda: True,
        *,
        debounce: float = TIMER_DEBOUNCE,
        judge_cooldown: float = JUDGE_COOLDOWN,
        rng: random.Random | None = None,
        clock=time.time,
    ):
        self.store = store
        self.model = model
        self.persona = persona
        self.send = send
        self.is_connected = is_connected
        self.debounce = debounce
        self.judge_cooldown = judge_cooldown
        self.rng = rng or random.Random()
        self.clock = clock
        self.timers: dict[str, asyncio.Task] = {}
        self.last_judge_at: dict[str, float] = {}
        self.last_interjection_at: float | None = None

    # --- ingestion ---------------------------------------------------------

    def enabled_for(self, group_id: str, settings: Settings | None = None) -> bool:
        settings = settings or self.store.load_settings()
        return bool(settings.proactive_enabled and group_id in settings.group_ids)

    def observe(self, group_id: str, user_id: str, name: str, text: str, *, addressed: bool = False):
        """Record one incoming group message; schedule a check only for non-addressed chatter."""
        if not self.enabled_for(group_id):
            return
        if text.startswith("/ping") or text.startswith("/reset"):
            return
        now = self.clock()
        self.store.add_group_message(group_id, user_id, name[:32] or user_id, text[:TEXT_LIMIT], _iso(now), "chat")
        if addressed:
            self._cancel(group_id)
            return
        self._schedule(group_id)

    def note_reply(self, group_id: str, text: str):
        """Record an @-mention reply so the bot's own words are part of the observed context."""
        if not self.enabled_for(group_id):
            return
        self._cancel(group_id)
        self.store.add_group_message(group_id, "bot", "肥鱼", text[:TEXT_LIMIT], _iso(self.clock()), "reply")

    # --- scheduling --------------------------------------------------------

    def _schedule(self, group_id: str):
        self._cancel(group_id)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self._settle_after_pause(group_id))
        self.timers[group_id] = task

        def finished(done, gid=group_id):
            if self.timers.get(gid) is done:
                del self.timers[gid]

        task.add_done_callback(finished)

    def _cancel(self, group_id: str):
        task = self.timers.pop(group_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _settle_after_pause(self, group_id: str):
        try:
            await asyncio.sleep(self.debounce)
            await self.evaluate(group_id)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.store.log("onebot", "warning", "群聊冒泡评估出错，已跳过本轮")

    def shutdown(self):
        for task in list(self.timers.values()):
            if not task.done():
                task.cancel()
        self.timers.clear()

    # --- evaluation --------------------------------------------------------

    def _transcript(self, group_id: str) -> str:
        rows = self.store.group_messages(group_id, TRANSCRIPT_LIMIT)
        lines = []
        for row in rows:
            stamp = datetime.fromtimestamp(_epoch(row["at"])).strftime("%H:%M")
            if row["kind"] in ("reply", "proactive"):
                speaker = "肥鱼（你）"
            else:
                speaker = row["name"] or row["user_id"]
            lines.append(f"[{stamp}] {speaker}：{row['text']}")
        return "\n".join(lines)

    def chance_for(self, settings: Settings, pending: list[dict]) -> float:
        chance = settings.proactive_chance
        if any(looks_like_question(row["text"]) for row in pending):
            chance = min(1.0, chance * 1.5)
        return chance

    async def evaluate(self, group_id: str) -> bool:
        """Decide whether to interject once. Returns True only when a message was actually sent."""
        settings = self.store.load_settings()
        if not settings.proactive_enabled or group_id not in settings.group_ids:
            return False
        if not self.is_connected():
            return False
        now = self.clock()
        last_bot = self.store.last_bot_group_message(group_id)
        if last_bot is not None and now - _epoch(last_bot["at"]) < settings.proactive_cooldown_minutes * 60:
            return False
        pending = [
            row for row in self.store.group_pending(group_id)
            if now - _epoch(row["at"]) <= PENDING_WINDOW
        ]
        if len(pending) < settings.proactive_min_messages:
            return False
        judged = self.last_judge_at.get(group_id)
        if judged is not None and now - judged < self.judge_cooldown:
            return False
        cutoff = _iso(now - CHECK_WINDOW)
        if self.store.proactive_count_since(group_id, cutoff) >= settings.proactive_max_per_hour:
            return False
        if self.rng.random() >= self.chance_for(settings, pending):
            return False

        self.last_judge_at[group_id] = now
        transcript = self._transcript(group_id)
        try:
            suggestion = await self.model.interject(settings, transcript)
        except ModelError as exc:
            self.store.log("onebot", "warning", f"群聊冒泡判断失败 · {exc}")
            return False
        if not suggestion:
            return False
        try:
            await self.send(group_id, suggestion)
        except Exception as exc:
            detail = f" · {exc}" if str(exc) else ""
            self.store.log("onebot", "error", f"群聊冒泡发送失败{detail}")
            return False

        done_at = self.clock()
        self.store.add_group_message(group_id, "bot", "肥鱼", suggestion, _iso(done_at), "proactive")
        self.last_interjection_at = done_at
        if self.persona:
            self.persona.react(gain=1, reason=INTERJECT_REASON)
        self.store.log("onebot", "info", f"群聊主动冒泡 · 看了 {len(pending)} 条消息后接了一句")
        return True

    def status(self, settings: Settings | None = None) -> dict:
        settings = settings or self.store.load_settings()
        return {
            "enabled": bool(settings.proactive_enabled),
            "watching": len(settings.group_ids) if settings.proactive_enabled else 0,
            "last_interjection_at": _iso(self.last_interjection_at) if self.last_interjection_at else None,
        }
