"""Render Telegram health reports, visual status cards, and A4 PDF reports."""
from html import escape
from textwrap import shorten

from agents.notification import STATE_ICONS


STATE_ORDER = ("CRITICAL", "WARNING", "UNKNOWN", "INITIALIZING", "CHECKING", "RECOVERY", "HEALTHY", "DISABLED")
SEVERITY_RANK = {"CRITICAL": 0, "UNKNOWN": 1, "INITIALIZING": 1, "WARNING": 2, "CHECKING": 2, "RECOVERY": 3, "HEALTHY": 4, "DISABLED": 5}


def compact(value, width):
    return escape(shorten(str(value), width=width, placeholder="…"), quote=False)


def normalize_state(state):
    if state == "INITIALIZING":
        return "UNKNOWN"
    return state or "UNKNOWN"


def worst_state(states, default="UNKNOWN"):
    valid = [normalize_state(item) for item in states if item and item != "DISABLED"]
    if not valid:
        return default
    return min(valid, key=lambda item: SEVERITY_RANK.get(item, 99))


def state_label(state):
    state = normalize_state(state)
    return f"{STATE_ICONS.get(state, '⚪')} <b>{escape(state)}</b>"


def summarize(rows, render, limit):
    if rows is None:
        return ["⚪ Monitoring disabled"]
    if not rows:
        return ["⚪ No resources reported"]
    ordered = sorted(rows, key=lambda row: STATE_ORDER.index(row["state"]) if row["state"] in STATE_ORDER else 99)
    lines = [render(row) for row in ordered[:limit]]
    if len(ordered) > limit:
        lines.append(f"+{len(ordered) - limit} more in local logs")
    return lines


def resource_line(row):
    return (f"{state_label(row['state'])} · {compact(row['name'], 38)}\n"
            f"{compact(row['summary'], 120)}")


def drive_line(drive):
    detail = f"SMART: {compact(drive['smart'], 20)} · Temp: {compact(drive['temperature'], 20)}"
    if drive.get("reason"):
        detail += f" · {compact(drive['reason'], 75)}"
    return (f"{state_label(drive['state'])} · {compact(drive['name'], 38)} "
            f"({compact(drive['media'], 12)})\n{detail}")


def capacity_label(value):
    if value is None:
        return "Unavailable"
    for unit, scale in (("TiB", 2**40), ("GiB", 2**30), ("MiB", 2**20), ("KiB", 2**10)):
        if value >= scale:
            return f"{value / scale:,.2f} {unit}"
    return f"{value:,} B"


def capacity_mounts(filesystems):
    return sorted(filesystems.get("mounts", []),
                  key=lambda row: (row["mount"] != "/", -(row.get("used_pct") or 0), row["mount"]))


def format_health_report(settings, state, timestamp, values, *, storage=None, components=None, network=None,
                         database=None, filesystems=None, project=None, storage_reason=None):
    def reading(metric, unit):
        value = values.get(metric)
        return "unavailable" if value is None else f"{value:.1f}{unit}"

    stamp = settings.report_time(timestamp)
    ram = None if components is None else [row for row in components if row["domain"] == "RAM"]
    sections = [
        ["🖥 <b>Server health report</b>",
         f"<b>{compact(settings.server_name, 70)}</b> · {compact(settings.project_name or settings.server_group, 60)}",
         f"<i>Startup snapshot · {stamp:%d %b %Y, %I:%M:%S %p %Z}</i>"],
        [f"⚙️ <b>CPU</b> · {state_label(state)}",
         f"CPU Utilization: {reading('utilization_pct', '%')} · CPU Temperature: {reading('temperature_c', '°C')}"],
        ["🧠 <b>RAM</b>", *summarize(ram, resource_line, 1)],
        ["🌐 <b>Network</b>", *summarize(network, resource_line, 4)],
        ["💾 <b>SSD / HDD</b>", *(summarize(storage, drive_line, 4) if storage_reason is None
                                  else [f"⚪ {escape(storage_reason)}"])],
    ]
    if project is not None:
        sections.insert(1, ["<b>Project service</b>", resource_line(project)])
    if filesystems is not None:
        mounts = capacity_mounts(filesystems)
        capacity = ["<b>Filesystem capacity</b>"]
        for row in mounts[:4]:
            capacity.append(f"{compact(row['mount'], 44)} · Used {capacity_label(row.get('used_bytes'))} · "
                            f"Available {capacity_label(row.get('available_bytes'))}")
        if len(mounts) > 4:
            capacity.append(f"+{len(mounts) - 4} more in local logs")
        if not mounts:
            capacity.append(compact(filesystems.get("reason") or "No readings", 120))
        sections.append(capacity)
    if database is None:
        sections.append(["🗄 <b>Internal database</b>",
                         "⚪ Monitoring disabled · Set APP_DB_ENABLED=true in the agent environment file."])
    else:
        query_status = {1: "Query passed", 0: "Query failed"}.get(database["query_ok"], "Query unavailable")
        latency = database["query_round_trip_ms"]
        detail = query_status if latency is None else f"{query_status} · {latency:.0f} ms"
        sections.append([f"🗄 <b>Internal database</b> · {state_label(database['state'])}", detail])
    return "\n\n".join("\n".join(section) for section in sections)


def _is_unexposed_optional(row):
    if row.get("domain") not in {"GPU", "PSU"}:
        return False
    summary = (row.get("summary") or "").lower()
    if "no supported gpu sensor" in summary or "no psu alarm interface" in summary:
        return True
    metrics = row.get("metrics")
    if isinstance(metrics, dict) and normalize_state(row.get("state")) == "UNKNOWN":
        return all(value is None for value in metrics.values())
    return False


