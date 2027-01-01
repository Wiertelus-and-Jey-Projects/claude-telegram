import os
import tomllib
from pathlib import Path

DEFAULTS = {
    "telegram": {"token": "", "api_url": "http://localhost:8081", "local_files": {}, "docker_container": ""},
    "access": {"owners": [], "users": [], "chats": [], "respond_all_threads": []},
    "bots": {"enabled": True, "chat": 0, "thread": 0, "allow": [], "plain": [], "max_exchanges": 6,
             "cooldown": 20, "hourly_limit": 30, "max_chars": 1200},
    "claude": {"binary": "claude", "workdir": "~", "model": "", "guest_model": "sonnet", "bot_model": "haiku",
               "owner_permission_mode": "bypassPermissions", "owner_args": [], "idle_timeout": 900,
               "max_processes": 4, "system_prompt_extra": ""},
    "usage": {"credentials": "~/.claude/.credentials.json", "poll_interval": 300, "economy_from": 75,
              "pace_margin": 10, "owner_max_5h": 100, "owner_max_week": 100, "guest_max_5h": 60,
              "guest_max_week": 70, "bot_max_5h": 50, "bot_max_week": 60, "bot_follow_pace": True,
              "alerts": [50, 75, 90, 100], "alert_chat": 0, "alert_thread": 0, "footer": "always"},
    "reactions": {"received": "👀", "tools": "👨‍💻", "writing": "✍", "done": "", "error": "🤯",
                  "limited": "😴", "ignored": "🙊", "actions": {}},
    "opencode": {"enabled": True, "binary": "opencode", "local_name": "server", "notify": "watched",
                 "permissions": True, "model": "claude-agent/sonnet", "user_model": "claude-agent/sonnet:low"},
    "emoji": {"status_pack": "AIActions", "thinking": 0, "tools": 40, "writing": 46, "packs": [],
              "claude_palette": 40},
}


def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in over.items():
        out[k] = _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) and k != "actions" else v
    return out


class Config:
    def __init__(self, path: Path):
        with open(path, "rb") as f:
            raw = _merge(DEFAULTS, tomllib.load(f))
        self.path = path
        self.tg, self.access, self.bots = raw["telegram"], raw["access"], raw["bots"]
        self.claude, self.usage = raw["claude"], raw["usage"]
        self.reactions, self.emoji, self.opencode = raw["reactions"], raw["emoji"], raw["opencode"]
        if not self.tg["token"]:
            raise SystemExit(f"telegram.token is empty in {path}")
        self.claude["workdir"] = os.path.expanduser(self.claude["workdir"])
        self.usage["credentials"] = os.path.expanduser(self.usage["credentials"])
        self.owners = {int(x) for x in self.access["owners"]}
        self.users = {int(x) for x in self.access["users"]}
        self.chats = {int(x) for x in self.access["chats"]}
        self.all_threads = set(self.access["respond_all_threads"])
        self.bot_allow = {str(x).lstrip("@").lower() for x in self.bots["allow"]}
