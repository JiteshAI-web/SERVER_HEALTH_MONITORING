"""Monitor the SMART health of explicitly configured HDDs and SSDs."""
import argparse
import json
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Literal

import yaml
from pydantic import Field, ValidationError, model_validator

from agents.notification import NotificationAgent, STATE_ICONS
from collectors.storage import METRICS, collect
from utils.cli import positive_integer
from agents.resource import ResourceHealth, validate_domain_rules
from models import ROOT, Observation, identify, load_settings
from rules.schema import StrictModel, load_rules
from utils.logger import EventLogs

CHANNELS = ("storage_metrics", "storage_decisions", "storage_incidents", "notifications")


class DriveTarget(StrictModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_. -]*$")
    device: str = Field(pattern=r"^/dev/[A-Za-z0-9_.:/+-]+$", max_length=512)
    device_type: Literal["auto", "ata", "sat", "scsi", "nvme"] = "auto"
    media: Literal["SSD", "HDD", "drive"] = "drive"

    @model_validator(mode="after")
    def device_under_dev(self):
        if ".." in Path(self.device).parts:
            raise ValueError("Device must be under /dev")
        return self


class StorageConfig(StrictModel):
    interval_seconds: float = Field(60, ge=1)
    timeout_seconds: float = Field(10, gt=0, le=15)
    targets: list[DriveTarget] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def unique_targets(self):
        names = {target.name.casefold() for target in self.targets}
        devices = {Path(target.device).resolve() for target in self.targets}
        if len(names) != len(self.targets) or len(devices) != len(self.targets):
            raise ValueError("Drive names and device paths must be unique")
        return self


def load_config(path, *, discover_if_missing=False):
    if path.exists() or not discover_if_missing:
        return StorageConfig.model_validate(yaml.safe_load(path.read_text()))
    command = ["lsblk", "--json", "--nodeps", "--output", "NAME,PATH,TYPE,ROTA"]
    try:
        reply = subprocess.run(command, capture_output=True, text=True, check=True, timeout=5)
        devices = json.loads(reply.stdout)["blockdevices"]
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError) as error:
        raise RuntimeError("Could not discover drives with lsblk. Provide --storage-targets.") from error
    targets = []
    for device in devices:
        if device["type"] == "disk":
            rotational = device.get("rota")
            media = "HDD" if rotational in (True, "1") else "SSD" if rotational in (False, "0") else "drive"
            targets.append(DriveTarget(name=device["name"], device=device["path"], media=media))
    if not targets:
        raise RuntimeError("No whole drives found by lsblk. Provide --storage-targets.")
    return StorageConfig(targets=targets)


def drive_status(reading):
    value = reading.metrics["smart_passed"]
    verdict = {0: "FAIL", 1: "PASS"}.get(value, "unavailable")
    temperature = reading.metrics["temperature_c"]
    temp = f"{temperature}°C" if temperature is not None else "unavailable"
    reason = reading.unavailable.get("smart_passed") if value is None else None
    return verdict, temp, reason


def drive_status_line(target, reading, state, stamp):
    verdict, temp, reason = drive_status(reading)
    return (f"{stamp.isoformat()} STORAGE {target.media} {target.name} ({target.device}) "
            f"{state} | SMART={verdict} temp={temp}" + (f" | {reason}" if reason else ""))


def validate_rules(knowledge):
    validate_domain_rules(knowledge, "DISK", METRICS)


