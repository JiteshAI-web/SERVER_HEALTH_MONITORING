"""Bounded historical memory and reset-aware, per-source counter deltas."""
from collections import deque
from statistics import mean

COUNTERS = {
    "context_switches": "context_switches_per_sec",
    "interrupts": "interrupts_per_sec",
    "thermal_throttle": "thermal_throttle_delta",
    "hardware_corrected": "hardware_corrected_delta",
    "hardware_uncorrected": "hardware_uncorrected_delta",
}


def counter_delta(before, after):
    if not before or not after or before.keys() != after.keys():
        return None
    differences = [value - before[key] for key, value in after.items()]
    return sum(differences) if all(value >= 0 for value in differences) else None


class AnalysisAgent:
    def __init__(self, settings, restored=()):
        self.settings = settings
        self.history = deque(restored, maxlen=settings.history_samples)
        self.previous = None
        self.thermal_points = deque(maxlen=settings.history_samples)

    def observe(self, observation, now, stale_after):
        values = dict(observation.metrics)
        previous = self.previous
        elapsed = now - previous[0] if previous else 0
        continuous = (
            0 < elapsed <= stale_after and previous[1].details.get("boot_id") == observation.details.get("boot_id")
        )
        prior_counters = previous[1].details.get("counters", {}) if continuous else {}
        current_counters = observation.details.get("counters", {})
        unavailable = dict(observation.unavailable)
        for name, metric in COUNTERS.items():
            delta = counter_delta(prior_counters.get(name), current_counters.get(name))
            values[metric] = delta / elapsed if delta is not None and metric.endswith("_per_sec") else delta
            if delta is None:
                unavailable[metric] = "counter unavailable, baseline missing, source changed or counter reset"
        self.previous = now, observation
        self.history.append(observation)

        for key, prefix in (("utilization_pct", "utilization"), ("temperature_c", "temperature")):
            for window, label in ((self.settings.rolling_seconds, "rolling"),
                                  (self.settings.baseline_seconds, "baseline")):
                points = self.points(observation, key, window, include_current=label == "rolling")
                values[f"{prefix}_{label}_mean"] = mean(value for _, value in points) if points else None

        temperature = observation.metrics.get("temperature_c")
        if not continuous or temperature is None:
            self.thermal_points.clear()
        if temperature is not None:
            self.thermal_points.append((now, temperature))
        while self.thermal_points and now - self.thermal_points[0][0] > self.settings.rolling_seconds:
            self.thermal_points.popleft()
        values["temperature_trend_c_per_min"] = None
        if len(self.thermal_points) >= 3:
            first_time, first_value = self.thermal_points[0]
            if now > first_time:
                values["temperature_trend_c_per_min"] = (temperature - first_value) * 60 / (now - first_time)
        current, maximum = values.get("frequency_current_mhz"), values.get("frequency_max_mhz")
        values["frequency_pct_of_max"] = 100 * current / maximum if current is not None and maximum else None
        for name, value in values.items():
            if value is None:
                unavailable.setdefault(name, "input or sufficient history unavailable")
        return values, unavailable

    def points(self, observation, key, seconds, include_current):
        points = []
        for item in reversed(self.history):
            if item is observation and not include_current:
                continue
            age = (observation.timestamp - item.timestamp).total_seconds()
            if age > seconds:
                break
            value = item.metrics.get(key)
            if age >= 0 and value is not None:
                points.append((item.timestamp, value))
        return list(reversed(points))
