"""Require uninterrupted evidence before declaring a verified recovery."""


class VerificationAgent:
    def __init__(self, recovery_rule):
        self.rule = recovery_rule
        self.since = None
        self.incident_rules = set()

    def observe(self, results, data, now, recovering):
        self.incident_rules.update(item.rule_id for item in results if item.active)
        blocked = [
            result.rule_id for result in results
            if result.active or result.matched is True
            or (result.rule_id in self.incident_rules and (
               result.cleared is not True or any(value is None for value in result.evidence.values())
           ))
        ]
        stable = recovering and data["valid"] and not blocked
        if stable and self.since is None:
            self.since = now
        elif not stable:
            self.since = None
        elapsed = now - self.since if self.since is not None else 0.0
        complete = stable and elapsed >= self.rule.duration_seconds
        event = {
            "rule_id": self.rule.id, "stable_seconds": elapsed,
            "required_seconds": self.rule.duration_seconds, "blocked_by": blocked,
            "valid_observation": data["valid"], "complete": complete,
        }
        if complete:
            self.incident_rules.clear()
            self.since = None
        return event
