import errno
import socket
from threading import Event

import pytest

import availability
from models import Settings
from utils.logger import EventLogs


def test_target_streaks_and_recovery():
    state = availability.TargetState()
    assert state.observe(False, 3, 2) is None
    assert state.observe(True, 3, 2) is None
    assert state.observe(False, 3, 2) is None
    assert state.observe(False, 3, 2) is None
    assert state.observe(False, 3, 2) == "vm_unreachable"
    assert state.observe(False, 3, 2) is None
    assert state.observe(True, 3, 2) is None
    assert state.observe(False, 3, 2) is None
    assert state.observe(True, 3, 2) is None
    assert state.observe(True, 3, 2) == "vm_recovered"
    assert state.observe(True, 3, 2) is None


def test_reject_duplicate_target_identity():
    target = {"name": "vm-a", "address": "192.0.2.10"}
    with pytest.raises(ValueError):
        availability.AvailabilityConfig.model_validate({"targets": [target, {**target, "name": "VM-A"}]})


def test_probe_loopback():
    try:
        listener = socket.socket()
    except PermissionError:
        pytest.skip("This sandbox denies opening TCP sockets")
    with listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        target = availability.Target(name="vm-local", address="127.0.0.1", port=port)
        assert availability.probe(target, 0.25)[0] is False
        listener.listen()
        assert availability.probe(target, 0.25)[0] is True


@pytest.mark.parametrize("error, expected", [(None, True), (ConnectionRefusedError(errno.ECONNREFUSED, "refused"), False),
                                            (TimeoutError(), False), (PermissionError(errno.EPERM, "forbidden"), None)])
def test_probe_results(monkeypatch, error, expected):
    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def settimeout(self, timeout):
            assert timeout == 0.25

        def connect(self, address):
            assert address == ("192.0.2.10", 22)
            if error is not None:
                raise error

    monkeypatch.setattr(socket, "socket", lambda *_: Connection())
    target = availability.Target(name="vm-test", address="192.0.2.10")
    assert availability.probe(target, 0.25)[0] is expected


def test_watcher_alerts_and_logs(monkeypatch, tmp_path):
    from json import loads

    readings = iter([False, False, False, False, True, True, True])
    monkeypatch.setattr(availability, "probe", lambda *_: (next(readings), "test fixture"))
    config = availability.AvailabilityConfig(
        interval_seconds=0.001, targets=[{"name": "vm-test", "address": "192.0.2.10"}]
    )
    settings = Settings(server_id="observer-id", server_name="observer", telegram_enabled=False)
    logs = EventLogs(tmp_path, settings, channels=("availability", "notifications"))
    try:
        availability.run(config, settings, logs, Event(), samples=7)
    finally:
        logs.close()
    probes = [loads(line) for line in logs.path("availability").read_text().splitlines()]
    events = [row for row in probes if row["event_type"] != "vm_probe"]
    assert [(row["event_type"], row["severity"]) for row in events] == [
        ("vm_unreachable", "CRITICAL"), ("vm_recovered", None),
    ]
    notices = [loads(line)["result"] for line in logs.path("notifications").read_text().splitlines()]
    assert [(notice["alert_key"], notice["delivery"]) for notice in notices] == [
        ("vm_unreachable:vm-test", "disabled"), ("vm_recovered:vm-test", "disabled"),
    ]
