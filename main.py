"""Command line entry point for real and simulated monitoring."""
import argparse
import signal
import sys
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from threading import Event

from pydantic import ValidationError
from yaml import YAMLError

from models import ROOT, identify, load_settings
from orchestrator import Orchestrator
from rules.schema import load_rules
from utils.cli import positive_integer
from utils.logger import EventLogs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("real", "simulation"), default="real")
    parser.add_argument("--samples", type=positive_integer, help="Stop after this many observations")
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.yaml")
    parser.add_argument("--rules", type=Path, default=ROOT / "config/rules.yaml")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs")
    parser.add_argument("--check-config", action="store_true", help="Validate configuration without monitoring")
    parser.add_argument("--storage", action="store_true", help="Show local HDD and SSD health alongside CPU")
    parser.add_argument("--storage-sudo", action="store_true",
                        help="Run only local smartctl queries through passwordless-in-session sudo")
    parser.add_argument("--storage-targets", type=Path, help="Use this drive inventory instead of local discovery")
    parser.add_argument("--storage-rules", type=Path, default=ROOT / "config/storage_rules.yaml")
    parser.add_argument("--no-telegram", action="store_true")
    args = parser.parse_args()
    if args.storage_sudo and not args.storage:
        parser.error("--storage-sudo requires --storage")
    if args.storage and args.mode == "simulation":
        parser.error("--storage reads local drives and requires real mode")
    stop = Event()

    def shutdown(_signal, _frame):
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, shutdown)
    logs = disk_logs = None
    try:
        simulate = args.mode == "simulation"
        settings = load_settings(args.settings, args.env_file, args.no_telegram or simulate)
        if simulate:
            settings.monitor_interval_seconds = 5
        knowledge = load_rules(args.rules)
        disk_config = disk_knowledge = None
        if args.storage:
            import storage
            disk_config = storage.load_config(args.storage_targets or ROOT / "config/storage.yaml",
                                              discover_if_missing=args.storage_targets is None)
            disk_knowledge = load_rules(args.storage_rules)
            storage.validate_rules(disk_knowledge)
        if args.check_config:
            if disk_config:
                print(f"Storage configuration valid for {len(disk_config.targets)} drive(s)")
            print(f"CPU configuration valid ({len(knowledge.rules)} alert rules plus data failure and recovery)")
            return 0
        directory = args.logs_dir / "simulation" if simulate else args.logs_dir
        directory.mkdir(parents=True, exist_ok=True)
        identify(settings, directory)
        logs = EventLogs(directory, settings)
        storage_snapshot = Future() if disk_config else None
        orchestrator = Orchestrator(settings, knowledge, logs, simulate, storage_snapshot=storage_snapshot)
        if not disk_config:
            orchestrator.run(stop, args.samples)
        else:
            disk_dir = directory / "storage"
            disk_dir.mkdir(parents=True, exist_ok=True)
            disk_settings = settings.model_copy(
                update={"monitor_interval_seconds": disk_config.interval_seconds})
            disk_logs = EventLogs(disk_dir, disk_settings, channels=storage.CHANNELS)
            with ThreadPoolExecutor(max_workers=1) as worker:
                disk_task = worker.submit(storage.run, disk_config, disk_knowledge,
                                          disk_settings, disk_logs, stop, None, storage_snapshot,
                                          use_sudo=args.storage_sudo)
                disk_task.add_done_callback(lambda _: stop.set())
                try:
                    orchestrator.run(stop, args.samples)
                finally:
                    stop.set()
                disk_task.result()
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
    finally:
        if disk_logs:
            disk_logs.close()
        if logs:
            logs.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
