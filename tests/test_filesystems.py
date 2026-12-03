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
