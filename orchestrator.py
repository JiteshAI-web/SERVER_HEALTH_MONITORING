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
from agents.health_report import (
    _compute_assessment,
    build_status_caption,
    format_a4_report,
    format_health_report,
    format_report_card,
)
from agents.perception import PerceptionAgent
from agents.reasoning import ReasoningAgent
from agents.telegram_bot import TelegramBotListener, report_keyboard, server_token
from agents.verification import VerificationAgent
from collectors.simulation import observations
from models import Observation
from agents.filesystem import FilesystemRules
from utils.live_state import LiveHealthStore
from utils.log_inspector import summarize_logs


class Orchestrator:
    def __init__(self, settings, knowledge, logs, simulate=False, *, storage_snapshot=None, component_snapshot=None, network_snapshot=None,
                 database_snapshot=None, filesystem_rules=None, report_image=None, report_pdf=None, project_snapshot=None,
                 storage_report=None, live_state=None):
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
        self.live_state = live_state if live_state is not None else LiveHealthStore()
        self.latest_readings = {}
        self.analysis = AnalysisAgent(settings)
        self.reasoning = ReasoningAgent(knowledge, settings)
        self.decision = DecisionAgent(VerificationAgent(knowledge.recovery))
        self.maintenance = MaintenanceAgent(knowledge)
        self.notifications = NotificationAgent(settings, logs, simulate)
        unified = bool(not simulate and settings.telegram_unified_reports)
        self.filesystem = FilesystemRules(filesystem_rules, settings, logs, self.notifications,
                                          suppress_alerts=unified) if filesystem_rules else None
        self.storage_report_deadline = None
        self._was_failing = False
        self._reported_overall = None
        self._reported_failures = ()
        self._failing_domains = set()
        self._last_failure_report_at = None
        self._storage_report_mtime = None
        self.bot_listener = (
            TelegramBotListener(settings, logs, self.live_report_snapshot)
            if settings.telegram_enabled and settings.telegram_interactive and not simulate else None
        )

    def alert(self, key, title, state, observation, values, severity=None, plan=None):
        message = format_alert(self.settings, title, state, observation.timestamp, values, plan)
        evidence = {name: values.get(name) for name in ("utilization_pct", "temperature_c", "normalized_load")}
        if plan:
            evidence.update(plan.get("supporting_observations", {}))
        self.notifications.submit(key, message, severity, evidence)

    _DOMAIN_LABELS = {
        "CPU": "CPU",
        "DB": "Internal Database",
        "Internal Database": "Internal Database",
        "NET": "Network",
        "Network": "Network",
        "FS": "Storage",
        "Storage": "Storage",
        "storage": "Storage",
        "RAM": "RAM",
        "PSU": "Power / PSU",
        "GPU": "GPU",
        "APP": "Project Service",
        "Project Service": "Project Service",
    }

    @staticmethod
    def _is_optional_unexposed(incident):
        domain = incident.get("domain")
        explanation = (incident.get("explanation") or "").lower()
        return domain in {"GPU", "PSU"} and (
            "no supported gpu sensor" in explanation or "no psu alarm interface" in explanation
        )

    def _assessment_signature(self, state, values, readings, incidents):
        info = _compute_assessment(state, values, incidents=incidents, **readings)
        failing = [
            inc for inc in info["incidents"]
            if inc.get("severity") in {"CRITICAL", "WARNING", "UNKNOWN"}
            and not self._is_optional_unexposed(inc)
        ]
        sig = tuple(sorted(
            (inc.get("domain", ""), inc.get("resource", ""), inc.get("rule_id", ""), inc.get("severity", ""))
            for inc in failing
        ))
        labels = {self._DOMAIN_LABELS.get(inc.get("domain", ""), inc.get("domain", "")) for inc in failing}
        labels.discard("")
        return info, sig, labels

    def _submit_visual_report(self, key, report_state, stamp, values, readings, incidents, *,
                              report_type="Startup Snapshot", recovery_note=None, bypass_cooldown=False):
        message = format_health_report(self.settings, report_state, stamp, values, **readings)
        need_visual = self.settings.telegram_enabled or self.report_image or self.report_pdf
        document = (format_report_card(self.settings, report_state, stamp, values,
                                       incidents=incidents, report_type=report_type,
                                       recovery_note=recovery_note, **readings)
                    if need_visual else None)
        a4_document = (format_a4_report(self.settings, report_state, stamp, values,
                                        incidents=incidents, report_type=report_type,
                                        log_summary=summarize_logs(self.logs.directory, self.settings),
                                        **readings)
                       if self.report_pdf else None)
        caption = (build_status_caption(self.settings, report_state, stamp,
                                        incidents=incidents, report_type=report_type,
                                        recovery_note=recovery_note, **readings)
                   if self.settings.telegram_enabled and not self.simulate else None)
        keyboard = (report_keyboard(server_token(self.settings.server_id, self.settings.server_name))
                    if self.settings.telegram_enabled and self.settings.telegram_interactive and not self.simulate
                    else None)
        severity = report_state if report_state in {"WARNING", "CRITICAL", "UNKNOWN"} else None
        self.notifications.submit(
            key, message, severity, {**readings}, parse_mode="HTML",
            report_html=document, report_image=self.report_image, report_pdf=self.report_pdf,
            report_caption=caption, reply_markup=keyboard, report_a4_html=a4_document,
            bypass_cooldown=bypass_cooldown,
        )

    def _refresh_storage_report(self):
        if not (self.storage_report and self.storage_snapshot is None):
            return
        try:
            mtime = self.storage_report.stat().st_mtime
            if mtime == self._storage_report_mtime:
                return
            snapshot = json.loads(self.storage_report.read_text())
            if time.time() <= snapshot["expires_at"]:
                self._storage_report_mtime = mtime
                self.live_state.update_domain(
                    "storage", snapshot["drives"], active_incidents=snapshot.get("incidents") or [],
                )
        except (OSError, ValueError, TypeError, KeyError):
            pass

    def _evaluate_unified_report(self, now, stamp):
        self._refresh_storage_report()
        snap = self.live_report_snapshot()
        if snap is None:
            return
        info, sig, labels = self._assessment_signature(
            snap["state"], snap["values"], snap["readings"], snap["incidents"],
        )
        overall = info["overall"]
        is_failing = overall in {"CRITICAL", "WARNING", "UNKNOWN"}
        if is_failing:
            self._failing_domains.update(labels)
            escalated = self._reported_overall != "CRITICAL" and overall == "CRITICAL"
            new_issue = bool(set(sig) - set(self._reported_failures))
            coalesced = (self._last_failure_report_at is None or now - self._last_failure_report_at >= 30.0)
            if not self._was_failing or escalated or (new_issue and coalesced):
                domains_text = ", ".join(sorted(self._failing_domains))
                report_type = f"Failure Alert · {domains_text}" if domains_text else "Failure Alert"
                self._submit_visual_report(
                    "unified_failure", overall, stamp, snap["values"], snap["readings"],
                    snap["incidents"], report_type=report_type, bypass_cooldown=True,
                )
                self._was_failing = True
                self._reported_overall = overall
                self._reported_failures = sig
                self._last_failure_report_at = now
        elif self._was_failing and overall == "HEALTHY":
            restored = ", ".join(sorted(self._failing_domains))
            recovery_note = (f"{restored} restored to HEALTHY. All monitored components are operating normally."
                             if restored else "All monitored components restored to HEALTHY.")
            report_type = f"Restored · {restored}" if restored else "Recovery Verified"
            self._submit_visual_report(
                "unified_recovery", overall, stamp, snap["values"], snap["readings"],
                snap["incidents"], report_type=report_type, recovery_note=recovery_note,
                bypass_cooldown=True,
            )
            self._was_failing = False
            self._reported_overall = "HEALTHY"
            self._reported_failures = ()
            self._failing_domains.clear()
            self._last_failure_report_at = None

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
        if self.filesystem is not None and not stale:
            self.filesystem.observe(observation, now)
        active_plans = [self.maintenance.plan(result, observation) for result in active]
        cpu_report_state = state if data["valid"] or state == "CRITICAL" else "UNKNOWN"
        fs_snapshot = (self.filesystem.current_snapshot() if self.filesystem is not None
                       else observation.details.get("filesystems"))
        self.live_state.update_cpu(
            state=cpu_report_state, timestamp=stamp, values=values,
            active_rules=active_plans, data_failure=data,
            filesystems=fs_snapshot,
            fs_monitors=self.filesystem.monitors if self.filesystem is not None else None,
        )
        snapshots = {"storage": self.storage_snapshot, "components": self.component_snapshot,
                     "network": self.network_snapshot, "database": self.database_snapshot,
                     "project": self.project_snapshot}
        ready = all(snapshot is None or snapshot.done() for snapshot in snapshots.values())
        installed_drives = None
        installed_incidents = []
        if not self.startup_reported and ready and self.storage_report and self.storage_snapshot is None:
            try:
                snapshot = json.loads(self.storage_report.read_text())
                if time.time() <= snapshot["expires_at"]:
                    installed_drives = snapshot["drives"]
                    installed_incidents = snapshot.get("incidents") or []
            except (OSError, ValueError, TypeError, KeyError):
                pass
            if installed_drives is None and self.storage_report.parent.is_dir():
                if self.storage_report_deadline is None:
                    self.storage_report_deadline = now + 15
                ready = now >= self.storage_report_deadline
        just_started = False
        if not self.startup_reported and ready:
            readings = {name: snapshot.result() for name, snapshot in snapshots.items()
                        if snapshot is not None}
            report_state = cpu_report_state
            if installed_drives is not None:
                readings["storage"] = installed_drives
                if installed_incidents:
                    self.live_state.update_domain("storage", installed_drives, active_incidents=installed_incidents)
            elif self.storage_report and "storage" not in readings:
                readings["storage_reason"] = (
                    "No fresh SMART snapshot. Check cpu-health-storage.service or rerun setup with --storage."
                )
            if fs_snapshot is not None:
                readings["filesystems"] = fs_snapshot
            self.latest_readings = dict(readings)
            live = self.live_state.snapshot()
            incidents = live["incidents"]
            self.startup_reported = True
            just_started = True
            self._submit_visual_report("startup", report_state, stamp, values, readings, incidents)
            info, sig, labels = self._assessment_signature(report_state, values, readings, incidents)
            self._reported_overall = info["overall"]
            self._reported_failures = sig
            self._was_failing = info["overall"] in {"CRITICAL", "WARNING", "UNKNOWN"}
            self._failing_domains = set(labels) if self._was_failing else set()
        use_legacy_alerts = self.simulate or not self.settings.telegram_unified_reports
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
                if use_legacy_alerts and (strongest.severity == result.severity or result.rule_id.startswith("CPU-012")):
                    title = ("⚠️ EARLY CPU THERMAL RISK" if result.rule_id == "CPU-010" else
                             f"CPU HARDWARE ERROR {result.severity}" if result.rule_id.startswith("CPU-012")
                             else f"CPU HEALTH {result.severity}")
                    self.alert(f"activate:{result.rule_id}", title, state, observation, values,
                               result.severity, plan)
            if use_legacy_alerts and previous == "CRITICAL" and state == "WARNING" and result is strongest and not result.activated:
                plan = self.maintenance.plan(result, observation)
                self.alert(f"downgrade:{result.rule_id}", "⚠️ CPU HEALTH WARNING", state,
                           observation, values, "WARNING", plan)
        if data["active"] and not self.data_alerted and use_legacy_alerts:
            plan = {"rule_id": data["rule_id"], "duration_seconds": data["missing_intervals"] *
                    self.settings.monitor_interval_seconds, "explanation": "Required data unavailable or stale.",
                    "recommended_action": "Check kernel interfaces, service permissions and collection delays.",
                    "supporting_observations": data}
            self.alert("data_failure", "CPU MONITORING DATA FAILURE", state, observation, values, "UNKNOWN", plan)
        self.data_alerted = data["active"]
        if previous in {"WARNING", "CRITICAL", "UNKNOWN", "RECOVERY"} or state == "RECOVERY":
            self.logs.emit("recovery", "recovery_verified" if recovery["complete"] and state == "HEALTHY"
                           else "recovery_check", recovery, observations=evidence, timestamp=stamp)
        if previous == "RECOVERY" and state == "HEALTHY" and use_legacy_alerts:
            self.alert("recovery", "✅ CPU RECOVERY VERIFIED", state, observation, values, plan={
                "rule_id": recovery["rule_id"], "duration_seconds": recovery["stable_seconds"],
                "explanation": "The verification window completed with stable observations.",
                "recommended_action": "Review the incident and continue routine monitoring.",
            })
        if not use_legacy_alerts and self.startup_reported and not just_started:
            self._evaluate_unified_report(now, stamp)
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

    def live_report_snapshot(self):
        live = self.live_state.snapshot()
        cpu = live["cpu"]
        if cpu is None:
            return None
        readings = dict(self.latest_readings)
        for domain in ("storage", "components", "network", "database", "project"):
            if domain in live["domains"]:
                readings[domain] = live["domains"][domain]
        if live["filesystems"]:
            readings["filesystems"] = live["filesystems"]
        if self.storage_report and self.storage_snapshot is None and "storage" not in live["domains"]:
            try:
                snapshot = json.loads(self.storage_report.read_text())
                if time.time() <= snapshot["expires_at"]:
                    readings["storage"] = snapshot["drives"]
                    readings.pop("storage_reason", None)
                    if snapshot.get("incidents"):
                        self.live_state.update_domain(
                            "storage", snapshot["drives"], active_incidents=snapshot["incidents"],
                        )
                        live = self.live_state.snapshot()
                else:
                    readings["storage_reason"] = (
                        "No fresh SMART snapshot. Check cpu-health-storage.service or rerun setup with --storage."
                    )
            except (OSError, ValueError, TypeError, KeyError):
                pass
        return {
            "state": cpu["state"],
            "timestamp": cpu["timestamp"],
            "values": cpu["values"],
            "readings": readings,
            "incidents": live["incidents"],
        }

    def run(self, stop, samples=None):
        startup = datetime.now(timezone.utc)
        self.logs.emit("agent_decisions", "agent_started", {
            "mode": "simulation" if self.simulate else "real", "fsm_backend": self.decision.fsm.backend,
        }, timestamp=startup)
        if self.bot_listener is not None:
            self.bot_listener.start()
        try:
            if self.simulate:
                for index, (elapsed, sample) in enumerate(observations(startup, 5.0)):
                    if stop.is_set() or (samples is not None and index >= samples):
                        break
                    self.tick(sample, elapsed)
            else:
                self.run_real(stop, samples)
        finally:
            if self.bot_listener is not None:
                self.bot_listener.close()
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
