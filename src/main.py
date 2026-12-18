"""Command line entry point.

Examples
--------
Replay the bundled sample outage:
    python -m src.main --sample data/sample_outages/aws_us_east_1_major.json --profile national

Check live status pages once:
    python -m src.main --live aws azure gcp --profile regional --within-hours 24

Keep watching and print running losses every 60 seconds:
    python -m src.main --live aws azure --watch --interval 60

Business case for a reliability investment:
    python -m src.main --roi --annual-minutes 600 --cost-per-minute 45000 \
        --reduction 60 --investment 750000
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .engine import calculate_loss, load_outage_file, load_profiles, reliability_roi
from .monitors import SampleMonitor, filter_recent, get_monitor
from .reporter import append_csv, money, render_json, render_markdown, render_text, write_report

DEFAULT_PROFILES = Path(__file__).resolve().parent.parent / "data" / "profiles.yaml"
log = logging.getLogger("outage-calculator")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="outage-calculator",
        description="Translate cloud outages into airline revenue loss.",
    )
    p.add_argument("--version", action="version", version=__version__)
    p.add_argument("--profiles", default=str(DEFAULT_PROFILES), help="Path to profiles.yaml")
    p.add_argument("--profile", default="national", help="Airline profile key (regional/national/global)")

    src = p.add_argument_group("outage source")
    src.add_argument("--sample", metavar="JSON", help="Replay an outage from a JSON file")
    src.add_argument("--live", nargs="+", metavar="PROVIDER", help="Live providers: aws azure gcp")
    src.add_argument("--within-hours", type=float, default=24, help="Only outages from the last N hours (live mode)")
    src.add_argument("--watch", action="store_true", help="Poll continuously (live mode)")
    src.add_argument("--interval", type=int, default=60, help="Seconds between polls in watch mode")

    out = p.add_argument_group("output")
    out.add_argument("--format", choices=["text", "markdown", "json"], default="text")
    out.add_argument("--output", metavar="FILE", help="Also write the report to this file")
    out.add_argument("--csv-log", metavar="FILE", help="Append each result to a CSV log")

    roi = p.add_argument_group("reliability ROI calculator")
    roi.add_argument("--roi", action="store_true", help="Run the ROI business-case calculator instead")
    roi.add_argument("--annual-minutes", type=float, help="Expected outage minutes per year")
    roi.add_argument("--cost-per-minute", type=float, help="Cost per minute of downtime (USD)")
    roi.add_argument("--reduction", type=float, help="Percent downtime reduction expected (0-100)")
    roi.add_argument("--investment", type=float, help="Cost of the reliability investment (USD)")

    p.add_argument("-v", "--verbose", action="store_true")
    return p


def render(result, fmt: str) -> str:
    return {"text": render_text, "markdown": render_markdown, "json": render_json}[fmt](result)


def run_once(monitors, profile, args) -> int:
    outages = []
    for mon in monitors:
        try:
            found = mon.fetch()
        except Exception as exc:  # network errors must not kill the tool
            log.warning("%s monitor failed: %s", mon.name, exc)
            continue
        if args.sample is None:
            found = filter_recent(found, args.within_hours)
        outages.extend(found)

    if not outages:
        print("No outages found.")
        return 0

    for outage in sorted(outages, key=lambda o: o.start):
        result = calculate_loss(profile, outage)
        print(render(result, args.format))
        print()
        if args.output:
            write_report(result, args.output, "markdown" if args.format == "text" else args.format)
        if args.csv_log:
            append_csv(result, args.csv_log)
    return len(outages)


def watch(monitors, profile, args) -> None:
    """Poll forever, printing a running loss for ongoing outages."""
    seen_resolved: set[str] = set()
    print(f"Watching {', '.join(m.name for m in monitors)} every {args.interval}s. Ctrl+C to stop.")
    try:
        while True:
            stamp = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
            active = 0
            for mon in monitors:
                try:
                    outages = filter_recent(mon.fetch(), args.within_hours)
                except Exception as exc:
                    log.warning("%s monitor failed: %s", mon.name, exc)
                    continue
                for o in outages:
                    key = f"{o.provider}:{o.source_id}"
                    if not o.ongoing:
                        if key in seen_resolved:
                            continue
                        seen_resolved.add(key)
                    else:
                        active += 1
                    r = calculate_loss(profile, o)
                    tag = "LIVE " if o.ongoing else "FINAL"
                    print(
                        f"[{stamp}] {tag} {o.provider:<5} {o.title[:50]:<50} "
                        f"{r.duration_minutes:>6,.0f} min  {money(r.total):>14}  ({money(r.per_minute)}/min)"
                    )
                    if args.csv_log and not o.ongoing:
                        append_csv(r, args.csv_log)
            if active == 0:
                print(f"[{stamp}] all clear")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        print("\nStopped.")


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(levelname)s: %(message)s")

    if args.roi:
        needed = (args.annual_minutes, args.cost_per_minute, args.reduction, args.investment)
        if any(v is None for v in needed):
            print("--roi needs --annual-minutes, --cost-per-minute, --reduction and --investment", file=sys.stderr)
            return 2
        result = reliability_roi(*needed)
        print(json.dumps(result, indent=2))
        return 0

    profiles = load_profiles(args.profiles)
    if args.profile not in profiles:
        print(f"Unknown profile '{args.profile}'. Available: {', '.join(profiles)}", file=sys.stderr)
        return 2
    profile = profiles[args.profile]

    if args.sample:
        monitors = [SampleMonitor(args.sample)]
    elif args.live:
        try:
            monitors = [get_monitor(name) for name in args.live]
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    else:
        print("Choose a source: --sample FILE or --live aws azure gcp (or --roi).", file=sys.stderr)
        return 2

    if args.watch and args.live:
        watch(monitors, profile, args)
    else:
        run_once(monitors, profile, args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
