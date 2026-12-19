"""Network resources evaluated by the shared health and alert coordinator."""
import ipaddress
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic

import yaml
from pydantic import Field, field_validator, model_validator

from agents.notification import NotificationAgent, STATE_ICONS
from agents.outbox import InternetOutbox
from agents.resource import validate_domain_rules
from collectors.components import Resource
from collectors import network as signals
from agents.resource_monitor import ResourceMonitor
from models import Observation
from rules.schema import Rule, StrictModel, load_rules
from typing import Literal

CHANNELS = ("network_metrics", "network_decisions", "network_incidents", "notifications")
NET_SYS = Path("/sys/class/net")


class Target(StrictModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9][A-Za-z0-9_. -]*$")
    role: Literal["router", "switch", "firewall", "lan", "internet"]
    address: ipaddress.IPv4Address | ipaddress.IPv6Address
    method: Literal["tcp", "icmp"] = "icmp"
    port: int | None = Field(None, ge=1, le=65535)

    @model_validator(mode="after")
    def validate_method(self):
        if (self.method == "tcp") != (self.port is not None):
            raise ValueError("Specify a port for TCP probes only")
        if self.address.is_unspecified or self.address.is_multicast:
            raise ValueError("Use a specific unicast endpoint")
        return self


class NetworkConfig(StrictModel):
    interval_seconds: float = Field(5, ge=1)
    probe_timeout_seconds: float = Field(2, ge=0.5, le=5)
    interfaces: list[str] = Field(default_factory=list, max_length=32)
    dhcp_interfaces: list[str] = Field(default_factory=list, max_length=32)
    require_default_route: bool = False
    check_local_firewall: bool = False
    targets: list[Target] = Field(default_factory=list, max_length=32)
    internet_targets: list[Target] = Field(default_factory=lambda: [
        Target(name="Cloudflare", role="internet", address="1.1.1.1", method="tcp", port=443),
        Target(name="Google DNS", role="internet", address="8.8.8.8", method="tcp", port=53),
    ], max_length=8)


    @field_validator("interfaces", "dhcp_interfaces")
    @classmethod
    def interface_names(cls, entries):
        if len(entries) != len(set(entries)) or any(not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", name)
                                                     or name in {".", "..", "lo"} for name in entries):
            raise ValueError("Use unique Linux interface names other than loopback")
        return entries

    @model_validator(mode="after")
    def unique_target_names(self):
        if len({target.name.casefold() for target in self.targets}) != len(self.targets):
            raise ValueError("Target names must be unique")
        if any(target.role == "internet" for target in self.targets):
            raise ValueError("Configure public checks under internet_targets")
        if self.internet_targets and (len({target.address for target in self.internet_targets}) < 2
                                      or any(target.role != "internet" for target in self.internet_targets)):
            raise ValueError("Internet monitoring requires two distinct Internet addresses")
        return self


# Older installed inventories and rule files are preserved on upgrades.
# The YAML definition overrides this compatibility default whenever present.
INTERNET_RULE = Rule.model_validate({
    "id": "NET-013", "severity": "CRITICAL", "priority": 100, "duration_seconds": 15,
    "when": {"metric": "internet_reachable", "op": "eq", "value": 0},
    "clear_when": {"metric": "internet_reachable", "op": "eq", "value": 1},
    "explanation": "All configured Internet connectivity probes failed continuously.",
    "action": "Check the default gateway, upstream firewall and Internet provider.",
})


def load_config(path, rules_path):
    config = NetworkConfig.model_validate(yaml.safe_load(path.read_text()))
    knowledge = load_rules(rules_path)
    if config.internet_targets and all(rule.id != INTERNET_RULE.id for rule in knowledge.rules):
        knowledge = knowledge.model_copy(update={"rules": [*knowledge.rules, INTERNET_RULE]})
    validate_domain_rules(knowledge, "NET", signals.METRICS)
    return config, knowledge


def internet_reading(probes):
    statuses = [entry["reachable"] for entry in probes]
    reachable = 1 if 1 in statuses else 0 if statuses and all(value == 0 for value in statuses) else None
    return {"telemetry": 1 if reachable is not None else None, "internet_reachable": reachable}


def format_network_report(settings, summaries, timestamp):
    header = (f"🌐 NETWORK HEALTH REPORT\n\nServer: {settings.server_name} ({settings.server_group})\n"
              f"Host: {socket.gethostname()}\nServer ID: {settings.server_id}\n\n")
    for row in summaries:
        icon = STATE_ICONS.get(row["state"], "")
        line = f"{icon} {row['name']} — {row['state']}\n{row['summary']}\n\n"
        if len(header) + len(line) > 1850:
            header += "More resources are listed in the network logs.\n\n"
            break
        header += line
    return header + f"Checked: {settings.report_time(timestamp):%d %b %Y · %I:%M:%S %p %Z}"


