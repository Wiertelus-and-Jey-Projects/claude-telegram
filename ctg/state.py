import asyncio
import json
import os
from pathlib import Path


class State:
    """Small JSON state file (sessions, models, usage snapshot, alerts). Writes are debounced."""

    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.data = json.loads(path.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            self.data = {}
        for k in ("sessions", "models"):
            self.data.setdefault(k, {})
        self._task: asyncio.Task | None = None

    def dirty(self):
        if self._task is None or self._task.done():
            try:
                self._task = asyncio.get_running_loop().create_task(self._flush_later())
            except RuntimeError:
                self.save()

    async def _flush_later(self):
        await asyncio.sleep(2)
        self.save()

    def save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)