def _extract_network_summary(network):
    if network is None:
        return {
            "state": "DISABLED",
            "checks": [],
            "ip": "Monitoring disabled",
            "gateway": "—",
            "dns": "—",
        }
    if not network:
        return {
            "state": "UNKNOWN",
            "checks": [{"ok": None, "text": "No network resources reported"}],
            "ip": "Unavailable",
            "gateway": "Unavailable",
            "dns": "Unavailable",
        }
    overall = worst_state([row.get("state") for row in network])
    checks = []
    ips = []
    gateway = "Unavailable"
    dns = "Unavailable"

    for row in network:
        name = row.get("name", "")
        st = normalize_state(row.get("state"))
        details = row.get("details") or {}
        metrics = row.get("metrics") or {}
        ok = st == "HEALTHY"

        if "internet_probes" in details or name == "Internet":
            probes = details.get("internet_probes") or []
            if probes:
                reached = sum(1 for p in probes if p.get("reachable") == 1)
                total = len(probes)
                label = "Reachable" if metrics.get("internet_reachable") == 1 else "Unreachable"
                checks.append({"ok": metrics.get("internet_reachable") == 1,
                               "text": f"Internet: {label} ({reached}/{total} probes)"})
            else:
                checks.append({"ok": ok, "text": f"Internet: {row.get('summary', st)}"})
        elif "routes" in details or name == "host":
            routes = details.get("routes")
            if routes:
                gateway = ", ".join(
                    f"{r.get('gateway')}" for r in routes if r.get("family") == 4
                ) or ", ".join(f"{r.get('gateway')}" for r in routes)
            elif routes is not None:
                gateway = "None"
            dns_list = details.get("dns_servers")
            if dns_list:
                dns = ", ".join(dns_list[:2])
        elif name.startswith("LAN ") or "addresses" in details:
            iface = name.removeprefix("LAN ").strip() or name
            link_val = metrics.get("link_up")
            link_label = "UP" if link_val == 1 else "DOWN" if link_val == 0 else st
            if link_val is None and "Link: up" in (row.get("summary") or ""):
                link_label = "UP"
                ok = True
            checks.append({"ok": ok and link_label == "UP", "text": f"LAN ({iface}): {link_label}"})
            for addr in details.get("addresses") or []:
                ip = addr.get("address")
                if ip and not ip.startswith("fe80:") and ip not in ips:
                    ips.append(ip)
        else:
            checks.append({"ok": ok, "text": f"{name}: {row.get('summary', st)}"})

    if not checks:
        for row in network[:3]:
            checks.append({"ok": normalize_state(row.get("state")) == "HEALTHY",
                           "text": f"{row.get('name', 'NET')}: {row.get('summary', '')}"})

    return {
        "state": overall,
        "checks": checks[:4],
        "ip": ", ".join(ips[:2]) if ips else "Unavailable" if any("addresses" in (r.get("details") or {}) for r in network) else "—",
        "gateway": gateway,
        "dns": dns,
    }


def _compute_assessment(state, values, *, storage=None, components=None, network=None,
                        database=None, filesystems=None, project=None, storage_reason=None,
                        incidents=None):
    cpu_state = normalize_state(state)
    ram_row = next((row for row in (components or []) if row.get("domain") == "RAM"), None)
    ram_state = normalize_state(ram_row["state"]) if ram_row else ("DISABLED" if components is None else "UNKNOWN")

    net_info = _extract_network_summary(network)
    net_state = net_info["state"]

    mounts = capacity_mounts(filesystems or {})
    fs_states = [normalize_state(m.get("state")) for m in mounts if m.get("state")]
    drive_states = [normalize_state(d.get("state")) for d in (storage or [])]
    if storage is None and not mounts and storage_reason is None:
        storage_state = "DISABLED"
    elif storage_reason and not mounts:
        storage_state = "UNKNOWN"
    else:
        storage_state = worst_state([*drive_states, *fs_states], default="HEALTHY" if mounts else "UNKNOWN")

    if database is None:
        db_state = "DISABLED"
    else:
        db_state = "UNKNOWN" if database.get("query_ok") is None else normalize_state(database.get("state"))

    assessed = [
        ("CPU", cpu_state),
        ("RAM", ram_state),
        ("Network", net_state),
        ("Storage", storage_state),
        ("Internal Database", db_state),
    ]
    if project is not None:
        assessed.append(("Project Service", normalize_state(project.get("state"))))
    for row in (components or []):
        if row.get("domain") in {"GPU", "PSU"} and not _is_unexposed_optional(row):
            assessed.append((f"{row['domain']} ({row['name']})", normalize_state(row.get("state"))))

    active_assessed = [(name, st) for name, st in assessed if st != "DISABLED"]
    overall = worst_state([st for _, st in active_assessed], default=cpu_state)

    counts = {
        "total": len(active_assessed),
        "healthy": sum(1 for _, st in active_assessed if st == "HEALTHY"),
        "critical": sum(1 for _, st in active_assessed if st == "CRITICAL"),
        "warning": sum(1 for _, st in active_assessed if st in {"WARNING", "CHECKING"}),
        "unknown": sum(1 for _, st in active_assessed if st == "UNKNOWN"),
        "recovery": sum(1 for _, st in active_assessed if st == "RECOVERY"),
    }

    derived_incidents = list(incidents or [])
    if not derived_incidents:
        for name, st in active_assessed:
            if st in {"CRITICAL", "WARNING", "UNKNOWN", "CHECKING"}:
                detail = f"{name} agent reported a {st.lower()} condition."
                if name == "Storage" and storage:
                    bad = next((d for d in storage if normalize_state(d.get("state")) == st), None)
                    if bad and bad.get("reason"):
                        detail = f"{bad['name']}: {bad['reason']}"
                elif name == "Storage" and storage_reason:
                    detail = storage_reason
                elif name == "Internal Database" and database and database.get("reason"):
                    detail = database["reason"]
                derived_incidents.append({
                    "domain": name,
                    "resource": name,
                    "rule_id": st,
                    "severity": st,
                    "explanation": detail,
                })

    return {
        "overall": overall,
        "cpu_state": cpu_state,
        "ram_state": ram_state,
        "ram_row": ram_row,
        "net_info": net_info,
        "storage_state": storage_state,
        "db_state": db_state,
        "counts": counts,
        "incidents": derived_incidents,
    }


def _pill_class(st):
    st = normalize_state(st).lower()
    if st in {"healthy", "warning", "critical", "recovery", "unknown", "disabled"}:
        return st
    if st == "checking":
        return "warning"
    return "unknown"


def _bar_color(pct):
    if pct is None:
        return "#94a3b8"
    if pct >= 90:
        return "#dc2626"
    if pct >= 75:
        return "#f59e0b"
    return "#38b249"


def _state_icon_svg(st):
    st = normalize_state(st)
    if st == "HEALTHY":
        return '<svg class="pill-ico" viewBox="0 0 20 20"><circle cx="10" cy="10" r="9" fill="#ffffff" fill-opacity="0.22"/><path d="M6 10.5l2.6 2.6L14.4 7.4" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    if st in {"CRITICAL", "WARNING", "CHECKING"}:
        return '<svg class="pill-ico" viewBox="0 0 20 20"><circle cx="10" cy="10" r="9" fill="#ffffff" fill-opacity="0.22"/><path d="M10 5.5v5.5M10 13.8v.6" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round"/></svg>'
    return '<svg class="pill-ico" viewBox="0 0 20 20"><circle cx="10" cy="10" r="9" fill="#ffffff" fill-opacity="0.22"/><circle cx="10" cy="10" r="3" fill="currentColor"/></svg>'


def _badge_html(st, large=False):
    label = normalize_state(st)
    cls = _pill_class(label)
    size_cls = " pill-lg" if large else ""
    return f'<span class="pill {cls}{size_cls}">{_state_icon_svg(label)}<span>{escape(label)}</span></span>'


