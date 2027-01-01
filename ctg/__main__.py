import argparse
import asyncio
import logging
import signal
import sys
import time
import urllib.request
from pathlib import Path

from .config import Config


def wait_api(url: str, seconds: int) -> int:
    """Block until the Bot API server answers (used as systemd ExecStartPre)."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            urllib.request.urlopen(url.rstrip("/") + "/", timeout=3)
            return 0
        except urllib.error.HTTPError:
            return 0  # any HTTP answer (usually 404) means it's up
        except OSError:
            if time.monotonic() > deadline:
                print(f"Bot API at {url} not reachable after {seconds}s", file=sys.stderr)
                return 1
            time.sleep(1)


def main():
    ap = argparse.ArgumentParser(prog="claude-telegram")
    ap.add_argument("-c", "--config", default=str(Path(__file__).resolve().parent.parent / "config.toml"))
    ap.add_argument("-v", "--verbose", action="store_true")
    ap.add_argument("--wait-api", type=int, metavar="SECONDS", help="wait for the Bot API server, then exit")
    a = ap.parse_args()
    cfg = Config(Path(a.config).resolve())
    if a.wait_api is not None:
        sys.exit(wait_api(cfg.tg["api_url"], a.wait_api))
    logging.basicConfig(level=logging.DEBUG if a.verbose else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s", stream=sys.stdout)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    from .bot import App

    async def run():
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, task.cancel)
        try:
            await App(cfg).run()
        except asyncio.CancelledError:
            pass

    asyncio.run(run())


if __name__ == "__main__":
    main()
