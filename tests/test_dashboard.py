from base64 import b64encode
from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest

from dashboard.__main__ import handler
from dashboard.data import build_fleet, sql_text

NOW = datetime(2026, 12, 3, tzinfo=timezone.utc)


def record(server="test", channel="cpu_metrics", domain="CPU", seconds=1, result=None, evidence=None,
           event_type="cpu_observation", resource=None):
    return {"server_id": server, "server_name": server, "server_group": "Production", "channel": channel,
            "domain": domain, "resource": resource, "event_type": event_type, "severity": "CRITICAL",
            "observed_at": (NOW - timedelta(seconds=seconds)).isoformat(),
            "result": result or {}, "observations": evidence or {}}


def test_fleet_joins_by_id_and_keeps_warning_and_staleness_distinct():
    live = record(evidence={"metrics": {"utilization_pct": 11, "temperature_c": 51}})
    ram = record(channel="component_metrics", domain="RAM", evidence={"metrics": {"memory_available_pct": 76}})
    gpu = record(channel="component_metrics", domain="GPU", resource="card0")
    net = record(channel="network_decisions", domain="NET", result={"state": "WARNING"})
    stale = record(server="stale", seconds=61, evidence={"metrics": {"utilization_pct": 0}})
    down = record(server="observer", channel="availability", domain="VM", event_type="vm_probe",
                  result={"state": "UNREACHABLE"}, evidence={"target_server_id": "new-vm", "name": "VM"})
    incident = {**down, "event_type": "vm_unreachable"}
    result = build_fleet({"latest": [live, ram, gpu, net, stale], "observer": [down],
                          "incidents": [incident], "aliases": {"test": "Database", "new-vm": "Worker"}}, 45, NOW)
    servers = {item["id"]: item for item in result["servers"]}
    assert servers["test"]["name"] == "Database"
    assert (servers["test"]["cpu"], servers["test"]["ram_available"], servers["test"]["gpu"]) == (11, 76, "Yes")
    assert servers["test"]["health"] == "WARNING"
    assert servers["stale"]["availability"] == "Stale" and servers["stale"]["cpu"] is None
    assert servers["new-vm"]["availability"] == "Unreachable"
    assert result["incidents"][0]["server"] == "Worker"


def test_old_outage_is_not_shown_as_current_and_gpu_no_is_evidence_based():
    old = record(server="obs", channel="availability", seconds=100, event_type="vm_probe",
                 result={"state": "UNREACHABLE"}, evidence={"target_server_id": "test"})
    gpu = record(channel="component_decisions", event_type="component_not_exposed",
                 result={"domain": "GPU", "state": "UNKNOWN"})
    result = build_fleet({"latest": [record(), gpu], "observer": [old], "incidents": [], "aliases": {}}, 45, NOW)
    assert result["servers"][0]["availability"] == "Online"
    assert result["servers"][0]["gpu"] == "Not exposed"


def test_sql_alias_input_does_not_appear_in_query():
    value = "Worker'); DROP TABLE fake; --"
    assert value not in sql_text(value)
    assert value.encode().hex() in sql_text(value)


class FakeSocket:
    def __init__(self, request):
        self.input = BytesIO(request)
        self.output = bytearray()

    def settimeout(self, value):
        pass

    def makefile(self, *args):
        return self.input

    def sendall(self, data):
        self.output.extend(data)


@pytest.mark.parametrize("role,status", [("", 401), ("viewer", 403), ("admin", 200)])
def test_rename_permissions_without_network_socket(role, status):
    saved = []

    class Fleet:
        def rename(self, identity, name):
            saved.append((identity, name))
            return True

    auth = b64encode(f"{role}:pass".encode()).decode()
    payload = b'{"id":"test","name":"Database VM"}'
    request = (f"POST /api/rename HTTP/1.0\r\nAuthorization: Basic {auth}\r\n"
               f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n\r\n").encode() + payload
    socket = FakeSocket(request)
    handler(Fleet(), [("admin", "admin", "pass"), ("viewer", "viewer", "pass")])(socket, ("localhost", 1), None)
    assert socket.output.startswith(f"HTTP/1.0 {status}".encode())
    assert saved == ([("test", "Database VM")] if role == "admin" else [])


def test_dashboard_preflight_reports_missing_aliases(monkeypatch):
    from dashboard import data
    from models import Settings

    monkeypatch.setattr(data, "run_psql", lambda *args, **kwargs:
                        '{"agent_health_events":"readable","agent_server_aliases":"missing"}')
    with pytest.raises(RuntimeError, match="public.agent_server_aliases: missing"):
        data.FleetStore(Settings()).check_read_access()
