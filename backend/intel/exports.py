"""backend/intel/exports.py - CSV, JSON, GeoJSON and PDF files that keep the evidence with every statement."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path
from typing import Any, Dict, List, Optional
from xml.sax.saxutils import escape

from backend.exporters import _csv_safe

BOUNDARY_NOTE = "Boundaries: Natural Earth (public domain), de facto view. They express no position on disputed areas."
SAMPLE_NOTE = "SAMPLE DATA. These records are invented and describe nothing that happened."
UNICODE_FONTS = ("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "/usr/share/fonts/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/arial.ttf",
                 "/System/Library/Fonts/Supplemental/Arial Unicode.ttf", "/Library/Fonts/Arial Unicode.ttf")


def events_csv(events: List[Dict[str, Any]], state: str) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["event_id", "data_state", "category", "event_type", "title", "event_time_utc", "status", "country", "admin1", "place", "latitude", "longitude", "location_precision", "severity",
                     "severity_basis", "violence", "confidence", "independent_sources", "contradicting_sources", "sources", "source_links"])
    for e in events:
        proof = [s for s in e["evidence"] if s["stance"] == "SUPPORTS"]
        writer.writerow([_csv_safe(v) for v in (
            e["event_id"], state, e["category"], e["event_type"], e["title"], e["event_time"], e["status"], e["country"], e["admin1"], e["place"], e["lat"], e["lon"], e["precision"], e["severity"],
            e["severity_basis"], e["violence"], e["confidence"]["level"], e["confidence"]["independent_sources"], e["confidence"]["contradicting_sources"],
            "; ".join(dict.fromkeys(s["source_name"] for s in proof)), " ".join(s["url"] for s in proof if s["url"]))])
    return out.getvalue()


def events_geojson(events: List[Dict[str, Any]], meta: Dict[str, Any]) -> str:
    features = []
    for e in events:
        geometry = e.get("geometry") or ({"type": "Point", "coordinates": [e["lon"], e["lat"]]} if e["lat"] is not None and e["precision"] in ("EXACT", "CITY") else None)
        # A country or state label point is not a location, so such events are exported without a geometry
        properties = {k: e[k] for k in ("event_id", "category", "event_type", "title", "event_time", "status", "country", "admin1", "place", "precision", "severity", "severity_basis", "violence", "confidence")}
        properties["evidence"] = [{k: s[k] for k in ("source_name", "url", "stance", "reliability", "published_at")} for s in e["evidence"]]
        features.append({"type": "Feature", "id": e["event_id"], "geometry": geometry, "properties": properties})
    return json.dumps({"type": "FeatureCollection", "features": features, **meta}, ensure_ascii=False)


def _fonts() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFError, TTFont

    if "Report" in pdfmetrics.getRegisteredFontNames():
        return "Report"
    for path in UNICODE_FONTS:
        if Path(path).exists():
            try:
                pdfmetrics.registerFont(TTFont("Report", path))
                return "Report"
            except TTFError:
                continue
    return "Helvetica"


def _when(value: Optional[str]) -> str:
    return (value or "")[:16].replace("T", " ") + (" UTC" if value else "")


def pdf(title: str, subtitle: str, sections: List[Dict[str, Any]], state: str) -> bytes:
    """Lays out sections of {heading, text, rows, events}. Numbered references link every event to its sources."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font = _fonts()
    ink, grey, line = colors.HexColor("#1b2126"), colors.HexColor("#5b666f"), colors.HexColor("#d5dadd")
    body = ParagraphStyle("body", fontName=font, fontSize=9, leading=13, textColor=ink)
    small = ParagraphStyle("small", parent=body, fontSize=7.5, leading=10.5, textColor=grey)
    head = ParagraphStyle("head", parent=body, fontSize=12, leading=16, spaceBefore=10, spaceAfter=4)

    def clean(text: Any) -> str:
        text = str(text)
        return escape(text if font == "Report" else text.encode("cp1252", "replace").decode("cp1252"))

    flow: List[Any] = [Paragraph(clean(title), ParagraphStyle("title", parent=body, fontSize=18, leading=23)), Paragraph(clean(subtitle), small), Spacer(1, 6)]
    if state == "SAMPLE":
        flow.append(Table([[Paragraph(SAMPLE_NOTE, body)]], style=TableStyle([("BOX", (0, 0), (-1, -1), 1, colors.HexColor("#b3261e")), ("PADDING", (0, 0), (-1, -1), 6)])))
    references: List[str] = []
    numbers: Dict[str, int] = {}

    def cite(event: Dict[str, Any]) -> str:
        found = []
        for source in event.get("evidence", [])[:4]:
            key = source["url"] or source["source_name"]
            if key not in numbers:
                references.append(f"{source['source_name']}, {_when(source['published_at'])}. {source['url'] or 'No link'}" + (" (contradicts)" if source["stance"] == "CONTRADICTS" else ""))
                numbers[key] = len(references)
            found.append(str(numbers[key]))
        return f" [{', '.join(found)}]" if found else " [no source recorded]"

    for section in sections:
        flow.append(Paragraph(clean(section["heading"]), head))
        for text in section.get("text", []):
            flow.append(Paragraph(clean(text), body))
        if section.get("rows"):
            rows = [[Paragraph(clean(cell), small if i == 0 else body) for cell in row] for i, row in enumerate(section["rows"])]
            table = Table(rows, colWidths=[w * mm for w in section["widths"]], repeatRows=1, hAlign="LEFT")
            table.setStyle(TableStyle([("LINEBELOW", (0, 0), (-1, -1), 0.4, line), ("VALIGN", (0, 0), (-1, -1), "TOP"), ("LEFTPADDING", (0, 0), (-1, -1), 0), ("TOPPADDING", (0, 0), (-1, -1), 3)]))
            flow.append(table)
        for event in section.get("events", []):
            proof = event["confidence"]
            flow.append(Paragraph(clean(event["title"]) + clean(cite(event)), body))
            flow.append(Paragraph(clean(f"{_when(event['event_time'])}  |  severity {event['severity']:.2f}  |  {proof['level'].lower()} confidence, {proof['independent_sources']} independent "
                                        f"source(s)  |  location: {event['precision'].lower()}"), small))
            flow.append(Spacer(1, 3))
    if references:
        flow.append(Paragraph("Sources", head))
        flow += [Paragraph(clean(f"[{i}] {text}"), small) for i, text in enumerate(references, 1)]
    flow += [Spacer(1, 8), Paragraph(clean(f"Data state: {state}. Confidence ranks the evidence and is not a probability. {BOUNDARY_NOTE}"), small)]

    def footer(canvas: Any, document: Any) -> None:
        canvas.setFont(font, 7)
        canvas.setFillColor(grey)
        canvas.drawString(18 * mm, 10 * mm, ("SAMPLE DATA  |  " if state == "SAMPLE" else "") + "LocalOSINT")
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, str(document.page))

    out = io.BytesIO()
    SimpleDocTemplate(out, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=18 * mm, title=title, author="LocalOSINT").build(flow, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()


def briefing_pdf(data: Dict[str, Any]) -> bytes:
    totals = data["totals"]
    sections: List[Dict[str, Any]] = [{"heading": "Overview", "text": [
        f"{totals['events']} new events in {totals['countries']} countries from {totals['independent_sources']} independent sources. {totals['ongoing']} situations continue. {totals['contradicted']} events are disputed."]}]
    if data["breaking"]:
        sections.append({"heading": "Breaking", "events": data["breaking"]})
    sections.append({"heading": "Key events", "events": data["key_events"]} if data["key_events"] else {"heading": "Key events", "text": ["None were recorded."]})
    sections.append({"heading": "By category", "widths": [80, 30, 60], "rows": [["Category", "New events", "Coverage"]] + [[r["label"], r["events"], r["coverage"].lower()] for r in data["by_category"]]})
    if data["stories"]:
        sections.append({"heading": "Corroborated news", "text": [f"{s['title']} ({s['independent_sources']} independent sources, {s['article_count']} articles). {s['articles'][0]['url']}" for s in data["stories"]]})
    if data["gaps"]:
        sections.append({"heading": "What this briefing cannot see", "text": [f"{g['category']}: {g['note']}" for g in data["gaps"]]})
    left_out = [f"{data['leads']} machine-read reports were left out, because no headline and no other source supports them."] if data["leads"] else []
    sections.append({"heading": "Method", "text": [data["method"], *left_out]})
    scope = ", ".join(data["regions"]) or "Worldwide"
    return pdf(data["title"], f"{scope}  |  {_when(data['from'])} to {_when(data['at'])}", sections, data["state"])


def region_pdf(data: Dict[str, Any], labels: Dict[str, str]) -> bytes:
    rows = [["Category", "Events", "Activity", "Confidence", "Sources", "Trend"]]
    for r in data["categories"]:
        rows.append([labels[r["category"]], r["events"], f"{r['activity']:.2f}" if r["activity"] is not None else "not rated", r["confidence"].lower(), r["independent_sources"], r["trend"]["direction"].lower()])
    sections: List[Dict[str, Any]] = [{"heading": "Summary", "text": [line["text"] for line in data["summary"]]}]
    if len(rows) > 1:
        sections.append({"heading": "Categories", "rows": rows, "widths": [55, 20, 25, 27, 20, 25]})
    if data["events"]:
        sections.append({"heading": f"Events ({min(40, len(data['events']))} of {data['event_total']})", "events": data["events"][:40]})
    sections.append({"heading": "Misinformation", "text": [data["misinformation"]["explanation"]]})
    if data["claims"]:
        sections.append({"heading": "Fact-checked claims that involve this country", "text": [
            f"{c['text']} - {c['verdict'].replace('_', ' ').lower()}. {c['explanation']} {c['reviews'][-1]['url']} (role: {', '.join(c['roles']).lower()})" for c in data["claims"][:15]]})
    sections.append({"heading": "Coverage", "text": [f"{labels[c]}: {v['status'].lower()}. {v['note']}" for c, v in data["coverage"].items()]})
    return pdf(data["name"], f"Region report  |  {data['hours']:g} hours up to {_when(data['at'])}", sections, data["state"])
