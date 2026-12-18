import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.engine import (
    AirlineProfile,
    Outage,
    VendorContract,
    calculate_loss,
    load_outage_file,
    load_profiles,
    reliability_roi,
)
from src.monitors import AWSMonitor, AzureMonitor, GCPMonitor, filter_recent

ROOT = Path(__file__).resolve().parent.parent


def make_profile(contracts=None, multiplier=2.0) -> AirlineProfile:
    """Round numbers so expected values can be checked by hand. Times are UTC."""
    return AirlineProfile(
        key="test",
        name="Test Air",
        online_bookings_per_hour=60,       # 1 booking / min
        avg_ticket_price=100.0,
        booking_conversion_loss_rate=1.0,  # -> $100 / min
        peak_hour_multiplier=multiplier,
        employees_affected=10,
        avg_hourly_labor_cost=30.0,
        productivity_loss_rate=0.5,        # -> $2.50 / min
        flights_per_hour=60,
        delay_cost_per_flight_hour=120.0,
        flights_delayed_rate=0.5,          # -> $60 / min
        vendor_contracts=contracts or [],
        timezone="UTC",
    )


def outage(start_hour, minutes, severity="major") -> Outage:
    start = datetime(2026, 7, 14, start_hour, 0, tzinfo=timezone.utc)
    return Outage(
        provider="AWS",
        service="EC2",
        title="test outage",
        start=start,
        end=start + timedelta(minutes=minutes),
        severity=severity,
    )


def test_off_peak_components():
    r = calculate_loss(make_profile(), outage(10, 60))
    assert r.lost_ticket_sales == pytest.approx(6000)
    assert r.idle_labor == pytest.approx(150)
    assert r.operational_delays == pytest.approx(3600)
    assert r.vendor_penalties == 0
    assert r.total == pytest.approx(9750)
    assert r.per_minute == pytest.approx(9750 / 60)
    assert r.peak_minutes == 0


def test_peak_hours_double_sales_and_delays_but_not_labor():
    r = calculate_loss(make_profile(), outage(6, 60))
    assert r.peak_minutes == 60
    assert r.lost_ticket_sales == pytest.approx(12000)
    assert r.operational_delays == pytest.approx(7200)
    assert r.idle_labor == pytest.approx(150)


def test_outage_crossing_into_peak_is_split_correctly():
    # 05:30 -> 06:30 : 30 off-peak minutes, 30 peak minutes
    start = datetime(2026, 7, 14, 5, 30, tzinfo=timezone.utc)
    o = Outage("AWS", "EC2", "x", start, start + timedelta(minutes=60))
    r = calculate_loss(make_profile(), o)
    assert r.peak_minutes == 30
    assert r.lost_ticket_sales == pytest.approx(30 * 100 + 30 * 200)


def test_severity_scales_impact():
    full = calculate_loss(make_profile(), outage(10, 60, "major"))
    degraded = calculate_loss(make_profile(), outage(10, 60, "degraded"))
    assert degraded.lost_ticket_sales == pytest.approx(full.lost_ticket_sales * 0.4)


def test_vendor_penalty_when_sla_budget_exceeded():
    contract = VendorContract("PSS", 99.9, 1000.0, 10.0)  # 43.2 min / month allowed
    r = calculate_loss(make_profile([contract]), outage(10, 60))
    over = 60 - 43.2
    assert r.vendor_penalties == pytest.approx(1000 + over * 10)
    assert r.vendor_penalty_detail[0].vendor == "PSS"


def test_no_vendor_penalty_inside_sla_budget():
    contract = VendorContract("PSS", 99.0, 1000.0, 10.0)  # 432 min / month allowed
    r = calculate_loss(make_profile([contract]), outage(10, 60))
    assert r.vendor_penalties == 0


def test_prior_downtime_this_month_triggers_penalty():
    contract = VendorContract("PSS", 99.0, 1000.0, 10.0)
    r = calculate_loss(
        make_profile([contract]), outage(10, 60), prior_downtime_minutes={"PSS": 400}
    )
    assert r.vendor_penalties > 0


def test_minor_incidents_do_not_trigger_penalties():
    contract = VendorContract("PSS", 99.99, 1000.0, 10.0)
    r = calculate_loss(make_profile([contract]), outage(10, 120, "minor"))
    assert r.vendor_penalties == 0


