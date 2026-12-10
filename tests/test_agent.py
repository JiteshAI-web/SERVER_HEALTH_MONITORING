import json
import os
import subprocess
import sys
from collections import namedtuple
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from agents.analysis import AnalysisAgent, counter_delta
from agents.decision import DecisionAgent
from agents.notification import NotificationAgent, format_alert
from agents.reasoning import ReasoningAgent
from agents.verification import VerificationAgent
from collectors.cpu import cpu_percentages
from fsm.state_machine import HealthStateMachine
from models import Observation, Settings, identify
from rules.engine import RuleTracker, evaluate
from rules.schema import Condition, Rule, load_rules
from utils.logger import EventLogs
from utils.telegram import TelegramClient

ROOT = Path(__file__).resolve().parents[1]
STAMP = datetime.now(timezone.utc)
GREEN = {"utilization_pct": 25, "normalized_load": 0.4, "temperature_c": 50}


def records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def knowledge():
    return load_rules(ROOT / "config/rules.yaml")


def test_nested_conditions_treat_missing_as_unknown():
    expression = Condition.model_validate({"all": [
        {"metric": "a", "op": "ge", "value": 2},
        {"any": [{"metric": "b", "op": "eq", "value": 1}, {"metric": "c", "op": "lt", "value": 5}]},
    ]})
    assert evaluate(expression, {"a": 3}) is None
    assert evaluate(expression, {"a": 3, "c": 4}) is True
    assert evaluate(expression, {"a": 1}) is False


@pytest.mark.parametrize("condition", [
    {"metric": "a", "op": "__import__", "value": 1},
    {"all": []},
    {"metric": "a", "op": "ge", "value": 1, "python": "raise Exception"},
    {"metric": "a", "op": "ge", "value": float("nan")},
])
def test_invalid_conditions_rejected(condition):
    with pytest.raises(ValueError):
        Condition.model_validate(condition)


def test_duration_and_hysteresis(knowledge):
    tracker = RuleTracker(knowledge.rules[0])
    for t in range(0, 60, 5):
        assert not tracker.update({"utilization_pct": 88}, t, True).active
    assert tracker.update({"utilization_pct": 88}, 60, True).activated
    assert tracker.update({"utilization_pct": 78}, 65, True).active
    assert tracker.update({}, 70, False).active
    assert not tracker.update({"utilization_pct": 74}, 75, True).active


def test_duration_cannot_bridge_missing_or_delayed_intervals(knowledge):
    agent = ReasoningAgent(knowledge, Settings())
    hot = {**GREEN, "utilization_pct": 88}
    for t in range(0, 60, 5):
        agent.observe(hot, t)
    assert not agent.observe(hot, 75)[0][0].active
    for t in range(80, 135, 5):
        agent.observe(hot, t)
    agent.observe({**hot, "normalized_load": None}, 135)
    assert not agent.observe(hot, 140)[0][0].active


def test_unknown_recovery_and_critical_precedence(knowledge):
    reasoner = ReasoningAgent(knowledge, Settings())
    decision = DecisionAgent(VerificationAgent(knowledge.recovery))

    def check(values, now):
        results, data = reasoner.observe(values, now)
        return decision.observe(results, data, now)

    assert check(GREEN, 0)[1] == "HEALTHY"
    for t in (5, 10):
        assert check({}, t)[1] == "HEALTHY"
    assert check({}, 15)[1] == "UNKNOWN"
    assert check(GREEN, 20)[1] == "RECOVERY"
    for t in range(25, 140, 5):
        assert check(GREEN, t)[1] == "RECOVERY"
    assert check(GREEN, 140)[1] == "HEALTHY"
    assert check({**GREEN, "hardware_uncorrected_delta": 2}, 145)[1] == "CRITICAL"
    for t in (150, 155, 160):
        assert check({}, t)[1] == "CRITICAL"


def test_optional_metric_disappearance_cannot_verify_its_incident(knowledge):
    reasoner = ReasoningAgent(knowledge, Settings())
    decision = DecisionAgent(VerificationAgent(knowledge.recovery))

    def check(values, now):
        return decision.observe(*reasoner.observe(values, now), now)

    assert check({**GREEN, "thermal_throttle_delta": 1}, 0)[1] == "WARNING"
    assert check({**GREEN, "thermal_throttle_delta": 0}, 5)[1] == "RECOVERY"
    for t in range(10, 140, 5):
        assert not check(GREEN, t)[3]["complete"]
    for t in range(140, 260, 5):
        assert check({**GREEN, "thermal_throttle_delta": 0}, t)[1] == "RECOVERY"
    assert check({**GREEN, "thermal_throttle_delta": 0}, 260)[1] == "HEALTHY"


