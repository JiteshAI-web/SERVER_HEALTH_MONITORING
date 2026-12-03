"""Compose independent collectors into a validated observation."""
from datetime import datetime, timezone
import psutil

from collectors.cpu import CPUCollector
from collectors.filesystems import FilesystemCollector
from collectors.hardware import counters, identity
from collectors.thermal import temperatures
from models import Observation


class PerceptionAgent:
    def __init__(self, settings):
        self.cpu = CPUCollector(settings.top_processes)
        self.identity = identity()
        self.filesystems = FilesystemCollector()

    def observe(self):
        metrics, missing, details = self.cpu.observe()
        thermal, thermal_missing, thermal_details = temperatures()
        details.update(thermal_details)
        details["counters"].update(counters())
        details.update(self.identity)
        details["filesystems"] = self.filesystems.read()
        for key, value in details.items():
            if value is None:
                missing[key] = "CPU identity, topology or channel unavailable"
        for key, value in details["counters"].items():
            if value is None:
                missing[key] = "no readable kernel counter"
        timestamp = datetime.now(timezone.utc)
        return Observation(timestamp=timestamp, metrics={
            **metrics, **thermal, "uptime_seconds": max(0, timestamp.timestamp() - psutil.boot_time()),
        }, unavailable={**missing, **thermal_missing}, details=details)
