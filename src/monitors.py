"""Cloud status monitors.

Each monitor has a `fetch()` method returning a list of `Outage` objects and a
pure `parse()` function that turns the raw feed into outages (easy to unit test
without network access).

Feeds used (all public, no API key):
  AWS    https://health.aws.amazon.com/public/currentevents   (JSON)
  Azure  https://azure.status.microsoft/en-us/status/feed/    (RSS)
  GCP    https://status.cloud.google.com/incidents.json       (JSON)

Feed formats can change without notice, so parsing is defensive: an item that
cannot be understood is skipped instead of crashing the monitor.
"""

from __future__ import annotations

import json
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Optional

import requests

from .engine import Outage, load_outage_file, parse_iso

log = logging.getLogger(__name__)

USER_AGENT = "airline-outage-calculator/1.0 (+status page monitor)"
TIMEOUT = 15


def _get(url: str) -> requests.Response:
    resp = requests.get(url, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
    resp.raise_for_status()
    return resp


def _classify(text: str) -> str:
    """Map free-text incident wording to a severity bucket."""
    t = text.lower()
    if any(w in t for w in ("outage", "unavailable", "down", "disruption", "unreachable")):
        return "major"
    if any(w in t for w in ("degraded", "increased error", "elevated", "latency", "delay", "intermittent")):
        return "degraded"
    return "minor"


# --------------------------------------------------------------------------- #
# AWS
# --------------------------------------------------------------------------- #
class AWSMonitor:
    name = "AWS"
    url = "https://health.aws.amazon.com/public/currentevents"

    def fetch(self) -> list[Outage]:
        resp = _get(self.url)
        # The AWS endpoint has historically served UTF-16 with a BOM.
        raw = resp.content
        for enc in ("utf-8-sig", "utf-16"):
            try:
                text = raw.decode(enc)
                json.loads(text)
                return self.parse(text)
            except (UnicodeError, ValueError):
                continue
        log.warning("AWS feed could not be decoded")
        return []

    @staticmethod
    def parse(text: str) -> list[Outage]:
        events = json.loads(text) if text.strip() else []
        outages: list[Outage] = []
        for ev in events:
            try:
                start = datetime.fromtimestamp(int(ev["date"]), tz=timezone.utc)
                summary = ev.get("summary", "AWS event")
                status = str(ev.get("status", ""))
                # Status "3" means resolved in the public feed.
                end = None if status != "3" else start
                outages.append(
                    Outage(
                        provider="AWS",
                        service=ev.get("service_name", ev.get("service", "")),
                        title=summary,
                        start=start,
                        end=end,
                        severity=_classify(summary),
                        region=ev.get("region_name", ""),
                        source_id=str(ev.get("arn", ev.get("event_type_code", summary))),
                    )
                )
            except (KeyError, ValueError, TypeError):
                continue
        return outages


# --------------------------------------------------------------------------- #
# Azure
# --------------------------------------------------------------------------- #
class AzureMonitor:
    name = "Azure"
    url = "https://azure.status.microsoft/en-us/status/feed/"

    def fetch(self) -> list[Outage]:
        return self.parse(_get(self.url).text)

    @staticmethod
    def parse(xml_text: str) -> list[Outage]:
        outages: list[Outage] = []
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            log.warning("Azure feed was not valid XML")
            return outages

        for item in root.iter("item"):
            title = (item.findtext("title") or "").strip()
            desc = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
            pub = item.findtext("pubDate")
            if not title or not pub:
                continue
            try:
                start = parsedate_to_datetime(pub)
                if start.tzinfo is None:
                    start = start.replace(tzinfo=timezone.utc)
            except (TypeError, ValueError):
                continue

            text = f"{title} {desc}"
            resolved = bool(re.search(r"\b(resolved|mitigated)\b", text, re.I))
            outages.append(
                Outage(
                    provider="Azure",
                    service=title,
                    title=title,
                    start=start,
                    end=start if resolved else None,
                    severity=_classify(text),
                    source_id=item.findtext("guid") or title,
                )
            )
        return outages


# --------------------------------------------------------------------------- #
# Google Cloud
# --------------------------------------------------------------------------- #
class GCPMonitor:
    name = "GCP"
    url = "https://status.cloud.google.com/incidents.json"

    def fetch(self) -> list[Outage]:
        return self.parse(_get(self.url).text)

    @staticmethod
    def parse(text: str) -> list[Outage]:
        outages: list[Outage] = []
        for inc in json.loads(text):
            try:
                begin = parse_iso(inc["begin"])
                end = parse_iso(inc["end"]) if inc.get("end") else None
                sev = str(inc.get("severity", "")).lower()
                severity = {"high": "major", "medium": "degraded", "low": "minor"}.get(
                    sev, _classify(inc.get("external_desc", ""))
                )
                outages.append(
                    Outage(
                        provider="GCP",
                        service=inc.get("service_name", ""),
                        title=inc.get("external_desc", "GCP incident"),
                        start=begin,
                        end=end,
                        severity=severity,
                        source_id=str(inc.get("id", inc.get("number", ""))),
                    )
                )
            except (KeyError, ValueError, TypeError):
                continue
        return outages


# --------------------------------------------------------------------------- #
# Sample / replay monitor (offline demo and tests)
# --------------------------------------------------------------------------- #
class SampleMonitor:
    name = "Sample"

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def fetch(self) -> list[Outage]:
        return [load_outage_file(self.path)]


MONITORS = {
    "aws": AWSMonitor,
    "azure": AzureMonitor,
    "gcp": GCPMonitor,
}


def get_monitor(name: str):
    try:
        return MONITORS[name.lower()]()
    except KeyError:
        raise ValueError(f"Unknown provider '{name}'. Choose from: {', '.join(MONITORS)}")


def filter_recent(outages: list[Outage], within_hours: Optional[float], now: Optional[datetime] = None) -> list[Outage]:
    """Keep ongoing outages plus those that started within the last N hours."""
    if not within_hours:
        return outages
    now = now or datetime.now(timezone.utc)
    cutoff = now.timestamp() - within_hours * 3600
    return [o for o in outages if o.ongoing or o.start.timestamp() >= cutoff]