def test_cpu_monitoring_on_vm_without_thermal_sensors(knowledge):
    reasoner = ReasoningAgent(knowledge, Settings())
    decision = DecisionAgent(VerificationAgent(knowledge.recovery))
    values = {**GREEN, "temperature_c": None, "frequency_pct_of_max": None}
    results, data = reasoner.observe(values, 0)
    assert data["valid"]
    assert decision.observe(results, data, 0)[1] == "HEALTHY"
    for seconds in range(5, 130, 5):
        results, data = reasoner.observe({**values, "utilization_pct": 97}, seconds)
        state = decision.observe(results, data, seconds)[1]
        if seconds == 65:
            assert state == "WARNING"
    assert state == "CRITICAL"


def test_missing_or_branch_does_not_prove_clear():
    rule = Rule.model_validate({
        "id": "CPU-900", "severity": "WARNING", "explanation": "Example", "action": "Inspect",
        "when": {"all": [{"metric": "a", "op": "ge", "value": 10},
                         {"metric": "b", "op": "ge", "value": 10}]},
        "clear_when": {"any": [{"metric": "a", "op": "lt", "value": 8},
                               {"metric": "b", "op": "lt", "value": 8}]},
    })
    tracker = RuleTracker(rule)
    assert tracker.update({"a": 10, "b": 10}, 0, True).active
    assert tracker.update({"a": 3}, 5, True).active
    assert not tracker.update({"a": 3, "b": 12}, 10, True).active


def test_invalid_state_transition():
    fsm = HealthStateMachine()
    with pytest.raises(ValueError):
        fsm.move("RECOVERY")
    fsm.move("WARNING")
    fsm.move("RECOVERY")
    fsm.move("HEALTHY")
    assert fsm.state == "HEALTHY"


def test_cpu_time_delta_excludes_double_counted_guest():
    Snapshot = namedtuple("Snapshot", "user system idle iowait steal guest")
    before = Snapshot(5, 5, 20, 1, 1, 0)
    after = Snapshot(8, 6, 25, 2, 1, 2)
    assert cpu_percentages(before, after)["utilization_pct"] == 40
    assert cpu_percentages(after, before) is None
    assert cpu_percentages(after, after) is None


def test_counter_rate_and_reset():
    agent = AnalysisAgent(Settings())

    def observation(value, seconds):
        return Observation(timestamp=STAMP + timedelta(seconds=seconds), metrics=GREEN,
                           details={"boot_id": "id", "counters": {"context_switches": {"system": value}}})

    assert agent.observe(observation(10, 0), 0, 10)[0]["context_switches_per_sec"] is None
    assert agent.observe(observation(35, 5), 5, 10)[0]["context_switches_per_sec"] == 5
    assert agent.observe(observation(3, 10), 10, 10)[0]["context_switches_per_sec"] is None
    assert agent.observe(observation(8, 15), 15, 10)[0]["context_switches_per_sec"] == 1
    assert counter_delta({"a": 10, "b": 7}, {"a": 1, "b": 100}) is None
    assert counter_delta({"a": 10}, {"b": 20}) is None


def test_json_logging_identity_rotation_and_history(tmp_path):
    settings = Settings(server_name="example", log_max_bytes=16384, log_backups=2)
    identify(settings, tmp_path)
    followup = Settings()
    identify(followup, tmp_path)
    assert followup.server_id == settings.server_id
    logs = EventLogs(tmp_path, settings)
    try:
        with pytest.raises(RuntimeError):
            EventLogs(tmp_path, settings)
        observation = Observation(timestamp=STAMP, metrics=GREEN, details={"boot_id": "b", "hostname": "h"})
        event = logs.emit("cpu_metrics", "sample", {}, observations=observation.model_dump(mode="json"))
        assert {item for item in event} >= {
            "timestamp", "server_id", "server_name", "event_id", "event_type", "severity",
            "supporting_observations", "result",
        }
        assert list(logs.restore("b", "h")) == [observation]
        assert list(logs.restore("other-boot", "h")) == []
        for _ in range(25):
            logs.emit("errors", "test", "x" * 7000)
        assert len(list(tmp_path.glob("errors.log*"))) == 3
        assert all(path.stat().st_size <= 16384 for path in tmp_path.glob("errors.log*"))
        old = tmp_path / "errors.log.2"
        os.utime(old, (1, 1))
        logs.next_prune = 0
        logs.prune()
        assert not old.exists()
    finally:
        logs.close()


