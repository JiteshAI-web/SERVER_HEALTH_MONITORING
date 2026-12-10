"""Render the combined startup snapshot using Telegram's HTML formatting."""
from datetime import timezone
from html import escape
from textwrap import shorten

from agents.notification import STATE_ICONS


STATE_ORDER = ("CRITICAL", "WARNING", "UNKNOWN", "INITIALIZING", "CHECKING", "RECOVERY", "HEALTHY")


def compact(value, width):
    return escape(shorten(str(value), width=width, placeholder="…"), quote=False)


def state_label(state):
    state = "UNKNOWN" if state == "INITIALIZING" else state
    return f"{STATE_ICONS.get(state, '⚪')} <b>{escape(state)}</b>"


def summarize(rows, render, limit):
    if rows is None:
        return ["⚪ Monitoring disabled"]
    if not rows:
        return ["⚪ No resources reported"]
    ordered = sorted(rows, key=lambda row: STATE_ORDER.index(row["state"]))
    lines = [render(row) for row in ordered[:limit]]
    if len(ordered) > limit:
        lines.append(f"+{len(ordered) - limit} more in local logs")
    return lines


def resource_line(row):
    return (f"{state_label(row['state'])} · {compact(row['name'], 38)}\n"
            f"{compact(row['summary'], 120)}")