class DriveMonitor:
    def __init__(self, target, knowledge, settings, logs, notifier, *, combined_startup=False, suppress_alerts=False):
        self.target = target
        self.knowledge = knowledge
        self.settings = settings
        self.logs = logs
        self.notifier = notifier
        self.combined_startup = combined_startup
        self.suppress_alerts = suppress_alerts
        self.identity = None
        self.reset()

    def reset(self):
        self.health = ResourceHealth(self.knowledge, self.settings)
        self.startup_reported = False
        self.first_valid_reported = False
        self.current_incidents = []

    def emit(self, channel, kind, outcome, evidence, stamp, severity=None):
        self.logs.emit(channel, kind, outcome, observations=evidence, timestamp=stamp, severity=severity)

    def alert(self, title, rule_id, state, observation, detail, evidence, severity=None, *, phase="activation", show_rule=True):
        if self.suppress_alerts:
            return
        rule_line = f"Rule: {rule_id}\n" if show_rule else ""
        message = (
            f"{title}\n\nServer: {self.settings.server_name} ({self.settings.server_group})\n"
            f"Server ID: {self.settings.server_id}\nDrive: {self.target.name}\n"
            f"Drive type: {self.target.media}\nDevice: {self.target.device}\n"
            f"State: {state} {STATE_ICONS.get(state, '')}\n\n{rule_line}{detail}\n"
            f"Timestamp: {self.settings.report_time(observation.timestamp).isoformat()}"
        )
        self.notifier.submit(f"storage:{self.target.name}:{rule_id}:{phase}", message[:2000], severity, evidence)

    def observe(self, reading, now, stamp):
        evidence = {"drive": self.target.name, "device": self.target.device}
        details = dict(reading.details)
        identity = details.pop("serial_number", None)
        if identity and self.identity and identity != self.identity:
            self.emit("storage_incidents", "storage_drive_replaced", {"reason": "drive identity changed"},
                      evidence, stamp)
            self.reset()
        if identity:
            self.identity = identity
        observation = Observation(timestamp=stamp, metrics=reading.metrics, unavailable=reading.unavailable,
                                  details=details)
        results, data, previous, state, active, recovery, activated, new_data_failure = (
            self.health.assess(observation, now))
        incidents = []
        for result in active:
            rule = self.health.maintenance.rules.get(result.rule_id)
            ev_items = {k: v for k, v in result.evidence.items() if v is not None}
            ev_text = ", ".join(f"{key}={value}" for key, value in ev_items.items())
            explanation = rule.explanation if rule else result.rule_id
            if ev_text:
                explanation = f"{explanation} ({ev_text})"
            incidents.append({
                "domain": "Storage",
                "resource": self.target.name,
                "rule_id": result.rule_id,
                "severity": result.severity,
                "explanation": explanation,
                "action": rule.action if rule else "",
                "duration_seconds": result.duration_seconds,
                "evidence": ev_items,
            })
        if data["active"]:
            missing_detail = "; ".join(observation.unavailable.get(name, "required reading missing")
                                       for name in data["missing_metrics"]) or "Readings delayed."
            incidents.append({
                "domain": "Storage",
                "resource": self.target.name,
                "rule_id": data["rule_id"],
                "severity": "UNKNOWN",
                "explanation": missing_detail,
                "action": "Check drive access, smartmontools permissions, and device path.",
                "duration_seconds": 0,
            })
        self.current_incidents = incidents
        self.emit("storage_metrics", "storage_observation", {"valid": data["valid"]},
                  {**evidence, **observation.model_dump(mode="json")}, stamp)
        self.emit("storage_decisions", "storage_evaluation", {
            "previous": previous, "state": state, "rules": [asdict(result) for result in results],
            "data_failure": data, "recovery": recovery,
        }, evidence, stamp, state if state in {"WARNING", "CRITICAL", "UNKNOWN"} else None)
        initial_status = not self.startup_reported or (data["valid"] and not self.first_valid_reported)
        separate_status = not self.combined_startup or self.startup_reported
        if initial_status and separate_status and not active and not data["active"]:
            verdict, temperature, reason = drive_status(reading)
            label = "STORAGE MONITOR STARTED" if not self.startup_reported else "STORAGE FIRST VALID READING"
            phase = "startup" if not self.startup_reported else "first-valid"
            detail = f"SMART: {verdict}\nTemperature: {temperature}"
            if reason:
                detail += f"\nReason: {reason}"
            self.alert(label, "status", state, observation, detail,
                       {**evidence, "metrics": observation.metrics, "unavailable": observation.unavailable},
                       phase=phase, show_rule=False)
        self.startup_reported = True
        self.first_valid_reported |= data["valid"]
        for result in active:
            downgrade = previous == "CRITICAL" and state == "WARNING" and result is active[0]
            if not (result.rule_id in activated or downgrade):
                continue
            plan = self.health.maintenance.plan(result, observation)
            supporting = {**evidence, **plan["supporting_observations"]}
            if result.activated:
                self.emit("storage_incidents", "storage_incident_opened", plan, supporting, stamp, result.severity)
            if result.severity != active[0].severity:
                continue
            values = ", ".join(f"{key}={value}" for key, value in result.evidence.items()
                               if value is not None)
            detail = (f"Evidence: {values}\nAnalysis: {plan['explanation']}\n"
                      f"Recommended action: {plan['recommended_action']}")
            self.alert(f"STORAGE HEALTH {result.severity}", result.rule_id, state, observation,
                       detail, supporting, result.severity,
                       phase="downgrade" if downgrade else "activation")
        if new_data_failure:
            reasons = {name: observation.unavailable.get(name, "required reading missing")
                       for name in data["missing_metrics"]}
            supporting = {**evidence, "data_failure": data, "unavailable": reasons}
            detail = "; ".join(f"{name}: {reason}" for name, reason in reasons.items()) or "Readings delayed."
            self.emit("storage_incidents", "storage_data_unavailable", data, supporting, stamp, "UNKNOWN")
            self.alert("STORAGE MONITORING DATA UNAVAILABLE", data["rule_id"], state, observation,
                       detail, supporting, "UNKNOWN")
        if previous == "RECOVERY" and state == "HEALTHY":
            self.emit("storage_incidents", "storage_recovery_verified", recovery, evidence, stamp)
            self.alert("STORAGE RECOVERY VERIFIED", recovery["rule_id"], state, observation,
                       f"Stable for {recovery['stable_seconds']:.0f} seconds.", {**evidence, **recovery})
        return state


