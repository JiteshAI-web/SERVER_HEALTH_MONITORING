"""Filesystem rules driven by fresh capacity samples, independently of SMART."""
from agents.resource import validate_domain_rules
from agents.resource_monitor import ResourceMonitor
from collectors.components import Resource
from collectors.filesystems import SAMPLE_INTERVAL
from models import Observation
from rules.schema import load_rules

CHANNELS = ("filesystem_metrics", "filesystem_decisions", "filesystem_incidents")
METRICS = {"used_pct", "used_bytes", "available_bytes", "total_bytes"}


def load_filesystem_rules(path):
    rules = load_rules(path)
    validate_domain_rules(rules, "FS", METRICS)
    return rules


class FilesystemRules:
    def __init__(self, knowledge, settings, logs, notifier, *, suppress_alerts=False):
        self.knowledge = knowledge
        self.settings = settings.model_copy(update={"monitor_interval_seconds": SAMPLE_INTERVAL})
        self.logs = logs
        self.notifier = notifier
        self.suppress_alerts = suppress_alerts
        self.monitors = {}
        self.last_sample = None
        self.latest_sample = None

    def current_snapshot(self):
        if not self.latest_sample:
            return None
        mounts = []
        seen = set()
        for row in sorted(self.latest_sample.get("mounts", []),
                          key=lambda item: (item["mount"] != "/", len(item["mount"]), item["mount"])):
            identity = (row.get("source"), row.get("total_bytes"))
            if identity in seen and row.get("used_pct") is not None:
                continue
            seen.add(identity)
            item = dict(row)
            monitor = self.monitors.get(row["mount"])
            if monitor is not None:
                st = monitor.health.decision.fsm.state
                item["state"] = "UNKNOWN" if st == "INITIALIZING" else st
            mounts.append(item)
        return {**self.latest_sample, "mounts": mounts}

    def observe(self, observation, now):
        sample = observation.details.get("filesystems")
        if not sample or sample["sampled_at"] == self.last_sample:
            return
        self.last_sample = sample["sampled_at"]
        self.latest_sample = sample
        mounts = {}
        seen = set()
        for row in sorted(sample["mounts"], key=lambda item: (item["mount"] != "/", len(item["mount"]), item["mount"])):
            # Bind mounts share the same filesystem capacity. Keep the primary path.
            identity = (row["source"], row.get("total_bytes"))
            if identity in seen and row.get("used_pct") is not None:
                continue
            seen.add(identity)
            mounts[row["mount"]] = row
        for mount in mounts.keys() | self.monitors.keys():
            row = mounts.get(mount)
            if mount not in self.monitors:
                self.monitors[mount] = ResourceMonitor(Resource("FS", mount), self.knowledge, self.settings,
                                                       self.logs, self.notifier, prefix="filesystem",
                                                       suppress_alerts=self.suppress_alerts)
            metrics = {key: (row or {}).get(key) for key in METRICS}
            reason = (row or {}).get("reason") or sample.get("reason") or "Filesystem reading unavailable."
            reading = Observation(timestamp=sample["sampled_at"], metrics=metrics,
                                  unavailable={key: reason for key, value in metrics.items() if value is None},
                                  details={key: row[key] for key in ("media", "source", "filesystem") if row and key in row})
            self.monitors[mount].observe(reading, now)
