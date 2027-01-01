"""Pairing with OpenCode (V2) machines, so the bot can check in on them and hand out instructions.

Pairing uses OpenCode's own one-time links (`opencode pair` prints them, `/auth/connect/<code>`):
redeeming one returns a token that is used as the Basic-auth password (user "opencode").
The OpenCode service on the bot's own machine is paired automatically at startup.

Also a small CLI, so owner Claude sessions can drive the machines themselves:
    python -m ctg.opencode list | sessions NODE | tell NODE SESSION|new[:DIR] TEXT... | read NODE SESSION
"""
import asyncio
import base64
import json
import logging
import re
import sys
import time
from pathlib import Path

import aiohttp

log = logging.getLogger("opencode")
LINK = re.compile(r"(https?://[^\s/]+(?:/[^\s]*?)?)/auth/connect/([A-Za-z0-9_-]+)")
WATCH_TYPES = ["session.execution.succeeded", "session.execution.failed", "session.execution.interrupted",
               "permission.asked"]


class OpenCodeError(Exception):
    pass


# Enforced by OpenCode itself (not by prompt text): no shell, nothing outside the session's folder.
# Denied actions are removed from the model's tool list or rejected with permission.rejected.
CONFINED = ([{"action": "*", "resource": "*", "effect": "deny"}]
            + [{"action": a, "resource": "*", "effect": "allow"}
               for a in ("read", "edit", "write", "glob", "grep", "list", "webfetch", "websearch", "question",
                         "todowrite", "todoread")]
            + [{"action": "external_directory", "resource": "*", "effect": "deny"}])


def model_ref(spec: str) -> dict:
    """'provider/model[:variant]' -> OpenCode Model.Ref."""
    spec, _, variant = spec.partition(":")
    provider, _, mid = spec.partition("/")
    return {"providerID": provider, "id": mid, **({"variant": variant} if variant else {})}


class Node:
    def __init__(self, name: str, url: str, token: str, session: aiohttp.ClientSession):
        self.name, self.url, self.token, self.http = name, url.rstrip("/"), token, session
        auth = base64.b64encode(f"opencode:{token}".encode()).decode()
        self.headers = {"Authorization": f"Basic {auth}", "Accept": "application/json"}
        self.online = False

    async def req(self, method: str, path: str, timeout: float = 20, **kw):
        try:
            async with self.http.request(method, self.url + path, headers=self.headers,
                                         timeout=aiohttp.ClientTimeout(total=timeout), **kw) as r:
                body = await r.text()
                if r.status >= 400:
                    raise OpenCodeError(f"{self.name}: {method} {path} → HTTP {r.status} {body[:200]}")
                self.online = True
                return json.loads(body) if body else None
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.online = False
            raise OpenCodeError(f"{self.name} unreachable: {e or type(e).__name__}") from None

    async def info(self):
        return await self.req("GET", "/api/info", timeout=6)

    async def sessions(self, limit: int = 8) -> list[dict]:
        return (await self.req("GET", "/api/session", params={"limit": limit}))["data"]

    async def active(self) -> set[str]:
        return set((await self.req("GET", "/api/session/active"))["data"])

    async def home(self) -> str:
        return (await self.req("GET", "/api/location")).get("directory") or "/"

    async def projects(self) -> list[dict]:
        return await self.req("GET", "/api/project")

    async def create(self, directory: str, title: str, model: str | None = None,
                     permissions: list[dict] | None = None) -> dict:
        body = {"title": title, "location": {"directory": directory}}
        if model:
            body["model"] = model_ref(model)
        if permissions:
            body["permissions"] = permissions
        return (await self.req("POST", "/api/session", json=body))["data"]

    async def confine(self, sid: str):
        return await self.req("PATCH", f"/api/session/{sid}", json={"permissions": CONFINED})

    async def set_model(self, sid: str, model: str):
        return await self.req("POST", f"/api/session/{sid}/model", json={"model": model_ref(model)})

    async def prompt(self, sid: str, text: str):
        return await self.req("POST", f"/api/session/{sid}/prompt", json={"text": text})

    async def wait(self, sid: str, timeout: float = 3600):
        return await self.req("POST", f"/api/experimental/session/{sid}/wait", timeout=timeout)

    async def interrupt(self, sid: str) -> bool:
        return (await self.req("POST", f"/api/session/{sid}/interrupt"))["interrupted"]

    async def reply_permission(self, sid: str, rid: str, decision: str):
        return await self.req("POST", f"/api/session/{sid}/permission/{rid}/reply", json={"decision": decision})

    async def last_reply(self, sid: str) -> str:
        msgs = (await self.req("GET", f"/api/session/{sid}/message", params={"limit": 20, "order": "desc"}))["data"]
        for m in msgs:
            if m.get("type") == "assistant":
                text = "\n\n".join(c["text"] for c in m.get("content", []) if c.get("type") == "text" and c.get("text"))
                if text:
                    return text
        return ""

    async def events(self):
        """Yield events from the server's SSE stream (volatile: reconnects are handled by the caller)."""
        params = [("types", t) for t in WATCH_TYPES]
        async with self.http.get(self.url + "/api/event", params=params, headers=self.headers,
                                 timeout=aiohttp.ClientTimeout(total=None, sock_read=90)) as r:
            if r.status != 200:
                raise OpenCodeError(f"{self.name}: event stream HTTP {r.status}")
            self.online = True
            async for raw in r.content:
                line = raw.decode(errors="replace").strip()
                if line.startswith("data:"):
                    try:
                        yield json.loads(line[5:])
                    except json.JSONDecodeError:
                        continue