CARD_STYLE = """
* { box-sizing: border-box; }
body { margin: 0; background: #eef3f9; color: #1b2b4b; font: 16px/1.4 'Inter', system-ui, -apple-system, sans-serif; }
main.report-card { width: 1050px; background: #ffffff; border-radius: 22px; padding: 24px 28px 22px; border: 1px solid #d7e2ef; }
.hdr { display: flex; justify-content: space-between; align-items: center; gap: 16px; padding-bottom: 16px; border-bottom: 1.5px solid #e4edf7; }
.hdr-left { display: flex; align-items: center; gap: 16px; }
.hdr-icon { width: 56px; height: 56px; flex: 0 0 auto; }
.hdr-divider { width: 2px; height: 48px; background: #dce6f2; }
.hdr h1 { margin: 0; font-size: 31px; font-weight: 800; letter-spacing: -.02em; color: #162647; line-height: 1.1; }
.hdr-sub { margin: 3px 0 0; font-size: 16px; color: #546884; font-weight: 500; }
.agent-badge { display: flex; align-items: center; gap: 10px; padding: 10px 16px; border-radius: 14px; background: #f4f8fd; border: 1.5px solid #d5e3f4; color: #1d355e; }
.agent-badge strong { display: block; font-size: 15px; font-weight: 700; line-height: 1.2; }
.agent-badge span { display: block; font-size: 13px; color: #526785; }
.meta-box { margin-top: 14px; background: #edf4fc; border: 1px solid #d3e3f5; border-radius: 14px; padding: 14px 20px; display: grid; grid-template-columns: 1.25fr 1fr; gap: 18px; }
.meta-col { display: grid; gap: 6px; }
.meta-col + .meta-col { border-left: 1.5px solid #cfe0f3; padding-left: 20px; }
.meta-row { display: grid; grid-template-columns: 120px 1fr; gap: 8px; align-items: baseline; font-size: 15px; }
.meta-k { color: #4f6482; font-weight: 600; }
.meta-v { color: #162647; font-weight: 700; overflow-wrap: anywhere; }
.summary-bar { margin-top: 14px; border-radius: 16px; padding: 14px 18px; display: flex; justify-content: space-between; align-items: center; gap: 16px; border: 1.5px solid transparent; }
.summary-bar.critical { background: #fdecef; border-color: #f6c7cf; }
.summary-bar.warning { background: #fef5e4; border-color: #f8dda9; }
.summary-bar.healthy { background: #eaf8ef; border-color: #bfe8cd; }
.summary-bar.recovery { background: #ebf3fe; border-color: #c2daf8; }
.summary-bar.unknown { background: #f1f5f9; border-color: #cbd5e1; }
.overall-box { display: flex; flex-direction: column; align-items: flex-start; gap: 7px; }
.overall-title { font-size: 17px; font-weight: 700; color: #1a2947; }
.summary-tiles { display: flex; gap: 10px; }
.tile { min-width: 112px; border-radius: 12px; padding: 10px 14px; text-align: center; background: #ffffff; border: 1px solid #d7e3f0; }
.tile strong { display: block; font-size: 26px; font-weight: 800; line-height: 1.05; font-variant-numeric: tabular-nums; }
.tile span { display: inline-flex; align-items: center; gap: 5px; margin-top: 4px; font-size: 13px; font-weight: 700; color: #3f5574; }
.tile.total { background: #e8f1fc; border-color: #cadef7; }
.tile.total strong { color: #153e80; }
.tile.ok { background: #e6f7ec; border-color: #bee8cd; }
.tile.ok strong { color: #15803d; }
.tile.crit { background: #fde6ea; border-color: #f4bec8; }
.tile.crit strong { color: #dc2626; }
.tile.warn { background: #fef3d9; border-color: #f6d58e; }
.tile.warn strong { color: #b45309; }
.tile.unk { background: #eef2f6; border-color: #cbd5e1; }
.tile.unk strong { color: #475569; }
.rows { margin-top: 14px; display: grid; gap: 11px; }
.comp-row { display: grid; grid-template-columns: 220px 1fr 225px 140px; align-items: center; gap: 15px; padding: 14px 18px; border-radius: 16px; background: #ffffff; border: 1.5px solid #dce6f2; }
.comp-row.critical { background: #fff8f9; border-color: #f1b3bd; }
.comp-row.warning { background: #fffdf7; border-color: #f5d38a; }
.comp-row.unknown { background: #fafbfd; border-color: #cbd5e1; }
.comp-id { display: flex; align-items: center; gap: 13px; }
.comp-ico { width: 42px; height: 42px; border-radius: 11px; background: #eff5fc; display: grid; place-items: center; color: #205295; flex: 0 0 auto; }
.comp-row.critical .comp-ico { background: #fde9ec; color: #c81e32; }
.comp-row.warning .comp-ico { background: #fef3dc; color: #b45309; }
.comp-id h2 { margin: 0; font-size: 20px; font-weight: 800; color: #152544; line-height: 1.15; }
.comp-id p { margin: 2px 0 0; font-size: 13px; color: #5b6e89; font-weight: 500; }
.comp-mid { border-left: 1.5px solid #e4ecf5; padding-left: 16px; min-width: 0; }
.comp-right { min-width: 0; font-size: 14px; color: #334866; display: grid; gap: 3px; }
.comp-status { display: flex; justify-content: flex-end; }
.kv { display: flex; justify-content: space-between; gap: 8px; font-size: 14px; }
.kv span { color: #586c87; font-weight: 600; }
.kv strong { color: #152544; font-weight: 700; text-align: right; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.metric-big { font-size: 15px; color: #3f5574; margin-bottom: 6px; font-weight: 600; }
.metric-big strong { font-size: 18px; color: #152544; font-weight: 800; font-variant-numeric: tabular-nums; }
.bar { height: 11px; border-radius: 99px; background: #e2e9f2; overflow: hidden; }
.bar span { display: block; height: 100%; border-radius: 99px; }
.chk { display: flex; align-items: center; gap: 8px; font-size: 14.5px; font-weight: 600; color: #1e3153; margin: 3px 0; }
.chk-dot { width: 18px; height: 18px; border-radius: 99px; display: inline-grid; place-items: center; font-size: 11px; font-weight: 800; color: #fff; flex: 0 0 auto; }
.chk-dot.ok { background: #22a947; }
.chk-dot.bad { background: #dc2626; }
.chk-dot.unk { background: #64748b; }
.pill { display: inline-flex; align-items: center; justify-content: center; gap: 6px; padding: 6px 13px; border-radius: 99px; font-size: 13px; font-weight: 800; letter-spacing: .03em; color: #fff; white-space: nowrap; }
.pill-lg { padding: 8px 16px; font-size: 16px; }
.pill-ico { width: 16px; height: 16px; flex: 0 0 auto; }
.pill.healthy { background: #1e9e49; }
.pill.warning { background: #d97706; }
.pill.critical { background: #dc2626; }
.pill.recovery { background: #2563eb; }
.pill.unknown, .pill.disabled { background: #64748b; }
.capacity { margin-top: 6px; padding-top: 6px; border-top: 1px dashed #dce6f2; font-size: 13px; }
.capacity:first-child { margin-top: 0; padding-top: 0; border-top: 0; }
.capacity-heading { display: flex; justify-content: space-between; gap: 8px; font-size: 14px; color: #152544; margin-bottom: 4px; }
.capacity-sub { font-size: 12px; color: #5b6e89; margin-bottom: 4px; overflow-wrap: anywhere; }
.capacity-values { display: flex; flex-wrap: wrap; gap: 3px 12px; margin-top: 5px; font-size: 11px; color: #4f6482; }
.capacity-values > div { white-space: nowrap; }
.capacity-values strong { color: #152544; margin-left: 3px; }
.capacity-bar { height: 9px; border-radius: 99px; background: #e2e9f2; overflow: hidden; }
.capacity-bar span { display: block; height: 100%; border-radius: 99px; background: #38b249; }
.sub { font-size: 13px; color: #526785; overflow-wrap: anywhere; }
.incident-banner { margin-top: 14px; border-radius: 14px; padding: 12px 18px; display: flex; align-items: center; gap: 16px; border: 1.5px solid #f1b3bd; background: #fdf0f2; }
.incident-banner.healthy { border-color: #bfe8cd; background: #eefaf2; }
.incident-banner.warning { border-color: #f6d58e; background: #fff9eb; }
.incident-banner.unknown { border-color: #cbd5e1; background: #f4f7fa; }
.incident-title { display: flex; align-items: center; gap: 8px; font-size: 16px; font-weight: 800; color: #b91c1c; white-space: nowrap; padding-right: 16px; border-right: 1.5px solid #e7bcc4; }
.incident-banner.healthy .incident-title { color: #15803d; border-right-color: #bfe8cd; }
.incident-banner.warning .incident-title { color: #b45309; border-right-color: #f3d08a; }
.incident-banner.unknown .incident-title { color: #475569; border-right-color: #cbd5e1; }
.incident-text { font-size: 14px; color: #1f3050; font-weight: 500; overflow-wrap: anywhere; }
.card-footer { margin-top: 10px; display: flex; justify-content: space-between; font-size: 12px; color: #64748b; }
"""


