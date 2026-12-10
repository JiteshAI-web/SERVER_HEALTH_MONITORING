"""Coordinate a passive CPU monitoring cycle and isolate collection failures."""
import json
import sys
import time
import traceback
from dataclasses import asdict
from datetime import datetime, timezone

from agents.analysis import AnalysisAgent
from agents.decision import DecisionAgent
from agents.maintenance import MaintenanceAgent
from agents.notification import NotificationAgent, format_alert
from agents.health_report import format_health_report, format_report_card
from agents.perception import PerceptionAgent
from agents.reasoning import ReasoningAgent
from agents.verification import VerificationAgent
from collectors.simulation import observations
from models import Observation
from agents.filesystem import FilesystemRules


class Orchestrator:
    def __init__(self, settings, knowledge, logs, simulate=False, *, storage_snapshot=None, component_snapshot=None, network_snapshot=None,
                 database_snapshot=None, filesystem_rules=None, report_image=None, report_pdf=None, project_snapshot=None,
                 storage_report=None):
        self.settings = settings
        self.logs = logs
        self.simulate = simulate
        self.perception = None
        self.data_alerted = False
        self.startup_reported = False
        self.storage_snapshot = storage_snapshot
        self.component_snapshot = component_snapshot
        self.network_snapshot = network_snapshot
        self.database_snapshot = database_snapshot
        self.report_image = report_image
        self.report_pdf = report_pdf
        self.project_snapshot = project_snapshot
        self.storage_report = storage_report
        self.storage_report_deadline = None
        self.analysis = AnalysisAgent(settings)
        self.reasoning = ReasoningAgent(knowledge, settings)
        self.decision = DecisionAgent(VerificationAgent(knowledge.recovery))
        self.maintenance = MaintenanceAgent(knowledge)
        self.notifications = NotificationAgent(settings, logs, simulate)
        self.filesystem = FilesystemRules(filesystem_rules, settings, logs, self.notifications) if filesystem_rules else None

    def alert(self, key, title, state, observation, values, severity=None, plan=None):
        message = format_alert(self.settings, title, state, observation.timestamp, values, plan)
        evidence = {name: values.get(name) for name in ("utilization_pct", "temperature_c", "normalized_load")}
        if plan:
            evidence.update(plan.get("supporting_observations", {}))
        self.notifications.submit(key, message, severity, evidence)

    def collect(self):
        if self.perception is None:
            self.initialize_perception()
        return self.perception.observe()

    def initialize_perception(self):
        self.perception = PerceptionAgent(self.settings)
        info = self.perception.identity
        self.analysis.history.extend(self.logs.restore(info["boot_id"], info["hostname"]))

    def error(self, operation, error):
        message = {"operation": operation, "exception": type(error).__name__, "message": str(error),
                   "traceback": traceback.format_exc(limit=8)}
        try:
            self.logs.emit("errors", "agent_error", message, severity="ERROR")
        except Exception:
            pass
        print(f"{operation} failed ({type(error).__name__}): {error}", file=sys.stderr, flush=True)

    def tick(self, observation, now, stale=False):
        values, unavailable = self.analysis.observe(observation, now, self.reasoning.stale_after)
        if stale:
            self.analysis.history.pop()
            self.analysis.previous = None
            self.analysis.thermal_points.clear()
        results, data = self.reasoning.observe(values, now, stale)
        previous, state, active, recovery = self.decision.observe(results, data, now)
        evidence = {
            "utilization_pct": values.get("utilization_pct"),
            "temperature_c": values.get("temperature_c"),
            "normalized_load": values.get("normalized_load"),
        }
        stamp = observation.timestamp
        self.logs.emit("cpu_metrics", "cpu_observation", {
            "analysis": values, "analysis_unavailable": unavailable, "valid": data["valid"],
            "mode": "simulation" if self.simulate else "real",
        }, observations=observation.model_dump(mode="json"), timestamp=stamp)
        self.logs.emit("rule_evaluations", "rules_evaluated", {
            "rules": [asdict(result) for result in results], "data_failure": data, "recovery": recovery,
        }, observations=evidence, timestamp=stamp)
        strongest = active[0] if active else None
        decision = {
            "previous": previous, "state": state, "active_rules": [rule.rule_id for rule in active],
            "reason": ("verified stable operation" if previous == "RECOVERY" and state == "HEALTHY"
                       else f"confirmed {strongest.severity.lower()} condition {strongest.rule_id}"
                       if strongest and state == strongest.severity
                       else "required observations unavailable" if state == "UNKNOWN"
                       else "verifying stable operation" if state == "RECOVERY"
                       else "observation incomplete; held current state" if not data["valid"]
                       else "no confirmed abnormal condition"),
        }
        severity = state if state in {"WARNING", "CRITICAL", "UNKNOWN"} else None
        self.logs.emit("agent_decisions", "health_decision", decision,
                       observations=evidence, severity=severity, timestamp=stamp)
        if previous != state:
            self.logs.emit("state_transitions", "health_state_changed", decision,
                           observations=evidence, severity=severity, timestamp=stamp)
        snapshots = {"storage": self.storage_snapshot, "components": self.component_snapshot,
                     "network": self.network_snapshot, "database": self.database_snapshot,
                     "project": self.project_snapshot}
        ready = all(snapshot is None or snapshot.done() for snapshot in snapshots.values())
        installed_drives = None
        if not self.startup_reported and ready and self.storage_report and self.storage_snapshot is None:
            try:
                snapshot = json.loads(self.storage_report.read_text())
                if time.time() <= snapshot["expires_at"]:
                    installed_drives = snapshot["drives"]
            except (OSError, ValueError, TypeError, KeyError):
                pass
            if installed_drives is None and self.storage_report.parent.is_dir():
                if self.storage_report_deadline is None:
                    self.storage_report_deadline = now + 15
                ready = now >= self.storage_report_deadline
        if not self.startup_reported and ready:
            readings = {name: snapshot.result() for name, snapshot in snapshots.items()
                        if snapshot is not None}
            report_state = state if data["valid"] or state == "CRITICAL" else "UNKNOWN"
            if installed_drives is not None:
                readings["storage"] = installed_drives
            elif self.storage_report and "storage" not in readings:
                readings["storage_reason"] = (
                    "No fresh SMART snapshot. Check cpu-health-storage.service or rerun setup with --storage."
                )
            if "filesystems" in observation.details:
                readings["filesystems"] = observation.details["filesystems"]
            message = format_health_report(self.settings, report_state, stamp, values, **readings)
            document = (format_report_card(self.settings, report_state, stamp, values, **readings)
                        if self.settings.telegram_enabled or self.report_image or self.report_pdf else None)
            self.startup_reported = True
            self.notifications.submit("startup", message, None, {**evidence, **readings}, parse_mode="HTML",
                                      report_html=document, report_image=self.report_image, report_pdf=self.report_pdf)
        for result in active:
            if result.activated:
                plan = self.maintenance.plan(result, observation)
                incident = self.logs.emit("incidents", "incident_opened", plan, severity=result.severity,
                                          observations=plan["supporting_observations"], timestamp=stamp)
                self.logs.emit("maintenance", "recommendation", {**plan, "incident_id": incident["event_id"]},
                               severity=result.severity, observations=plan["supporting_observations"],
                               timestamp=stamp)
                # Keep lower severity activations in the incident log while a
                # critical condition is driving the state.
                if strongest.severity == result.severity or result.rule_id.startswith("CPU-012"):
                    title = ("⚠️ EARLY CPU THERMAL RISK" if result.rule_id == "CPU-010" else
                             f"CPU HARDWARE ERROR {result.severity}" if result.rule_id.startswith("CPU-012")
                             else f"CPU HEALTH {result.severity}")
                    self.alert(f"activate:{result.rule_id}", title, state, observation, values,
                               result.severity, plan)
            if previous == "CRITICAL" and state == "WARNING" and result is strongest and not result.activated:
                plan = self.maintenance.plan(result, observation)
                self.alert(f"downgrade:{result.rule_id}", "⚠️ CPU HEALTH WARNING", state,
                           observation, values, "WARNING", plan)
        if data["active"] and not self.data_alerted:
            plan = {"rule_id": data["rule_id"], "duration_seconds": data["missing_intervals"] *
                    self.settings.monitor_interval_seconds, "explanation": "Required data unavailable or stale.",
                    "recommended_action": "Check kernel interfaces, service permissions and collection delays.",
                    "supporting_observations": data}
            self.alert("data_failure", "CPU MONITORING DATA FAILURE", state, observation, values, "UNKNOWN", plan)
        self.data_alerted = data["active"]
        if self.filesystem is not None and not stale:
            self.filesystem.observe(observation, now)
        if previous in {"WARNING", "CRITICAL", "UNKNOWN", "RECOVERY"} or state == "RECOVERY":
            self.logs.emit("recovery", "recovery_verified" if recovery["complete"] and state == "HEALTHY"
                           else "recovery_check", recovery, observations=evidence, timestamp=stamp)
        if previous == "RECOVERY" and state == "HEALTHY":
            self.alert("recovery", "✅ CPU RECOVERY VERIFIED", state, observation, values, plan={
                "rule_id": recovery["rule_id"], "duration_seconds": recovery["stable_seconds"],
                "explanation": "The verification window completed with stable observations.",
                "recommended_action": "Review the incident and continue routine monitoring.",
            })
        fields = " ".join(
            f"{label}={value:.1f}{unit}" if value is not None else f"{label}=unavailable"
            for label, value, unit in (("CPU", evidence["utilization_pct"], "%"),
                                       ("temp", evidence["temperature_c"], "°C"),
                                       ("load/core", evidence["normalized_load"], ""))
        )
        rules = ",".join(item.rule_id for item in active) or ("CPU-013" if data["active"] else "—")
        phase = observation.details.get("simulation_phase")
        print(f"{stamp.isoformat()} {self.settings.server_name} {state:12} {fields} rules={rules}"
              f"{' simulation=' + phase if phase else ''}", flush=True)

    def run(self, stop, samples=None):
        startup = datetime.now(timezone.utc)
        self.logs.emit("agent_decisions", "agent_started", {
            "mode": "simulation" if self.simulate else "real", "fsm_backend": self.decision.fsm.backend,
        }, timestamp=startup)
        try:
            if self.simulate:
                for index, (elapsed, sample) in enumerate(observations(startup, 5.0)):
                    if stop.is_set() or (samples is not None and index >= samples):
                        break
                    self.tick(sample, elapsed)
            else:
                self.run_real(stop, samples)
        finally:
            self.notifications.close()
            self.logs.emit("agent_decisions", "agent_stopped", {"reason": "monitoring loop exited"})

    def run_real(self, stop, samples):
        interval = self.settings.monitor_interval_seconds
        self.prime()
        if stop.wait(interval):
            return
        deadline = time.monotonic()
        count = 0
        while not stop.is_set() and (samples is None or count < samples):
            self.real_tick()
            count += 1
            if samples is not None and count >= samples:
                break
            deadline += interval
            now = time.monotonic()
            if deadline <= now:
                deadline += (int((now - deadline) / interval) + 1) * interval
            stop.wait(max(0, deadline - now))

    def prime(self):
        try:
            self.initialize_perception()
        except Exception as error:
            self.error("collector_initialization", error)

    def real_tick(self):
        begin = time.monotonic()
        try:
            observation = self.collect()
        except Exception as error:
            self.error("collection", error)
            keys = self.reasoning.knowledge.data_failure.required_metrics
            reason = f"collection failed ({type(error).__name__})"
            observation = Observation(
                timestamp=datetime.now(timezone.utc),
                metrics=dict.fromkeys(keys),
                unavailable=dict.fromkeys(keys, reason),
            )
        now = time.monotonic()
        try:
            self.tick(observation, now, stale=now - begin > self.reasoning.stale_after)
            self.logs.prune()
        except Exception as error:
            self.error("monitoring_cycle", error)
