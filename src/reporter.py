"""Turns LossResult objects into executive-friendly output."""

from __future__ import annotations

import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from .engine import LossResult


def money(value: float) -> str:
    return f"${value:,.0f}"


def _pct(part: float, whole: float) -> str:
    return f"{part / whole * 100:4.1f}%" if whole else "  -  "


def render_text(result: LossResult) -> str:
    status = "ONGOING" if result.ongoing else "RESOLVED"
    lines = [
        "=" * 64,
        "AIRLINE IT OUTAGE - FINANCIAL IMPACT",
        "=" * 64,
        f"Airline profile : {result.profile}",
        f"Provider        : {result.provider}  ({status}, severity: {result.severity})",
        f"Incident        : {result.outage_title[:80]}",
        f"Duration        : {result.duration_minutes:,.0f} min "
        f"({result.duration_minutes / 60:.1f} h), {result.peak_minutes:,.0f} min in peak hours",
        "-" * 64,
        f"{'Lost ticket sales':<24}{money(result.lost_ticket_sales):>16}  {_pct(result.lost_ticket_sales, result.total)}",
        f"{'Idle employee labor':<24}{money(result.idle_labor):>16}  {_pct(result.idle_labor, result.total)}",
        f"{'Operational delays':<24}{money(result.operational_delays):>16}  {_pct(result.operational_delays, result.total)}",
        f"{'Vendor SLA penalties':<24}{money(result.vendor_penalties):>16}  {_pct(result.vendor_penalties, result.total)}",
    ]
    for p in result.vendor_penalty_detail:
        lines.append(f"    - {p.vendor}: {p.minutes_over_sla:,.0f} min over SLA -> {money(p.amount)}")
    lines += [
        "-" * 64,
        f"{'TOTAL LOSS':<24}{money(result.total):>16}",
        f"{'Average cost per minute':<24}{money(result.per_minute):>16}",
        "=" * 64,
    ]
    return "\n".join(lines)


def render_markdown(result: LossResult) -> str:
    rows = [
        ("Lost ticket sales", result.lost_ticket_sales),
        ("Idle employee labor", result.idle_labor),
        ("Operational delays", result.operational_delays),
        ("Vendor SLA penalties", result.vendor_penalties),
    ]
    md = [
        f"# Outage Impact Report - {result.provider}",
        "",
        f"- **Airline profile:** {result.profile}",
        f"- **Incident:** {result.outage_title}",
        f"- **Severity:** {result.severity} ({'ongoing' if result.ongoing else 'resolved'})",
        f"- **Duration:** {result.duration_minutes:,.0f} minutes ({result.peak_minutes:,.0f} in peak hours)",
        "",
        "| Component | Loss | Share |",
        "|---|---:|---:|",
    ]
    for label, value in rows:
        md.append(f"| {label} | {money(value)} | {_pct(value, result.total).strip()} |")
    md += [
        f"| **Total** | **{money(result.total)}** | 100% |",
        "",
        f"**Average cost per minute of downtime: {money(result.per_minute)}**",
        "",
        f"_Generated {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}_",
    ]
    return "\n".join(md)


def render_json(result: LossResult) -> str:
    return json.dumps(result.to_dict(), indent=2, default=str)


def append_csv(result: LossResult, path: str | Path) -> None:
    """Append one row per calculation so losses can be tracked over time."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    new_file = not path.exists()
    with open(path, "a", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        if new_file:
            writer.writerow([
                "logged_at", "provider", "profile", "incident", "severity",
                "duration_min", "ticket_sales", "idle_labor", "delays",
                "vendor_penalties", "total", "per_minute",
            ])
        writer.writerow([
            datetime.now(timezone.utc).isoformat(timespec="seconds"),
            result.provider, result.profile, result.outage_title, result.severity,
            result.duration_minutes, result.lost_ticket_sales, result.idle_labor,
            result.operational_delays, result.vendor_penalties,
            round(result.total, 2), round(result.per_minute, 2),
        ])


def write_report(result: LossResult, path: str | Path, fmt: str = "markdown") -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    renderers = {"markdown": render_markdown, "json": render_json, "text": render_text}
    path.write_text(renderers[fmt](result), encoding="utf-8")
    return path