def run(config, knowledge, settings, logs, stop, samples, startup_snapshot=None, *, use_sudo=False, report_path=None, live_state=None):
    notifier = NotificationAgent(settings, logs, simulate=False)
    unified = bool((report_path or live_state is not None) and settings.telegram_unified_reports)
    monitors = [DriveMonitor(target, knowledge, settings, logs, notifier,
                             combined_startup=(startup_snapshot is not None or unified),
                             suppress_alerts=unified) for target in config.targets]
    count = 0
    collector = partial(collect, use_sudo=True) if use_sudo else collect
    try:
        with ThreadPoolExecutor(max_workers=min(16, len(monitors))) as workers:
            while not stop.is_set() and (samples is None or count < samples):
                start = monotonic()
                first_readings = []
                tasks = [(monitor, workers.submit(collector, monitor.target, config.timeout_seconds))
                         for monitor in monitors]
                for monitor, task in tasks:
                    reading = task.result()
                    stamp = datetime.now(timezone.utc)
                    state = monitor.observe(reading, monotonic(), stamp)
                    print(drive_status_line(monitor.target, reading, state, stamp), flush=True)
                    if report_path or live_state is not None or (count == 0 and startup_snapshot is not None):
                        verdict, temperature, reason = drive_status(reading)
                        if reason is None and monitor.current_incidents:
                            top = monitor.current_incidents[0]
                            reason = f"{top['rule_id']}: {top['explanation']}"
                        first_readings.append({
                            "name": monitor.target.name, "device": monitor.target.device,
                            "media": monitor.target.media, "state": state,
                            "smart": verdict, "temperature": temperature, "reason": reason,
                        })
                incidents = [inc for monitor in monitors for inc in getattr(monitor, "current_incidents", ())]
                if live_state is not None:
                    live_state.update_domain("storage", first_readings, active_incidents=incidents)
                if count == 0 and startup_snapshot is not None:
                    startup_snapshot.set_result(first_readings)
                if report_path:
                    pending = report_path.with_suffix(".tmp")
                    pending.write_text(json.dumps({
                        "expires_at": datetime.now(timezone.utc).timestamp() + 3 * config.interval_seconds,
                        "drives": first_readings,
                        "incidents": incidents,
                    }))
                    pending.replace(report_path)
                logs.prune()
                count += 1
                if samples is None or count < samples:
                    stop.wait(max(0, config.interval_seconds - (monotonic() - start)))
    finally:
        notifier.close()


def probe_drives(config):
    """Check access and print the verdict without creating logs or a notifier."""
    unreadable = 0
    for target in config.targets:
        reading = collect(target, config.timeout_seconds)
        verdict, temperature, reason = drive_status(reading)
        unreadable += verdict == "unavailable"
        print(f"{target.name} ({target.device}) | SMART={verdict} temp={temperature}"
              + (f" | {reason}" if reason else ""), flush=True)
    if unreadable:
        print(f"SMART unavailable for {unreadable}/{len(config.targets)} drive(s).", file=sys.stderr)
        return 3
    print(f"SMART is readable for all {len(config.targets)} drive(s).")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--targets", type=Path, default=ROOT / "config/storage.yaml")
    parser.add_argument("--rules", type=Path, default=ROOT / "config/storage_rules.yaml")
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.yaml")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs/storage")
    parser.add_argument("--identity-dir", type=Path)
    parser.add_argument("--report-path", type=Path, help="Publish the latest SMART snapshot for the VM report")
    parser.add_argument("--samples", type=positive_integer)
    validation = parser.add_mutually_exclusive_group()
    validation.add_argument("--check-config", action="store_true")
    validation.add_argument("--probe", action="store_true",
                            help="Check SMART access once without logs or Telegram. Exit 3 if unavailable.")
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--no-database", action="store_true")
    args = parser.parse_args()
    if args.probe and args.samples is not None:
        parser.error("--probe takes exactly one reading per drive")
    if args.samples is not None and not args.no_telegram:
        parser.error("--samples requires --no-telegram for a bounded local check")
    stop = Event()

    def shutdown(_signal, _frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, shutdown)
    logs = None
    try:
        config = load_config(args.targets)
        if args.probe:
            return probe_drives(config)
        settings = load_settings(args.settings, args.env_file, args.no_telegram, args.no_database)
        settings.monitor_interval_seconds = config.interval_seconds
        knowledge = load_rules(args.rules)
        validate_rules(knowledge)
        if args.check_config:
            print(f"Storage configuration valid for {len(config.targets)} drive(s) and {len(knowledge.rules)} rules")
            return 0
        args.logs_dir.mkdir(parents=True, exist_ok=True)
        identity_dir = args.identity_dir or (
            args.logs_dir.parent if args.logs_dir == ROOT / "logs/storage" else args.logs_dir)
        identity_dir.mkdir(parents=True, exist_ok=True)
        identify(settings, identity_dir)
        logs = EventLogs(args.logs_dir, settings, channels=CHANNELS)
        run(config, knowledge, settings, logs, stop, args.samples, report_path=args.report_path)
    except ValidationError as error:
        for detail in error.errors(include_url=False, include_context=False, include_input=False):
            print(f"Invalid configuration {detail['loc']} ({detail['type']})", file=sys.stderr)
        return 2
    except yaml.YAMLError:
        print("Invalid YAML configuration", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Storage monitor failed ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    finally:
        if logs is not None:
            logs.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
