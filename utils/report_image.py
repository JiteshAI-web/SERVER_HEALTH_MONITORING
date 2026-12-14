"""Render self-contained health reports and A4 PDFs in Chromium."""
from math import ceil
from pathlib import Path
import shutil


def render_report_image(document):
    return render_report(document, pdf=False)


def render_report_pdf(document):
    return render_report(document, pdf=True)


def render_a4_pdf(document):
    """Render a print-ready A4 portrait PDF report."""
    return render_report(document, pdf=True, a4=True)


def render_report(document, *, pdf, a4=False):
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
            viewport = {"width": 794, "height": 1123} if a4 else {"width": 1050, "height": 1000}
            page = browser.new_page(viewport=viewport, device_scale_factor=1 if pdf else 2)
            page.route("**/*", lambda route: route.abort())
            page.set_content(document, wait_until="load", timeout=8_000)
            if pdf and a4:
                page.emulate_media(media="print")
                return page.pdf(
                    format="A4",
                    margin={"top": "12mm", "right": "12mm", "bottom": "12mm", "left": "12mm"},
                    print_background=True,
                    tagged=True,
                )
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
        'body { background: #101923; color: #f3f6fa; font: 28px/1.35 system-ui, sans-serif; }'
        'main.incident-card { width: 1050px; overflow: hidden; border-radius: 24px; background: #1d2937; border: 1px solid #334457; }'
        'header.incident-hdr { padding: 24px 30px; background: #15202c; }'
        'header.incident-hdr h1 { margin: 0 0 4px; font-size: 42px; color: #f8fafc; }'
        'header.incident-hdr p { margin: 0; color: #c3d2e4; }'
        '.incident-heading { padding: 16px 30px; font-weight: 750; font-size: 26px; letter-spacing: .04em; }'
        '.incident-heading.critical { background: #572a38; color: #ffc0c6; }'
        '.incident-heading.warning { background: #493511; color: #ffda8a; }'
        '.incident-heading.unknown { background: #334155; color: #e2e8f0; }'
        '.incident-heading.recovered { background: #153d32; color: #9cf1c6; }'
        '.incident-body { padding: 18px 30px; }'
        '.incident-body h2 { margin: 0 0 10px; color: #ffd281; font-size: 32px; }'
        '.metric { display: flex; justify-content: space-between; gap: 18px; padding: 8px 0; border-bottom: 1px solid #334457; }'
        '.metric:last-child { border: 0; }'
        '.metric span { color: #cbd5e1; }'
        '.metric strong { color: #ffffff; max-width: 72%; overflow-wrap: anywhere; text-align: right; }'
        '.sub { color: #cbd5e1; margin: 8px 0; overflow-wrap: anywhere; }'
        '</style><main class="incident-card"><header class="incident-hdr"><h1>Server health alert</h1>'
        f'<p>{identity}</p></header><div class="incident-heading {state.lower()}">'
        f'{state}</div><section class="incident-body"><h2>{escape(title)}</h2>{"".join(rows)}</section></main></html>'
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
