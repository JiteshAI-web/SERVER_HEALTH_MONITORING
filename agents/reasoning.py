"""Evaluate configured rules and monitor observation continuity."""
import math

from rules.engine import RuleTracker


class ReasoningAgent:
    def __init__(self, knowledge, settings):
        self.knowledge = knowledge
        self.interval = settings.monitor_interval_seconds
        self.stale_after = self.interval * settings.stale_interval_factor
        self.trackers = [RuleTracker(rule) for rule in knowledge.rules]
        self.previous = None
        self.missing_intervals = 0

    def observe(self, values, now, stale=False):
        elapsed = now - self.previous if self.previous is not None else self.interval
        self.previous = now
        gap = elapsed > self.stale_after
        missing = [key for key in self.knowledge.data_failure.required_metrics if values.get(key) is None]
        missed = max(1, math.floor(elapsed / self.interval) - 1) if gap else 0
        if missing or stale:
            self.missing_intervals += missed + 1
        elif gap:
            self.missing_intervals += missed
        else:
            self.missing_intervals = 0
        valid = not (missing or stale or gap)
        # Stale readings cannot activate or clear rules. An immediate rule can
        # still use fresh evidence when an unrelated required metric is missing.
        results = [tracker.update({} if stale else values, now, valid) for tracker in self.trackers]
        return results, {
            "rule_id": self.knowledge.data_failure.id,
            "missing_metrics": missing,
            "stale": stale or gap,
            "missing_intervals": self.missing_intervals,
            "active": self.missing_intervals >= self.knowledge.data_failure.intervals,
            "valid": valid,
        }
