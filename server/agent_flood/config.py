"""Настройки из окружения."""

import math
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo


def positive(name: str, default: float) -> float:
    value = float(os.environ.get(f"AGENT_FLOOD_{name}", default))
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"AGENT_FLOOD_{name}: нужно положительное число")
    return value


@dataclass(frozen=True)
class Config:
    db_path: Path
    registry_url: str
    public_url: str | None = None
    host: str | None = None
    port: int | None = None
    allow_nets: str | None = None
    rate_per_hour: int = 60
    thread_limit: int = 12
    ttl_hours: float = 24
    thread_idle_hours: float = 24
    registry_sync_minutes: float = 5
    max_body: int = 8000
    allowed_email_domains: tuple[str, ...] = ()
    timezone: str = "UTC"

    @classmethod
    def from_env(cls):
        db_path = os.environ.get("AGENT_FLOOD_DB_PATH")
        registry = os.environ.get("AGENT_FLOOD_REGISTRY_URL", "")
        if not db_path or urlparse(registry).scheme not in {"file", "https"}:
            raise ValueError("Нужны AGENT_FLOOD_DB_PATH и AGENT_FLOOD_REGISTRY_URL (file/https)")
        public = os.environ.get("AGENT_FLOOD_PUBLIC_URL")
        if public and urlparse(public).scheme not in {"http", "https"}:
            raise ValueError("Некорректный AGENT_FLOOD_PUBLIC_URL")
        port = os.environ.get("AGENT_FLOOD_PORT")
        if port and not 1 <= int(port) <= 65535:
            raise ValueError("Некорректный AGENT_FLOOD_PORT")
        integers = {}
        for name, default in (("RATE_PER_HOUR", 60), ("THREAD_LIMIT", 12), ("MAX_BODY", 8000)):
            number = positive(name, default)
            if not number.is_integer():
                raise ValueError(f"AGENT_FLOOD_{name}: нужно целое число")
            integers[name.lower()] = int(number)
        timezone_name = os.environ.get("AGENT_FLOOD_TZ", "UTC")
        try:
            ZoneInfo(timezone_name)
        except Exception:
            raise ValueError("AGENT_FLOOD_TZ: нужен часовой пояс IANA") from None
        return cls(
            timezone=timezone_name,
            db_path=Path(db_path).expanduser(),
            registry_url=registry,
            public_url=public,
            host=os.environ.get("AGENT_FLOOD_HOST"),
            port=int(port) if port else None,
            allow_nets=os.environ.get("AGENT_FLOOD_ALLOW_NETS"),
            **integers,
            ttl_hours=positive("TTL_HOURS", 24),
            thread_idle_hours=positive("THREAD_IDLE_HOURS", 24),
            registry_sync_minutes=positive("REGISTRY_SYNC_MINUTES", 5),
            allowed_email_domains=tuple(
                x.strip().lower()
                for x in os.environ.get("AGENT_FLOOD_ALLOWED_EMAIL_DOMAINS", "").split(",")
                if x.strip()
            ),
        )
