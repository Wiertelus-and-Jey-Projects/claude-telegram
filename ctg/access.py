"""Who may talk to the bot. Owners come from config; approved users, groups and counseling topics
are managed with owner commands (/allow, /group, /counseling …) and persisted in the state file.
Anyone else is ignored completely - no reply, no reaction."""

ANON_ADMIN = 1087968824  # @GroupAnonymousBot
CHANNEL_BOT = 136817688  # @Channel_Bot (messages sent "as a channel")


class Access:
    def __init__(self, cfg, state):
        self.owners = cfg.owners
        self.state = state
        a = state.data.setdefault("access", {})
        a.setdefault("users", {})
        a.setdefault("groups", {})
        a.setdefault("counseling", {})
        # seed from config (config entries can't be removed by commands, only added to)
        for uid in cfg.users:
            a["users"].setdefault(str(uid), "config")
        for cid in cfg.chats:
            a["groups"].setdefault(str(cid), "config")
        b = cfg.bots
        if b.get("chat"):
            a["counseling"].setdefault(self.where(b["chat"], b.get("thread") or None), sorted(cfg.bot_allow))
        self.a = a

    @staticmethod
    def where(chat_id: int, thread: int | None) -> str:
        return f"{chat_id}:{thread or 0}"

    # ---- queries -------------------------------------------------------
    def is_owner(self, uid: int) -> bool:
        return uid in self.owners

    def is_user(self, uid: int) -> bool:
        return uid in self.owners or str(uid) in self.a["users"]

    def group_ok(self, chat_id: int) -> bool:
        return str(chat_id) in self.a["groups"]

    def counseling(self, chat_id: int, thread: int | None) -> list[str] | None:
        """Allowed bot usernames for this topic ([] = any bot), or None if it isn't a counseling topic."""
        c = self.a["counseling"]
        return c.get(self.where(chat_id, thread), c.get(self.where(chat_id, None) if thread else "-"))

    def bot_ok(self, chat_id: int, thread: int | None, bot: dict) -> bool:
        allowed = self.counseling(chat_id, thread)
        if allowed is None:
            return False
        return not allowed or (bot.get("username") or "").lower() in allowed or str(bot["id"]) in allowed

    # ---- owner commands ------------------------------------------------
    def allow(self, uid: int, note: str = ""):
        self.a["users"][str(uid)] = note or "approved"
        self.state.dirty()

    def deny(self, uid: int) -> bool:
        ok = self.a["users"].pop(str(uid), None) is not None
        self.state.dirty()
        return ok

    def add_group(self, chat_id: int, note: str = ""):
        self.a["groups"][str(chat_id)] = note or "approved"
        self.state.dirty()

    def remove_group(self, chat_id: int) -> bool:
        ok = self.a["groups"].pop(str(chat_id), None) is not None
        for k in [k for k in self.a["counseling"] if k.startswith(f"{chat_id}:")]:
            del self.a["counseling"][k]
        self.state.dirty()
        return ok

    def set_counseling(self, chat_id: int, thread: int | None, bots: list[str]):
        self.a["counseling"][self.where(chat_id, thread)] = sorted({b.lstrip("@").lower() for b in bots})
        self.state.dirty()

    def remove_counseling(self, chat_id: int, thread: int | None) -> bool:
        ok = self.a["counseling"].pop(self.where(chat_id, thread), None) is not None
        self.state.dirty()
        return ok

    def report_md(self) -> str:
        lines = ["**Access**", f"Owners: {', '.join(f'`{o}`' for o in sorted(self.owners)) or '—'}"]
        lines.append("Users: " + (", ".join(f"`{u}` ({n})" for u, n in self.a["users"].items()) or "—"))
        lines.append("Groups: " + (", ".join(f"`{g}` ({n})" for g, n in self.a["groups"].items()) or "—"))
        lines.append("Counseling: " + (", ".join(
            f"`{w}` → {', '.join('@' + b for b in bots) or 'any bot'}" for w, bots in self.a["counseling"].items())
            or "—"))
        return "\n".join(lines)
