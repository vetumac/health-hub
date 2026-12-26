"""Настройки сервера из переменных окружения."""

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse


@dataclass(frozen=True)
class Config:
    public_url: str
    owner_email: str
    google_client_id: str
    google_client_secret: str
    encryption_key: str
    data_dir: Path = Path("data")
    default_timezone: str = "UTC"
    garmin_base_url: str = "https://personal.connectapi.garmin.com"
    garmin_daily_budget: int = 120
    garmin_max_budget: int = 500

    @property
    def mcp_url(self) -> str:
        return f"{self.public_url}/mcp"

    @property
    def host(self) -> str:
        return urlparse(self.public_url).netloc

    @property
    def secure(self) -> bool:
        return self.public_url.startswith("https://")

    @classmethod
    def from_env(cls) -> "Config":
        def required(name: str) -> str:
            value = os.environ.get(name, "").strip()
            if not value:
                raise SystemExit(f"Не задана переменная {name}, см. .env.example")
            return value

        return cls(
            public_url=required("PUBLIC_URL").rstrip("/"),
            owner_email=required("OWNER_EMAIL").lower(),
            google_client_id=required("GOOGLE_CLIENT_ID"),
            google_client_secret=required("GOOGLE_CLIENT_SECRET"),
            encryption_key=required("ENCRYPTION_KEY"),
            data_dir=Path(os.environ.get("DATA_DIR", "data")),
            default_timezone=os.environ.get("DEFAULT_TIMEZONE", "UTC"),
            garmin_daily_budget=int(os.environ.get("GARMIN_REQUESTS_START", "120")),
            garmin_max_budget=int(os.environ.get("GARMIN_REQUESTS_MAX", "500")),
        )
