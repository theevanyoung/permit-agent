"""Configuration loading and validation."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import List

from dotenv import load_dotenv

load_dotenv()


@dataclass
class Target:
    permit_id: str
    name: str
    dates: List[str]
    party_size: int
    release_time: str       # "HH:MM" local time
    release_timezone: str   # IANA tz string, e.g. "America/Los_Angeles"

    def __post_init__(self) -> None:
        if not self.permit_id:
            raise ValueError("permit_id must not be empty")
        if not self.dates:
            raise ValueError(f"target '{self.name}' has no dates")
        if self.party_size < 1:
            raise ValueError(f"party_size must be >= 1 for '{self.name}'")
        try:
            h, m = self.release_time.split(":")
            assert 0 <= int(h) <= 23 and 0 <= int(m) <= 59
        except Exception:
            raise ValueError(
                f"release_time '{self.release_time}' must be HH:MM for '{self.name}'"
            )


@dataclass
class PushoverConfig:
    user_key: str = ""
    api_token: str = ""

    @property
    def enabled(self) -> bool:
        return bool(self.user_key and self.api_token)


@dataclass
class Config:
    targets: List[Target]
    pushover: PushoverConfig
    recgov_email: str
    recgov_password: str
    # Tuning knobs (all overridable in config.json)
    aggressive_window_minutes: int = 10
    relaxed_interval_seconds: int = 300
    aggressive_interval_ms: int = 500

    @classmethod
    def load(cls, path: Path = Path("config.json")) -> "Config":
        if not path.exists():
            raise FileNotFoundError(f"Config file not found: {path}")

        raw = json.loads(path.read_text())

        targets = [
            Target(
                permit_id=str(t["permit_id"]),
                name=t["name"],
                dates=t["dates"],
                party_size=int(t["party_size"]),
                release_time=t["release_time"],
                release_timezone=t["release_timezone"],
            )
            for t in raw["targets"]
        ]

        po = raw.get("pushover", {})
        pushover = PushoverConfig(
            user_key=po.get("user_key", "") or os.getenv("PUSHOVER_USER_KEY", ""),
            api_token=po.get("api_token", "") or os.getenv("PUSHOVER_API_TOKEN", ""),
        )

        email = os.getenv("RECGOV_EMAIL", "")
        password = os.getenv("RECGOV_PASSWORD", "")
        if not email or not password:
            raise ValueError(
                "RECGOV_EMAIL and RECGOV_PASSWORD must be set in .env or environment"
            )

        return cls(
            targets=targets,
            pushover=pushover,
            recgov_email=email,
            recgov_password=password,
            aggressive_window_minutes=int(
                raw.get("aggressive_window_minutes", 10)
            ),
            relaxed_interval_seconds=int(
                raw.get("relaxed_interval_seconds", 300)
            ),
            aggressive_interval_ms=int(
                raw.get("aggressive_interval_ms", 500)
            ),
        )
