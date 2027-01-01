"""Text helpers: premium emoji, rich-markdown sanitizing, chunking, reply directives."""
import html
import logging
import re

log = logging.getLogger("render")

# status name -> preferred plain emoji (the first one found in the loaded packs wins)
STATUS = {
    "thinking": ["🤔", "💭", "🧠", "✨"],
    "tools": ["👨‍💻", "💻", "🛠", "⚙️", "🔧"],
    "writing": ["✍️", "✍", "📝", "⌨️"],
    "usage": ["📊", "⚡", "🔋"],
    "warn": ["⚠️", "❗"],
    "done": ["✅", "👌"],
    "stop": ["⏹", "🛑"],
}

# Reactions a bot may set (standard Telegram reaction emoji)
REACTIONS = set("👍 👎 ❤ 🔥 🥰 👏 😁 🤔 🤯 😱 🤬 😢 🎉 🤩 🤮 💩 🙏 👌 🕊 🤡 🥱 🥴 😍 🐳 ❤‍🔥 🌚 🌭 💯 🤣 ⚡ 🍌 🏆 💔 "
                "🤨 😐 🍓 🍾 💋 🖕 😈 😴 😭 🤓 👻 👨‍💻 👀 🎃 🙈 😇 😨 🤝 ✍ 🤗 🫡 🎅 🎄 ☃ 💅 🤪 🗿 🆒 💘 🙉 🦄 😘 "
                "💊 🙊 😎 👾 🤷‍♂ 🤷 🤷‍♀ 😡".split())


def _norm(e: str) -> str:
    return e.replace("️", "")


# AIActions pack indices (https://t.me/addemoji/AIActions) per Claude Code tool
AIACTIONS_TOOLS = {
    "Bash": 37, "BashOutput": 38, "KillShell": 38, "Monitor": 38,
    "Read": 18, "NotebookRead": 18, "Grep": 6, "Glob": 7, "LS": 7,
    "Edit": 39, "MultiEdit": 39, "Write": 36, "NotebookEdit": 39,
    "WebSearch": 4, "WebFetch": 5,
    "Task": 12, "Agent": 12, "SendMessage": 19, "Skill": 10, "ToolSearch": 8,
    "TodoWrite": 35, "*": 40,
}


class Emoji:
    """Premium emoji. Status emoji come from `status_pack` (picked by index, or set by custom_emoji_id);
    `packs` provide the palette Claude may use and fill in status emoji by matching characters."""

    def __init__(self):
        self.by_char: dict[str, str] = {}   # plain emoji -> custom_emoji_id
        self.palette: list[tuple[str, str]] = []
        self.status: dict[str, str] = {}    # status name -> custom_emoji_id
        self.tools: dict[str, str] = {}     # tool name -> custom_emoji_id

    @staticmethod
    async def _pack(bot, name: str) -> list[tuple[str, str]]:
        try:
            s = await bot.call("getStickerSet", name=name)
        except Exception as e:  # noqa: BLE001
            log.warning("emoji pack %s: %s", name, e)
            return []
        return [(st.get("emoji", ""), st["custom_emoji_id"]) for st in s.get("stickers", []) if st.get("custom_emoji_id")]

    async def load(self, bot, cfg):
        e = cfg.emoji
        status_pack = await self._pack(bot, e["status_pack"]) if e.get("status_pack") else []
        for name in STATUS:
            v = e.get(name)
            if v is None or v == "":
                continue
            v = int(v)
            if v >= 100000:                      # a custom_emoji_id
                self.status[name] = str(v)
            elif 0 <= v < len(status_pack):      # an index into the status pack
                self.status[name] = status_pack[v][1]
        if e.get("status_pack") == "AIActions" and len(status_pack) >= 48:
            self.tools = {t: status_pack[i][1] for t, i in AIACTIONS_TOOLS.items()}
        for name in e["packs"]:
            for ch, cid in await self._pack(bot, name):
                self.by_char.setdefault(_norm(ch), cid)
                self.palette.append((ch, cid))
        log.info("premium emoji: %d status, %d palette", len(self.status), len(self.palette))

    def _pick(self, name: str) -> tuple[str, str | None]:
        prefs = STATUS[name]
        if name in self.status:
            return prefs[0], self.status[name]
        for ch in prefs:
            if _norm(ch) in self.by_char:
                return ch, self.by_char[_norm(ch)]
        return prefs[0], None

    def _resolve(self, name: str) -> tuple[str, str | None]:
        """`name` is a status name or a Claude Code tool name."""
        if name in STATUS:
            return self._pick(name)
        cid = self.tools.get(name) or self.tools.get("*")
        return (STATUS["tools"][0], cid) if cid else self._pick("tools")

    def md(self, name: str) -> str:
        ch, cid = self._resolve(name)
        return f"![{ch}](tg://emoji?id={cid}) " if cid else f"{ch} "

    def html(self, name: str) -> str:
        ch, cid = self._resolve(name)
        return f'<tg-emoji emoji-id="{cid}">{ch}</tg-emoji> ' if cid else f"{ch} "

    def prompt_palette(self, n: int) -> str:
        seen, out = set(), []
        for ch, cid in self.palette:
            if ch not in seen:
                seen.add(ch)
                out.append(f"{ch}={cid}")
            if len(out) >= n:
                break
        return " ".join(out)


_CODE = re.compile(r"(```.*?(?:```|$)|`[^`\n]*`)", re.S)
_CUSTOM = re.compile(r"!\[([^\]]*)\]\(tg://(?:emoji|time)\?[^)]*\)")


def sanitize_md(md: str) -> str:
    """Claude writes GitHub markdown; Telegram rich markdown treats $…$ as math. Escape stray dollars."""
    parts = _CODE.split(md)
    for i in range(0, len(parts), 2):
        parts[i] = re.sub(r"(?<!\\)\$", r"\\$", parts[i])
    return "".join(parts)


def plain(md: str) -> str:
    return _CUSTOM.sub(lambda m: m.group(1), md)


def escape_html(s: str) -> str:
    return html.escape(s, quote=False)


def chunks(md: str, limit: int) -> list[str]:
    """Split on paragraph/line boundaries, re-opening code fences that get cut."""
    out, cur, fence = [], "", None
    for line in md.splitlines(keepends=True):
        while len(line) > limit:  # pathological single line
            out.append(cur + line[: limit - len(cur)])
            line, cur = line[limit - len(cur):], ""
        if len(cur) + len(line) + 4 > limit:
            out.append(cur + ("```\n" if fence is not None else ""))
            cur = (fence + "\n") if fence is not None else ""
        cur += line
        s = line.strip()
        if s.startswith("```"):
            fence = None if fence is not None else s
    if cur.strip():
        out.append(cur)
    return out or [""]


_REACT = re.compile(r"\[\[REACT:\s*([^\]]+?)\s*\]\]")
_NO_REPLY = "[[NO_REPLY]]"


def directives(text: str) -> tuple[str, list[str], bool]:
    reacts = [r for r in _REACT.findall(text) if _norm(r) in {_norm(x) for x in REACTIONS}]
    text = _REACT.sub("", text)
    silent = _NO_REPLY in text
    text = text.replace(_NO_REPLY, "").strip()
    return text, reacts, silent or not text


def tool_summary(name: str, inp: dict) -> str:
    for k in ("description", "command", "file_path", "pattern", "url", "query", "prompt", "path"):
        v = inp.get(k)
        if isinstance(v, str) and v:
            v = v.strip().splitlines()[0]
            return f"{name}: {v[:80]}{'…' if len(v) > 80 else ''}"
    return name
