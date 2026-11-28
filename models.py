"""Validated observation and runtime configuration contracts."""
import os
import re
import socket
from pathlib import Path
from uuid import uuid4

import yaml
from dotenv import dotenv_values
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, model_validator

ROOT = Path(__file__).resolve().parent


class Observation(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)
    timestamp: AwareDatetime
    metrics: dict[str, float | None]
    unavailable: dict[str, str] = Field(default_factory=dict)
    details: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def explain_missing(self):
        for name, value in self.metrics.items():
            if value is None:
                self.unavailable.setdefault(name, "source unavailable")
        return self


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    monitor_interval_seconds: float = Field(5, gt=0)
    server_id: str = ""
    server_name: str = ""
    server_group: str = "Development"
    telegram_enabled: bool = False
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""
    telegram_alert_cooldown_seconds: float = Field(300, ge=0)
    log_retention_days: int = Field(30, ge=1)
    log_max_bytes: int = Field(5_000_000, ge=16384)
    log_backups: int = Field(5, ge=1)
    history_samples: int = Field(180, ge=2, le=10000)
    rolling_seconds: float = Field(60, gt=0)
    baseline_seconds: float = Field(600, gt=0)
    top_processes: int = Field(5, ge=0, le=30)
    stale_interval_factor: float = Field(2.5, gt=1)

    @model_validator(mode="after")
    def telegram_credentials(self):
        if self.telegram_enabled and (
            not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", self.telegram_bot_token.get_secret_value())
            or not self.telegram_chat_id.strip()
        ):
            raise ValueError("Enabled Telegram requires a valid bot token and chat ID")
        return self


def load_settings(path: Path, env_file: Path, telegram_off: bool) -> Settings:
    data = yaml.safe_load(path.read_text())
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Settings YAML must contain a mapping")
    env = {**dotenv_values(env_file), **os.environ}
    for key in Settings.model_fields:
        if env.get(key.upper()) is not None:
            data[key] = env[key.upper()]
    if telegram_off:
        data["telegram_enabled"] = False
    return Settings.model_validate(data)


def identify(settings: Settings, directory: Path) -> None:
    settings.server_name = settings.server_name.strip() or socket.gethostname()
    settings.server_id = settings.server_id.strip()
    if settings.server_id:
        return
    path = directory / "server-id"
    if not path.exists():
        temp = directory / f".server-id-{uuid4()}"
        try:
            temp.write_text(str(uuid4()) + "\n")
            try:
                os.link(temp, path)
            except FileExistsError:
                pass
        finally:
            temp.unlink(missing_ok=True)
    settings.server_id = path.read_text().strip()
    if not settings.server_id:
        raise ValueError("Persistent server-id is empty")