def _component_icon(kind):
    icons = {
        "cpu": '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M1 9h3M1 15h3M20 9h3M20 15h3"/></svg>',
        "ram": '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="2" y="7" width="20" height="10" rx="2"/><path d="M6 17v3M10 17v3M14 17v3M18 17v3M6 10v4M10 10v4M14 10v4M18 10v4"/></svg>',
        "net": '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a14 14 0 0 1 0 18M12 3a14 14 0 0 0 0 18"/></svg>',
        "storage": '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/></svg>',
        "db": '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><ellipse cx="12" cy="5" rx="7" ry="2.5"/><path d="M5 5v14c0 1.4 3.1 2.5 7 2.5s7-1.1 7-2.5V5M5 12c0 1.4 3.1 2.5 7 2.5s7-1.1 7-2.5"/></svg>',
        "app": '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="12 2 22 7.5 22 16.5 12 22 2 16.5 2 7.5"/><path d="M12 22V12M22 7.5 12 12 2 7.5"/></svg>',
    }
    return icons.get(kind, icons["app"])


def _progress_bar(pct):
    if pct is None:
        return '<div class="bar"><span style="width:0%"></span></div>'
    width = min(100.0, max(0.0, float(pct)))
    color = _bar_color(width)
    return f'<div class="bar"><span style="width:{width:.1f}%;background:{color}"></span></div>'


