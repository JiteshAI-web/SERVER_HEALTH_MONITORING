"""Bounded JSON Lines logging and passive restoration of recent samples."""
import fcntl
import json
import logging
import time
from collections import deque
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from uuid import uuid4

from pydantic import ValidationError

from models import Observation
from utils.database import DatabaseSink

CHANNELS = ("cpu_metrics", "rule_evaluations", "agent_decisions", "state_transitions",
            "incidents", "maintenance", "notifications", "recovery", "errors")


class EventLogs:
    def __init__(self, directory, settings, channels=CHANNELS, *, database=None):
        self.directory = directory
        self.settings = settings
        self.handlers = {}
        self.loggers = {}
        self.lock = (directory / ".run.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise RuntimeError(f"An agent already owns log directory {directory}") from None
        for channel in channels:
            handler = RotatingFileHandler(self.path(channel), maxBytes=settings.log_max_bytes,
                                          backupCount=settings.log_backups, encoding="utf-8", delay=True)
            logger = logging.Logger(f"cpu-health.{channel}", level=logging.INFO)
            logger.addHandler(handler)
            self.handlers[channel] = handler
            self.loggers[channel] = logger
        self.next_prune = 0
        self.prune()
        self.owns_database = database is None and settings.db_enabled
        self.database = DatabaseSink(settings) if self.owns_database else database

    def path(self, channel):
        return self.directory / ("errors.log" if channel == "errors" else f"{channel}.jsonl")

    def prune(self):
        current = time.time()
        if current < self.next_prune:
            return
        self.next_prune = current + 3600
        expiry = current - self.settings.log_retention_days * 86400
        for name, handler in self.handlers.items():
            path = self.path(name)
            handler.acquire()
            try:
                for candidate in [path, *path.parent.glob(f"{path.name}.[0-9]*")]:
                    try:
                        suffix = candidate.name.removeprefix(path.name + ".")
                        extra = suffix.isdigit() and int(suffix) > self.settings.log_backups
                        expired = candidate.stat().st_mtime < expiry
                        if extra or expired:
                            if candidate == path and handler.stream:
                                handler.stream.close()
                                handler.stream = None
                            candidate.unlink()
                    except FileNotFoundError:
                        continue
            finally:
                handler.release()

    def emit(self, channel, event_type, result, *, observations=None, severity=None, timestamp=None):
        event = {
            "timestamp": (timestamp or datetime.now(timezone.utc)).isoformat(),
            "server_id": self.settings.server_id, "server_name": self.settings.server_name,
            "server_group": self.settings.server_group, "event_id": str(uuid4()),
            "event_type": event_type, "severity": severity,
            "supporting_observations": observations if observations is not None else {}, "result": result,
        }
        serialized = json.dumps(event, ensure_ascii=False, allow_nan=False)
        if len(serialized.encode()) + 1 > self.settings.log_max_bytes:
            event["supporting_observations"] = {}
            event["result"] = {"reason": "event exceeded configured per-file size", "original_type": event_type}
            serialized = json.dumps(event, ensure_ascii=False)
        self.loggers[channel].info(serialized)
        if self.database:
            self.database.submit(channel, event)
        return event

    def restore(self, boot_id, hostname):
        baseline = self.settings.baseline_seconds
        cutoff = datetime.now(timezone.utc).timestamp() - max(baseline, self.settings.rolling_seconds)
        path = self.path("cpu_metrics")
        samples = deque(maxlen=self.settings.history_samples)
        for candidate in [*(path.with_name(f"{path.name}.{index}")
                            for index in range(self.settings.log_backups, 0, -1)), path]:
            try:
                with candidate.open(encoding="utf-8", errors="replace") as stream:
                    for line in stream:
                        try:
                            record = json.loads(line)
                            if record["server_id"] != self.settings.server_id:
                                continue
                            item = Observation.model_validate(record["supporting_observations"])
                            if (cutoff <= item.timestamp.timestamp() <= time.time()
                                    and boot_id and item.details.get("boot_id") == boot_id
                                    and item.details.get("hostname") == hostname):
                                samples.append(item)
                        except (KeyError, TypeError, ValueError, ValidationError):
                            continue
            except FileNotFoundError:
                continue
        return samples

    def close(self):
        if self.owns_database:
            self.database.close()
        for handler in self.handlers.values():
            handler.close()
        self.lock.close()
