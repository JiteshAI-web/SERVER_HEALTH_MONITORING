"""Three-valued comparisons and stateful duration and hysteresis tracking."""
import operator
from dataclasses import dataclass

from rules.schema import Rule

OPS = {"gt": operator.gt, "ge": operator.ge, "lt": operator.lt, "le": operator.le,
       "eq": operator.eq, "ne": operator.ne}


def evaluate(condition, values):
    if condition.metric is not None:
        value = values.get(condition.metric)
        return None if value is None else OPS[condition.op](value, condition.value)
    outcomes = [evaluate(child, values) for child in (condition.all or condition.any)]
    if condition.all is not None:
        return False if False in outcomes else None if None in outcomes else True
    return True if True in outcomes else None if None in outcomes else False


@dataclass
class RuleResult:
    rule_id: str
    severity: str
    priority: int
    matched: bool | None
    cleared: bool | None
    active: bool
    activated: bool
    duration_seconds: float
    evidence: dict


@dataclass
class RuleTracker:
    rule: Rule
    since: float | None = None
    active: bool = False

    def update(self, values, now, continuity):
        matched = evaluate(self.rule.when, values)
        cleared = evaluate(self.rule.clear_when, values)
        metrics = self.rule.when.metrics() | self.rule.clear_when.metrics()
        evidence = {name: values.get(name) for name in sorted(metrics)}
        if cleared is True and any(values.get(name) is None for name in self.rule.clear_when.metrics()):
            cleared = None
        previously_active = self.active
        if not continuity or matched is not True:
            self.since = None
        if matched is True and (continuity or self.rule.duration_seconds == 0):
            if self.since is None:
                self.since = now
            if now - self.since >= self.rule.duration_seconds:
                self.active = True
        elif cleared is True and matched is False:
            self.active = False
        duration = now - self.since if self.since is not None else 0.0
        return RuleResult(self.rule.id, self.rule.severity, self.rule.priority, matched, cleared, self.active,
                          self.active and not previously_active, duration,
                          evidence)
