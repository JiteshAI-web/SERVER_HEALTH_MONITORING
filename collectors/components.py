"""Read-only RAM, graphics and PMBus power-supply collectors for Linux."""
from dataclasses import dataclass
from pathlib import Path
import re

import psutil

from agents.analysis import counter_delta
from collectors.hardware import counters
from collectors import psu_ipmi
from collectors.thermal import millidegrees, read

SYS = Path("/sys")
PSU_DRIVERS = {"bel-pfe", "dps920ab", "pfe", "q54sj108a2"}
METRICS = {
    "RAM": {"memory_available_pct", "memory_available_bytes", "memory_total_bytes", "swap_used_pct",
            "ecc_corrected_delta", "ecc_uncorrected_delta"},
    "GPU": {"telemetry", "gpu_temperature_c", "gpu_utilization_pct", "vram_used_pct"},
    "PSU": {"telemetry", "critical_alarm", "warning_alarm", "psu_temperature_c", "psu_power_w"},
}


@dataclass(frozen=True)
class Resource:
    domain: str
    name: str
    path: Path | None = None


def number(path):
    try:
        return int(read(path))
    except (ValueError, TypeError):
        return None


def discover(sys=SYS, psu_names=()):
    yield Resource("RAM", "system-memory")
    for card in sorted((sys / "class/drm").glob("card[0-9]*")):
        if not re.fullmatch(r"card\d+", card.name):
            continue
        device = card / "device"
        if number(device / "class") is None and not device.exists():
            continue
        yield Resource("GPU", card.name, device)
    accepted = PSU_DRIVERS | set(psu_names)
    for hwmon in sorted((sys / "class/hwmon").glob("hwmon*")):
        name = read(hwmon / "name")
        if name in accepted:
            yield Resource("PSU", f"{name}/{hwmon.name}", hwmon)


def temperatures(paths):
    readings = [millidegrees(path) for path in paths]
    return max((value for value in readings if value is not None and -40 <= value <= 160), default=None)


class MemoryCollector:
    def __init__(self):
        self.previous = {}

    def read(self):
        memory, swap = psutil.virtual_memory(), psutil.swap_memory()
        current = counters(include_thermal=False)
        values = {
            "memory_available_pct": 100 * memory.available / memory.total if memory.total else None,
            "memory_available_bytes": memory.available,
            "memory_total_bytes": memory.total,
            "swap_used_pct": swap.percent if swap.total else None,
        }
        reasons = {"swap_used_pct": "no swap configured"} if not swap.total else {}
        for severity in ("corrected", "uncorrected"):
            key = f"hardware_{severity}"
            metric = f"ecc_{severity}_delta"
            values[metric] = counter_delta(self.previous.get(key), current.get(key))
            if values[metric] is None:
                reasons[metric] = "EDAC counter unavailable, baseline missing or counter reset"
        self.previous = current
        return values, reasons


def graphics(path):
    busy = number(path / "gpu_busy_percent")
    used = number(path / "mem_info_vram_used")
    total = number(path / "mem_info_vram_total")
    return {
        "gpu_temperature_c": temperatures(path.glob("hwmon/hwmon*/temp*_input")),
        "gpu_utilization_pct": busy if busy is not None and 0 <= busy <= 100 else None,
        "vram_used_pct": (100 * used / total if used is not None and total and 0 <= used <= total else None),
    }


def power_supply(path, expected_alarms):
    def alarms(paths):
        readings = [number(entry) for entry in paths]
        if 1 in readings:
            return 1
        return 0 if readings and all(entry == 0 for entry in readings) else None

    critical_paths = set(path.glob("*_crit_alarm")) | set(path.glob("*_lcrit_alarm")) | set(path.glob("*_fault"))
    warning_paths = set(path.glob("*_alarm")) - critical_paths
    expected_alarms["critical"].update(critical_paths)
    expected_alarms["warning"].update(warning_paths)
    critical = alarms(expected_alarms["critical"])
    warning = alarms(expected_alarms["warning"])
    power = number(path / "power1_input")
    return {
        "critical_alarm": critical,
        "warning_alarm": warning,
        "telemetry": (1 if any(expected_alarms.values())
                      and (not expected_alarms["critical"] or critical is not None)
                      and (not expected_alarms["warning"] or warning is not None) else None),
        "psu_temperature_c": temperatures(path.glob("temp*_input")),
        "psu_power_w": power / 1_000_000 if power is not None and power >= 0 else None,
    }


class ComponentCollector:
    def __init__(self):
        self.memory = MemoryCollector()
        self.psu_alarms = {}
        self.local_bmc = psu_ipmi.LocalPowerSupplies()

    def read(self, resource):
        if resource.domain == "RAM":
            return self.memory.read()
        if resource.domain == "GPU":
            values = graphics(resource.path)
            values["telemetry"] = 1 if any(value is not None for value in values.values()) else None
            reason = "GPU driver did not expose a readable sensor"
        elif resource.name == "local-bmc" and resource.path is None:
            values = dict.fromkeys(METRICS["PSU"])
            health, reason = self.local_bmc.read()
            values.update(health)
        elif resource.path is None:
            values = dict.fromkeys(METRICS["PSU"])
            reason = "No supported PSU alarm interface on this system"
        else:
            alarms = self.psu_alarms.setdefault(resource, {"critical": set(), "warning": set()})
            values = power_supply(resource.path, alarms)
            reason = "PSU driver did not expose a readable sensor"
        unavailable = {key: reason for key, value in values.items() if value is None}
        if resource.domain == "PSU" and resource.path is not None and values["telemetry"] is None:
            unavailable["telemetry"] = "PSU alarm readings absent or incomplete"
        return values, unavailable
