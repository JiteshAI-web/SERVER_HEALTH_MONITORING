"""Validated observation and runtime configuration contracts."""
import os
import re
import socket
from datetime import datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from dotenv import dotenv_values
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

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
    report_timezone: str = "UTC"
    project_name: str = Field("", max_length=120)
    telegram_incident_images: bool = True
    telegram_unified_reports: bool = True
    telegram_enabled: bool = False
    telegram_interactive: bool = True
    telegram_bot_token: SecretStr = SecretStr("")
    telegram_chat_id: str = ""
    telegram_alert_cooldown_seconds: float = Field(300, ge=0)
    log_retention_days: int = Field(30, ge=1)
    log_max_bytes: int = Field(5_000_000, ge=16384)
    log_backups: int = Field(5, ge=1)
    history_samples: int = Field(180, ge=2, le=10000)
    rolling_seconds: float = Field(60, gt=0)
    baseline_seconds: float = Field(600, gt=0)
    components_enabled: bool = False
    component_interval_seconds: float = Field(5, ge=1)
    psu_hwmon_names: str = ""
    psu_required: bool = False
    network_enabled: bool = False
    project_service: str = Field("", max_length=180, pattern=r"^(?:[A-Za-z0-9_.@-]+\.service)?$")
    app_db_enabled: bool = False
    app_db_host: str = "192.168.1.199"
    app_db_port: int = Field(5432, ge=1, le=65535)
    app_db_name: str = ""
    app_db_user: str = "bariflo"
    app_db_password: SecretStr = SecretStr("")
    app_db_sslmode: Literal["disable", "prefer", "require", "verify-ca", "verify-full"] = "prefer"
    app_db_sslrootcert: str = ""
    db_enabled: bool | None = None
    db_host: str = ""
    db_port: int = Field(5432, ge=1, le=65535)
    db_name: str = ""
    db_user: str = ""
    db_password: SecretStr = SecretStr("")
    db_sslmode: Literal["disable", "prefer", "require", "verify-ca", "verify-full"] = "prefer"
    db_sslrootcert: str = ""
    db_auto_create: bool = True
    psu_source: Literal["auto", "hwmon", "ipmi"] = "auto"
    top_processes: int = Field(5, ge=0, le=30)
    stale_interval_factor: float = Field(2.5, gt=1)

    @field_validator("report_timezone")
    @classmethod
    def validate_report_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError("Use an IANA timezone such as Asia/Kolkata or UTC") from None
        return value

    def report_time(self, timestamp: datetime) -> datetime:
        return timestamp.astimezone(ZoneInfo(self.report_timezone))

    @model_validator(mode="after")
    def database_settings(self):
        if self.app_db_enabled and not all(value.strip() for value in (
            self.app_db_host, self.app_db_name, self.app_db_user, self.app_db_password.get_secret_value()
        )):
            raise ValueError("Application database monitoring requires APP_DB_HOST, APP_DB_NAME, APP_DB_USER and APP_DB_PASSWORD")
        configured = all(value.strip() for value in (self.db_host, self.db_name, self.db_user))
        if self.db_enabled is None:
            self.db_enabled = configured and bool(self.db_password.get_secret_value())
        if self.db_enabled and not configured:
            raise ValueError("Enabled PostgreSQL requires DB_HOST, DB_NAME and DB_USER")
        return self

    @model_validator(mode="after")
    def telegram_credentials(self):
        if self.telegram_enabled and (
            not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", self.telegram_bot_token.get_secret_value())
            or not self.telegram_chat_id.strip()
        ):
            raise ValueError("Enabled Telegram requires a valid bot token and chat ID")
        return self


def load_settings(path: Path, env_file: Path, telegram_off: bool, database_off: bool = False) -> Settings:
    data = yaml.safe_load(path.read_text())
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("Settings YAML must contain a mapping")
    env = dotenv_values(env_file)
    if "APP_DB_PASSWORD" in env:
        env["APP_DB_PASSWORD"] = dotenv_values(env_file, interpolate=False)["APP_DB_PASSWORD"]
    env.update(os.environ)
    for key in Settings.model_fields:
        if env.get(key.upper()) is not None:
            data[key] = env[key.upper()]
    if telegram_off:
        data["telegram_enabled"] = False
    if database_off:
        data["db_enabled"] = False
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