def format_report_card(settings, state, timestamp, values, *, storage=None, components=None, network=None,
                       database=None, filesystems=None, project=None, storage_reason=None,
                       incidents=None, report_type="Startup Snapshot", recovery_note=None):
    def text(value):
        return escape(str(value))

    def reading(metrics, key, unit):
        value = metrics.get(key)
        return "Unavailable" if value is None else f"{value:.2f}{unit}"

    stamp = settings.report_time(timestamp)
    info = _compute_assessment(
        state, values, storage=storage, components=components, network=network,
        database=database, filesystems=filesystems, project=project,
        storage_reason=storage_reason, incidents=incidents,
    )
    overall = info["overall"]
    counts = info["counts"]

    # Build summary tiles
    tiles = [
        f'<div class="tile total"><strong>{counts["total"]}</strong><span>Components</span></div>',
        f'<div class="tile ok"><strong>{counts["healthy"]}</strong><span>Healthy</span></div>',
    ]
    if counts["critical"]:
        tiles.append(f'<div class="tile crit"><strong>{counts["critical"]}</strong><span>Critical</span></div>')
    if counts["warning"]:
        tiles.append(f'<div class="tile warn"><strong>{counts["warning"]}</strong><span>Warning</span></div>')
    if counts["unknown"]:
        tiles.append(f'<div class="tile unk"><strong>{counts["unknown"]}</strong><span>Unknown</span></div>')
    if not (counts["critical"] or counts["warning"] or counts["unknown"]):
        tiles.append('<div class="tile ok"><strong>0</strong><span>Issues</span></div>')

    # 1. CPU Row
    cpu_pct = values.get("utilization_pct")
    cpu_mid = (
        f'<div class="metric-big">Utilization: <strong>{reading(values, "utilization_pct", "%")}</strong></div>'
        + _progress_bar(cpu_pct)
    )
    cpu_right = f'<div class="kv"><span>Temperature</span><strong>{reading(values, "temperature_c", " °C")}</strong></div>'
    if values.get("normalized_load") is not None:
        cpu_right += f'<div class="kv"><span>Load / Core</span><strong>{values["normalized_load"]:.2f}</strong></div>'
    cpu_row = (
        f'<section class="comp-row {_pill_class(info["cpu_state"])}">'
        f'<div class="comp-id"><div class="comp-ico">{_component_icon("cpu")}</div>'
        f'<div><h2>CPU</h2><p>Processor Utilization</p></div></div>'
        f'<div class="comp-mid">{cpu_mid}</div>'
        f'<div class="comp-right">{cpu_right}</div>'
        f'<div class="comp-status">{_badge_html(info["cpu_state"])}</div></section>'
    )

    # 2. RAM Row
    ram = info["ram_row"]
    if ram and "metrics" in ram:
        avail_pct = ram["metrics"].get("memory_available_pct")
        used_pct = (100.0 - avail_pct) if avail_pct is not None else None
        swap_pct = ram["metrics"].get("swap_used_pct")
        used_label = "Unavailable" if used_pct is None else f"{used_pct:.1f}%"
        avail_label = "Unavailable" if avail_pct is None else f"{avail_pct:.1f}%"
        swap_label = "No swap" if swap_pct is None else f"{swap_pct:.1f}%"
        ram_mid = (
            f'<div class="metric-big">Utilization: <strong>{used_label}</strong></div>'
            + _progress_bar(used_pct)
        )
        ram_right = (
            f'<div class="kv"><span>Available</span><strong>{avail_label}</strong></div>'
            f'<div class="kv"><span>Swap Used</span><strong>{swap_label}</strong></div>'
        )
    elif ram:
        ram_mid = f'<div class="sub">{text(ram["summary"])}</div>'
        ram_right = '<div class="sub">System memory</div>'
    else:
        msg = "Monitoring disabled" if components is None else "No readings"
        ram_mid = f'<div class="sub">{msg}</div>'
        ram_right = '<div class="sub">Enable --components</div>' if components is None else '<div class="sub">—</div>'
    ram_row = (
        f'<section class="comp-row {_pill_class(info["ram_state"])}">'
        f'<div class="comp-id"><div class="comp-ico">{_component_icon("ram")}</div>'
        f'<div><h2>RAM</h2><p>System Memory</p></div></div>'
        f'<div class="comp-mid">{ram_mid}</div>'
        f'<div class="comp-right">{ram_right}</div>'
        f'<div class="comp-status">{_badge_html(info["ram_state"])}</div></section>'
    )

    # 3. Network Row
    net_info = info["net_info"]
    if net_info["checks"]:
        net_mid = "".join(
            f'<div class="chk"><span class="chk-dot {"ok" if c["ok"] is True else "bad" if c["ok"] is False else "unk"}">'
            f'{"✓" if c["ok"] is True else "✗" if c["ok"] is False else "•"}</span>'
            f'<span>{text(c["text"])}</span></div>'
            for c in net_info["checks"]
        )
    else:
        net_mid = f'<div class="sub">{"Monitoring disabled" if network is None else "No checks reported"}</div>'
    net_right = (
        f'<div class="kv"><span>IP</span><strong>{text(net_info["ip"])}</strong></div>'
        f'<div class="kv"><span>Gateway</span><strong>{text(net_info["gateway"])}</strong></div>'
        f'<div class="kv"><span>DNS</span><strong>{text(net_info["dns"])}</strong></div>'
    )
    net_row = (
        f'<section class="comp-row {_pill_class(net_info["state"])}">'
        f'<div class="comp-id"><div class="comp-ico">{_component_icon("net")}</div>'
        f'<div><h2>Network</h2><p>Connectivity &amp; LAN</p></div></div>'
        f'<div class="comp-mid">{net_mid}</div>'
        f'<div class="comp-right">{net_right}</div>'
        f'<div class="comp-status">{_badge_html(net_info["state"])}</div></section>'
    )

    # 4. Storage (SSD / HDD) Row
    mounts = capacity_mounts(filesystems or {})
    drive_lines = []
    if storage_reason:
        drive_lines.append(f'<div class="sub">{text(storage_reason)}</div>')
    elif storage:
        for d in storage[:2]:
            drive_lines.append(f'<div class="metric-big" style="margin-bottom:4px">Device: <strong>{text(d["name"])} ({text(d["media"])})</strong></div>')
    elif storage is None:
        drive_lines.append('<div class="sub">Drive SMART checks disabled (start with --storage).</div>')

    mount_blocks = []
    for row in mounts[:2]:
        used_pct = row.get("used_pct")
        location = f'{text(row["media"])} · {text(row["source"])} · {text(row["filesystem"])}'
        if used_pct is None:
            detail = text(row.get("reason") or "Filesystem capacity unavailable.")
            mount_blocks.append(
                f'<div class="capacity"><strong>{text(row["mount"])}</strong>'
                f'<div class="capacity-sub">{location} · {detail}</div></div>'
            )
        else:
            width = min(100.0, max(0.0, float(used_pct)))
            color = _bar_color(width)
            amount_cards = "".join(
                f'<div><span>{label}</span><strong>{capacity_label(row.get(key))}</strong></div>'
                for label, key in (("Used", "used_bytes"), ("Available", "available_bytes"), ("Total", "total_bytes"))
            )
            mount_blocks.append(
                f'<div class="capacity"><div class="capacity-heading"><span>Filesystem (<strong>{text(row["mount"])}</strong>)</span>'
                f'<strong>{used_pct:.1f}% used</strong></div>'
                f'<div class="capacity-sub">{location}</div>'
                f'<div class="capacity-bar"><span style="width:{width}%;background:{color}"></span></div>'
                f'<div class="capacity-values">{amount_cards}</div></div>'
            )
    if len(mounts) > 2:
        mount_blocks.append(f'<div class="sub">+{len(mounts) - 2} more mount(s) in A4 report</div>')
    storage_mid = "".join(drive_lines) + "".join(mount_blocks)
    if not storage_mid:
        storage_mid = '<div class="sub">No mounted filesystems or drives reported.</div>'

    storage_right_parts = []
    if mounts and mounts[0].get("used_pct") is not None:
        storage_right_parts.append(f'<div class="kv"><span>Used</span><strong>{capacity_label(mounts[0].get("used_bytes"))}</strong></div>')
        storage_right_parts.append(f'<div class="kv"><span>Available</span><strong>{capacity_label(mounts[0].get("available_bytes"))}</strong></div>')
    if storage:
        lead = sorted(storage, key=lambda r: SEVERITY_RANK.get(normalize_state(r.get("state")), 99))[0]
        storage_right_parts.append(f'<div class="kv"><span>SMART:</span><strong>{text(lead["smart"])}</strong></div>')
        storage_right_parts.append(f'<div class="kv"><span>Temperature:</span><strong>{text(lead["temperature"])}</strong></div>')
        if lead.get("reason"):
            storage_right_parts.append(f'<div class="sub">SMART: {text(lead["smart"])} · {text(lead["reason"])}</div>')
        if len(storage) > 1:
            storage_right_parts.append(f'<div class="sub">+{len(storage) - 1} more drive(s)</div>')
    storage_right = "".join(storage_right_parts) or '<div class="sub">Local filesystems</div>'

    storage_row = (
        f'<section class="comp-row {_pill_class(info["storage_state"])}">'
        f'<div class="comp-id"><div class="comp-ico">{_component_icon("storage")}</div>'
        f'<div><h2>Storage (SSD / HDD)</h2><p>Disk Health &amp; Usage</p></div></div>'
        f'<div class="comp-mid">{storage_mid}</div>'
        f'<div class="comp-right">{storage_right}</div>'
        f'<div class="comp-status">{_badge_html(info["storage_state"])}</div></section>'
    )

    # 5. Internal Database Row
    if database is None:
        db_mid = '<div class="sub">Monitoring disabled · Set APP_DB_ENABLED=true in agent.env</div>'
        db_right = '<div class="kv"><span>Status</span><strong>Disabled</strong></div>'
    else:
        qok = database.get("query_ok")
        status_word = {1: "Passed", 0: "Failed"}.get(qok, "Unavailable")
        latency = database.get("query_round_trip_ms")
        lat_text = "Unavailable" if latency is None else f"{latency} ms"
        db_mid = (
            f'<div class="chk"><span class="chk-dot {"ok" if qok == 1 else "bad" if qok == 0 else "unk"}">'
            f'{"✓" if qok == 1 else "✗" if qok == 0 else "•"}</span>'
            f'<span>Query Status : <strong>{status_word}</strong></span></div>'
            f'<div class="chk"><span class="chk-dot {"ok" if qok == 1 else "unk"}">'
            f'{"✓" if qok == 1 else "•"}</span>'
            f'<span>Response Time : <strong>{text(lat_text)}</strong></span></div>'
        )
        db_right = (
            f'<div class="sub">{text(database["reason"])}</div>' if database.get("reason")
            else '<div class="kv"><span>Mode</span><strong>Read-only SELECT 1</strong></div>'
        )
    db_row = (
        f'<section class="comp-row {_pill_class(info["db_state"])}">'
        f'<div class="comp-id"><div class="comp-ico">{_component_icon("db")}</div>'
        f'<div><h2>Internal Database</h2><p>Connectivity &amp; Query</p></div></div>'
        f'<div class="comp-mid">{db_mid}</div>'
        f'<div class="comp-right">{db_right}</div>'
        f'<div class="comp-status">{_badge_html(info["db_state"])}</div></section>'
    )

    extra_rows = []
    if project is not None:
        pst = normalize_state(project.get("state"))
        extra_rows.append(
            f'<section class="comp-row {_pill_class(pst)}">'
            f'<div class="comp-id"><div class="comp-ico">{_component_icon("app")}</div>'
            f'<div><h2>Project Service</h2><p>Application Unit</p></div></div>'
            f'<div class="comp-mid"><div class="metric-big"><strong>{text(project.get("name", "service"))}</strong></div>'
            f'<div class="sub">{text(project.get("summary", ""))}</div></div>'
            f'<div class="comp-right"><div class="kv"><span>Type</span><strong>systemd</strong></div></div>'
            f'<div class="comp-status">{_badge_html(pst)}</div></section>'
        )

    for comp in (components or []):
        if comp.get("domain") in {"GPU", "PSU"} and not _is_unexposed_optional(comp):
            cst = normalize_state(comp.get("state"))
            extra_rows.append(
                f'<section class="comp-row {_pill_class(cst)}">'
                f'<div class="comp-id"><div class="comp-ico">{_component_icon("cpu")}</div>'
                f'<div><h2>{text(comp["domain"])}</h2><p>{text(comp["name"])}</p></div></div>'
                f'<div class="comp-mid"><div class="sub">{text(comp["summary"])}</div></div>'
                f'<div class="comp-right"><div class="kv"><span>Resource</span><strong>{text(comp["name"])}</strong></div></div>'
                f'<div class="comp-status">{_badge_html(cst)}</div></section>'
            )

    # Incident Banner
    active_inc = info["incidents"]
    if recovery_note and overall == "HEALTHY":
        inc_html = (
            '<div class="incident-banner healthy">'
            '<div class="incident-title">✓ System Restored</div>'
            f'<div class="incident-text">{text(recovery_note)}</div></div>'
        )
    elif active_inc:
        top = active_inc[0]
        banner_cls = _pill_class(top.get("severity", overall))
        more = f" (+{len(active_inc) - 1} more)" if len(active_inc) > 1 else ""
        inc_msg = f'{text(top.get("domain", ""))} ({text(top.get("rule_id", ""))}) — {text(top.get("explanation", ""))}{more}'
        inc_html = (
            f'<div class="incident-banner {banner_cls}">'
            f'<div class="incident-title">▲ Active Incident</div>'
            f'<div class="incident-text">{inc_msg}</div></div>'
        )
    else:
        inc_html = (
            '<div class="incident-banner healthy">'
            '<div class="incident-title">✓ System Status</div>'
            '<div class="incident-text">No active incidents. All monitored components are operating within configured rule thresholds.</div></div>'
        )

    header_svg = (
        '<svg class="hdr-icon" viewBox="0 0 64 64" fill="none">'
        '<rect x="6" y="8" width="40" height="12" rx="3" fill="#2c446e"/>'
        '<rect x="6" y="24" width="40" height="12" rx="3" fill="#2c446e"/>'
        '<rect x="6" y="40" width="40" height="12" rx="3" fill="#2c446e"/>'
        '<circle cx="13" cy="14" r="2.2" fill="#93c5fd"/><circle cx="13" cy="30" r="2.2" fill="#93c5fd"/><circle cx="13" cy="46" r="2.2" fill="#93c5fd"/>'
        '<circle cx="46" cy="42" r="14" fill="#22a947" stroke="#ffffff" stroke-width="3"/>'
        '<path d="M37 42h4l2.5-5 3.5 10 2.5-5h4" stroke="#ffffff" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg>'
    )
    bot_svg = (
        '<svg width="30" height="30" viewBox="0 0 32 32" fill="none" stroke="#2563eb" stroke-width="2">'
        '<rect x="5" y="9" width="22" height="16" rx="5"/><path d="M16 4v5M11 16h2M19 16h2M12 21h8"/></svg>'
    )

    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><style>{CARD_STYLE}</style>'
        f'<main class="report-card">'
        f'<header class="hdr"><div class="hdr-left">{header_svg}<div class="hdr-divider"></div>'
        f'<div><h1>SERVER HEALTH REPORT</h1><div class="hdr-sub">Infrastructure &amp; Application Monitoring</div></div></div>'
        f'<div class="agent-badge">{bot_svg}<div><strong>Rule-Based Agent</strong><span>FSM Monitoring</span></div></div></header>'
        f'<section class="meta-box">'
        f'<div class="meta-col">'
        f'<div class="meta-row"><span class="meta-k">Server</span><span class="meta-v">: {text(settings.server_name)}</span></div>'
        f'<div class="meta-row"><span class="meta-k">Application</span><span class="meta-v">: {text(settings.project_name or settings.server_group)}</span></div>'
        f'<div class="meta-row"><span class="meta-k">Report Type</span><span class="meta-v">: {text(report_type)}</span></div>'
        f'</div><div class="meta-col">'
        f'<div class="meta-row"><span class="meta-k">Date</span><span class="meta-v">: {stamp:%d %b %Y}</span></div>'
        f'<div class="meta-row"><span class="meta-k">Time</span><span class="meta-v">: {stamp:%I:%M:%S %p %Z}</span></div>'
        f'<div class="meta-row"><span class="meta-k">Group</span><span class="meta-v">: {text(settings.server_group)}</span></div>'
        f'</div></section>'
        f'<section class="summary-bar {_pill_class(overall)}">'
        f'<div class="overall-box"><span class="overall-title">Overall System Status</span>{_badge_html(overall, large=True)}</div>'
        f'<div class="summary-tiles">{"".join(tiles)}</div></section>'
        f'<div class="rows">{"".join([*extra_rows, cpu_row, ram_row, net_row, storage_row, db_row])}</div>'
        f'{inc_html}'
        f'<footer class="card-footer"><span>Server ID: {text(settings.server_id or "local")}</span>'
        f'<span>{stamp:%d %b %Y · %I:%M:%S %p %Z}</span></footer>'
        f'</main></html>'
    )