async def redeem(session: aiohttp.ClientSession, link: str, client_name: str) -> tuple[str, str]:
    m = LINK.search(link)
    if not m:
        raise OpenCodeError("That isn't an OpenCode pairing link (…/auth/connect/<code>).")
    base, code = m.group(1), m.group(2)
    try:
        async with session.get(f"{base}/auth/connect/{code}", params={"name": client_name},
                               headers={"Accept": "application/json"}, timeout=aiohttp.ClientTimeout(total=15)) as r:
            if r.status != 200:
                raise OpenCodeError(f"Pairing refused (HTTP {r.status}) - links work once and expire after 5 min.")
            return base, (await r.json())["token"]
    except aiohttp.ClientError as e:
        raise OpenCodeError(f"Can't reach {base}: {e}") from None


async def local_link(binary: str = "opencode") -> str | None:
    """Ask the OpenCode service on this machine for a one-time pairing link."""
    try:
        p = await asyncio.create_subprocess_exec(binary, "pair", stdin=asyncio.subprocess.DEVNULL,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        out, _ = await asyncio.wait_for(p.communicate(), 30)
    except (OSError, asyncio.TimeoutError):
        return None
    m = LINK.search(out.decode(errors="replace"))
    return m.group(0) if m else None


async def decode_qr(path: str) -> str | None:
    """Pairing link from a QR code screenshot (needs `zbarimg`, package zbar)."""
    try:
        p = await asyncio.create_subprocess_exec("zbarimg", "-q", "--raw", path, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 20)
    except (OSError, asyncio.TimeoutError):
        return None
    m = LINK.search(out.decode(errors="replace"))
    return m.group(0) if m else None


class OpenCode:
    """Paired nodes (persisted in the state file) plus event watchers that report back to Telegram."""

    def __init__(self, cfg, state, http: aiohttp.ClientSession | None = None):
        self.cfg, self.state = cfg, state
        self.http = http
        self.data = state.data.setdefault("opencode", {"nodes": {}, "targets": {}, "watched": {}})
        for k in ("nodes", "targets", "watched"):
            self.data.setdefault(k, {})
        self.nodes: dict[str, Node] = {}
        self.watchers: dict[str, asyncio.Task] = {}
        self.on_event = None  # async callback(node, event)

    def start(self, http: aiohttp.ClientSession):
        self.http = http
        for name, n in self.data["nodes"].items():
            self._add(name, n["url"], n["token"])

    def _add(self, name: str, url: str, token: str):
        self.nodes[name] = Node(name, url, token, self.http)
        if self.on_event and name not in self.watchers:
            self.watchers[name] = asyncio.create_task(self._watch(self.nodes[name]))

    async def pair(self, name: str, link: str, client_name: str) -> Node:
        url, token = await redeem(self.http, link, client_name)
        await self.unpair(name)
        self.data["nodes"][name] = {"url": url, "token": token, "paired": int(time.time())}
        self.state.dirty()
        self._add(name, url, token)
        await self.nodes[name].info()
        return self.nodes[name]

    async def unpair(self, name: str) -> bool:
        t = self.watchers.pop(name, None)
        if t:
            t.cancel()
        self.nodes.pop(name, None)
        ok = self.data["nodes"].pop(name, None) is not None
        self.state.dirty()
        return ok

    async def auto_pair_local(self, name: str, client_name: str):
        if name in self.data["nodes"]:
            try:
                await self.nodes[name].info()
                return
            except OpenCodeError as e:
                if "HTTP 401" not in str(e):
                    log.info("local opencode not reachable: %s", e)
                    return
        link = await local_link(self.cfg.opencode["binary"])
        if not link:
            log.info("no local OpenCode service to pair with")
            return
        try:
            await self.pair(name, link, client_name)
            log.info("paired local OpenCode as %r", name)
        except OpenCodeError as e:
            log.warning("local OpenCode pairing failed: %s", e)

    def watch(self, node: str, sid: str, chat_id: int, thread: int | None, reply_to: int | None):
        """Report this session's next completion to a chat."""
        self.data["watched"][f"{node}/{sid}"] = [chat_id, thread, reply_to]
        self.state.dirty()

    async def _watch(self, node: Node):
        delay = 5
        while True:
            try:
                async for ev in node.events():
                    delay = 5
                    if ev.get("type") in WATCH_TYPES:
                        asyncio.create_task(self.on_event(node, ev))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep watching whatever happens
                log.debug("event stream %s: %s", node.name, e)
                node.online = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, 300)


