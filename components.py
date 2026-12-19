"""Scheduler and logging for RAM, GPU and power-supply resource adapters."""
from datetime import datetime, timezone
from time import monotonic

import yaml

from agents.notification import NotificationAgent
from agents.resource import validate_domain_rules
from agents.resource_monitor import ResourceMonitor as ComponentMonitor
from collectors import psu_ipmi
from collectors.components import ComponentCollector, METRICS, Resource, discover
from models import Observation
from rules.schema import KnowledgeBase

CHANNELS = ("component_metrics", "component_decisions", "component_incidents", "notifications")


def load_component_rules(path):
    data = yaml.safe_load(path.read_text())
    if not isinstance(data, dict) or data.keys() != METRICS.keys():
        raise ValueError("Component rules must define RAM, GPU and PSU")
    knowledge = {domain: KnowledgeBase.model_validate(raw) for domain, raw in data.items()}
    for domain, rules in knowledge.items():
        validate_domain_rules(rules, domain, METRICS[domain])
    return knowledge


def describe(domain, values):
    fields = {
        "RAM": (("Available RAM", "memory_available_pct", "%"), ("Swap used", "swap_used_pct", "%")),
        "GPU": (("Temperature", "gpu_temperature_c", "°C"), ("Utilization", "gpu_utilization_pct", "%"),
                ("VRAM used", "vram_used_pct", "%")),
        "PSU": (("Critical alarm", "critical_alarm", ""), ("Alarm", "warning_alarm", ""),
                ("Temperature", "psu_temperature_c", "°C"), ("Power channel 1", "psu_power_w", " W")),
    }
    return "  |  ".join(f"{label}: {values[key]:.1f}{unit}" if values.get(key) is not None
                      else f"{label}: unavailable" for label, key, unit in fields[domain])



def run(knowledge, settings, logs, stop, snapshot, *, live_state=None):
    collector = ComponentCollector()
    notifier = NotificationAgent(settings, logs, simulate=False)
    names = tuple(name.strip() for name in settings.psu_hwmon_names.split(",") if name.strip())
    resources = list(discover(psu_names=names))
    if settings.psu_source == "ipmi":
        resources = [resource for resource in resources if resource.domain != "PSU"]
        resources.append(Resource("PSU", "local-bmc"))
    elif not any(resource.domain == "PSU" for resource in resources):
        if settings.psu_source == "auto" and psu_ipmi.available():
            resources.append(Resource("PSU", "local-bmc"))
        elif settings.psu_required:
            resources.append(Resource("PSU", "hardware"))
    suppress = bool(live_state is not None and settings.telegram_unified_reports)
    monitors = [ComponentMonitor(resource, knowledge[resource.domain], settings, logs, notifier,
                                 suppress_alerts=suppress)
                for resource in resources]
    try:
        while not stop.is_set():
            start = monotonic()
            readings = []
            for monitor in monitors:
                resource = monitor.resource
                try:
                    metrics, reasons = collector.read(resource)
                except (ValueError, OSError) as error:
                    metrics = dict.fromkeys(METRICS[resource.domain])
                    reasons = dict.fromkeys(metrics, f"collection failed ({type(error).__name__})")
                stamp = datetime.now(timezone.utc)
                observation = Observation(timestamp=stamp, metrics=metrics, unavailable=reasons)
                state = monitor.observe(observation, monotonic())
                status = "UNKNOWN" if state == "INITIALIZING" else state
                summary = describe(resource.domain, metrics)
                if status == "UNKNOWN" and resource.domain == "PSU":
                    reason = reasons.get("telemetry")
                    if reason:
                        summary += f"\nReason: {reason}."
                print(f"{stamp.isoformat()} {resource.domain} {resource.name} {status} | {summary}", flush=True)
                readings.append({"domain": resource.domain, "name": resource.name, "state": status,
                                 "summary": summary, "metrics": metrics})
            if not snapshot.done():
                for domain in ("GPU", "PSU"):
                    if not any(resource.domain == domain for resource in resources):
                        summary = ("No PSU alarm interface exposed by Linux hwmon or a local BMC." if domain == "PSU"
                                   else "No supported GPU sensor exposed to this system.")
                        readings.append({"domain": domain, "name": "hardware", "state": "UNKNOWN", "summary": summary})
                        print(f"{domain} UNKNOWN | {summary}", flush=True)
                        logs.emit("component_decisions", "component_not_exposed",
                                  {"domain": domain, "state": "UNKNOWN", "reason": summary})
                snapshot.set_result(readings)
            if live_state is not None:
                incidents = [inc for monitor in monitors for inc in getattr(monitor, "current_incidents", ())]
                live_state.update_domain("components", readings, active_incidents=incidents)
            logs.prune()
            stop.wait(max(0, settings.monitor_interval_seconds - (monotonic() - start)))
    finally:
        notifier.close()