def drive_line(drive):
    detail = f"SMART: {compact(drive['smart'], 20)} · Temp: {compact(drive['temperature'], 20)}"
    if drive["reason"]:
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

    stamp = timestamp.astimezone(timezone.utc)
    ram = None if components is None else [row for row in components if row["domain"] == "RAM"]
    sections = [
        ["🖥 <b>Server health report</b>",
         f"<b>{compact(settings.server_name, 70)}</b> · {compact(settings.project_name or settings.server_group, 60)}",
         f"<i>Startup snapshot · {stamp:%d %b %Y, %H:%M:%S UTC}</i>"],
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


CARD_STYLE = """
* { box-sizing: border-box; }
body { margin: 0; background: #101923; color: #f3f6fa; font: 30px/1.3 system-ui, sans-serif; }
main { width: 1050px; overflow: hidden; border-radius: 25px; background: #202d3b; }
header { padding: 27px 31px; background: #1a2634; }
header p { margin: 0; color: #c3d2e4; overflow-wrap: anywhere; }
h1 { margin: 0 0 5px; font-size: 52px; letter-spacing: -.025em; }
h2 { margin: 0; font-size: 34px; }
.stamp { display: flex; justify-content: space-between; gap: 16px; padding: 14px 31px;
         background: #493511; color: #ffda8a; font-size: 24px; }
.stamp small { font-size: inherit; }
.card { background: #202d3b; padding: 14px 30px; border-bottom: 1px solid #374655; }
.card-header { display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 5px; }
.icon { display: inline-block; width: 46px; margin-right: 9px; text-align: center; }
.card h2, .metric span, .capacity-title { color: #ffd281; }
.reading { margin-top: 5px; overflow-wrap: anywhere; }
.metric, .resource { display: flex; align-items: baseline; justify-content: space-between;
                     gap: 18px; padding: 6px 0; border-bottom: 1px solid #374655; }
.metric:last-child, .resource:last-child { border: 0; }
.metric span { color: #c5d3e2; }
.metric strong { text-align: right; font-size: 37px; }
.resource { overflow-wrap: anywhere; }
.resource .sub { text-align: right; max-width: 72%; }
.sub { color: #d1dce9; font-size: 27px; margin-top: 2px; overflow-wrap: anywhere; }
.badge { display: inline-block; margin-left: 7px; padding: 3px 9px; border-radius: 8px;
         font-size: 22px; font-weight: 750; color: #d9e5f2; background: #394b60; }
.healthy { color: #9cf1c6; background: #153d32; }
.warning, .checking { color: #ffda8a; background: #493511; }
.critical { color: #ffc0c6; background: #572a38; }
.recovery { color: #c0ddff; background: #243e61; }
.capacity-title { font-size: 26px; margin: 10px 0 2px; }
.capacity { padding: 7px 0; border-bottom: 1px solid #374655; overflow-wrap: anywhere; }
.capacity-values { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 9px; margin: 6px 0; }
.capacity-value span { display: block; color: #c5d3e2; font-size: 22px; }
.capacity-value strong { display: block; font-size: 34px; }
.capacity-bar { height: 8px; border-radius: 8px; background: #41536a; overflow: hidden; }
.capacity-bar span { display: block; height: 100%; background: #ffca69; }
.capacity-heading { display: flex; justify-content: space-between; gap: 12px; }
.metric strong, .capacity-value strong, .capacity-heading { font-variant-numeric: tabular-nums; }
"""


def format_report_card(settings, state, timestamp, values, *, storage=None, components=None, network=None,
                       database=None, filesystems=None, project=None, storage_reason=None):
    def text(value):
        return escape(str(value))

    def badge(value):
        label = "UNKNOWN" if value == "INITIALIZING" else value
        return f'<span class="badge {text(label.lower())}">{text(label)}</span>'

    def card(icon, title, body, status=""):
        return (
            f'<section class="card"><div class="card-header">'
            f'<h2><span class="icon" aria-hidden="true">{icon}</span>{title}</h2>{status}</div>'
            f'{body}</section>'
        )

    def metric(label, value):
        return f'<div class="metric"><span>{label}</span><strong>{text(value)}</strong></div>'

    def resource(row, detail):
        return (f'<div class="resource"><div><strong>{text(row["name"])}</strong>{badge(row["state"])}</div>'
                f'<div class="sub">{text(detail)}</div></div>')

    def rows(entries, formatter):
        if not entries:
            return '<div class="sub">Monitoring disabled</div>' if entries is None else '<div class="sub">No readings</div>'
        ordered = sorted(entries, key=lambda row: STATE_ORDER.index(row["state"]))
        extra = len(ordered) - 4
        footer = f'<div class="sub">+{extra} more in local logs</div>' if extra > 0 else ""
        return "".join(formatter(row) for row in ordered[:4]) + footer

    def disk(row):
        details = f'{row["media"]} · SMART: {row["smart"]} · Temperature: {row["temperature"]}'
        if row["reason"]:
            details += f' · {row["reason"]}'
        return resource(row, details)

    def mount_capacity(row):
        used_pct = row.get("used_pct")
        location = f'{text(row["media"])} · {text(row["source"])} · {text(row["filesystem"])}'
        if used_pct is None:
            detail = text(row.get("reason") or "Filesystem capacity unavailable.")
            return f'<div class="capacity"><strong>{text(row["mount"])}</strong><div class="sub">{location} · {detail}</div></div>'
        amount_cards = "".join(
            f'<div class="capacity-value"><span>{label}</span><strong>{capacity_label(row.get(key))}</strong></div>'
            for label, key in (("Used", "used_bytes"), ("Available", "available_bytes"), ("Total", "total_bytes"))
        )
        width = min(100, max(0, used_pct))
        return (
            f'<div class="capacity"><div class="capacity-heading"><strong>{text(row["mount"])}</strong>'
            f'<strong>{used_pct:.1f}% used</strong></div><div class="sub">{location}</div>'
            f'<div class="capacity-values">{amount_cards}</div>'
            f'<div class="capacity-bar"><span style="width:{width}%"></span></div></div>'
        )

    def reading(metrics, key, unit):
        value = metrics.get(key)
        return "Unavailable" if value is None else f"{value:.2f}{unit}"

    ram = next((row for row in components or [] if row["domain"] == "RAM"), None)
    cpu = '<div class="metrics">' + metric("Utilization", reading(values, "utilization_pct", "%"))
    cpu += metric("Temperature", reading(values, "temperature_c", " °C")) + '</div>'
    if ram and "metrics" in ram:
        memory = '<div class="metrics">' + metric("Available RAM", reading(ram["metrics"], "memory_available_pct", "%"))
        memory += metric("Swap used", reading(ram["metrics"], "swap_used_pct", "%")) + '</div>'
    elif ram:
        memory = f'<div class="sub">{text(ram["summary"])}</div>'
    else:
        memory = f'<div class="sub">{"Monitoring disabled" if components is None else "No readings"}</div>'
    if database is None:
        db_status = badge("DISABLED")
        db = ('<div class="sub">Set APP_DB_ENABLED=true and add the PostgreSQL database name and '
              'credentials in the agent environment file.</div>')
    else:
        result = {1: "Read-only query passed", 0: "Read-only query failed"}.get(
            database["query_ok"], "Read-only query unavailable")
        latency = database["query_round_trip_ms"]
        detail = result if latency is None else f"{result} · {latency} ms round trip"
        db_status = badge("UNKNOWN" if database["query_ok"] is None else database["state"])
        db = f'<div class="reading">{text(detail)}</div>'
        if database.get("reason"):
            db += f'<div class="sub">{text(database["reason"])}</div>'
        elif database["query_ok"] == 0:
            db += '<div class="sub">Check the database address, login, TLS settings and network access.</div>'

    filesystem_snapshot = filesystems or {}
    mounts = capacity_mounts(filesystem_snapshot)
    capacity = "".join(mount_capacity(row) for row in mounts[:4])
    if len(mounts) > 4:
        capacity += f'<div class="sub">+{len(mounts) - 4} more mounts in local logs</div>'
    if not mounts:
        reason = text(filesystem_snapshot.get("reason") or "No mounted filesystem capacity was reported.")
        capacity = f'<div class="sub">{reason}</div>'
    drive_health = (f'<div class="sub">{text(storage_reason)}</div>' if storage_reason else
                    rows(storage, disk) if storage is not None else
                    '<div class="sub">Drive checks disabled. Start with --storage. '
                    'If SMART access is denied, run sudo -v and add --storage-sudo.</div>')
    storage_body = ('<h3 class="capacity-title">Mounted filesystem capacity</h3>'
                    f'<div class="mount-grid">{capacity}</div>'
                    '<h3 class="capacity-title">Drive SMART health</h3>'
                    f'<div class="drive-grid">{drive_health}</div>')

    stamp = timestamp.astimezone(timezone.utc)
    cards = [
        card("⚙", "CPU", cpu, status=badge(state)),
        card("🧠", "RAM", memory, status=badge(ram["state"]) if ram else ""),
        card("🌐", "Network", rows(network, lambda row: resource(row, row["summary"]))),
        card("🗄", "Internal database", db, status=db_status),
        card("💾", "SSD / HDD", storage_body),
    ]
    if project is not None:
        cards.insert(0, card("▸", "Project service", resource(project, project["summary"])))
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><style>{CARD_STYLE}</style><main>'
        f'<header><div><h1>🖥 Server health report</h1><p>{text(settings.server_name)} · {text(settings.project_name or settings.server_group)}</p></div></header>'
        f'<div class="stamp"><strong>● Startup snapshot</strong><small>{stamp:%d %b %Y · %H:%M:%S UTC}</small></div>'
        f'<div class="grid">{"".join(cards)}</div></main></html>'
    )
