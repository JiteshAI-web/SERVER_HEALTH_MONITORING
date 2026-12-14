"""Thread-safe shared live state across CPU and background domain monitors."""
from copy import deepcopy
from datetime import datetime, timezone
from threading import Lock


class LiveHealthStore:
    """Store the latest telemetry, state, and active incidents per subsystem."""

    def __init__(self):
        self._lock = Lock()
        self._cpu = None
        self._filesystems = []
        self._domains = {}
        self._incidents = {}
        self._updated_at = None

    def update_cpu(self, *, state, timestamp, values, active_rules=(), data_failure=None,
                   filesystems=None, fs_monitors=None):
        with self._lock:
            self._cpu = {
                "state": state,
                "timestamp": timestamp,
                "values": dict(values),
                "active_rules": list(active_rules),
                "data_failure": dict(data_failure) if data_failure else None,
            }
            if filesystems is not None:
                self._filesystems = deepcopy(filesystems)
            self._replace_incidents("CPU", self._build_cpu_incidents(active_rules, data_failure))
            if fs_monitors is not None:
                self._replace_domain_monitors("FS", fs_monitors)
            self._updated_at = datetime.now(timezone.utc)

    def update_domain(self, domain, data, *, active_incidents=None):
        with self._lock:
            self._domains[domain] = deepcopy(data)
            if active_incidents is not None:
                self._replace_incidents(domain, active_incidents)
            self._updated_at = datetime.now(timezone.utc)

    def update_monitor_incidents(self, domain, resource, incidents):
        with self._lock:
            prefix = f"{domain}:{resource}"
            if incidents:
                self._incidents[prefix] = list(incidents)
            else:
                self._incidents.pop(prefix, None)

    def snapshot(self):
        with self._lock:
            cpu = deepcopy(self._cpu)
            filesystems = deepcopy(self._filesystems)
            domains = deepcopy(self._domains)
            incidents = [item for entries in self._incidents.values() for item in entries]
            incidents.sort(key=lambda item: (item.get("severity") != "CRITICAL", item.get("domain", ""), item.get("rule_id", "")))
            return {
                "cpu": cpu,
                "filesystems": filesystems,
                "domains": domains,
                "incidents": incidents,
                "updated_at": self._updated_at,
            }

    def _replace_incidents(self, domain, entries):
        stale_keys = [key for key in self._incidents if key == domain or key.startswith(f"{domain}:")]
        for key in stale_keys:
            del self._incidents[key]
        for entry in entries:
            resource = entry.get("resource") or domain
            self._incidents.setdefault(f"{domain}:{resource}", []).append(dict(entry))

    def _replace_domain_monitors(self, domain, monitors):
        stale_keys = [key for key in self._incidents if key == domain or key.startswith(f"{domain}:")]
        for key in stale_keys:
            del self._incidents[key]
        for resource, monitor in monitors.items():
            entries = getattr(monitor, "current_incidents", None)
            if entries:
                self._incidents[f"{domain}:{resource}"] = list(entries)

    @staticmethod
    def _build_cpu_incidents(active_rules, data_failure):
        entries = []
        for item in active_rules or ():
            entries.append({
                "domain": "CPU",
                "resource": "CPU",
                "rule_id": item["rule_id"],
                "severity": item["severity"],
                "explanation": item.get("explanation", ""),
                "action": item.get("recommended_action", ""),
                "duration_seconds": item.get("duration_seconds", 0),
            })
        if data_failure and data_failure.get("active"):
            missing = ", ".join(data_failure.get("missing_metrics") or ()) or "required metrics"
            entries.append({
                "domain": "CPU",
                "resource": "CPU",
                "rule_id": data_failure.get("rule_id", "CPU-013"),
                "severity": "UNKNOWN",
                "explanation": f"Required CPU telemetry unavailable ({missing}).",
                "action": "Check kernel interfaces, sensor permissions and collection intervals.",
                "duration_seconds": 0,
            })
        return entries
