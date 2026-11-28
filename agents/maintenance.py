"""Turn each rule activation into an advisory maintenance recommendation."""


class MaintenanceAgent:
    def __init__(self, knowledge):
        self.rules = {rule.id: rule for rule in knowledge.rules}

    def plan(self, activation, observation):
        rule = self.rules[activation.rule_id]
        evidence = dict(activation.evidence)
        if "utilization_pct" in evidence:
            evidence["top_processes"] = observation.details.get("top_processes", [])
        return {
            "rule_id": rule.id, "severity": rule.severity, "timestamp": observation.timestamp.isoformat(),
            "duration_seconds": activation.duration_seconds, "supporting_observations": evidence,
            "explanation": rule.explanation, "recommended_action": rule.action,
        }
