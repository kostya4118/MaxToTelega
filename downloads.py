"""Временная выдача крупных вложений по случайным ссылкам."""

import asyncio
import os
import re
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlencode

from aiohttp import web

DOWNLOAD_PORT = 8091
DOWNLOAD_TTL = 24 * 60 * 60
DOWNLOAD_LIMIT = 1024**3
DOWNLOAD_QUOTA = 4 * DOWNLOAD_LIMIT
TOKEN_PATTERN = r"[0-9a-f]{48}"


@dataclass(frozen=True)
class DownloadLink:
    token: str
    url: str


class DownloadCache:
    def __init__(self, work_dir: str, public_url: str) -> None:
        self.root = Path(work_dir) / "downloads"
        self.root.mkdir(mode=0o700, exist_ok=True)
        self.public_url = public_url.rstrip("/")
        # Одновременно скачиваем один файл сверх лимита Telegram.
        self.download_lock = asyncio.Lock()
        app = web.Application()
        app.router.add_get(f"/{{token:{TOKEN_PATTERN}}}", self.serve)
        self.runner = web.AppRunner(app, access_log=None)

    async def start(self) -> None:
        self.prune()
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", DOWNLOAD_PORT).start()

    def prune(self) -> int:
        """Удаляет просроченные файлы и возвращает размер оставшихся."""
        cutoff = time.time() - DOWNLOAD_TTL
        used = 0
        for path in self.root.iterdir():
            if not re.fullmatch(TOKEN_PATTERN, path.name) or path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_mtime <= cutoff:
                path.unlink()
            else:
                used += stat.st_size
        return used

    def publish(self, path: str, filename: str) -> DownloadLink | None:
        if self.prune() + os.path.getsize(path) > DOWNLOAD_QUOTA:
            return None
        token = secrets.token_hex(24)
        os.utime(path, None)
        os.replace(path, self.root / token)
        query = urlencode({"name": filename[:180]})
        return DownloadLink(token, f"{self.public_url}/{token}?{query}")

    async def serve(self, request: web.Request) -> web.StreamResponse:
        path = self.root / request.match_info["token"]
        info = path.stat() if not path.is_symlink() and path.is_file() else None
        if info is None or info.st_mtime + DOWNLOAD_TTL <= time.time():
            raise web.HTTPNotFound(headers={"Cache-Control": "no-store"})

        # Имя передаётся отдельно, чтобы его не было в пути на диске.
        name = request.query.get("name", "file").replace("\\", "/").rsplit("/", 1)[-1]
        return web.FileResponse(path, headers={
            "Content-Type": "application/octet-stream",
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name[:180], safe='')}",
            "Cache-Control": "private, no-store",
            "Referrer-Policy": "no-referrer",
            "X-Content-Type-Options": "nosniff",
        })