def display(metrics, details):
    if "internet_probes" in details:
        status = {1: "Reachable", 0: "All configured probes failed"}.get(
            metrics["internet_reachable"], "Internet probe status unavailable")
        counts = sum(item["reachable"] == 1 for item in details["internet_probes"])
        return f"{status} | {counts}/{len(details['internet_probes'])} probes reached"
    if "probe" in details:
        value = metrics["network_reachable"]
        state = {1: "Reachable", 0: "Unreachable"}.get(value, "Probe unavailable")
        latency = f" | {metrics['latency_ms']:.1f} ms" if metrics["latency_ms"] is not None else ""
        return state + latency + f" | {details['probe']}"
    if "routes" in details:
        routes = details["routes"]
        gateways = ", ".join(f"{row['gateway']} via {row['interface']}" for row in routes or [])
        route = gateways or ("none" if routes is not None else "unavailable")
        resolver = ", ".join(details["dns_servers"]) or "unavailable"
        firewall = {True: "input hook present", False: "no input hook"}.get(
            metrics.get("firewall_input_hook"),
            "reading unavailable" if details.get("firewall_enabled") else "check disabled",
        )
        return f"Gateway: {route} | DNS: {resolver} | Firewall: {firewall}"
    addresses = details["addresses"]
    address = ", ".join(item["address"] for item in addresses or []) or (
        "unavailable" if addresses is None else "none")
    link = {1: "up", 0: "down"}.get(metrics["link_up"], "unknown")
    lease = details["dhcp"]
    dhcp = f" | DHCP address: {lease.get('address', 'unavailable')}" if details["dhcp_expected"] else ""
    return f"Link: {link} | IP: {address}{dhcp}"


