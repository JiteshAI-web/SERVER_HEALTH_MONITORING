from types import SimpleNamespace

from collectors.filesystems import FilesystemCollector, local_mounts


def test_local_mounts_skip_snap_and_network_filesystems():
    content = (
        "26 1 8:1 / / rw - ext4 /dev/sda1 rw\n"
        "27 1 8:2 / /data\\040disk rw - xfs /dev/sda2 rw\n"
        "28 1 7:1 / /snap/tool ro - squashfs /dev/loop1 ro\n"
        "29 1 0:7 / /shared rw - nfs host:/share rw\n"
    )
    assert list(local_mounts(content)) == [
        ("/", "/dev/sda1", "ext4", "8:1"), ("/data disk", "/dev/sda2", "xfs", "8:2"),
    ]


def test_partitions_use_backing_drive_type_and_real_usage(tmp_path, monkeypatch):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text("26 1 8:1 / / rw - ext4 /dev/sda1 rw\n")
    disk = tmp_path / "sda"
    (disk / "queue").mkdir(parents=True)
    (disk / "queue/rotational").write_text("0\n")
    partition = disk / "sda1"
    partition.mkdir()
    (partition / "partition").touch()
    devices = tmp_path / "dev"
    devices.mkdir()
    (devices / "8:1").symlink_to(partition, target_is_directory=True)
    calls = []

    def measure(path):
        calls.append(path)
        return SimpleNamespace(total=100, used=40, free=60, percent=40)

    monkeypatch.setattr("collectors.filesystems.psutil.disk_usage", measure)
    collector = FilesystemCollector(mountinfo=mountinfo, devices=devices)
    observed = collector.read()
    assert observed["mounts"][0] == {"mount": "/", "source": "/dev/sda1", "media": "SSD",
                                    "filesystem": "ext4", "total_bytes": 100, "used_bytes": 40,
                                    "available_bytes": 60, "used_pct": 40}
    assert collector.read() == observed and calls == ["/"]


def test_capacity_rules_use_fresh_samples_and_dedup_bind_mounts(tmp_path):
    from datetime import datetime, timedelta, timezone
    import json

    from agents.filesystem import CHANNELS, FilesystemRules, load_filesystem_rules
    from agents.notification import NotificationAgent
    from models import Observation, ROOT, Settings
    from utils.logger import EventLogs

    settings = Settings(server_id="fixture")
    logs = EventLogs(tmp_path, settings, channels=(*CHANNELS, "notifications"))
    monitor = FilesystemRules(load_filesystem_rules(ROOT / "config/filesystem_rules.yaml"), settings,
                              logs, NotificationAgent(settings, logs, simulate=True))
    origin = datetime(2026, 12, 3, tzinfo=timezone.utc)

    def sample(seconds, usage, observed=None):
        stamp = origin + timedelta(seconds=seconds)
        row = {"source": "/dev/sda2", "total_bytes": 100, "used_pct": usage}
        reading = Observation(timestamp=stamp, metrics={}, details={"filesystems": {
            "sampled_at": stamp.isoformat(), "mounts": [{**row, "mount": "/"},
                                                       {**row, "mount": "/var/tmp"}],
        }})
        monitor.observe(reading, observed if observed is not None else seconds)

    try:
        for seconds in (0, 30, 60, 90, 120):
            sample(seconds, 86)
        sample(120, 86, 135)  # Reusing a cached sample cannot advance the duration.
        for seconds in (150, 180, 210):
            sample(seconds, 96)
        for seconds in (240, 270, 300, 330, 360):
            sample(seconds, 75)
        rows = [json.loads(line) for line in logs.path("notifications").read_text().splitlines()]
        assert [row["severity"] for row in rows] == ["WARNING", "CRITICAL", None]
        assert list(monitor.monitors) == ["/"]
        assert "FILESYSTEM HEALTH CRITICAL" in rows[1]["result"]["message"]
        assert "used_pct=96.0" in rows[1]["result"]["message"]
    finally:
        logs.close()
