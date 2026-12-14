"""Command line entry point for real and simulated monitoring."""
import argparse
import signal
import sys

from agents import database_health, project_health
import components
import network
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path
from threading import Event

from pydantic import ValidationError
from yaml import YAMLError

from agents.filesystem import CHANNELS as FS_CHANNELS, load_filesystem_rules
from models import ROOT, identify, load_settings
from orchestrator import Orchestrator
from rules.schema import load_rules
from utils.cli import positive_integer
from utils.live_state import LiveHealthStore
from utils.logger import CHANNELS, EventLogs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("real", "simulation"), default="real")
    parser.add_argument("--samples", type=positive_integer, help="Stop after this many observations")
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.yaml")
    parser.add_argument("--rules", type=Path, default=ROOT / "config/rules.yaml")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs")
    parser.add_argument("--check-config", action="store_true", help="Validate configuration without monitoring")
    parser.add_argument("--components", action="store_true", help="Monitor RAM, GPU and power supplies")
    parser.add_argument("--component-rules", type=Path, default=ROOT / "config/component_rules.yaml")
    parser.add_argument("--filesystem-rules", type=Path, default=ROOT / "config/filesystem_rules.yaml")
    parser.add_argument("--storage", action="store_true", help="Show local HDD and SSD health alongside CPU")
    parser.add_argument("--storage-sudo", action="store_true",
                        help="Run only local smartctl queries through passwordless-in-session sudo")
    parser.add_argument("--storage-targets", type=Path, help="Use this drive inventory instead of local discovery")
    parser.add_argument("--storage-rules", type=Path, default=ROOT / "config/storage_rules.yaml")
    parser.add_argument("--network", action="store_true", help="Monitor LAN, routes and configured network endpoints")
    parser.add_argument("--network-config", type=Path, default=ROOT / "config/network.yaml")
    parser.add_argument("--network-rules", type=Path, default=ROOT / "config/network_rules.yaml")
    parser.add_argument("--project-rules", type=Path, default=ROOT / "config/project_rules.yaml")
    parser.add_argument("--storage-report", type=Path, help="Read SMART snapshot from the installed storage service")
    parser.add_argument("--app-db-rules", type=Path, default=ROOT / "config/app_db_rules.yaml")
    parser.add_argument("--no-database", action="store_true")
    parser.add_argument("--replay-database", type=Path, metavar="LOG_DIRECTORY",
                        help="Replay existing real JSONL events into PostgreSQL; duplicate UUIDs are ignored")
    parser.add_argument("--check-database", action="store_true", help="Test PostgreSQL login without writing events")
    parser.add_argument("--report-pdf", type=Path, help="Save the startup report as a PDF")
    parser.add_argument("--report-image", type=Path, help="Save the startup report as a PNG")
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()
    if (args.report_image or args.report_pdf) and args.mode == "simulation":
        parser.error("--report-image and --report-pdf require real mode")
    if args.storage_sudo and not args.storage:
        parser.error("--storage-sudo requires --storage")
    if (args.storage or args.components or args.network) and args.mode == "simulation":
        parser.error("--storage, --components and --network require real mode")
    stop = Event()

    def shutdown(_signal, _frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, shutdown)
    try:
        simulate = args.mode == "simulation"
        settings = load_settings(args.settings, args.env_file, args.no_telegram or simulate,
                                 args.no_database or simulate)
        if args.replay_database:
            from utils.database import replay_directory
            if not settings.db_enabled:
                print("PostgreSQL is disabled or its settings are incomplete.", file=sys.stderr)
                return 2
            if "simulation" in args.replay_database.resolve().parts:
                parser.error("Use a real monitoring log directory for replay")
            total, skipped = replay_directory(settings, args.replay_database)
            print(f"PostgreSQL replay submitted {total} events; skipped {skipped} invalid records.")
            return 0
        if args.check_database:
            from utils.database import check_connection
            if not settings.db_enabled:
                print("PostgreSQL is disabled or its settings are incomplete.", file=sys.stderr)
                return 2
            if not check_connection(settings):
                print("PostgreSQL connection failed. Check client, network, credentials and TLS.", file=sys.stderr)
                return 2
            print("PostgreSQL connection verified.")
            return 0
        if simulate:
            settings.monitor_interval_seconds = 5
        knowledge = load_rules(args.rules)
        filesystem_rules = None if simulate else load_filesystem_rules(args.filesystem_rules)
        component_enabled = not simulate and (args.components or settings.components_enabled)
        component_knowledge = components.load_component_rules(args.component_rules) if component_enabled else None
        network_enabled = not simulate and (args.network or settings.network_enabled)
        net_config, net_knowledge = (network.load_config(args.network_config, args.network_rules)
                                     if network_enabled else (None, None))
        app_db_rules = (database_health.load_knowledge(args.app_db_rules)
                        if not simulate and settings.app_db_enabled else None)
        project_rules = (project_health.load_knowledge(args.project_rules)
                         if not simulate and settings.project_service else None)
        disk_config = disk_knowledge = None
        if args.storage:
            import storage
            disk_config = storage.load_config(args.storage_targets or ROOT / "config/storage.yaml",
                                              discover_if_missing=args.storage_targets is None)
            disk_knowledge = load_rules(args.storage_rules)
            storage.validate_rules(disk_knowledge)
        if args.check_config:
            if project_rules:
                print("Project service monitoring configuration valid")
            if app_db_rules:
                print("Application PostgreSQL monitoring configuration valid")
            if net_config is not None:
                print(f"Network configuration valid for {len(net_config.targets)} local and "
                      f"{len(net_config.internet_targets)} Internet endpoint(s)")
            if component_knowledge:
                print("Component configuration valid for RAM, GPU and PSU")
            if disk_config:
                print(f"Storage configuration valid for {len(disk_config.targets)} drive(s)")
            if filesystem_rules:
                print(f"Filesystem configuration valid ({len(filesystem_rules.rules)} capacity alert rules)")
            print(f"CPU configuration valid ({len(knowledge.rules)} alert rules plus data failure and recovery)")
            return 0
        directory = args.logs_dir / "simulation" if simulate else args.logs_dir
        directory.mkdir(parents=True, exist_ok=True)
        identify(settings, directory)
        storage_snapshot = Future() if disk_config else None
        component_snapshot = Future() if component_enabled else None
        network_snapshot = Future() if network_enabled else None
        database_snapshot = Future() if app_db_rules else None
        project_snapshot = Future() if project_rules else None
        live_state = LiveHealthStore()
        with ExitStack() as resources:
            logs = EventLogs(directory, settings, channels=(*CHANNELS, *FS_CHANNELS) if filesystem_rules else CHANNELS)
            resources.callback(logs.close)
            starters = []
            if disk_config:
                disk_dir = directory / "storage"
                disk_dir.mkdir(parents=True, exist_ok=True)
                disk_settings = settings.model_copy(update={"monitor_interval_seconds": disk_config.interval_seconds})
                disk_logs = EventLogs(disk_dir, disk_settings, channels=storage.CHANNELS, database=logs.database)
                # Background writers must finish before their log files close.
                resources.callback(disk_logs.close)
                starters.append((storage.run, (disk_config, disk_knowledge, disk_settings, disk_logs,
                                                stop, None, storage_snapshot),
                                 {"use_sudo": args.storage_sudo, "live_state": live_state}))
            if component_enabled:
                component_dir = directory / "components"
                component_dir.mkdir(parents=True, exist_ok=True)
                component_settings = settings.model_copy(update={
                    "monitor_interval_seconds": settings.component_interval_seconds})
                component_logs = EventLogs(component_dir, component_settings, channels=components.CHANNELS, database=logs.database)
                resources.callback(component_logs.close)
                starters.append((components.run, (component_knowledge, component_settings, component_logs,
                                                   stop, component_snapshot), {"live_state": live_state}))
            if net_config is not None:
                net_dir = directory / "network"
                net_dir.mkdir(parents=True, exist_ok=True)
                net_settings = settings.model_copy(update={"monitor_interval_seconds": net_config.interval_seconds})
                net_logs = EventLogs(net_dir, net_settings, channels=network.CHANNELS, database=logs.database)
                resources.callback(net_logs.close)
                starters.append((network.run, (net_config, net_knowledge, net_settings, net_logs,
                                                stop), {"startup_snapshot": network_snapshot, "live_state": live_state}))
            if app_db_rules:
                db_dir = directory / "database"
                db_dir.mkdir(parents=True, exist_ok=True)
                db_logs = EventLogs(db_dir, settings, channels=database_health.CHANNELS, database=logs.database)
                resources.callback(db_logs.close)
                starters.append((database_health.run, (app_db_rules, settings, db_logs, stop, database_snapshot),
                                 {"live_state": live_state}))
            if project_rules:
                project_dir = directory / "project"
                project_dir.mkdir(parents=True, exist_ok=True)
                project_logs = EventLogs(project_dir, settings, channels=project_health.CHANNELS, database=logs.database)
                resources.callback(project_logs.close)
                starters.append((project_health.run, (project_rules, settings, project_logs, stop, project_snapshot),
                                 {"live_state": live_state}))
            worker = resources.enter_context(ThreadPoolExecutor(max_workers=max(1, len(starters))))
            resources.callback(stop.set)
            tasks = [worker.submit(function, *arguments, **options) for function, arguments, options in starters]
            for task in tasks:
                task.add_done_callback(lambda _: stop.set())
            try:
                Orchestrator(settings, knowledge, logs, simulate, storage_snapshot=storage_snapshot,
                             component_snapshot=component_snapshot, network_snapshot=network_snapshot,
                             database_snapshot=database_snapshot, filesystem_rules=filesystem_rules,
                             report_image=args.report_image, report_pdf=args.report_pdf,
                             project_snapshot=project_snapshot,
                             storage_report=args.storage_report, live_state=live_state).run(stop, args.samples)
            finally:
                stop.set()
                for task in tasks:
                    task.result()
    except ValidationError as error:
        for detail in error.errors(include_url=False, include_context=False, include_input=False):
            print(f"Invalid configuration {detail['loc']} ({detail['type']})", file=sys.stderr)
        return 2
    except YAMLError as error:
        mark = getattr(error, "problem_mark", None)
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        print(f"Invalid YAML configuration{where}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError, ValueError) as error:
        print(f"CPU monitoring could not start or finish ({type(error).__name__}): {error}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
