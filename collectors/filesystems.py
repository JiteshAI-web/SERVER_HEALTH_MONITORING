"""Capacity and usage for local mounted block filesystems."""
from datetime import datetime, timezone
from pathlib import Path
import re
from time import monotonic

import psutil

SAMPLE_INTERVAL = 30


def unescape(field):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match[1], 8)), field)


def local_mounts(mountinfo):
    for line in mountinfo.splitlines():
        mount, sep, filesystem = line.partition(" - ")
        fields, attributes = mount.split(), filesystem.split()
        if sep and len(fields) >= 6 and len(attributes) >= 2:
            source = unescape(attributes[1])
            if (source.startswith("/dev/") and re.fullmatch(r"\d+:\d+", fields[2])
                    and not re.fullmatch(r"/dev/(?:loop|zram|sr)\d+(?:p\d+)?", source)
                    and attributes[0] not in {"squashfs", "iso9660"}):
                yield unescape(fields[4]), source, attributes[0], fields[2]


def backing_media(device, visited=None):
    visited = set() if visited is None else visited
    try:
        device = device.resolve(strict=True)
        if device in visited:
            return set()
        visited.add(device)
        children = list((device / "slaves").glob("*"))
        if children:
            return set().union(*(backing_media(child, visited) for child in children))
        if (device / "partition").is_file():
            device = device.parent
        rotational = (device / "queue/rotational").read_text().strip()
        return {"0": {"SSD"}, "1": {"HDD"}}.get(rotational, {"Unknown"})
    except OSError:
        return {"Unknown"}


class FilesystemCollector:
    def __init__(self, interval=SAMPLE_INTERVAL, mountinfo=Path("/proc/self/mountinfo"), devices=Path("/sys/dev/block")):
        self.interval = interval
        self.mountinfo = mountinfo
        self.devices = devices
        self.next_sample = 0
        self.latest = None

    def read(self):
        now = monotonic()
        if self.latest is not None and now < self.next_sample:
            return self.latest
        self.next_sample = now + self.interval
        rows = []
        reason = None
        try:
            mounts = sorted(set(local_mounts(self.mountinfo.read_text())), key=lambda item: (item[0] != "/", item))
        except OSError:
            reason = "Could not read Linux mount information."
        else:
            for mount, source, filesystem, identity in mounts:
                media = backing_media(self.devices / identity)
                row = {
                    "mount": mount, "source": source, "filesystem": filesystem,
                    "media": "Mixed" if media == {"SSD", "HDD"} else next(iter(media)) if len(media) == 1 else "Unknown",
                }
                try:
                    usage = psutil.disk_usage(mount)
                    row.update(total_bytes=usage.total, used_bytes=usage.used,
                               available_bytes=usage.free, used_pct=usage.percent)
                except (OSError, RuntimeError):
                    row.update(used_pct=None, reason="Filesystem capacity could not be read.")
                rows.append(row)
            if not rows:
                reason = "No local block filesystems were visible to the agent."
        self.latest = {"sampled_at": datetime.now(timezone.utc).isoformat(), "mounts": rows, "reason": reason}
        return self.latest
