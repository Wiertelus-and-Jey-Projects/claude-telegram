"""Claude subscription usage tracking (rolling 5-hour window + weekly window).

Two sources, both free:
  * `rate_limit_event` lines streamed by Claude Code (utilization as a 0..1 fraction)
  * GET /api/oauth/usage with Claude Code's own OAuth token (utilization in percent). The token is
    only read, never refreshed here, so we can't race Claude Code's token rotation. If it has
    expired, the next Claude run refreshes it.
Because the limits are shared with every other Claude Code session on the account, polling matters.
"""
import json
import logging
import time
from datetime import datetime

import aiohttp

log = logging.getLogger("usage")
WEEK = 7 * 86400
FIVE_H = 5 * 3600
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"


def _ts(v) -> float:
    if not v:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v / 1000 if v > 1e12 else v)
    try:
        return datetime.fromisoformat(v).timestamp()
    except ValueError:
        return 0.0


class Window:
    __slots__ = ("pct", "resets", "status")

    def __init__(self, pct=0.0, resets=0.0, status="allowed"):
        self.pct, self.resets, self.status = pct, resets, status

    def current(self, length: int) -> "Window":
        # a window that already reset is back to 0
        if self.resets and time.time() >= self.resets:
            return Window(0.0, self.resets + length * ((time.time() - self.resets) // length + 1), "allowed")
        return self


class Usage:
    def __init__(self, cfg, state):
        self.cfg, self.state = cfg.usage, state
        s = state.data.get("usage", {})
        self.five = Window(*s.get("five", (0.0, 0.0, "allowed")))
        self.week = Window(*s.get("week", (0.0, 0.0, "allowed")))
        self.updated = s.get("updated", 0.0)
        self._last_poll = 0.0
        self.on_alert = None  # async callback(text)

    # ---- sources -------------------------------------------------------
    def from_event(self, info: dict):
        w = info.get("unifiedWindows") or {}
        if "five_hour" in w or "seven_day" in w:
            for key, attr in (("five_hour", "five"), ("seven_day", "week")):
                if key in w:
                    d = w[key]
                    setattr(self, attr, Window(float(d.get("utilization", 0)) * 100, _ts(d.get("resetsAt")),
                                               d.get("status", "allowed")))
        else:
            attr = {"five_hour": "five", "seven_day": "week"}.get(info.get("rateLimitType"))
            if attr:
                old = getattr(self, attr)
                pct = info.get("utilization")
                setattr(self, attr, Window(float(pct) * 100 if pct is not None else old.pct,
                                           _ts(info.get("resetsAt")) or old.resets, info.get("status", "allowed")))
        self._touch()

    def limited_until(self) -> float:
        """If a window is rejecting requests, when it resets."""
        ts = [w.resets for w in (self.five, self.week) if w.status == "rejected" and w.resets > time.time()]
        return max(ts) if ts else 0.0

    async def poll(self, session: aiohttp.ClientSession, min_age: float = 0) -> bool:
        now = time.time()
        if now - self._last_poll < max(min_age, 20):
            return False
        self._last_poll = now
        try:
            with open(self.cfg["credentials"]) as f:
                oauth = json.load(f)["claudeAiOauth"]
            if _ts(oauth.get("expiresAt")) < now:
                return False
            async with session.get(USAGE_URL, timeout=aiohttp.ClientTimeout(total=10), headers={
                "Authorization": f"Bearer {oauth['accessToken']}",
                "anthropic-beta": "oauth-2025-04-20",
                "User-Agent": "claude-telegram",
            }) as r:
                if r.status != 200:
                    log.debug("usage poll HTTP %s", r.status)
                    return False
                d = await r.json()
        except Exception as e:  # noqa: BLE001 - never let usage polling break the bot
            log.debug("usage poll failed: %s", e)
            return False
        for key, attr in (("five_hour", "five"), ("seven_day", "week")):
            v = d.get(key)
            if v:
                pct = v.get("utilization_precise", v.get("utilization")) or 0.0
                old = getattr(self, attr)
                status = "rejected" if pct >= 100 else ("allowed" if old.status == "rejected" else old.status)
                setattr(self, attr, Window(float(pct), _ts(v.get("resets_at")), status))
        self._touch()
        return True

    # ---- derived -------------------------------------------------------
    def snapshot(self):
        return self.five.current(FIVE_H), self.week.current(WEEK)

    def week_pace(self) -> float:
        """Percent of the week that has elapsed = the 'on pace' usage level."""
        _, w = self.snapshot()
        if not w.resets:
            return 100.0
        return max(0.0, min(100.0, 100 * (1 - (w.resets - time.time()) / WEEK)))

    def ahead_of_pace(self) -> bool:
        _, w = self.snapshot()
        return w.pct > self.week_pace() + self.cfg["pace_margin"]

    def economy(self) -> bool:
        f, w = self.snapshot()
        return f.pct >= self.cfg["economy_from"] or self.ahead_of_pace() or w.pct >= 90

    def gate(self, role: str) -> tuple[bool, str]:
        f, w = self.snapshot()
        if self.limited_until():
            return False, "limit reached"
        m5, mw = self.cfg[f"{role}_max_5h"], self.cfg[f"{role}_max_week"]
        if f.pct >= m5:
            return False, f"5h usage {f.pct:.0f}% ≥ {m5}%"
        if w.pct >= mw:
            return False, f"weekly usage {w.pct:.0f}% ≥ {mw}%"
        if role == "bot" and self.cfg["bot_follow_pace"] and self.ahead_of_pace():
            return False, f"week ahead of pace ({w.pct:.0f}% used, {self.week_pace():.0f}% elapsed)"
        return True, ""

    def header(self) -> str:
        """Compact line given to Claude with every message."""
        f, w = self.snapshot()
        age = int((time.time() - self.updated) / 60) if self.updated else -1
        return (f"5h={f.pct:.0f}% (resets in {_dur(f.resets)}) week={w.pct:.0f}% (resets in {_dur(w.resets)},"
                f" on-pace={self.week_pace():.0f}%) economy={'on' if self.economy() else 'off'}"
                + (f" data_age={age}m" if age > 10 else ""))

    def footer_md(self, emoji: str = "") -> str:
        f, w = self.snapshot()
        warn = "⚠️ " if self.economy() else ""
        return (f"{emoji}{warn}_5h {f.pct:.0f}%{_reset_md(f.resets)} · week {w.pct:.0f}%"
                f"{_reset_md(w.resets)}_")

    def report_md(self) -> str:
        f, w = self.snapshot()
        pace = self.week_pace()
        lines = [
            "**Claude usage**",
            f"5-hour  `{_bar(f.pct)}` **{f.pct:.1f}%**{_reset_md(f.resets, 'wt')}",
            f"Weekly `{_bar(w.pct)}` **{w.pct:.1f}%**{_reset_md(w.resets, 'wDt')}",
            f"Week elapsed: {pace:.0f}% → {'⚠️ ahead of pace' if self.ahead_of_pace() else '✅ on pace'}",
        ]
        if self.economy():
            lines.append("Economy mode **on**: Claude keeps answers and tool use minimal.")
        if self.updated:
            lines.append(f"_updated ![x](tg://time?unix={int(self.updated)}&format=r)_")
        return "\n".join(lines)

    # ---- bookkeeping ---------------------------------------------------
    def _touch(self):
        self.updated = time.time()
        self.state.data["usage"] = {"five": [self.five.pct, self.five.resets, self.five.status],
                                    "week": [self.week.pct, self.week.resets, self.week.status],
                                    "updated": self.updated}
        self.state.dirty()
        self._check_alerts()

    def _check_alerts(self):
        if not self.on_alert:
            return
        sent = self.state.data.setdefault("alerts", {})
        for name, win, length in (("5h", self.five, FIVE_H), ("week", self.week, WEEK)):
            w = win.current(length)
            key = f"{name}:{int(w.resets)}"
            last = sent.get(key, 0)
            hit = max((a for a in self.cfg["alerts"] if w.pct >= a), default=0)
            if hit > last:
                sent[key] = hit
                self.on_alert(f"{'🛑' if hit >= 100 else '⚠️'} **{name} usage at {w.pct:.0f}%** "
                              f"(crossed {hit}%) — resets{_reset_md(w.resets, 'wt')}\n\n" + self.report_md())
        for k in [k for k in sent if float(k.split(":")[1]) < time.time() - WEEK]:
            del sent[k]


def _bar(pct: float, n: int = 12) -> str:
    full = min(n, round(pct / 100 * n))
    return "█" * full + "░" * (n - full)


def _dur(ts: float) -> str:
    if not ts:
        return "?"
    s = max(0, int(ts - time.time()))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d{h}h" if d else f"{h}h{m:02d}m"


def _reset_md(ts: float, fmt: str = "r") -> str:
    return f" (resets ![{_dur(ts)}](tg://time?unix={int(ts)}&format={fmt}))" if ts else ""
