"""Bounded asynchronous PostgreSQL event persistence via the local psql client."""
import csv
import io
import json
import os
import queue
import shutil
import subprocess
import sys
from threading import Event, Thread
from time import monotonic

SCHEMA = """
CREATE TABLE IF NOT EXISTS public.agent_health_events (
    event_id uuid PRIMARY KEY,
    observed_at timestamptz NOT NULL,
    server_id text NOT NULL,
    server_name text NOT NULL,
    server_group text NOT NULL,
    domain text NOT NULL,
    resource text,
    channel text NOT NULL,
    event_type text NOT NULL,
    severity text,
    observations jsonb NOT NULL,
    result jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS agent_health_server_time
    ON public.agent_health_events (server_id, observed_at DESC);
CREATE INDEX IF NOT EXISTS agent_health_domain_time
    ON public.agent_health_events (domain, observed_at DESC);
"""
INSERT = """
BEGIN;
CREATE TEMP TABLE agent_batch (LIKE public.agent_health_events) ON COMMIT DROP;
COPY agent_batch (event_id, observed_at, server_id, server_name, server_group,
                  domain, resource, channel, event_type, severity, observations, result)
    FROM STDIN WITH (FORMAT csv);
"""
FINISH = """\\.
INSERT INTO public.agent_health_events SELECT * FROM agent_batch
ON CONFLICT (event_id) DO NOTHING;
COMMIT;
"""
DOMAINS = {"cpu_metrics": "CPU", "rule_evaluations": "CPU", "agent_decisions": "CPU",
           "state_transitions": "CPU", "incidents": "CPU", "maintenance": "CPU", "recovery": "CPU", "storage_metrics": "DISK", "network_metrics": "NET",
           "storage_decisions": "DISK", "storage_incidents": "DISK", "network_decisions": "NET",
           "network_incidents": "NET", "availability": "VM"}


def copy_payload(batch):
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, lineterminator="\r\n")
    def single_line(value):
        escape = chr(92)
        return str(value).replace(chr(13), escape + "r").replace(chr(10), escape + "n").replace(chr(0), escape + "u0000")

    for channel, event in batch:
        evidence = event["supporting_observations"]
        domain = evidence.get("domain") or DOMAINS.get(channel, "AGENT")
        writer.writerow([
            *(single_line(value) for value in (
                event["event_id"], event["timestamp"], event["server_id"], event["server_name"],
                event["server_group"], domain, evidence.get("resource") or evidence.get("drive") or "",
                channel, event["event_type"], event["severity"] or "",
            )),
            json.dumps(evidence, ensure_ascii=False), json.dumps(event["result"], ensure_ascii=False),
        ])
    return INSERT + buffer.getvalue() + FINISH


def run_psql(cfg, binary, sql, *, output=False):
    if not binary:
        return None if output else False
    # An explicit local client invocation avoids shell and command-line secrets.
    env = {k: v for k, v in os.environ.items() if not k.startswith("PG")}
    env.update(PGHOST=cfg.db_host, PGPORT=str(cfg.db_port), PGDATABASE=cfg.db_name,
               PGUSER=cfg.db_user, PGPASSWORD=cfg.db_password.get_secret_value(),
               PGSSLMODE=cfg.db_sslmode, PGCONNECT_TIMEOUT="4", PGCLIENTENCODING="UTF8")
    if cfg.db_sslrootcert:
        env["PGSSLROOTCERT"] = cfg.db_sslrootcert
    try:
        process = subprocess.run([binary, "-X", "-w", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
                                 input=sql, text=True, stdout=subprocess.PIPE if output else subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, env=env, timeout=8, check=False)
        if output:
            return process.stdout.strip() if process.returncode == 0 else None
        return process.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return None if output else False


def check_connection(settings):
    return run_psql(settings, shutil.which("psql"), "SELECT 1;\n")


class DatabaseSink:
    def __init__(self, settings):
        self.settings = settings
        self.binary = shutil.which("psql")
        self.pending = queue.Queue(maxsize=4096)
        self.stopped = Event()
        self.thread = Thread(target=self.run, name="postgres", daemon=True)
        self.last_warning = -float("inf")
        self.thread.start()

    def execute(self, sql):
        return run_psql(self.settings, self.binary, sql)

    def warn(self, text):
        now = monotonic()
        if now - self.last_warning >= 30:
            self.last_warning = now
            print(f"PostgreSQL: {text}", file=sys.stderr, flush=True)

    def submit(self, channel, event):
        try:
            self.pending.put_nowait((channel, event))
        except queue.Full:
            self.warn("queue full; these events remain in JSONL")

    def run(self):
        initialized = not self.settings.db_auto_create
        while not self.stopped.is_set() or not self.pending.empty():
            try:
                first = self.pending.get(timeout=0.25)
            except queue.Empty:
                continue
            batch = [first]
            deadline = monotonic() + 0.5
            while len(batch) < 128:
                try:
                    if self.stopped.is_set() or monotonic() >= deadline:
                        row = self.pending.get_nowait()
                    else:
                        row = self.pending.get(timeout=max(0, deadline - monotonic()))
                except queue.Empty:
                    break
                batch.append(row)
            payload = copy_payload(batch)
            while True:
                if not initialized:
                    initialized = self.execute(SCHEMA)
                if initialized and self.execute(payload):
                    break
                self.warn("could not write events; check client, connectivity and table permissions. JSONL is retained")
                if self.stopped.wait(5):
                    return

    def close(self):
        self.stopped.set()
        self.thread.join(timeout=10)


def replay_directory(settings, directory):
    """Replay real rotating JSONL logs in batches, ignoring duplicate event UUIDs."""
    from uuid import UUID

    binary = shutil.which("psql")
    if not directory.is_dir():
        raise ValueError("Replay directory does not exist")
    if settings.db_auto_create and not run_psql(settings, binary, SCHEMA):
        raise RuntimeError("Could not initialize PostgreSQL schema")
    candidates = []
    for root in (directory, *(directory / name for name in ("components", "storage", "network", "availability", "database", "project"))):
        candidates.extend(root.glob("*.jsonl*"))
        candidates.extend(root.glob("errors.log*"))
    total = skipped = 0
    batch = []
    for path in sorted(candidates):
        if not path.is_file():
            continue
        channel = "errors" if path.name.startswith("errors.log") else path.name.split(".jsonl", 1)[0]
        with path.open(encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    event = json.loads(line)
                    UUID(event["event_id"])
                    if not isinstance(event["supporting_observations"], dict):
                        raise ValueError("invalid evidence")
                    if any(key not in event for key in ("timestamp", "server_id", "server_name",
                                                       "server_group", "event_type", "severity", "result")):
                        raise ValueError("incomplete event")
                    if (channel == "cpu_metrics" and isinstance(event["result"], dict)
                            and event["result"].get("mode") == "simulation"):
                        raise ValueError("simulation event")
                except (AttributeError, KeyError, TypeError, ValueError):
                    skipped += 1
                    continue
                batch.append((channel, event))
                if len(batch) == 128:
                    if not run_psql(settings, binary, copy_payload(batch)):
                        raise RuntimeError("PostgreSQL replay failed; previous successful batches can be safely retried")
                    total += len(batch)
                    batch.clear()
    if batch:
        if not run_psql(settings, binary, copy_payload(batch)):
            raise RuntimeError("PostgreSQL replay failed; previous successful batches can be safely retried")
        total += len(batch)
    return total, skipped
