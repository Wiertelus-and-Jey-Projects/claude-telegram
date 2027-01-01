"""Who may talk to the bot. Owners come from config; approved users, groups and counseling topics
are managed with owner commands (/allow, /group, /counseling …) and persisted in the state file.
Anyone else is ignored completely - no reply, no reaction."""
import os

ANON_ADMIN = 1087968824  # @GroupAnonymousBot
CHANNEL_BOT = 136817688  # @Channel_Bot (messages sent "as a channel")


def fs_resolve(path: str, roots: list[str] | None) -> str | None:
    """Real path of `path` if it is absolute, has no `..` and (when roots is given) lies inside one of them.
    Symlinks are resolved first, so a link pointing out of a folder is rejected. roots=None: any location."""
    if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path) or ".." in path.split("/"):
        return None
    real = os.path.realpath(path)
    if roots is None:
        return real
    for r in roots:
        if os.path.realpath(r) != r:  # a granted folder that was swapped for a symlink/moved: no longer trusted
            continue
        if real == r or real.startswith(r.rstrip("/") + "/"):
            return real
    return None


class Access:
    def __init__(self, cfg, state):
        self.owners = cfg.owners
        self.state = state
        a = state.data.setdefault("access", {})
        a.setdefault("users", {})
        a.setdefault("groups", {})
        a.setdefault("counseling", {})
        a.setdefault("usernames", {})
        a.setdefault("plain", {})
        a.setdefault("fs", {})  # "u:<uid>" | "c:<chat_id>" -> [real folder, ...]
        a.setdefault("opencode", {})  # uid -> {"dir", "note", "sessions": [sid, ...]}
        # seed from config (config entries can't be removed by commands, only added to)
        for uid in cfg.users:
            a["users"].setdefault(str(uid), "config")
        for cid in cfg.chats:
            a["groups"].setdefault(str(cid), "config")
        b = cfg.bots
        if b.get("chat"):
            a["counseling"].setdefault(self.where(b["chat"], b.get("thread") or None), sorted(cfg.bot_allow))
        for p in b.get("plain", []):
            t = str(p).lstrip("@").lower()
            if t.lstrip("-").isdigit():
                a["plain"].setdefault(str(int(t)), "config")
            elif t:
                a["plain"].setdefault(t, "config")  # username token, resolved by uid/username at check time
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

    def remember(self, u: dict):
        """Cache username -> id from an incoming sender so /allow @username works later."""
        uid, uname = u.get("id"), (u.get("username") or "").lstrip("@").lower()
        if uid and uname and self.a["usernames"].get(uname) != uid:
            self.a["usernames"][uname] = uid
            self._resolve_plain(uname, uid)
            self.state.dirty()

    def uid_for(self, username: str) -> int | None:
        return self.a["usernames"].get(username.lstrip("@").lower())

    def _resolve_plain(self, username: str, uid: int):
        """Move a config/plain username token to the resolved user id."""
        uname = username.lstrip("@").lower()
        if uname in self.a["plain"]:
            note = self.a["plain"].pop(uname)
            self.a["plain"].setdefault(str(uid), note)
            self.state.dirty()

    def is_plain(self, uid: int, username: str | None = None) -> bool:
        p = self.a["plain"]
        if str(uid) in p:
            return True
        uname = (username or "").lstrip("@").lower()
        if uname and uname in p:
            return True
        # also catch a username token that was resolved earlier but kept under another key
        for k, v in list(p.items()):
            if not k.lstrip("-").isdigit() and k == uname:
                return True
        return False

    def set_plain(self, uid: int, note: str = ""):
        self.a["plain"][str(uid)] = note or "plain"
        self.state.dirty()

    def remove_plain(self, uid: int) -> bool:
        ok = self.a["plain"].pop(str(uid), None) is not None
        self.state.dirty()
        return ok

    # ---- OpenCode grants (non-owners drive OpenCode only inside their own folder) ----
    def oc_grant(self, uid: int) -> dict | None:
        return self.a["opencode"].get(str(uid))

    def set_oc(self, uid: int, directory: str, note: str = ""):
        g = self.a["opencode"].setdefault(str(uid), {"sessions": []})
        g.update(dir=directory, note=note or g.get("note") or "opencode")
        self.state.dirty()

    def remove_oc(self, uid: int) -> bool:
        ok = self.a["opencode"].pop(str(uid), None) is not None
        self.state.dirty()
        return ok

    def oc_owns(self, uid: int, sid: str) -> bool:
        g = self.oc_grant(uid)
        return bool(g) and sid in g["sessions"]

    def oc_add_session(self, uid: int, sid: str):
        g = self.oc_grant(uid)
        if g and sid not in g["sessions"]:
            g["sessions"] = (g["sessions"] + [sid])[-20:]
            self.state.dirty()

    # ---- folder grants (read/send files bot-side, sessions stay tool-less) ----
    def fs_grant(self, scope: str, path: str):
        if path not in self.a["fs"].setdefault(scope, []):
            self.a["fs"][scope].append(path)
            self.state.dirty()

    def fs_revoke(self, scope: str, path: str) -> bool:
        paths = self.a["fs"].get(scope, [])
        ok = path in paths
        if ok:
            paths.remove(path)
            if not paths:
                del self.a["fs"][scope]
            self.state.dirty()
        return ok

    def fs_roots(self, uid: int, chat_id: int) -> list[str]:
        """Folders this sender may use here: their own grants plus those of the current chat."""
        u = [] if uid in (ANON_ADMIN, CHANNEL_BOT) else self.a["fs"].get(f"u:{uid}", [])
        return list(dict.fromkeys(u + self.a["fs"].get(f"c:{chat_id}", [])))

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
        plain = []
        for k, n in self.a["plain"].items():
            plain.append(f"`{k}` ({n})" if n and n != "plain" else f"`{k}`")
        lines.append("Plain text: " + (", ".join(plain) or "—"))
        lines.append("OpenCode: " + (", ".join(f"`{u}` ({g.get('note')}) → `{g['dir']}`"
                                                for u, g in self.a["opencode"].items()) or "—"))
        lines.append("Folders: " + (", ".join(f"`{k}` → {', '.join(f'`{p}`' for p in v)}"
                                              for k, v in self.a["fs"].items()) or "—"))
        return "\n".join(lines)
