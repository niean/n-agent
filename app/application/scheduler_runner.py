from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone


logger = logging.getLogger(__name__)


class SchedulerRunner:
    def __init__(self, run_service, tick_seconds: float = 30):
        self.run_service = run_service
        self.tick_seconds = tick_seconds
        self._stopped = asyncio.Event()
        self.status = "stopped"
        self.last_successful_tick_at: str | None = None

    async def run_due_once(self, now: datetime | None = None) -> list[dict]:
        return await self.run_service.run_due_claims(now)

    async def run(self) -> None:
        self._stopped.clear()
        self.status = "starting"
        try:
            while not self._stopped.is_set():
                try:
                    await self.run_due_once()
                except asyncio.CancelledError:
                    if asyncio.current_task().cancelling():
                        raise
                    self.status = "recovering"
                    logger.exception("scheduler tick cancelled unexpectedly")
                except Exception:
                    self.status = "recovering"
                    logger.exception("scheduler tick failed")
                else:
                    self.last_successful_tick_at = datetime.now(timezone.utc).isoformat()
                    self.status = "ok"
                try:
                    await asyncio.wait_for(self._stopped.wait(), timeout=self.tick_seconds)
                except TimeoutError:
                    pass
        finally:
            self.status = "stopped"

    def stop(self) -> None:
        self._stopped.set()