# ---- CLI for Claude ---------------------------------------------------------
def _cli_model(root: Path) -> str:
    try:
        from .config import Config
        return Config(root / "config.toml").opencode["model"]
    except Exception:  # noqa: BLE001 - fall back to a paid Claude model, never the free tier
        return "claude-agent/sonnet"


async def _cli(argv: list[str]) -> int:
    root = Path(__file__).resolve().parent.parent
    state = json.loads((root / "data" / "state.json").read_text())
    nodes = state.get("opencode", {}).get("nodes", {})
    async with aiohttp.ClientSession() as http:
        def node(name):
            if name not in nodes:
                sys.exit(f"unknown node {name!r}; paired: {', '.join(nodes) or 'none'}")
            return Node(name, nodes[name]["url"], nodes[name]["token"], http)
        cmd = argv[0] if argv else "list"
        if cmd == "list":
            for name in nodes:
                n = node(name)
                try:
                    i = await n.info()
                    act = await n.active()
                    print(f"{name}\tonline\t{i.get('hostname')}\tv{i.get('version')}\t{len(act)} running")
                except OpenCodeError as e:
                    print(f"{name}\toffline\t{e}")
        elif cmd == "sessions" and len(argv) >= 2:
            n = node(argv[1])
            act = await n.active()
            for s in await n.sessions(15):
                print(f"{s['id']}\t{'RUNNING' if s['id'] in act else s.get('outcome', 'idle')}\t"
                      f"{s.get('location', {}).get('directory', '')}\t{s.get('title', '')}")
        elif cmd == "tell" and len(argv) >= 4:
            n, target, text = node(argv[1]), argv[2], " ".join(argv[3:])
            if target.startswith("new"):
                directory = target.partition(":")[2] or await n.home()
                target = (await n.create(directory, text[:60], _cli_model(root)))["id"]
            await n.prompt(target, text)
            print(f"sent to {argv[1]}/{target}; waiting…", flush=True)
            await n.wait(target)
            print(await n.last_reply(target))
        elif cmd == "read" and len(argv) >= 3:
            print(await node(argv[1]).last_reply(argv[2]))
        else:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_cli(sys.argv[1:])))