def test_ongoing_outage_uses_now():
    start = datetime(2026, 7, 14, 10, 0, tzinfo=timezone.utc)
    o = Outage("AWS", "EC2", "live", start, None)
    now = start + timedelta(minutes=30)
    r = calculate_loss(make_profile(), o, now=now)
    assert r.ongoing is True
    assert r.duration_minutes == 30
    assert r.lost_ticket_sales == pytest.approx(3000)


def test_zero_duration_is_safe():
    r = calculate_loss(make_profile(), outage(10, 0))
    assert r.total == 0
    assert r.per_minute == 0


def test_roi_math():
    roi = reliability_roi(
        expected_annual_outage_minutes=600,
        cost_per_minute=1000,
        downtime_reduction_pct=50,
        investment_cost=100_000,
    )
    assert roi["annual_expected_loss"] == 600_000
    assert roi["annual_savings"] == 300_000
    assert roi["net_benefit"] == 200_000
    assert roi["roi_pct"] == 200.0
    assert roi["payback_months"] == 4.0


def test_real_profiles_file_loads():
    profiles = load_profiles(ROOT / "data" / "profiles.yaml")
    assert {"regional", "national", "global"} <= set(profiles)
    assert profiles["national"].vendor_contracts


def test_sample_outage_replay_matches_expected_range():
    profiles = load_profiles(ROOT / "data" / "profiles.yaml")
    o = load_outage_file(ROOT / "data" / "sample_outages" / "aws_us_east_1_major.json")
    assert o.duration_minutes() == 210
    r = calculate_loss(profiles["national"], o)
    assert r.total > 1_000_000
    assert r.vendor_penalties > 0


# ----------------------------- monitor parsing ----------------------------- #
def test_aws_parse():
    feed = json.dumps([
        {"date": "1784030100", "summary": "Increased error rates in US-EAST-1",
         "service_name": "EC2", "region_name": "us-east-1", "status": "1", "arn": "a1"},
        {"summary": "malformed entry with no date"},
    ])
    outages = AWSMonitor.parse(feed)
    assert len(outages) == 1
    assert outages[0].provider == "AWS"
    assert outages[0].ongoing
    assert outages[0].severity == "degraded"


def test_azure_parse():
    xml = """<rss><channel>
      <item><title>Service outage in East US</title>
      <description>&lt;p&gt;Investigating&lt;/p&gt;</description>
      <pubDate>Tue, 14 Jul 2026 12:15:00 GMT</pubDate><guid>g1</guid></item>
      <item><title>Networking latency - Resolved</title>
      <description>Mitigated</description>
      <pubDate>Tue, 14 Jul 2026 09:00:00 GMT</pubDate><guid>g2</guid></item>
    </channel></rss>"""
    outages = AzureMonitor.parse(xml)
    assert len(outages) == 2
    assert outages[0].ongoing and outages[0].severity == "major"
    assert not outages[1].ongoing


def test_azure_bad_xml_returns_empty():
    assert AzureMonitor.parse("not xml") == []


def test_gcp_parse():
    feed = json.dumps([
        {"id": "i1", "begin": "2026-07-14T12:00:00+00:00", "end": "2026-07-14T13:00:00+00:00",
         "severity": "high", "service_name": "Compute Engine", "external_desc": "VM issue"},
        {"id": "i2", "begin": "2026-07-14T12:00:00+00:00", "severity": "low",
         "service_name": "Storage", "external_desc": "Slow"},
    ])
    outages = GCPMonitor.parse(feed)
    assert [o.severity for o in outages] == ["major", "minor"]
    assert outages[1].ongoing


def test_filter_recent_keeps_ongoing_and_recent():
    now = datetime(2026, 7, 15, 12, 0, tzinfo=timezone.utc)
    old = Outage("AWS", "", "old", now - timedelta(hours=72), now - timedelta(hours=70))
    recent = Outage("AWS", "", "recent", now - timedelta(hours=2), now - timedelta(hours=1))
    live = Outage("AWS", "", "live", now - timedelta(hours=100), None)
    kept = filter_recent([old, recent, live], within_hours=24, now=now)
    assert [o.title for o in kept] == ["recent", "live"]
