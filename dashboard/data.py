"""Fleet queries and projection from existing agent observations and decisions."""
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import unicodedata

from utils.database import run_psql

ROOT = Path(__file__).resolve().parents[1]
QUERY = """
WITH latest AS (
    SELECT DISTINCT ON (server_id, channel, coalesce(result->>'domain', domain), resource) *
    FROM public.agent_health_events
    WHERE channel IN ('cpu_metrics','agent_decisions','component_metrics','component_decisions',
                       'network_metrics','network_decisions','storage_metrics','storage_decisions',
                      'filesystem_metrics','filesystem_decisions','app_db_metrics','app_db_decisions')
      AND event_type IN ('cpu_observation','health_decision','component_observation',
                         'component_state','component_not_exposed','network_observation',
                         'network_state','storage_observation','storage_evaluation','filesystem_observation','filesystem_state',
                         'app_db_observation','app_db_state')
    ORDER BY server_id, channel, coalesce(result->>'domain', domain), resource, observed_at DESC, event_id DESC
), observer AS (
    SELECT DISTINCT ON (observations->>'target_server_id') *
    FROM public.agent_health_events
    WHERE channel = 'availability' AND event_type IN ('vm_probe','vm_probe_error')
      AND coalesce(observations->>'target_server_id','') <> ''
    ORDER BY observations->>'target_server_id', observed_at DESC, event_id DESC
), incidents AS (
    SELECT * FROM public.agent_health_events
    WHERE channel IN ('incidents','component_incidents','storage_incidents','network_incidents','filesystem_incidents','app_db_incidents','availability')
    AND severity IN ('WARNING','CRITICAL','UNKNOWN') AND observed_at > now() - interval '7 days'
    ORDER BY observed_at DESC LIMIT 60
)
SELECT json_build_object(
    'latest', coalesce((SELECT json_agg(latest) FROM latest), '[]'::json),
    'observer', coalesce((SELECT json_agg(observer) FROM observer), '[]'::json),
    'incidents', coalesce((SELECT json_agg(incidents) FROM incidents), '[]'::json),
    'aliases', coalesce((SELECT json_object_agg(server_id, display_name) FROM public.agent_server_aliases), '{}'::json)
);
"""
OPTIONAL = {"GPU", "PSU"}
ORDER = {"CRITICAL": 5, "WARNING": 4, "UNKNOWN": 3, "INITIALIZING": 3, "RECOVERY": 2, "HEALTHY": 1}


def sql_text(value):
    return "convert_from(decode('" + value.encode("utf-8").hex() + "','hex'),'UTF8')"


class FleetStore:
    def __init__(self, settings):
        self.settings = settings
        self.psql = shutil.which("psql")

    def initialize(self):
        return run_psql(self.settings, self.psql, (ROOT / "database/dashboard.sql").read_text())

    def check_read_access(self):
        output = run_psql(self.settings, self.psql, """
            SELECT json_build_object(
                'agent_health_events', CASE
                    WHEN to_regclass('public.agent_health_events') IS NULL THEN 'missing'
                    WHEN has_table_privilege(to_regclass('public.agent_health_events'), 'SELECT') THEN 'readable'
                    ELSE 'permission denied' END,
                'agent_server_aliases', CASE
                    WHEN to_regclass('public.agent_server_aliases') IS NULL THEN 'missing'
                    WHEN has_table_privilege(to_regclass('public.agent_server_aliases'), 'SELECT') THEN 'readable'
                    ELSE 'permission denied' END
            );
        """, output=True)
        if output is None:
            raise RuntimeError("Could not check the dashboard schema. Verify the PostgreSQL login and access to schema public.")
        failures = [f"public.{table}: {status}" for table, status in json.loads(output).items()
                    if status != "readable"]
        if failures:
            raise RuntimeError("Dashboard database check failed. " + "; ".join(failures))

    def read(self, stale_after):
        result = run_psql(self.settings, self.psql, QUERY, output=True)
        if result is None:
            raise RuntimeError("Fleet database is unavailable")
        return build_fleet(json.loads(result), stale_after)

    def rename(self, server_id, name):
        name = name.strip()
        if (not 1 <= len(server_id) <= 128 or not 1 <= len(name) <= 80
                or any(unicodedata.category(char).startswith("C") for char in server_id + name)):
            raise ValueError("Enter a name of 1–80 printable characters.")
        key, label = sql_text(server_id), sql_text(name)
        result = run_psql(self.settings, self.psql, f"""
            INSERT INTO public.agent_server_aliases (server_id, display_name)
            SELECT {key}, {label}
            WHERE EXISTS (SELECT 1 FROM public.agent_health_events
                WHERE (server_id = {key} AND channel <> 'availability')
                   OR observations->>'target_server_id' = {key})
            ON CONFLICT (server_id) DO UPDATE SET display_name = EXCLUDED.display_name, updated_at = now()
            RETURNING display_name;
        """, output=True)
        if result is None:
            raise RuntimeError("Fleet database is unavailable")
        return bool(result)


