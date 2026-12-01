"""Static identification and Linux hardware counters."""
import socket
import subprocess
from pathlib import Path

import psutil

from collectors.thermal import read


def identity():
    info = {}
    line_block = (read(Path("/proc/cpuinfo")) or "").split("\n\n", 1)[0]
    for line in line_block.splitlines():
        key, sep, value = line.partition(":")
        if sep:
            info[key.strip()] = value.strip()
    try:
        result = subprocess.run(["systemd-detect-virt"], capture_output=True, text=True, timeout=2)
        virtual = result.stdout.strip() if result.returncode in (0, 1) else None
    except (OSError, subprocess.SubprocessError):
        virtual = None
    return {
        "manufacturer": info.get("vendor_id") or info.get("CPU implementer"),
        "model": info.get("model name") or info.get("Hardware"),
        "physical_cores": psutil.cpu_count(logical=False),
        "logical_cpus": psutil.cpu_count(),
        "hostname": socket.gethostname(),
        "virtualization": virtual or None,
        "boot_id": read(Path("/proc/sys/kernel/random/boot_id")),
    }


def counters(*, include_thermal=True):
    cpu = Path("/sys/devices/system/cpu")
    edac = Path("/sys/devices/system/edac/mc")
    # Package counters are replicated per logical CPU. Keep one readable
    # representative per package and one core counter per physical core.
    throttle = {}
    throttle_paths = sorted(cpu.glob("cpu[0-9]*/thermal_throttle/*_throttle_count")) if include_thermal else ()
    for path in throttle_paths:
        topology = path.parent.parent / "topology"
        package = read(topology / "physical_package_id")
        core = read(topology / "core_id")
        die = read(topology / "die_id")
        key = (f"package:{package}" if path.name == "package_throttle_count"
               else f"core:{package}:{die}:{core}")
        if package is None or (path.name == "core_throttle_count" and core is None):
            key = str(path)
        try:
            throttle.setdefault(key, int(read(path)))
        except (TypeError, ValueError):
            continue

    def edac_counts(name):
        result = {}
        for path in sorted(edac.glob(f"mc[0-9]*/{name}_count")):
            try:
                result[path.parent.name] = int(read(path))
            except (TypeError, ValueError):
                continue
        return result or None

    return {"thermal_throttle": throttle or None, "hardware_corrected": edac_counts("ce"),
            "hardware_uncorrected": edac_counts("ue")}
