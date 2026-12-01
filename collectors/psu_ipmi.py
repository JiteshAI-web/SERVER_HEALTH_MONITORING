"""Read local BMC Power Supply sensor records through ipmitool."""
import os
import shutil
import subprocess
from pathlib import Path

DEVICES = (Path("/dev/ipmi0"), Path("/dev/ipmi/0"), Path("/dev/ipmidev/0"))
CRITICAL_STATES = {
    "failure detected", "power supply input lost (ac/dc)", "input lost (ac/dc)",
    "input lost or out-of-range", "input lost or out of range",
    "power supply ac lost", "ac lost or out-of-range",
}
WARNING_STATES = {
    "predictive failure", "input out-of-range, but present", "configuration error",
    "power supply inactive", "input out-of-range but present", "ac out-of-range but present",
}
PRESENCE = "presence detected"


def available():
    return any(path.exists() for path in DEVICES)


def parse_sensors(output, expected):
    """Keep known sensor IDs so disappearing rows cannot prove recovery."""
    readings = {}
    for line in output.splitlines():
        columns = [column.strip() for column in line.split("|")]
        if len(columns) < 5 or not columns[0] or not columns[1]:
            continue
        identity = tuple(columns[:2] + columns[3:4])
        states = " ".join(columns[4:]).casefold().strip()
        # Keep commas within an official state label intact.
        states = states.replace("out-of-range, but present", "out-of-range but present")
        flags = {value.strip() for value in states.split(",") if value.strip()}
        critical = bool(flags & CRITICAL_STATES)
        warning = bool(flags & WARNING_STATES)
        recognizable = bool(flags) and flags <= CRITICAL_STATES | WARNING_STATES | {PRESENCE}
        healthy_read = columns[2].casefold() == "ok" and PRESENCE in flags and recognizable
        readings[identity] = (critical, warning, healthy_read or critical or warning)
    expected.update(readings)
    critical = any(row[0] for row in readings.values())
    warning = any(row[1] for row in readings.values())
    complete = bool(expected) and all(identity in readings and readings[identity][2] for identity in expected)
    return {
        "critical_alarm": 1 if critical else 0 if complete else None,
        "warning_alarm": 1 if warning else 0 if complete else None,
        "telemetry": 1 if complete else None,
    }


class LocalPowerSupplies:
    def __init__(self):
        self.expected = set()

    def read(self):
        binary = shutil.which("ipmitool")
        if not binary:
            return parse_sensors("", self.expected), "ipmitool is unavailable"
        if not available():
            return parse_sensors("", self.expected), "No local IPMI device exposed"
        command = [binary, "-I", "open", "sdr", "type", "Power Supply"]
        try:
            reply = subprocess.run(command, capture_output=True, text=True, timeout=3,
                                   env={**os.environ, "LC_ALL": "C"}, check=False)
        except subprocess.TimeoutExpired:
            return parse_sensors("", self.expected), "Local BMC power-supply read timed out"
        except OSError:
            return parse_sensors("", self.expected), "Could not run ipmitool"
        if reply.returncode:
            return parse_sensors("", self.expected), "Local BMC read failed; check IPMI device access"
        values = parse_sensors(reply.stdout, self.expected)
        return values, ("BMC power-supply alarm data missing or incomplete"
                        if values["telemetry"] is None else "Not reported by local IPMI power-supply states")
