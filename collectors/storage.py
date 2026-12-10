"""Read-only ATA, SCSI and NVMe health telemetry from smartctl JSON."""
from dataclasses import dataclass, field
import json
from pathlib import Path
import shutil
import stat
import subprocess

ATA_ATTRIBUTES = {
    5: ("reallocated_sectors", {"reallocated_sector_ct", "reallocated_block_count"}),
    197: ("pending_sectors", {"current_pending_sector", "current_pending_sector_count"}),
    198: ("offline_uncorrectable", {"offline_uncorrectable", "offline_uncorrectable_sector_count"}),
}
NVME_FIELDS = {
    "critical_warning": "nvme_critical_warning",
    "percentage_used": "nvme_percentage_used",
    "media_errors": "nvme_media_errors",
    "available_spare": "nvme_available_spare_pct",
    "available_spare_threshold": "nvme_spare_threshold_pct",
}
METRICS = (
    "smart_passed", "temperature_c", "nvme_spare_below_threshold",
    *(metric for metric, _ in ATA_ATTRIBUTES.values()), *NVME_FIELDS.values(),
)


@dataclass
class DriveReading:
    metrics: dict = field(default_factory=lambda: dict.fromkeys(METRICS))
    unavailable: dict = field(default_factory=dict)
    details: dict = field(default_factory=dict)

    def explain_missing(self, reason):
        self.unavailable.update({name: reason for name, value in self.metrics.items() if value is None})
        return self


def mapping(value):
    return value if isinstance(value, dict) else {}


def unsigned(value):
    return value if type(value) is int and 0 <= value < 2**128 else None


def access_reason(message):
    if "permission denied" in message.casefold() or "operation not permitted" in message.casefold():
        return "SMART access denied. Use the installed storage service or run sudo -v, then add --storage-sudo."
    return message


def parse_smart(payload, status):
    result = DriveReading(details={"smartctl_exit_status": status})
    if status < 0 or status & 0b11:
        messages = mapping(payload.get("smartctl")).get("messages")
        errors = [msg["string"][:240] for msg in messages if isinstance(msg, dict)
                  and msg.get("severity") == "error" and isinstance(msg.get("string"), str)] if isinstance(messages, list) else []
        reason = errors[0] if errors else "smartctl could not open or query the device"
        return result.explain_missing(access_reason(reason))
    for field_name in ("model_name", "serial_number"):
        value = payload.get(field_name)
        if isinstance(value, str) and value.strip():
            result.details[field_name] = value.strip()[:160]
    protocol = mapping(payload.get("device")).get("protocol")
    if isinstance(protocol, str):
        result.details["protocol"] = protocol
    metrics = result.metrics
    nvme = mapping(payload.get("nvme_smart_health_information_log"))
    for source, target in NVME_FIELDS.items():
        metrics[target] = unsigned(nvme.get(source))
    # A spare threshold of zero can mean the threshold is unspecified.
    spare = metrics["nvme_available_spare_pct"]
    threshold = metrics["nvme_spare_threshold_pct"]
    if spare is not None and threshold is not None and 0 < threshold <= 100 and spare <= 100:
        metrics["nvme_spare_below_threshold"] = int(spare < threshold)
    passed = mapping(payload.get("smart_status")).get("passed")
    if passed is False or status & 0b11000 or metrics["nvme_critical_warning"]:
        metrics["smart_passed"] = 0
    elif not status & 0b100 and (passed is True or metrics["nvme_critical_warning"] == 0):
        metrics["smart_passed"] = 1
    temperature = mapping(payload.get("temperature")).get("current", nvme.get("temperature"))
    if type(temperature) is int and -40 <= temperature <= 150:
        metrics["temperature_c"] = temperature
    table = mapping(payload.get("ata_smart_attributes")).get("table")
    for attr in table if isinstance(table, list) else ():
        if not isinstance(attr, dict) or type(attr.get("id")) is not int:
            continue
        definition = ATA_ATTRIBUTES.get(attr["id"])
        name = attr.get("name")
        if definition and isinstance(name, str) and name.casefold() in definition[1]:
            metrics[definition[0]] = unsigned(mapping(attr.get("raw")).get("value"))
    reason = ("one or more SMART commands failed" if status & 0b100
              else "SMART field unsupported or absent on this device")
    return result.explain_missing(reason)


def collect(target, timeout, *, use_sudo=False):
    if use_sudo:
        binary = next((path for path in ("/usr/sbin/smartctl", "/usr/bin/smartctl")
                       if Path(path).is_file()), None)
    else:
        binary = shutil.which("smartctl")
    if not binary:
        return DriveReading().explain_missing("smartctl unavailable. Install smartmontools.")
    try:
        mode = Path(target.device).stat().st_mode
        if not (stat.S_ISBLK(mode) or stat.S_ISCHR(mode)):
            return DriveReading().explain_missing("configured path is not a device")
        command = [binary, "--json", "--health", "--attributes"]
        if target.device_type != "auto":
            command.extend(["--device", target.device_type])
        if use_sudo:
            command = ["/usr/bin/sudo", "-n", "--", *command]
        reply = subprocess.run([*command, target.device], capture_output=True, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return DriveReading().explain_missing("smartctl timed out")
    except OSError as error:
        return DriveReading().explain_missing(access_reason(error.strerror or type(error).__name__))
    if use_sudo and reply.returncode and not reply.stdout:
        return DriveReading().explain_missing(
            "sudo could not run smartctl. Run sudo -v in this terminal and confirm sudo permits smartctl.")
    try:
        payload = json.loads(reply.stdout)
    except (ValueError, UnicodeError):
        return DriveReading(details={"smartctl_exit_status": reply.returncode}).explain_missing(
            "smartctl returned no valid JSON")
    if not isinstance(payload, dict):
        return DriveReading().explain_missing("smartctl returned an invalid JSON object")
    return parse_smart(payload, reply.returncode)
