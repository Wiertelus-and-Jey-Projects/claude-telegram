"""Warm Claude Code processes speaking stream-json over stdin/stdout, one per conversation."""
import asyncio
import json
import logging
import os
import signal
import time

log = logging.getLogger("claude")


class ClaudeProcess:
    def __init__(self, argv: list[str], cwd: str):
        self.argv, self.cwd = argv, cwd
        self.proc: asyncio.subprocess.Process | None = None
        self.session_id: str | None = None
        self.last_used = time.monotonic()
        self.busy = False
        self._q: asyncio.Queue = asyncio.Queue()

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    async def start(self):
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, cwd=self.cwd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=64 << 20, start_new_session=True,
        )
        self.stderr_tail: list[str] = []
        asyncio.create_task(self._pump_out())
        asyncio.create_task(self._pump_err())

    async def _pump_out(self):
        async for line in self.proc.stdout:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if ev.get("type") == "system" and ev.get("subtype") == "init":
                self.session_id = ev.get("session_id") or self.session_id
            await self._q.put(ev)
        await self.proc.wait()
        await self._q.put({"type": "exit", "code": self.proc.returncode})

    async def _pump_err(self):
        async for line in self.proc.stderr:
            s = line.decode(errors="replace").rstrip()
            if s:
                self.stderr_tail = (self.stderr_tail + [s])[-20:]
                log.debug("stderr: %s", s)

    async def ask(self, content):
        """Send one user turn; yield events until its `result` (or the process dying)."""
        self.busy, self.last_used = True, time.monotonic()
        try:
            msg = {"type": "user", "message": {"role": "user", "content": content}}
            self.proc.stdin.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
            await self.proc.stdin.drain()
            while True:
                ev = await self._q.get()
                yield ev
                if ev.get("type") in ("result", "exit"):
                    return
        except (BrokenPipeError, ConnectionResetError):
            yield {"type": "exit", "code": -1}
        finally:
            self.busy, self.last_used = False, time.monotonic()

    def interrupt(self):
        """Hard stop: kill the process group. The session is resumed with --resume next turn."""
        if self.alive:
            try:
                os.killpg(self.proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass

    async def close(self):
        if self.alive:
            try:
                self.proc.stdin.close()
                await asyncio.wait_for(self.proc.wait(), 5)
            except (asyncio.TimeoutError, BrokenPipeError, ConnectionResetError):
                self.interrupt()


class Pool:
    """Keeps processes warm (no cold start per message) and reaps idle ones."""

    def __init__(self, cfg, state):
        self.cfg, self.state = cfg.claude, state
        self.procs: dict[str, ClaudeProcess] = {}

    def argv(self, role: str, model: str, system_prompt: str, resume: str | None) -> list[str]:
        a = [self.cfg["binary"], "-p", "--input-format", "stream-json", "--output-format", "stream-json",
             "--verbose", "--include-partial-messages", "--append-system-prompt", system_prompt]
        if resume:
            a += ["--resume", resume]
        if model:
            a += ["--model", model]
        if role == "owner":
            a += ["--permission-mode", self.cfg["owner_permission_mode"], *self.cfg["owner_args"]]
        else:  # guests and bots: plain chat, no tools, no MCP servers
            a += ["--tools", "", "--strict-mcp-config"]
        return a

    async def get(self, key: str, role: str, model: str, system_prompt: str) -> ClaudeProcess:
        p = self.procs.get(key)
        if p and p.alive:
            return p
        await self._make_room()
        resume = self.state.data["sessions"].get(key)
        p = ClaudeProcess(self.argv(role, model, system_prompt, resume), self.cfg["workdir"])
        p.session_id = resume
        await p.start()
        self.procs[key] = p
        log.info("started claude for %s (%s, resume=%s)", key, model or "default", bool(resume))
        return p

    def remember(self, key: str, p: ClaudeProcess):
        if p.session_id and self.state.data["sessions"].get(key) != p.session_id:
            self.state.data["sessions"][key] = p.session_id
            self.state.dirty()

    async def drop(self, key: str, forget: bool = False):
        p = self.procs.pop(key, None)
        if p:
            await p.close()
        if forget and self.state.data["sessions"].pop(key, None):
            self.state.dirty()

    async def _make_room(self):
        idle = sorted((p.last_used, k) for k, p in self.procs.items() if not p.busy)
        while len(self.procs) >= self.cfg["max_processes"] and idle:
            await self.drop(idle.pop(0)[1])

    async def reaper(self):
        while True:
            await asyncio.sleep(60)
            now = time.monotonic()
            for k, p in list(self.procs.items()):
                if not p.alive or (not p.busy and now - p.last_used > self.cfg["idle_timeout"]):
                    await self.drop(k)

    async def close(self):
        await asyncio.gather(*(p.close() for p in self.procs.values()), return_exceptions=True)
