"""Render self-contained health reports in Chromium."""
from math import ceil
from pathlib import Path
import shutil


def render_report_image(document):
    return render_report(document, pdf=False)


def render_report_pdf(document):
    return render_report(document, pdf=True)


def render_report(document, *, pdf):
    from playwright.sync_api import sync_playwright

    executable = next((path for name in ("chromium", "chromium-browser", "google-chrome")
                       if (path := shutil.which(name))), None)
    with sync_playwright() as playwright:
        chromium = playwright.chromium
        if Path(chromium.executable_path).is_file():
            executable = chromium.executable_path
        if not executable:
            raise FileNotFoundError(
                "Chromium is missing. Install it with this release's Python and PLAYWRIGHT_BROWSERS_PATH."
            )
        browser = chromium.launch(executable_path=executable, timeout=10_000)
        try:
            page = browser.new_page(viewport={"width": 1050, "height": 1000}, device_scale_factor=1 if pdf else 3)
            page.route("**/*", lambda route: route.abort())
            page.set_content(document, wait_until="load", timeout=8_000)
            report = page.locator("main")
            if pdf:
                page.emulate_media(media="screen")
                size = report.bounding_box(timeout=8_000)
                return page.pdf(width=f"{ceil(size['width'])}px", height=f"{ceil(size['height']) + 2}px",
                                print_background=True, tagged=True)
            return report.screenshot(timeout=8_000, animations="disabled")
        finally:
            browser.close()


def format_incident_card(settings, message, severity, evidence):
    """Reuse the report theme and show the same evidence as the text alert."""
    from html import escape

    from agents.health_report import CARD_STYLE

    title, _, detail = message.partition("\n")
    recovered = "RECOVER" in title.upper() or "RESTORED" in title.upper()
    if severity not in {"WARNING", "CRITICAL", "UNKNOWN"} and not recovered:
        return None
    state = severity or "RECOVERED"
    observed = "target_server_name" in evidence
    host = evidence["target_server_name"] if observed else settings.server_name
    project = evidence.get("project_name", "") if observed else settings.project_name
    identity = escape(f"{host} · {project}" if project else host)
    rows = []
    for line in detail.splitlines():
        if not line.strip():
            continue
        label, separator, value = line.partition(": ")
        if separator and len(label) <= 27:
            rows.append(f'<div class="metric"><span>{escape(label)}</span><strong>{escape(value)}</strong></div>')
        else:
            rows.append(f'<p class="sub">{escape(line)}</p>')
    return (
        f'<!doctype html><html lang="en"><meta charset="utf-8"><style>{CARD_STYLE}'
        '.metric strong { max-width: 72%; overflow-wrap: anywhere; }'
        '.incident-heading { padding: 18px 30px; font-weight: 750; }'
        '</style><main><header><h1>Server health alert</h1>'
        f'<p>{identity}</p></header><div class="incident-heading {state.lower()}">'
        f'{state}</div><section class="card"><h2>{escape(title)}</h2>{"".join(rows)}</section></main></html>'
    )


def send_incident_pdf(transport, stop, settings, message, severity, evidence):
    try:
        document = format_incident_card(settings, message, severity, evidence)
        if document:
            pdf = render_report_pdf(document)
            return transport.send_report(pdf, stop)
    except Exception as error:
        return {"delivery": "pdf_error", "reason": type(error).__name__}
    return None
