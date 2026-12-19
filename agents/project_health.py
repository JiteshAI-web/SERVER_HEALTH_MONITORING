"""Read the systemd state of the configured project service."""
from datetime import datetime, timezone
import subprocess
from time import monotonic

from agents.notification import NotificationAgent
from agents.resource import validate_domain_rules
from agents.resource_monitor import ResourceMonitor
from collectors.components import Resource
from models import Observation
from rules.schema import load_rules

CHANNELS = ("project_metrics", "project_decisions", "project_incidents", "notifications")
INTERVAL_SECONDS = 10


def load_knowledge(path):
    knowledge = load_rules(path)
    validate_domain_rules(knowledge, "APP", {"service_active"})
    return knowledge


def observe(unit):
    status = "unavailable"
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=LoadState,ActiveState", "--", unit],
            capture_output=True, text=True, timeout=4, check=False,
        )
        properties = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
        if properties.get("LoadState") == "not-found":
            status = "not found"
        elif result.returncode == 0 and properties.get("LoadState") == "loaded":
            status = properties.get("ActiveState", status)
    except (OSError, subprocess.SubprocessError):
        pass
    value = {"active": 1, "reloading": 1, "inactive": 0, "failed": 0,
             "activating": 0, "deactivating": 0, "not found": 0}.get(status)
    return Observation(timestamp=datetime.now(timezone.utc), metrics={"service_active": value},
                       details={"systemd_state": status})


def run(knowledge, settings, logs, stop, snapshot, *, live_state=None):
    service = settings.project_service
    notifier = NotificationAgent(settings, logs, simulate=False)
    suppress = bool(live_state is not None and settings.telegram_unified_reports)
    monitor = ResourceMonitor(Resource("APP", service), knowledge,
                              settings.model_copy(update={"monitor_interval_seconds": INTERVAL_SECONDS}),
                              logs, notifier, prefix="project", suppress_alerts=suppress)
    try:
        while not stop.is_set():
            started = monotonic()
            observation = observe(service)
            state = monitor.observe(observation, monotonic())
            status = observation.details["systemd_state"]
            snapshot_row = {"name": service, "state": state, "summary": f"systemd: {status}"}
            if live_state is not None:
                live_state.update_domain("project", snapshot_row, active_incidents=monitor.current_incidents)
            if not snapshot.done():
                snapshot.set_result(snapshot_row)
            print(f"{observation.timestamp.isoformat()} PROJECT {service} {state} | systemd: {status}", flush=True)
            logs.prune()
            stop.wait(max(0, INTERVAL_SECONDS - (monotonic() - started)))
    finally:
        notifier.close()
