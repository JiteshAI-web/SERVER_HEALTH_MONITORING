"""Structured observations and event delivery for monitored resources."""
from agents.notification import STATE_ICONS
from agents.resource import ResourceHealth


class ResourceMonitor:
    def __init__(self, resource, knowledge, settings, logs, notifier, *, prefix="component", alert_titles=None,
                 suppress_alerts=False):
        self.resource = resource
        self.prefix = prefix
        self.alert_titles = alert_titles or {}
        self.suppress_alerts = suppress_alerts
        self.health = ResourceHealth(knowledge, settings)
        self.settings = settings
        self.logs = logs
        self.notifier = notifier
        self.ever_readable = False
        self.current_incidents = []

    def observe(self, observation, now):
        _, data, previous, state, active, recovery, activated, new_data_failure = self.health.assess(observation, now)
        domain, resource = self.resource.domain, self.resource.name
        identity = {"domain": domain, "resource": resource}
        incidents = []
        for result in active:
            rule = self.health.maintenance.rules.get(result.rule_id)
            incidents.append({
                "domain": domain,
                "resource": resource,
                "rule_id": result.rule_id,
                "severity": result.severity,
                "explanation": rule.explanation if rule else result.rule_id,
                "action": rule.action if rule else "",
                "duration_seconds": result.duration_seconds,
            })
        if data["active"]:
            missing_detail = "; ".join(observation.unavailable.get(metric, "required reading missing")
                                       for metric in data["missing_metrics"]) or "Readings delayed."
            incidents.append({
                "domain": domain,
                "resource": resource,
                "rule_id": data["rule_id"],
                "severity": "UNKNOWN",
                "explanation": missing_detail,
                "action": "Check sensor permissions, kernel interfaces and collection intervals.",
                "duration_seconds": 0,
            })
        self.current_incidents = incidents
        self.logs.emit(f"{self.prefix}_metrics", f"{self.prefix}_observation", {"valid": data["valid"]},
                       observations={**identity, **observation.model_dump(mode="json")},
                       timestamp=observation.timestamp)
        self.logs.emit(f"{self.prefix}_decisions", f"{self.prefix}_state", {
            "previous": previous, "state": state, "active_rules": [item.rule_id for item in active],
            "data_failure": data, "recovery": recovery,
        }, observations=identity, timestamp=observation.timestamp)
        for result in active:
            downgrade = previous == "CRITICAL" and state == "WARNING" and result is active[0]
            if not (result.rule_id in activated or downgrade):
                continue
            plan = self.health.maintenance.plan(result, observation)
            evidence = {**identity, **plan["supporting_observations"]}
            if result.rule_id in activated:
                self.logs.emit(f"{self.prefix}_incidents", f"{self.prefix}_incident_opened", plan, severity=result.severity,
                               observations=evidence, timestamp=observation.timestamp)
            if result.severity == active[0].severity:
                metrics = ", ".join(f"{name}={value}" for name, value in result.evidence.items()
                                    if value is not None)
                self.alert(result.severity, result.rule_id, state, observation.timestamp, evidence,
                           f"{plan['explanation']}\nEvidence: {metrics}\nAction: {plan['recommended_action']}",
                           phase="downgrade" if downgrade else "activation")
        self.ever_readable |= data["valid"]
        if new_data_failure:
            detail = "; ".join(observation.unavailable.get(metric, "required reading missing")
                               for metric in data["missing_metrics"]) or "Readings delayed."
            self.logs.emit(f"{self.prefix}_incidents", f"{self.prefix}_data_unavailable", data, severity="UNKNOWN",
                           observations=identity, timestamp=observation.timestamp)
            if domain in {"RAM", "NET", "FS", "DB", "APP"} or self.ever_readable or (domain == "PSU" and self.settings.psu_required):
                self.alert("DATA UNAVAILABLE", data["rule_id"], state, observation.timestamp, identity,
                           detail, severity="UNKNOWN")
        if previous == "RECOVERY" and state == "HEALTHY":
            self.logs.emit(f"{self.prefix}_incidents", f"{self.prefix}_recovery_verified", recovery,
                           observations=identity, timestamp=observation.timestamp)
            self.alert("RECOVERY VERIFIED", recovery["rule_id"], state, observation.timestamp, identity,
                       f"Stable for {recovery['stable_seconds']:g} seconds.")
        return state

    def alert(self, title, rule_id, state, timestamp, evidence, detail, severity=None, *, phase="activation"):
        if self.suppress_alerts:
            return
        domain, resource = self.resource.domain, self.resource.name
        label = {"NET": "NETWORK", "FS": "FILESYSTEM"}.get(domain, domain)
        heading = self.alert_titles.get(title, f"{label} HEALTH {title}")
        message = (
            f"{heading}\n\nServer: {self.settings.server_name} ({self.settings.server_group})\n"
            f"Server ID: {self.settings.server_id}\nResource: {resource}\n"
            f"State: {state} {STATE_ICONS.get(state, '')}\nRule: {rule_id}\n\n{detail}\n"
            f"Timestamp: {self.settings.report_time(timestamp).isoformat()}"
        )
        if severity is None and title in {"WARNING", "CRITICAL"}:
            severity = title
        key = f"{domain}:{resource}:downgrade:{rule_id}" if phase == "downgrade" else f"{domain}:{resource}:{rule_id}"
        self.notifier.submit(key, message[:2000], severity, evidence)

