"""Check explicitly configured VM endpoints from a separate observer."""
import argparse
import errno
import ipaddress
import signal
import socket
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from time import monotonic

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from agents.notification import NotificationAgent
from utils.cli import positive_integer
from models import ROOT, identify, load_settings
from utils.logger import EventLogs


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_. -]*$")
    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    port: int = Field(22, ge=1, le=65535)
    project_name: str = Field("", max_length=120)
    target_server_id: str | None = Field(None, min_length=1, max_length=128)


class AvailabilityConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    interval_seconds: float = Field(10, gt=0)
    timeout_seconds: float = Field(2, gt=0, le=10)
    failures_to_alert: int = Field(3, ge=1)
    successes_to_recover: int = Field(2, ge=1)
    targets: list[Target] = Field(min_length=1, max_length=64)

    @model_validator(mode="after")
    def unique_targets(self):
        names = {target.name.casefold() for target in self.targets}
        endpoints = {(target.address, target.port) for target in self.targets}
        if len(names) != len(self.targets) or len(endpoints) != len(self.targets):
            raise ValueError("Target names and endpoints must be unique")
        return self


@dataclass
class TargetState:
    state: str = "UNKNOWN"
    streak: int = 0

    def observe(self, reachable, failures_to_alert, successes_to_recover):
        if reachable is None:
            self.streak = 0
            return None
        if reachable:
            self.streak = max(0, self.streak) + 1
            if self.state == "UNREACHABLE" and self.streak >= successes_to_recover:
                self.state = "REACHABLE"
                return "vm_recovered"
            if self.state == "UNKNOWN":
                self.state = "REACHABLE"
        else:
            self.streak = min(0, self.streak) - 1
            if self.state != "UNREACHABLE" and -self.streak >= failures_to_alert:
                self.state = "UNREACHABLE"
                return "vm_unreachable"
        return None


def probe(target, timeout):
    family = socket.AF_INET6 if target.address.version == 6 else socket.AF_INET
    try:
        with socket.socket(family, socket.SOCK_STREAM) as connection:
            connection.settimeout(timeout)
            connection.connect((str(target.address), target.port))
        return True, "TCP connection opened"
    except TimeoutError:
        return False, "connection timed out"
    except OSError as error:
        reason = error.strerror or type(error).__name__
        if error.errno in {errno.EACCES, errno.EPERM, errno.EMFILE, errno.ENFILE,
                           errno.ENOBUFS, errno.ENOMEM, errno.EADDRNOTAVAIL, errno.EAFNOSUPPORT}:
            return None, f"observer could not run probe ({reason})"
        return False, f"connection failed ({reason})"



def run(config, settings, logs, stop, samples=None):
    states = {target.name: TargetState() for target in config.targets}
    notifier = NotificationAgent(settings, logs, simulate=False)
    count = 0
    try:
        with ThreadPoolExecutor(max_workers=min(16, len(config.targets))) as workers:
            while not stop.is_set() and (samples is None or count < samples):
                start = monotonic()
                tasks = [(target, workers.submit(probe, target, config.timeout_seconds))
                         for target in config.targets]
                for target, task in tasks:
                    reachable, reason = task.result()
                    state = states[target.name]
                    event = state.observe(reachable, config.failures_to_alert, config.successes_to_recover)
                    evidence = {**target.model_dump(mode="json"), "reachable": reachable,
                                "probe_result": reason, "consecutive_results": abs(state.streak)}
                    stamp = datetime.now(timezone.utc)
                    logs.emit("availability", "vm_probe_error" if reachable is None else "vm_probe",
                              {"state": state.state}, observations=evidence,
                              severity="ERROR" if reachable is None else None, timestamp=stamp)
                    print(f"{stamp.isoformat()} {target.name} {state.state} | {reason}", flush=True)
                    if event:
                        down = event == "vm_unreachable"
                        severity = "CRITICAL" if down else None
                        title = "VM ENDPOINT UNREACHABLE — CRITICAL" if down else "VM CONNECTIVITY RECOVERED"
                        logs.emit("availability", event, {"state": state.state}, observations=evidence,
                                  severity=severity, timestamp=stamp)
                        project_line = f"Project: {target.project_name}\n" if target.project_name else ""
                        cause_line = ("Cause: Unconfirmed. Check the host power, hypervisor and network path.\n"
                                      if down else "")
                        message = (
                            f"{title}\n\nVM: {target.name}\nEndpoint: {target.address} (TCP {target.port})\n"
                            f"{project_line}Observer: {settings.server_name} ({settings.server_group})\n"
                            f"Probe: {reason}\nConsecutive results: {abs(state.streak)}\n{cause_line}"
                            f"Timestamp: {settings.report_time(stamp).isoformat()}"
                        )
                        notifier.submit(f"{event}:{target.name}", message, severity,
                                        {**evidence, "target_server_name": target.name})
                logs.prune()
                count += 1
                if samples is None or count < samples:
                    stop.wait(max(0, config.interval_seconds - (monotonic() - start)))
    finally:
        notifier.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=ROOT / "config/availability.yaml")
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.yaml")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs/availability")
    parser.add_argument("--samples", type=positive_integer)
    parser.add_argument("--check-config", action="store_true", help="Validate configuration without connecting")
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--no-database", action="store_true")
    args = parser.parse_args()
    if args.samples is not None and not args.no_telegram:
        parser.error("--samples requires --no-telegram for a bounded local check")
    stop = Event()

    def shutdown(_signal, _frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, shutdown)
    logs = None
    try:
        settings = load_settings(args.settings, args.env_file, args.no_telegram, args.no_database)
        config = AvailabilityConfig.model_validate(yaml.safe_load(args.targets.read_text()))
        if args.check_config:
            print(f"Availability configuration valid for {len(config.targets)} target(s)")
            return 0
        args.logs_dir.mkdir(parents=True, exist_ok=True)
        identify(settings, args.logs_dir)
        logs = EventLogs(args.logs_dir, settings, channels=("availability", "notifications"))
        run(config, settings, logs, stop, args.samples)
    except ValidationError as error:
        for detail in error.errors(include_url=False, include_context=False, include_input=False):
            print(f"Invalid configuration {detail['loc']} ({detail['type']})", file=sys.stderr)
        return 2
    except yaml.YAMLError:
        print("Invalid YAML configuration", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Availability monitor failed ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    finally:
        if logs is not None:
            logs.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
