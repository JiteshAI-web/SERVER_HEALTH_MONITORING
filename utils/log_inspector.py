"""Read and summarize local JSONL and error logs across all monitoring channels."""
from collections import deque
from datetime import datetime, timezone
from html import escape
import json
from pathlib import Path

INCIDENT_GLOBS = (
    ("CPU", "incidents.jsonl"),
    ("Filesystem", "filesystem_incidents.jsonl"),
    ("Storage", "storage/storage_incidents.jsonl"),
    ("Components", "components/component_incidents.jsonl"),
    ("Network", "network/network_incidents.jsonl"),
    ("Database", "database/app_db_incidents.jsonl"),
    ("Project", "project/project_incidents.jsonl"),
)

TRANSITION_GLOBS = (
    ("CPU", "state_transitions.jsonl"),
    ("Filesystem", "filesystem_decisions.jsonl"),
    ("Storage", "storage/storage_decisions.jsonl"),
    ("Components", "components/component_decisions.jsonl"),
    ("Network", "network/network_decisions.jsonl"),
    ("Database", "database/app_db_decisions.jsonl"),
    ("Project", "project/project_decisions.jsonl"),
)

NOTIFICATION_LOGS = (
    "notifications.jsonl",
    "storage/notifications.jsonl",
    "components/notifications.jsonl",
    "network/notifications.jsonl",
    "database/notifications.jsonl",
    "project/notifications.jsonl",
)

ERROR_LOGS = (
    "errors.log",
    "storage/errors.log",
    "components/errors.log",
    "network/errors.log",
    "database/errors.log",
    "project/errors.log",
)


def _tail_jsonl(path, limit=40):
    if not path.is_file():
        return []
    rows = deque(maxlen=limit)
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return list(rows)


def _format_ts(iso_text, settings):
    try:
        dt = datetime.fromisoformat(iso_text)
        return settings.report_time(dt).strftime("%d %b %H:%M:%S %Z")
    except (TypeError, ValueError):
        return str(iso_text or "unknown")


def summarize_logs(logs_dir: Path, settings, *, max_incidents=10, max_transitions=10, max_errors=8):
    """Aggregate recent incidents, state changes, notification errors, and error logs."""
    incidents = []
    transitions = []
    errors = []
    delivery_failures = []
    channel_stats = []

    for label, rel in INCIDENT_GLOBS:
        path = logs_dir / rel
        rows = _tail_jsonl(path, limit=30)
        if rows:
            channel_stats.append({"channel": f"{label} incidents", "count": len(rows), "path": rel})
        for row in rows:
            result = row.get("result") or {}
            obs = row.get("supporting_observations") or {}
            event_type = row.get("event_type", "")
            if "recovery" in event_type:
                continue
            rule_id = result.get("rule_id") or obs.get("rule_id") or event_type
            resource = obs.get("resource") or obs.get("drive") or label
            detail = (result.get("explanation")
                      or result.get("reason")
                      or (f"Missing: {', '.join(result.get('missing_metrics', []))}" if result.get("missing_metrics") else "")
                      or event_type)
            incidents.append({
                "timestamp": row.get("timestamp", ""),
                "time": _format_ts(row.get("timestamp"), settings),
                "domain": label,
                "resource": str(resource),
                "severity": row.get("severity") or result.get("severity") or "INFO",
                "rule_id": str(rule_id),
                "detail": str(detail),
                "action": str(result.get("recommended_action") or ""),
            })

    for label, rel in TRANSITION_GLOBS:
        path = logs_dir / rel
        rows = _tail_jsonl(path, limit=40)
        if rows:
            channel_stats.append({"channel": f"{label} decisions", "count": len(rows), "path": rel})
        for row in rows:
            result = row.get("result") or {}
            obs = row.get("supporting_observations") or {}
            prev = result.get("previous")
            curr = result.get("state")
            if prev and curr and prev != curr:
                transitions.append({
                    "timestamp": row.get("timestamp", ""),
                    "time": _format_ts(row.get("timestamp"), settings),
                    "domain": label,
                    "resource": str(obs.get("resource") or obs.get("drive") or label),
                    "previous": prev,
                    "state": curr,
                    "reason": str(result.get("reason") or ", ".join(result.get("active_rules") or []) or ""),
                })

    for rel in ERROR_LOGS:
        path = logs_dir / rel
        for row in _tail_jsonl(path, limit=20):
            result = row.get("result") or {}
            errors.append({
                "timestamp": row.get("timestamp", ""),
                "time": _format_ts(row.get("timestamp"), settings),
                "source": rel,
                "operation": str(result.get("operation") or row.get("event_type") or "error"),
                "message": str(result.get("message") or result.get("exception") or result),
            })

    for rel in NOTIFICATION_LOGS:
        path = logs_dir / rel
        for row in _tail_jsonl(path, limit=30):
            result = row.get("result") or {}
            if result.get("delivery") in {"failed", "dropped", "pdf_error"}:
                delivery_failures.append({
                    "timestamp": row.get("timestamp", ""),
                    "time": _format_ts(row.get("timestamp"), settings),
                    "alert_key": str(result.get("alert_key") or ""),
                    "delivery": str(result.get("delivery")),
                    "reason": str(result.get("reason") or ""),
                })

    incidents.sort(key=lambda item: item["timestamp"], reverse=True)
    transitions.sort(key=lambda item: item["timestamp"], reverse=True)
    errors.sort(key=lambda item: item["timestamp"], reverse=True)
    delivery_failures.sort(key=lambda item: item["timestamp"], reverse=True)

    return {
        "incidents": incidents[:max_incidents],
        "transitions": transitions[:max_transitions],
        "errors": errors[:max_errors],
        "delivery_failures": delivery_failures[:5],
        "channels": channel_stats,
        "total_incidents": len(incidents),
        "total_errors": len(errors),
    }