def format_a4_report(settings, state, timestamp, values, *, storage=None, components=None, network=None,
                     database=None, filesystems=None, project=None, storage_reason=None,
                     incidents=None, log_summary=None, report_type="Server Health Report"):
    """Render a clean, print-ready A4 portrait HTML report for PDF export."""
    def text(value):
        return escape(str(value))

    stamp = settings.report_time(timestamp)
    info = _compute_assessment(
        state, values, storage=storage, components=components, network=network,
        database=database, filesystems=filesystems, project=project,
        storage_reason=storage_reason, incidents=incidents,
    )
    overall = info["overall"]
    counts = info["counts"]
    net_info = info["net_info"]
    mounts = capacity_mounts(filesystems or {})

    cpu_util = "Unavailable" if values.get("utilization_pct") is None else f"{values['utilization_pct']:.2f}%"
    cpu_temp = "Unavailable" if values.get("temperature_c") is None else f"{values['temperature_c']:.2f} °C"
    cpu_load = "Unavailable" if values.get("normalized_load") is None else f"{values['normalized_load']:.2f}"

    ram = info["ram_row"]
    if ram and "metrics" in ram:
        avail = ram["metrics"].get("memory_available_pct")
        used = (100.0 - avail) if avail is not None else None
        swap = ram["metrics"].get("swap_used_pct")
        ram_metrics = (
            f"Used: {'Unavailable' if used is None else f'{used:.1f}%'} · "
            f"Available: {'Unavailable' if avail is None else f'{avail:.1f}%'} · "
            f"Swap Used: {'No swap' if swap is None else f'{swap:.1f}%'}"
        )
    elif ram:
        ram_metrics = ram.get("summary", "Unavailable")
    else:
        ram_metrics = "Monitoring disabled" if components is None else "No readings"

    net_metrics = "; ".join(c["text"] for c in net_info["checks"]) if net_info["checks"] else "Monitoring disabled"
    net_details = f"IP: {net_info['ip']} · Gateway: {net_info['gateway']} · DNS: {net_info['dns']}"

    if database is None:
        db_metrics = "Monitoring disabled"
        db_detail = "Enable APP_DB_ENABLED=true"
    else:
        qok = {1: "Passed", 0: "Failed"}.get(database.get("query_ok"), "Unavailable")
        lat = database.get("query_round_trip_ms")
        db_metrics = f"Query: {qok}" + (f" · Response: {lat} ms" if lat is not None else "")
        db_detail = database.get("reason") or "Read-only SELECT 1 check"

    subsystem_rows = [
        ("CPU", info["cpu_state"], f"Utilization: {cpu_util} · Temp: {cpu_temp}", f"Load/core: {cpu_load}"),
        ("RAM", info["ram_state"], ram_metrics, "System memory"),
        ("Network", info["net_info"]["state"], net_metrics, net_details),
        ("Internal Database", info["db_state"], db_metrics, db_detail),
    ]
    if project is not None:
        subsystem_rows.append(("Project Service", normalize_state(project.get("state")),
                               project.get("summary", ""), project.get("name", "")))

    storage_rows_html = []
    for d in (storage or []):
        storage_rows_html.append(
            f"<tr><td>{text(d['name'])} ({text(d['media'])})</td><td>Drive SMART</td>"
            f"<td>{text(d['smart'])}</td><td>{text(d['temperature'])}</td>"
            f"<td>{text(d.get('reason') or '—')}</td><td>{_badge_html(d['state'])}</td></tr>"
        )
    for m in mounts:
        used_pct = "Unavailable" if m.get("used_pct") is None else f"{m['used_pct']:.1f}%"
        cap = (
            f"Used {capacity_label(m.get('used_bytes'))} / Total {capacity_label(m.get('total_bytes'))} "
            f"(Avail {capacity_label(m.get('available_bytes'))})"
            if m.get("used_pct") is not None else (m.get("reason") or "Unavailable")
        )
        m_state = m.get("state") or ("HEALTHY" if m.get("used_pct") is not None else "UNKNOWN")
        storage_rows_html.append(
            f"<tr><td>{text(m['mount'])} ({text(m['source'])})</td><td>{text(m['filesystem'])} ({text(m['media'])})</td>"
            f"<td>{used_pct}</td><td>—</td><td>{text(cap)}</td><td>{_badge_html(m_state)}</td></tr>"
        )
    if not storage_rows_html:
        msg = storage_reason or "No drives or filesystems reported."
        storage_rows_html.append(f'<tr><td colspan="6">{text(msg)}</td></tr>')

    incident_rows = []
    for inc in info["incidents"]:
        incident_rows.append(
            f"<tr><td>{_badge_html(inc.get('severity', 'UNKNOWN'))}</td>"
            f"<td><strong>{text(inc.get('domain', ''))}</strong><br><small>{text(inc.get('resource', ''))}</small></td>"
            f"<td><code>{text(inc.get('rule_id', ''))}</code></td>"
            f"<td>{text(inc.get('explanation', ''))}"
            + (f"<br><small><b>Action:</b> {text(inc['action'])}</small>" if inc.get("action") else "")
            + "</td></tr>"
        )
    if not incident_rows:
        incident_rows.append('<tr><td colspan="4" class="ok-note">No active incidents. All monitored subsystems are healthy.</td></tr>')

    log_rows = []
    if log_summary:
        for item in log_summary.get("incidents", [])[:6]:
            log_rows.append(
                f"<tr><td>{text(item['time'])}</td><td>{text(item['domain'])}</td>"
                f"<td><code>{text(item['rule_id'])}</code></td><td>{text(item['severity'])}</td>"
                f"<td>{text(item['detail'][:140])}</td></tr>"
            )
        for err in log_summary.get("errors", [])[:4]:
            log_rows.append(
                f"<tr><td>{text(err['time'])}</td><td>Runtime</td>"
                f"<td><code>{text(err['operation'])}</code></td><td>ERROR</td>"
                f"<td>{text(err['message'][:140])}</td></tr>"
            )
    if not log_rows:
        log_rows.append('<tr><td colspan="5" class="ok-note">No failures or runtime errors recorded in recent logs.</td></tr>')

    a4_css = """
    @page { size: A4; margin: 12mm; }
    * { box-sizing: border-box; }
    body { margin: 0; color: #162647; font: 11px/1.4 'Inter', system-ui, -apple-system, sans-serif; background: #fff; }
    .a4-header { display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid #1d355e; padding-bottom: 10px; margin-bottom: 12px; }
    .a4-header h1 { margin: 0; font-size: 20px; color: #162647; letter-spacing: -.01em; }
    .a4-header p { margin: 2px 0 0; color: #4f6482; font-size: 11px; }
    .a4-meta { display: grid; grid-template-columns: repeat(3, 1fr); gap: 8px; background: #f3f7fc; border: 1px solid #d5e2f2; border-radius: 8px; padding: 10px 12px; margin-bottom: 12px; }
    .a4-meta div span { display: block; font-size: 9.5px; color: #546884; text-transform: uppercase; letter-spacing: .04em; }
    .a4-meta div strong { font-size: 11.5px; color: #162647; }
    .a4-status { display: flex; justify-content: space-between; align-items: center; padding: 10px 14px; border-radius: 8px; border: 1px solid #d5e2f2; margin-bottom: 14px; background: #f8fafc; }
    .a4-counts { display: flex; gap: 16px; font-size: 11px; }
    h2 { font-size: 13px; color: #1d355e; margin: 14px 0 6px; padding-bottom: 3px; border-bottom: 1px solid #dce6f2; text-transform: uppercase; letter-spacing: .04em; }
    table { width: 100%; border-collapse: collapse; margin-bottom: 10px; font-size: 10.5px; }
    th, td { border: 1px solid #dce6f2; padding: 6px 8px; text-align: left; vertical-align: top; overflow-wrap: anywhere; }
    th { background: #eef4fb; color: #1d355e; font-weight: 700; }
    .pill { display: inline-flex; align-items: center; gap: 4px; padding: 2px 8px; border-radius: 99px; font-size: 9.5px; font-weight: 800; color: #fff; white-space: nowrap; }
    .pill-ico { width: 11px; height: 11px; }
    .pill.healthy { background: #1e9e49; }
    .pill.warning { background: #d97706; }
    .pill.critical { background: #dc2626; }
    .pill.recovery { background: #2563eb; }
    .pill.unknown, .pill.disabled { background: #64748b; }
    .ok-note { color: #15803d; font-weight: 600; background: #f2fbf5; }
    code { background: #f1f5f9; padding: 1px 4px; border-radius: 4px; font-size: 10px; }
    .a4-footer { margin-top: 14px; padding-top: 8px; border-top: 1px solid #dce6f2; display: flex; justify-content: space-between; font-size: 9.5px; color: #64748b; }
    """

    sub_html = "".join(
        f"<tr><td><strong>{text(name)}</strong></td><td>{_badge_html(st)}</td>"
        f"<td>{text(metrics)}</td><td>{text(detail)}</td></tr>"
        for name, st, metrics, detail in subsystem_rows
    )

    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><style>{a4_css}</style><body>'
        f'<header class="a4-header"><div><h1>SERVER HEALTH REPORT</h1>'
        f'<p>Rule-Based Agentic FSM Infrastructure &amp; Application Monitoring</p></div>'
        f'<div>{_badge_html(overall)}</div></header>'
        f'<section class="a4-meta">'
        f'<div><span>Server Name</span><strong>{text(settings.server_name)}</strong></div>'
        f'<div><span>Application / Group</span><strong>{text(settings.project_name or settings.server_group)}</strong></div>'
        f'<div><span>Report Type</span><strong>{text(report_type)}</strong></div>'
        f'<div><span>Generated At</span><strong>{stamp:%d %b %Y, %I:%M:%S %p %Z}</strong></div>'
        f'<div><span>Environment Group</span><strong>{text(settings.server_group)}</strong></div>'
        f'<div><span>Server ID</span><strong>{text(settings.server_id or "local")}</strong></div>'
        f'</section>'
        f'<section class="a4-status"><div><strong>Overall System Status:</strong> {text(overall)}</div>'
        f'<div class="a4-counts"><span>Components: <b>{counts["total"]}</b></span>'
        f'<span>Healthy: <b>{counts["healthy"]}</b></span>'
        f'<span>Warning: <b>{counts["warning"]}</b></span>'
        f'<span>Critical: <b>{counts["critical"]}</b></span>'
        f'<span>Unknown: <b>{counts["unknown"]}</b></span></div></section>'
        f'<h2>Subsystem Health Summary</h2>'
        f'<table><thead><tr><th>Subsystem</th><th>Status</th><th>Current Readings</th><th>Details</th></tr></thead>'
        f'<tbody>{sub_html}</tbody></table>'
        f'<h2>Storage &amp; Mounted Filesystems</h2>'
        f'<table><thead><tr><th>Drive / Mount</th><th>Type</th><th>SMART / Used %</th><th>Temp</th><th>Capacity / Note</th><th>Status</th></tr></thead>'
        f'<tbody>{"".join(storage_rows_html)}</tbody></table>'
        f'<h2>Active Incidents &amp; Recommendations</h2>'
        f'<table><thead><tr><th>Severity</th><th>Component</th><th>Rule</th><th>Analysis &amp; Recommended Action</th></tr></thead>'
        f'<tbody>{"".join(incident_rows)}</tbody></table>'
        f'<h2>Recent Log &amp; Failure Audit</h2>'
        f'<table><thead><tr><th>Time</th><th>Domain</th><th>Rule / Op</th><th>Level</th><th>Summary</th></tr></thead>'
        f'<tbody>{"".join(log_rows)}</tbody></table>'
        f'<footer class="a4-footer"><span>Generated by CPU Health Agent (Rule-Based FSM)</span>'
        f'<span>Server: {text(settings.server_name)} · {stamp:%Y-%m-%d %H:%M:%S %Z}</span></footer>'
        f'</body></html>'
    )


