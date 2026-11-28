"""CPU time snapshots, frequency, load and process observations."""
from pathlib import Path

import psutil


def cpu_percentages(before, after):
    if before is None:
        return None
    delta = {key: value - getattr(before, key) for key, value in after._asdict().items()}
    # Linux iowait can decrease. Other regressions invalidate this interval.
    if any(value < 0 for key, value in delta.items() if key != "iowait"):
        return None
    iowait_valid = delta.get("iowait", -1) >= 0
    if "iowait" in delta:
        delta["iowait"] = max(0, delta["iowait"])
    total = sum(value for key, value in delta.items() if key not in {"guest", "guest_nice"})
    if total <= 0:
        return None
    busy = total - delta["idle"] - delta.get("iowait", 0)
    result = {"utilization_pct": 100 * busy / total}
    for key in ("user", "system", "idle", "iowait", "steal"):
        result[f"{key}_pct"] = 100 * delta[key] / total if key in delta else None
    if not iowait_valid:
        result["iowait_pct"] = None
    return result


def cpu_ids():
    return tuple(int(line.split()[0][3:]) for line in Path("/proc/stat").read_text().splitlines()
                 if line.startswith("cpu") and line.split()[0][3:].isdigit())


class CPUCollector:
    def __init__(self, top_count):
        self.top_count = top_count
        self.previous = None
        self.cores = {}
        self.processes = {}
        self.prime()

    def prime(self):
        self.previous = psutil.cpu_times()
        self.cores = dict(zip(cpu_ids(), psutil.cpu_times(percpu=True)))
        self.top_processes()

    def top_processes(self):
        if not self.top_count:
            return []
        current = {}
        sampled = []
        for process in psutil.process_iter():
            try:
                identity = (process.pid, process.create_time())
                tracked = self.processes.get(identity, process)
                percent = tracked.cpu_percent()
                current[identity] = tracked
                if identity in self.processes and percent > 0:
                    sampled.append({"pid": process.pid, "name": tracked.name(), "cpu_pct": percent})
            except (psutil.Error, OSError):
                continue
        self.processes = current
        return sorted(sampled, key=lambda entry: (-entry["cpu_pct"], entry["pid"]))[:self.top_count]

    def observe(self):
        times = psutil.cpu_times()
        cores = dict(zip(cpu_ids(), psutil.cpu_times(percpu=True)))
        percentages = cpu_percentages(self.previous, times) or {}
        per_core = {}
        for index, snapshot in cores.items():
            result = cpu_percentages(self.cores.get(index), snapshot)
            per_core[str(index)] = result["utilization_pct"] if result else None
        self.previous, self.cores = times, cores
        frequency = psutil.cpu_freq()
        load1, load5, load15 = psutil.getloadavg()
        count = len(cores)
        counters = psutil.cpu_stats()
        metrics = {
            **{name: percentages.get(name) for name in (
                "utilization_pct", "user_pct", "system_pct", "idle_pct", "iowait_pct", "steal_pct")},
            **{f"frequency_{name}_mhz": (getattr(frequency, name) or None) if frequency else None
               for name in ("current", "min", "max")},
            "load_1": load1, "load_5": load5, "load_15": load15,
            "normalized_load": load1 / count if count else None,
        }
        reasons = {name: "CPU time baseline missing, reset or field unavailable"
                   for name in metrics if name.endswith("_pct") and metrics[name] is None}
        reasons.update({name: "CPU frequency interface did not expose a positive reading"
                        for name in metrics if name.startswith("frequency_") and metrics[name] is None})
        return metrics, reasons, {
            "per_logical_cpu_pct": per_core,
            "per_logical_cpu_unavailable": {key: "CPU time baseline missing or reset"
                                            for key, value in per_core.items() if value is None},
            "cpu_times_seconds": times._asdict(),
            "top_processes": self.top_processes(),
            "counters": {"context_switches": {"system": counters.ctx_switches},
                         "interrupts": {"system": counters.interrupts}},
        }