def format_failure_logs_telegram(summary, settings):
    """Format failure, incident, and state-transition logs for Telegram HTML."""
    now_label = settings.report_time(datetime.now(timezone.utc)).strftime("%d %b %Y, %I:%M:%S %p %Z")
    lines = [
        f"📋 <b>Server Failure &amp; Incident Logs</b>",
        f"Server: <b>{escape(settings.server_name)}</b> ({escape(settings.server_group)})",
        f"Checked: <i>{escape(now_label)}</i>",
        "",
    ]
    incidents = summary["incidents"]
    if incidents:
        lines.append(f"🚨 <b>Recent Incidents / Failures ({summary['total_incidents']})</b>")
        for item in incidents[:6]:
            lines.append(
                f"• <b>[{escape(item['severity'])}]</b> {escape(item['domain'])} ({escape(item['resource'])}) "
                f"· <code>{escape(item['rule_id'])}</code> · {escape(item['time'])}\n"
                f"  {escape(item['detail'][:180])}"
            )
    else:
        lines.append("✅ <b>Incidents:</b> No failure or rule incidents recorded in logs.")

    errors = summary["errors"]
    lines.append("")
    if errors:
        lines.append(f"⚠️ <b>Collector / Runtime Errors ({summary['total_errors']})</b>")
        for err in errors[:4]:
            lines.append(
                f"• <code>{escape(err['operation'])}</code> ({escape(err['time'])}): "
                f"{escape(err['message'][:160])}"
            )
    else:
        lines.append("✅ <b>Runtime Errors:</b> None recorded in errors.log.")

    if summary["delivery_failures"]:
        lines.append("")
        lines.append("📡 <b>Notification Delivery Issues</b>")
        for item in summary["delivery_failures"][:3]:
            lines.append(
                f"• <code>{escape(item['alert_key'])}</code> · {escape(item['delivery'])} "
                f"({escape(item['reason'])}) · {escape(item['time'])}"
            )

    transitions = summary["transitions"]
    lines.append("")
    if transitions:
        lines.append("🔁 <b>Latest FSM State Transitions</b>")
        for tr in transitions[:6]:
            reason = f" — {escape(tr['reason'][:80])}" if tr["reason"] else ""
            lines.append(
                f"• {escape(tr['domain'])} ({escape(tr['resource'])}): "
                f"<code>{escape(tr['previous'])} → {escape(tr['state'])}</code> · {escape(tr['time'])}{reason}"
            )
    else:
        lines.append("ℹ️ <b>State Transitions:</b> No transitions recorded yet.")

    text = "\n".join(lines)
    if len(text) > 3950:
        text = text[:3900] + "\n\n<i>…truncated. Download Full Logs for complete details.</i>"
    return text


def build_full_log_bundle(logs_dir: Path, settings, *, max_lines_per_file=150):
    """Build a complete, readable plain-text log bundle from all monitoring log files."""
    now_label = settings.report_time(datetime.now(timezone.utc)).strftime("%d %b %Y, %I:%M:%S %p %Z")
    sections = [
        "=" * 72,
        f"SERVER HEALTH MONITORING — FULL LOG EXPORT",
        f"Server: {settings.server_name} ({settings.server_group})",
        f"Server ID: {settings.server_id}",
        f"Exported: {now_label}",
        f"Log Directory: {logs_dir}",
        "=" * 72,
        "",
    ]

    summary = summarize_logs(logs_dir, settings, max_incidents=50, max_transitions=50, max_errors=50)
    sections.append(f"SUMMARY: {summary['total_incidents']} incident(s), {summary['total_errors']} runtime error(s)")
    sections.append("")

    log_files = sorted(
        list(logs_dir.glob("*.jsonl"))
        + list(logs_dir.glob("*.log"))
        + list(logs_dir.glob("*/*.jsonl"))
        + list(logs_dir.glob("*/*.log"))
    )
    if not log_files:
        sections.append("No log files found.")
        return "\n".join(sections)

    for path in log_files:
        rel = path.relative_to(logs_dir)
        lines = deque(maxlen=max_lines_per_file)
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    stripped = line.rstrip("\n")
                    if stripped:
                        lines.append(stripped)
        except OSError as error:
            sections.append(f"--- {rel} (unreadable: {error}) ---")
            continue
        sections.append(f"--- {rel} (latest {len(lines)} entries) ---")
        for raw in lines:
            try:
                record = json.loads(raw)
                ts = _format_ts(record.get("timestamp"), settings)
                etype = record.get("event_type", "")
                sev = record.get("severity") or "-"
                res = json.dumps(record.get("result"), ensure_ascii=False)
                obs = json.dumps(record.get("supporting_observations"), ensure_ascii=False)
                if len(obs) > 300:
                    obs = obs[:297] + "..."
                sections.append(f"[{ts}] [{sev}] {etype} | result={res} | obs={obs}")
            except ValueError:
                sections.append(raw)
        sections.append("")

    return "\n".join(sections)
