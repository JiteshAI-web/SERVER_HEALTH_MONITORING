"""Deterministic simulation data. Used exclusively by --mode simulation."""
from datetime import datetime, timedelta

from models import Observation


SCENARIOS = (
    ("normal", 15, 23, 48, 0.4),
    ("initial_data_gap", 20, None, None, None),
    ("healthy_after_gap", 140, 23, 48, 0.4),
    ("sustained_overload", 70, 88, 53, 0.8),
    ("early_thermal_risk", 45, 53, 70, 0.6),
    ("thermal_warning", 40, 58, 77, 0.8),
    ("critical", 125, 97, 88, 1.7),
    ("missing_data", 20, None, None, None),
    ("stable_recovery", 140, 25, 48, 0.4),
)


def observations(start, interval):
    elapsed = 0.0
    for phase, duration, utilization, temperature, load in SCENARIOS:
        steps = max(1, int(duration / interval))
        for index in range(steps):
            heat = temperature + index * 0.4 if phase == "early_thermal_risk" else temperature
            yield elapsed, Observation(
                timestamp=start + timedelta(seconds=elapsed),
                metrics={
                    "utilization_pct": utilization, "temperature_c": heat, "normalized_load": load,
                    "iowait_pct": 2.0, "steal_pct": 0.0, "frequency_current_mhz": 3300.0,
                    "frequency_max_mhz": 4500.0,
                },
                unavailable={key: "simulated missing source" for key, value in (
                    ("utilization_pct", utilization), ("temperature_c", heat), ("normalized_load", load),
                ) if value is None},
                details={"simulation_phase": phase, "boot_id": "simulation", "top_processes": []},
            )
            elapsed += interval
