"""Read-only application PostgreSQL health checks using the existing rule engine."""
from datetime import datetime, timezone
import shutil
from time import monotonic

from agents.notification import NotificationAgent
from agents.resource import validate_domain_rules
from agents.resource_monitor import ResourceMonitor
from collectors.components import Resource
from models import Observation
from rules.schema import load_rules
from utils.database import run_psql

CHANNELS = ("app_db_metrics", "app_db_decisions", "app_db_incidents", "notifications")
INTERVAL_SECONDS = 15


def load_knowledge(path):
    knowledge = load_rules(path)
    validate_domain_rules(knowledge, "DB", {"query_ok", "query_round_trip_ms"})
    return knowledge


def observe(connection, binary):
    started = monotonic()
    ok = run_psql(connection, binary, "BEGIN READ ONLY; SELECT 1; COMMIT;\n") if binary else None
    return Observation(
        timestamp=datetime.now(timezone.utc),
        metrics={
            "query_ok": None if ok is None else int(ok),
            "query_round_trip_ms": round((monotonic() - started) * 1000, 1) if ok else None,
        },
        unavailable={"query_ok": "psql client unavailable"} if ok is None else {},
    )


def run(knowledge, settings, logs, stop, startup_snapshot=None, *, live_state=None):
    connection = settings.model_copy(update={
        f"db_{field}": getattr(settings, f"app_db_{field}")
        for field in ("host", "port", "name", "user", "password", "sslmode", "sslrootcert")
    })
    notifier = NotificationAgent(settings, logs, simulate=False)
    probe_settings = settings.model_copy(update={"monitor_interval_seconds": INTERVAL_SECONDS})
    suppress = bool(live_state is not None and settings.telegram_unified_reports)
    monitor = ResourceMonitor(Resource("DB", settings.app_db_name), knowledge,
                              probe_settings, logs, notifier, prefix="app_db", suppress_alerts=suppress)
    try:
        while not stop.is_set():
            started = monotonic()
            observation = observe(connection, shutil.which("psql"))
            state = monitor.observe(observation, monotonic())
            metrics = observation.metrics
            snapshot_row = {
                "state": state, **metrics,
                "reason": observation.unavailable.get("query_ok"),
            }
            if live_state is not None:
                live_state.update_domain("database", snapshot_row, active_incidents=monitor.current_incidents)
            if startup_snapshot is not None and not startup_snapshot.done():
                startup_snapshot.set_result(snapshot_row)
            print(f"{observation.timestamp.isoformat()} DATABASE {state} | "
                  f"query_ok={metrics['query_ok']} round_trip_ms={metrics['query_round_trip_ms']}", flush=True)
            logs.prune()
            stop.wait(max(0, INTERVAL_SECONDS - (monotonic() - started)))
    finally:
        notifier.close()
