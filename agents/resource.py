"""Reusable rule evaluation and recovery for one independently monitored resource."""
from agents.decision import DecisionAgent
from agents.maintenance import MaintenanceAgent
from agents.reasoning import ReasoningAgent
from agents.verification import VerificationAgent


class ResourceHealth:
    def __init__(self, knowledge, settings):
        self.reasoning = ReasoningAgent(knowledge, settings)
        self.decision = DecisionAgent(VerificationAgent(knowledge.recovery))
        self.maintenance = MaintenanceAgent(knowledge)
        self.data_alerted = False

    def assess(self, observation, now, stale=False):
        results, data = self.reasoning.observe(observation.metrics, now, stale)
        previous, state, active, recovery = self.decision.observe(results, data, now)
        activated = {result.rule_id for result in active if result.activated}
        new_data_failure = data["active"] and not self.data_alerted
        self.data_alerted = data["active"]
        return results, data, previous, state, active, recovery, activated, new_data_failure


def validate_domain_rules(knowledge, domain, metrics):
    ids = [*(rule.id for rule in knowledge.rules), knowledge.data_failure.id, knowledge.recovery.id]
    if any(not rule_id.startswith(domain + "-") for rule_id in ids):
        raise ValueError(f"Use {domain} rule IDs in this configuration")
    inputs = set(knowledge.data_failure.required_metrics)
    for rule in knowledge.rules:
        inputs.update(rule.when.metrics() | rule.clear_when.metrics())
    unknown = inputs.difference(metrics)
    if unknown:
        raise ValueError(f"Unknown {domain} metric(s): {', '.join(sorted(unknown))}")
