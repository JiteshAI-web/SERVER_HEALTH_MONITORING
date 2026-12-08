from unittest.mock import Mock

import pytest

from agents import database_health
from agents.resource import ResourceHealth
from models import ROOT, Settings, load_settings


@pytest.mark.parametrize("binary,answer,expected", [(None, False, None), ("psql", False, 0), ("psql", True, 1)])
def test_application_probe_collects_a_read_only_result(monkeypatch, binary, answer, expected):
    run = Mock(return_value=answer)
    monkeypatch.setattr(database_health, "run_psql", run)
    settings = Settings()
    observation = database_health.observe(settings, binary)
    assert observation.metrics["query_ok"] == expected
    assert (observation.metrics["query_round_trip_ms"] is not None) == (expected == 1)
    if binary:
        run.assert_called_once_with(settings, binary, "BEGIN READ ONLY; SELECT 1; COMMIT;\n")
    else:
        run.assert_not_called()


def test_outage_escalates_and_recovers(monkeypatch):
    run = Mock(return_value=False)
    monkeypatch.setattr(database_health, "run_psql", run)
    settings = Settings(monitor_interval_seconds=15)
    rules = database_health.load_knowledge(ROOT / "config/app_db_rules.yaml")
    monitor = ResourceHealth(rules, settings)

    def assess(now):
        observation = database_health.observe(settings, "psql")
        return monitor.assess(observation, now)[3]

    assert [assess(now) for now in (0, 15, 30)] == ["WARNING", "WARNING", "CRITICAL"]
    run.return_value = True
    assert [assess(now) for now in (45, 60, 75, 90, 105)] == ["RECOVERY"] * 4 + ["HEALTHY"]


def test_application_credentials_are_independent_of_export(tmp_path, monkeypatch):
    monkeypatch.delenv("APP_DB_PASSWORD", raising=False)
    env_file = tmp_path / "agent.env"
    env_file.write_text("APP_DB_ENABLED=true\nAPP_DB_NAME=accounting\nAPP_DB_PASSWORD='test${literal}'\n")
    settings = load_settings(ROOT / "config/settings.yaml", env_file, telegram_off=True, database_off=True)
    assert settings.app_db_enabled
    assert settings.app_db_password.get_secret_value() == "test${literal}"
    assert not settings.db_enabled