def build_status_caption(settings, state, timestamp, *, storage=None, components=None, network=None,
                         database=None, filesystems=None, project=None, storage_reason=None,
                         incidents=None, report_type="Startup Snapshot", recovery_note=None):
    """Build a concise Telegram HTML caption for the Server Health Report photo."""
    info = _compute_assessment(
        state, {}, storage=storage, components=components, network=network,
        database=database, filesystems=filesystems, project=project,
        storage_reason=storage_reason, incidents=incidents,
    )
    overall = info["overall"]
    counts = info["counts"]
    stamp = settings.report_time(timestamp)
    icon = STATE_ICONS.get(overall, "⚪")
    app = settings.project_name or settings.server_group
    lines = [
        f"🖥 <b>SERVER HEALTH REPORT</b> · {icon} <b>{escape(overall)}</b>",
        f"Server: <b>{escape(settings.server_name)}</b> · {escape(app)}",
        f"Components: <b>{counts['total']}</b> · Healthy: <b>{counts['healthy']}</b>"
        + (f" · Critical: <b>{counts['critical']}</b>" if counts["critical"] else "")
        + (f" · Warning: <b>{counts['warning']}</b>" if counts["warning"] else "")
        + (f" · Unknown: <b>{counts['unknown']}</b>" if counts["unknown"] else ""),
    ]
    if recovery_note and overall == "HEALTHY":
        lines.append(f"✅ <b>Restored:</b> {compact(recovery_note, 240)}")
    elif overall in {"CRITICAL", "WARNING", "UNKNOWN"} and info["incidents"]:
        top = info["incidents"][0]
        more = f" (+{len(info['incidents']) - 1} more)" if len(info["incidents"]) > 1 else ""
        lines.append(
            f"⚠️ <b>Issue:</b> {escape(str(top.get('domain', '')))} ({escape(str(top.get('rule_id', '')))}) — "
            f"{compact(top.get('explanation', ''), 200)}{more}"
        )
    lines.append(f"<i>{escape(report_type)} · {stamp:%d %b %Y, %I:%M:%S %p %Z}</i>")
    return "\n".join(lines)[:1024]