def build_fleet(data, stale_after, now=None):
    now = now or datetime.now(timezone.utc)

    def fresh(row, window):
        age = (now - datetime.fromisoformat(row["observed_at"])).total_seconds()
        return -10 <= age <= window

    groups = {}
    for row in data["latest"]:
        groups.setdefault(row["server_id"], []).append(row)
    probes = {row["observations"]["target_server_id"]: row for row in data["observer"]}
    servers = []
    for server_id in sorted(groups.keys() | probes.keys()):
        rows = groups.get(server_id, [])
        probe = probes.get(server_id)
        cpu = next((row for row in rows if row["channel"] == "cpu_metrics"), None)
        latest = max(rows, key=lambda row: datetime.fromisoformat(row["observed_at"]), default=None)
        name = (cpu or latest or {}).get("server_name") or (probe or {}).get("observations", {}).get("name") or server_id
        online = cpu is not None and fresh(cpu, stale_after)
        availability = "Stale" if cpu else "Awaiting agent"
        if online:
            availability = "Online"
        if probe and fresh(probe, stale_after) and probe["event_type"] == "vm_probe":
            if probe["result"].get("state") == "UNREACHABLE":
                availability = "Unreachable"
        states = {}
        resource_states = {}
        for row in rows:
            if not row["channel"].endswith("decisions"):
                continue
            domain = row["observations"].get("domain") or row["result"].get("domain") or row["domain"]
            state = row["result"].get("state")
            if row["event_type"] == "component_not_exposed":
                continue
            if not fresh(row, max(stale_after, 180) if domain == "DISK" else max(stale_after, 95) if domain == "FS" else stale_after):
                continue
            resource_states[domain, row["resource"]] = state
            if ORDER.get(state, 0) > ORDER.get(states.get(domain), 0):
                states[domain] = state
        details = []
        for row in rows:
            domain = row["observations"].get("domain") or row["result"].get("domain") or row["domain"]
            if row["event_type"] == "component_not_exposed" and domain in OPTIONAL and domain not in states and online:
                details.append({"domain": domain, "resource": None, "state": "NOT EXPOSED",
                                "metrics": {}, "unavailable": {}, "reason": row["result"].get("reason"),
                                "at": row["observed_at"]})
            elif row["channel"].endswith("_metrics"):
                current = fresh(row, max(stale_after, 180) if domain == "DISK" else max(stale_after, 95) if domain == "FS" else stale_after)
                state = resource_states.get((domain, row["resource"]), "UNKNOWN") if current else "STALE"
                obs = row["observations"]
                detail = {"domain": domain, "resource": row["resource"], "state": state, "at": row["observed_at"],
                          "metrics": obs.get("metrics", {}) if current else {},
                          "unavailable": obs.get("unavailable", {}) if current else {},
                          "reason": None if current else "Last reading is outside the freshness window."}
                if domain == "NET" and current:
                    network = obs.get("details", {})
                    detail["network"] = {key: network[key] for key in
                                         ("addresses", "routes", "probe", "internet_probes") if key in network}
                details.append(detail)
        if availability == "Unreachable":
            health = "CRITICAL"
        elif not online:
            health = "UNKNOWN"
        else:
            known = [state for domain, state in states.items()
                     if domain not in OPTIONAL or state not in {"UNKNOWN", "INITIALIZING"}]
            if "CPU" not in states:
                known.append("UNKNOWN")
            health = max(known, key=ORDER.get, default="UNKNOWN")
        cpu_values = cpu["observations"].get("metrics", {}) if online else {}
        filesystems = (cpu["observations"].get("details", {}).get("filesystems") or {}) if online else {}
        disk_sample = filesystems.get("sampled_at")
        if disk_sample and not fresh({"observed_at": disk_sample}, max(stale_after, 95)):
            filesystems = {"reason": "Filesystem sample is stale.", "sampled_at": disk_sample, "mounts": []}
        mounts = filesystems.get("mounts", [])
        busiest = max((row for row in mounts if row.get("used_pct") is not None),
                      key=lambda row: row["used_pct"], default=None)
        ram = next((row["observations"].get("metrics", {}) for row in rows
                    if row["channel"] == "component_metrics" and row["domain"] == "RAM"
                    and fresh(row, stale_after)), {})
        gpu = [row for row in rows if row["channel"] == "component_metrics" and row["domain"] == "GPU"
               and fresh(row, stale_after)]
        absent = any(row["event_type"] == "component_not_exposed" and row["result"].get("domain") == "GPU"
                     for row in rows)
        smps_state = states.get("PSU")
        if smps_state == "HEALTHY":
            smps = "OK"
        elif smps_state in {"WARNING", "CRITICAL", "RECOVERY"}:
            smps = smps_state
        else:
            smps = "Power available" if availability == "Online" else "Unknown"
        servers.append({
            "id": server_id, "name": data["aliases"].get(server_id, name), "reported_name": name,
            "group": (cpu or latest or {}).get("server_group", "Unassigned"),
            "availability": availability, "last_seen": cpu["observed_at"] if cpu else None,
            "cpu": cpu_values.get("utilization_pct"), "temperature": cpu_values.get("temperature_c"),
            "ram_available": ram.get("memory_available_pct"), "gpu": "Yes" if gpu else
                "No" if absent and online else "Unknown",
            "network": states.get("NET"), "health": health,
            "storage": {"sampled_at": filesystems.get("sampled_at"), "mounts": mounts, "busiest": busiest,
                        "reason": filesystems.get("reason") or (
                            "No filesystem readings from this agent yet." if online and not mounts else
                            "Server readings are not current." if not online else None)},
            "smps": smps, "states": states, "details": details,
        })
    names = {server["id"]: server["name"] for server in servers}
    incidents = []
    for row in data["incidents"]:
        identity = row["observations"]
        server_id = identity.get("target_server_id") or row["server_id"]
        incidents.append({"at": row["observed_at"], "server": names.get(server_id, row["server_name"]),
                          "severity": row["severity"], "domain": row["domain"],
                          "rule": row["result"].get("rule_id"), "event": row["event_type"],
                          "resource": row["resource"] or identity.get("name"),
                          "detail": row["result"].get("explanation")})
    return {"servers": servers, "incidents": incidents, "as_of": now.isoformat()}
