"""Loop protection for bot-to-bot conversations.

A reply to a bot is allowed only if all hold:
  * bots are enabled, the message is in a counseling topic, the sender bot is allowed there and
    addressed us (mention or reply) - checked by the caller via Access
  * fewer than `max_exchanges` bot replies in this thread since the last human message
  * the same bot didn't get a reply from us in the last `cooldown` seconds
  * fewer than `hourly_limit` bot replies in the last hour overall
  * the text isn't a near-duplicate of something seen in this thread recently (echo loops)
  * usage allows it (checked by the caller via Usage.gate("bot"))
On top of that Claude is told to end exchanges with [[NO_REPLY]] and gets no tools.
"""
import hashlib
import re
import time
from collections import deque


def _fingerprint(text: str) -> str:
    norm = re.sub(r"[\W\d_]+", " ", text.lower()).strip()
    return hashlib.blake2s(norm.encode(), digest_size=8).hexdigest()


class BotGuard:
    def __init__(self, cfg, state):
        self.cfg = cfg.bots
        self.state = state
        self.streak: dict[str, int] = {}
        self.paused_noted: set[str] = set()
        self.last_reply: dict[int, float] = {}
        self.hour: deque[float] = deque()
        self.seen: dict[str, deque] = {}

    @property
    def enabled(self) -> bool:
        return self.state.data.get("bots_enabled", self.cfg["enabled"])

    def set_enabled(self, on: bool):
        self.state.data["bots_enabled"] = on
        self.state.dirty()

    def human(self, where: str):
        self.streak[where] = 0
        self.paused_noted.discard(where)

    def reset(self):
        self.streak.clear()
        self.paused_noted.clear()
        self.seen.clear()

    def check(self, where: str, bot_id: int, text: str) -> tuple[bool, str]:
        now = time.time()
        if not self.enabled:
            return False, "bot chat disabled"
        if self.streak.get(where, 0) >= self.cfg["max_exchanges"]:
            return False, "streak"
        if now - self.last_reply.get(bot_id, 0) < self.cfg["cooldown"]:
            return False, "cooldown"
        while self.hour and now - self.hour[0] > 3600:
            self.hour.popleft()
        if len(self.hour) >= self.cfg["hourly_limit"]:
            return False, "hourly limit"
        seen = self.seen.setdefault(where, deque(maxlen=24))
        fp = _fingerprint(text)
        if any(f == fp and now - t < 1800 for f, t in seen):
            return False, "duplicate"
        seen.append((fp, now))
        return True, ""

    def replied(self, where: str, bot_id: int, text: str):
        now = time.time()
        self.streak[where] = self.streak.get(where, 0) + 1
        self.last_reply[bot_id] = now
        self.hour.append(now)
        self.seen.setdefault(where, deque(maxlen=24)).append((_fingerprint(text), now))

    def should_note_pause(self, where: str) -> bool:
        if where in self.paused_noted:
            return False
        self.paused_noted.add(where)
        return True