def run(config, knowledge, settings, logs, stop, samples=None, *, startup_snapshot=None, live_state=None):
    notifier = NotificationAgent(settings, logs, simulate=False)
    internet_delivery = InternetOutbox(settings, logs) if config.internet_targets else None
    collector = signals.InterfaceCollector()
    routes = signals.read_default_routes()
    candidates = sorted({row["interface"] for row in routes or []})
    if not candidates:
        # Without a detectable default route, avoid alarming on disconnected
        # spare adapters. Operators can explicitly monitor any of them.
        candidates = sorted(path.name for path in NET_SYS.glob("*")
                            if not re.fullmatch(r"lo|vnet\d+|veth.*|tap\d+", path.name)
                            and signals.integer(path / "carrier") == 1)
    interfaces = list(dict.fromkeys([*(config.interfaces or candidates[:32]), *config.dhcp_interfaces]))
    suppress = bool(live_state is not None and settings.telegram_unified_reports)
    def monitor(name, required=(), excluded_metrics=(), *, delivery=notifier, titles=None):
        data_rule = knowledge.data_failure
        domain_rules = knowledge.model_copy(update={"rules": [
            rule for rule in knowledge.rules if not rule.when.metrics().intersection(excluded_metrics)
        ], "data_failure": data_rule.model_copy(update={
            "required_metrics": list(dict.fromkeys([*data_rule.required_metrics, *required])),
        })})
        return ResourceMonitor(Resource("NET", name), domain_rules, settings, logs, delivery,
                               prefix="network", alert_titles=titles, suppress_alerts=suppress)

    local = monitor("host", (["default_route_present"] if config.require_default_route else [])
                    + (["firewall_input_hook"] if config.check_local_firewall else []),
                    excluded_metrics=[] if config.require_default_route else ["default_route_present"])
    links = {name: monitor(f"LAN {name}", ["dhcp_lease"] if name in config.dhcp_interfaces else [],
                           excluded_metrics=[] if name in config.dhcp_interfaces else ["has_ip_address", "dhcp_lease"])
             for name in interfaces}
    targets = [(target, monitor(f"{target.role} {target.name}")) for target in config.targets]
    internet = (monitor("Internet", delivery=internet_delivery,
                        titles={"CRITICAL": "🔴 INTERNET DOWN", "RECOVERY VERIFIED": "🟢 INTERNET RESTORED",
                                "DATA UNAVAILABLE": "⚪ INTERNET CHECK UNAVAILABLE"})
                if config.internet_targets else None)
    count = 0
    try:
        with ThreadPoolExecutor(max_workers=max(1, len(targets) + len(config.internet_targets))) as workers:
            while not stop.is_set() and (samples is None or count < samples):
                started = monotonic()
                action = [(target, check, workers.submit(signals.probe, target, config.probe_timeout_seconds))
                          for target, check in targets]
                internet_tasks = [(target, workers.submit(signals.probe, target, config.probe_timeout_seconds))
                                  for target in config.internet_targets]
                routes = signals.read_default_routes()
                host = {"telemetry": 1 if routes is not None else None,
                        "default_route_present": int(bool(routes)) if routes is not None else None,
                        "firewall_input_hook": signals.firewall_input_hook() if config.check_local_firewall else None}
                rows = [(local, host, {"routes": routes, "dns_servers": signals.read_resolver(),
                                           "firewall_enabled": config.check_local_firewall})]
                for name, check in links.items():
                    wants_dhcp = name in config.dhcp_interfaces
                    metrics, details = collector.read(name, monotonic(), settings.stale_interval_factor *
                                                      config.interval_seconds, wants_dhcp)
                    if wants_dhcp and metrics["has_ip_address"] == 0 and metrics["dhcp_lease"] is None:
                        metrics["dhcp_lease"] = 0
                    details["dhcp_expected"] = wants_dhcp
                    rows.append((check, metrics, details))
                for target, check, task in action:
                    reachable, latency, reason = task.result()
                    rows.append((check, {"telemetry": 1 if reachable is not None else None,
                                         "network_reachable": reachable, "latency_ms": latency},
                                 {"probe": reason, "target": target.model_dump(mode="json")}))
                if internet is not None:
                    probes = []
                    for target, task in internet_tasks:
                        reachable, latency, reason = task.result()
                        probes.append({"target": target.model_dump(mode="json"), "reachable": reachable,
                                       "latency_ms": latency, "reason": reason})
                    rows.insert(0, (internet, internet_reading(probes), {"internet_probes": probes}))
                summaries = []
                for check, metrics, details in rows:
                    stamp = datetime.now(timezone.utc)
                    observation = Observation(timestamp=stamp, metrics=metrics, details=details)
                    state = check.observe(observation, monotonic())
                    if check is internet and state in {"INITIALIZING", "HEALTHY"} and metrics["internet_reachable"] == 0:
                        state = "CHECKING"
                    elif state == "INITIALIZING":
                        state = "UNKNOWN"
                    summary = display(metrics, details)
                    print(f"{stamp.isoformat()} NETWORK {check.resource.name} {state} | {summary}", flush=True)
                    summaries.append({"domain": "NET", "name": check.resource.name, "state": state,
                                      "summary": summary, "metrics": metrics, "details": details})
                if live_state is not None:
                    net_monitors = [internet, local, *links.values(), *(check for _, check in targets)]
                    net_incidents = [inc for item in net_monitors if item is not None
                                     for inc in getattr(item, "current_incidents", ())]
                    live_state.update_domain("network", summaries, active_incidents=net_incidents)
                if count == 0 and startup_snapshot is not None:
                    startup_snapshot.set_result(summaries)
                elif count == 0:
                    stamp = datetime.now(timezone.utc)
                    notifier.submit("network:startup", format_network_report(settings, summaries, stamp),
                                    None, {"domain": "NET", "network": summaries})
                logs.prune()
                count += 1
                if samples is None or count < samples:
                    stop.wait(max(0, config.interval_seconds - (monotonic() - started)))
    finally:
        notifier.close()
        if internet_delivery is not None:
            internet_delivery.close()


def main():
    import argparse
    import signal
    import sys
    from threading import Event

    from pydantic import ValidationError

    from models import ROOT, identify, load_settings
    from utils.cli import positive_integer
    from utils.logger import EventLogs

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config/network.yaml")
    parser.add_argument("--rules", type=Path, default=ROOT / "config/network_rules.yaml")
    parser.add_argument("--settings", type=Path, default=ROOT / "config/settings.yaml")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--logs-dir", type=Path, default=ROOT / "logs/network")
    parser.add_argument("--samples", type=positive_integer)
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--no-database", action="store_true")
    args = parser.parse_args()
    stop = Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    logs = None
    try:
        config, knowledge = load_config(args.config, args.rules)
        settings = load_settings(args.settings, args.env_file, args.no_telegram, args.no_database)
        settings.monitor_interval_seconds = config.interval_seconds
        args.logs_dir.mkdir(parents=True, exist_ok=True)
        identity_dir = args.logs_dir.parent if args.logs_dir == ROOT / "logs/network" else args.logs_dir
        identify(settings, identity_dir)
        logs = EventLogs(args.logs_dir, settings, channels=CHANNELS)
        run(config, knowledge, settings, logs, stop, args.samples)
    except (ValidationError, yaml.YAMLError):
        print("Invalid network configuration.", file=sys.stderr)
        return 2
    except (OSError, ValueError, RuntimeError) as error:
        print(f"Network monitoring failed: {error}", file=sys.stderr)
        return 2
    finally:
        if logs is not None:
            logs.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
