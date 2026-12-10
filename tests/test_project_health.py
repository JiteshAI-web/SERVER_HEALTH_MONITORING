import subprocess
from unittest.mock import Mock

import pytest

from agents import project_health
from agents.resource import ResourceHealth
from models import ROOT, Settings


@pytest.mark.parametrize(("load", "active", "expected"), [
    ("loaded", "active", 1),
    ("loaded", "failed", 0),
    ("not-found", "inactive", 0),
    ("error", "inactive", None),
])
def test_project_status_is_read_from_systemd(monkeypatch, load, active, expected):
    probe = Mock(return_value=subprocess.CompletedProcess([], 0, f"LoadState={load}\nActiveState={active}\n"))
    monkeypatch.setattr(project_health.subprocess, "run", probe)

    observation = project_health.observe("accounting-bot.service")

    assert observation.metrics["service_active"] == expected
    assert probe.call_args.args[0][-2:] == ["--", "accounting-bot.service"]


def test_project_outage_escalates_and_recovers(monkeypatch):
    probe = Mock(return_value=subprocess.CompletedProcess([], 0, "LoadState=loaded\nActiveState=failed\n"))
    monkeypatch.setattr(project_health.subprocess, "run", probe)
    rules = project_health.load_knowledge(ROOT / "config/project_rules.yaml")
    monitor = ResourceHealth(rules, Settings(monitor_interval_seconds=10))

    def assess(now):
        return monitor.assess(project_health.observe("accounting-bot.service"), now)[3]

    assert [assess(now) for now in (0, 10, 20, 30)] == ["WARNING"] * 3 + ["CRITICAL"]
    probe.return_value.stdout = "LoadState=loaded\nActiveState=active\n"
    assert [assess(now) for now in (40, 50, 60, 70)] == ["RECOVERY"] * 3 + ["HEALTHY"]
