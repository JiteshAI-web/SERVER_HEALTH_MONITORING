"""Read CPU-backed hwmon devices, lm-sensors, and thermal zones."""
import json
import math
import shutil
import subprocess
from pathlib import Path

import psutil

CPU_CHIPS = ("coretemp", "k10temp", "zenpower", "k8temp", "cpu_thermal")
PACKAGE_LABELS = ("package", "tdie", "tctl", "physical id", "cpu temp")


def read(path):
    try:
        return path.read_text().strip()
    except OSError:
        return None


def millidegrees(path):
    try:
        return int(read(path)) / 1000
    except (TypeError, ValueError):
        return None


def temperatures():
    entries = []
    try:
        groups = psutil.sensors_temperatures()
    except OSError:
        groups = {}
    for chip, sensors in groups.items():
        if chip.startswith(CPU_CHIPS):
            entries.extend((chip, sensor.label, sensor.current) for sensor in sensors)
    if not entries and shutil.which("sensors"):
        try:
            output = subprocess.check_output(["sensors", "-j"], stderr=subprocess.DEVNULL, timeout=2)
            for chip, features in json.loads(output).items():
                if chip.startswith(CPU_CHIPS) and isinstance(features, dict):
                    for label, values in features.items():
                        if isinstance(values, dict):
                            entries.extend((chip, label, value) for key, value in values.items()
                                           if key.startswith("temp") and key.endswith("_input"))
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    # Preserve hwmon device identity when a machine exposes several packages.
    hwmon = []
    for device in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        chip = read(device / "name")
        if chip and chip.startswith(CPU_CHIPS):
            for channel in sorted(device.glob("temp*_input")):
                label = read(channel.with_name(channel.name.replace("_input", "_label")))
                hwmon.append((f"{chip}/{device.name}", label or channel.stem, millidegrees(channel)))
    if hwmon:
        entries = hwmon
    for zone in Path("/sys/class/thermal").glob("thermal_zone*"):
        kind = read(zone / "type")
        if kind in {"x86_pkg_temp", "cpu-thermal", "cpu_thermal"}:
            entries.append((zone.name, kind, millidegrees(zone / "temp")))
    valid = [{"source": chip, "label": label, "celsius": value}
             for chip, label, value in entries
             if isinstance(value, (int, float)) and math.isfinite(value) and -100 <= value <= 200]
    packages = [entry["celsius"] for entry in valid
                if entry["label"].lower().startswith(PACKAGE_LABELS)
                or entry["source"].startswith("thermal_zone")]
    cores = [entry for entry in valid if entry["label"].lower().startswith("core ")]
    metrics = {
        "temperature_c": max((entry["celsius"] for entry in valid), default=None),
        "package_temperature_c": max(packages, default=None),
        "core_temperature_max_c": max((entry["celsius"] for entry in cores), default=None),
    }
    return metrics, {name: "no readable CPU channel of this type" for name, value in metrics.items()
                     if value is None}, {"cpu_temperature_channels": valid, "core_temperatures": cores or None}