def test_telegram_format_and_rate_limit():
    text = format_alert(Settings(server_name="box", server_id="s1"), "WARNING", "WARNING", STAMP, GREEN, {
        "rule_id": "CPU-001", "duration_seconds": 65, "explanation": "Sustained load",
        "recommended_action": "Inspect workloads",
    })
    assert all(key in text for key in ("box", "s1", "25.0%", "50.0°C", "CPU-001", "65.0", STAMP.isoformat()))
    responses = iter([(429, {"parameters": {"retry_after": 4}}), (200, {"ok": True})])
    waits = []

    class Stop:
        def wait(self, delay):
            waits.append(delay)
            return False

    def response(request):
        assert request.method == "POST"
        assert json.loads(request.content)["text"] == text
        code, body = next(responses)
        return httpx.Response(code, json=body)

    client = TelegramClient("123:fake", "42", transport=httpx.MockTransport(response))
    try:
        assert client.send(text, Stop()) == {"delivery": "sent", "attempts": 2}
        assert waits == [4]
    finally:
        client.close()


def test_notification_cooldown_without_transport(tmp_path):
    settings = Settings()
    identify(settings, tmp_path)
    logs = EventLogs(tmp_path, settings)
    notifier = NotificationAgent(settings, logs, False)
    notifier.thread = object()  # Permit queueing without starting an HTTP worker.
    try:
        notifier.submit("CPU-001", "warning", "WARNING", {})
        notifier.submit("CPU-001", "warning", "WARNING", {})
        assert [row["result"]["delivery"] for row in records(logs.path("notifications"))] == [
            "queued", "suppressed",
        ]
    finally:
        logs.close()


def test_simulation_end_to_end(tmp_path):
    env = {**os.environ, "TELEGRAM_ENABLED": "true", "TELEGRAM_BOT_TOKEN": ""}
    completed = subprocess.run([sys.executable, str(ROOT / "main.py"), "--mode", "simulation",
                                "--logs-dir", str(tmp_path)],
                               env=env, capture_output=True, text=True, timeout=15, check=True)
    simulation = tmp_path / "simulation"
    transitions = records(simulation / "state_transitions.jsonl")
    assert {"HEALTHY", "WARNING", "CRITICAL", "UNKNOWN", "RECOVERY"} <= {
        row["result"]["state"] for row in transitions
    }
    alerts = records(simulation / "notifications.jsonl")
    assert all(alert["result"]["delivery"] == "simulated" for alert in alerts)
    startup = [alert["result"]["message"] for alert in alerts
               if alert["result"]["alert_key"] == "startup"]
    assert len(startup) == 1
    assert "CPU Utilization: 23.0%" in startup[0]
    assert "CPU Temperature: 48.0°C" in startup[0]
    assert "<b>CPU</b> · 🟢 <b>HEALTHY</b>" in startup[0]
    keys = {alert["result"]["alert_key"] for alert in alerts}
    assert {"startup", "data_failure", "recovery", "activate:CPU-001", "activate:CPU-003",
            "activate:CPU-004", "activate:CPU-010"} <= keys
    notices = {alert["result"]["alert_key"]: alert for alert in alerts}
    for key, severity in [("activate:CPU-001", "WARNING"), ("activate:CPU-004", "CRITICAL"),
                          ("activate:CPU-002", "CRITICAL")]:
        assert notices[key]["severity"] == severity
        assert notices[key]["result"]["message"].startswith(f"CPU HEALTH {severity}\n")
    assert any(row["event_type"] == "recovery_verified" for row in records(simulation / "recovery.jsonl"))
    assert "simulation=stable_recovery" in completed.stdout
    assert not (tmp_path / "cpu_metrics.jsonl").exists()
