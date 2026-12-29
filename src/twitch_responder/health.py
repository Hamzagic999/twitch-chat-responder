"""Lightweight HTTP health check server for Docker and cloud platforms."""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)


class HealthServer:
    """Exposes GET /health (and /) with live bot status JSON."""

    def __init__(self, port: int, status_provider: Callable[[], dict[str, Any]]) -> None:
        self._port = port
        self._status_provider = status_provider
        self._runner: Any = None

    async def start(self) -> None:
        if self._port <= 0:
            return
        from aiohttp import web

        async def handle_health(_request: Any) -> Any:
            return web.json_response(self._status_provider())

        app = web.Application()
        app.router.add_get("/", handle_health)
        app.router.add_get("/health", handle_health)

        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host="0.0.0.0", port=self._port)
        await site.start()
        logger.info("Health endpoint listening on http://0.0.0.0:%d/health", self._port)

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
