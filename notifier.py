"""Pushover notification wrapper."""
from __future__ import annotations

import structlog

import httpx
from config import PushoverConfig

log = structlog.get_logger()

PUSHOVER_URL = "https://api.pushover.net/1/messages.json"


class Notifier:
    def __init__(self, config: PushoverConfig) -> None:
        self._config = config

    async def send(self, title: str, message: str) -> None:
        if not self._config.enabled:
            log.debug("pushover_disabled", title=title, message=message)
            return

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(
                    PUSHOVER_URL,
                    data={
                        "token": self._config.api_token,
                        "user": self._config.user_key,
                        "title": title,
                        "message": message,
                    },
                )
                resp.raise_for_status()
                log.info("notification_sent", title=title)
        except Exception as exc:
            # Notification failures are non-fatal — log and continue
            log.error("notification_failed", title=title, error=str(exc))

    async def success(self, name: str, date: str, confirmation: str) -> None:
        await self.send(
            title="Permit Booked!",
            message=f"{name} — {date}\nConfirmation: {confirmation}",
        )

    async def failure(self, name: str, date: str, error: str) -> None:
        await self.send(
            title="Booking Failed",
            message=f"{name} — {date}\nError: {error}",
        )

    async def available(self, name: str, date: str) -> None:
        await self.send(
            title="Permit Available",
            message=f"{name} — {date} is available!",
        )
