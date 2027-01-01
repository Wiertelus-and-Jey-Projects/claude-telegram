"""Minimal async Telegram Bot API client: one pooled connection, raw methods, no models."""
import asyncio
import json
import logging

import aiohttp

log = logging.getLogger("tg")


class TelegramError(Exception):
    def __init__(self, method: str, code: int, desc: str, retry_after: int = 0):
        super().__init__(f"{method}: {code} {desc}")
        self.code, self.desc, self.retry_after = code, desc, retry_after


class Bot:
    def __init__(self, token: str, api_url: str):
        self._token = token
        self.base = f"{api_url.rstrip('/')}/bot{token}/"
        self.file_base = f"{api_url.rstrip('/')}/file/bot{token}/"
        self.session: aiohttp.ClientSession | None = None
        self.me: dict = {}

    async def start(self):
        self.session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=32, keepalive_timeout=120),
            json_serialize=lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":")),
        )
        self.me = await self.call("getMe")

    async def close(self):
        if self.session:
            await self.session.close()

    def _redact(self, s: str) -> str:
        return s.replace(self._token, "<token>")

    async def call(self, method: str, retry: bool = True, http_timeout: float = 30, **params):
        params = {k: v for k, v in params.items() if v is not None}
        for attempt in range(4):
            try:
                async with self.session.post(self.base + method, json=params,
                                             timeout=aiohttp.ClientTimeout(total=http_timeout)) as r:
                    data = await r.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if not retry or attempt == 3:
                    # `from None`: the chained aiohttp error would print the URL, which contains the token
                    raise TelegramError(method, 0, self._redact(str(e) or type(e).__name__)) from None
                await asyncio.sleep(1 + attempt)
                continue
            if data.get("ok"):
                return data["result"]
            ra = (data.get("parameters") or {}).get("retry_after", 0)
            err = TelegramError(method, data.get("error_code", 0), data.get("description", ""), ra)
            if ra and retry and attempt < 3:
                log.warning("%s flood wait %ss", method, ra)
                await asyncio.sleep(ra)
                continue
            raise err

    async def safe(self, method: str, **params):
        """Fire-and-forget style call: log and swallow errors."""
        try:
            return await self.call(method, retry=False, **params)
        except TelegramError as e:
            log.debug("%s failed: %s", method, e)
            return None

    async def download(self, file_path: str, dest) -> None:
        async with self.session.get(self.file_base + file_path) as r:
            r.raise_for_status()
            with open(dest, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 16):
                    f.write(chunk)
