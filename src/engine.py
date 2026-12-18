"""Core financial model: turns an outage (start/end/severity) into dollars.

Loss is the sum of four components, computed minute by minute so that peak
travel hours are weighted correctly:

1. Lost ticket sales   - bookings that fail and never come back
2. Idle labor          - paid employees who cannot work
3. Operational delays  - aircraft/crews held on the ground because systems are down
4. Vendor penalties    - SLA credits/penalties owed once the monthly downtime
                         budget of a contract is exceeded

All assumptions live in data/profiles.yaml so executives can tune them.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import yaml

# Local hours (start inclusive, end exclusive) when travel demand peaks.
PEAK_WINDOWS = ((6, 9), (16, 20))

# Share of normal business activity lost for each severity level.
SEVERITY_IMPACT = {
    "major": 1.0,      # full outage
    "degraded": 0.4,   # partial outage / elevated errors
    "minor": 0.1,      # small blip, most traffic unaffected
}

MINUTES_PER_30_DAY_MONTH = 30 * 24 * 60


# --------------------------------------------------------------------------- #
# Data models
# --------------------------------------------------------------------------- #
@dataclass
class VendorContract:
    name: str
    sla_uptime_pct: float
    penalty_per_breach: float
    penalty_per_minute_over_sla: float

    @property
    def allowed_downtime_minutes(self) -> float:
        """Downtime budget per 30-day month implied by the SLA."""
        return MINUTES_PER_30_DAY_MONTH * (1 - self.sla_uptime_pct / 100.0)


@dataclass
class AirlineProfile:
    key: str
    name: str
    online_bookings_per_hour: float
    avg_ticket_price: float
    booking_conversion_loss_rate: float
    peak_hour_multiplier: float
    employees_affected: int
    avg_hourly_labor_cost: float
    productivity_loss_rate: float
    flights_per_hour: float
    delay_cost_per_flight_hour: float
    flights_delayed_rate: float
    vendor_contracts: list[VendorContract] = field(default_factory=list)
    timezone: str = "America/New_York"


@dataclass
class Outage:
    provider: str
    service: str
    title: str
    start: datetime
    end: Optional[datetime] = None   # None = still ongoing
    severity: str = "major"
    region: str = ""
    source_id: str = ""

    def effective_end(self, now: Optional[datetime] = None) -> datetime:
        return self.end or (now or datetime.now(timezone.utc))

    @property
    def ongoing(self) -> bool:
        return self.end is None

    def duration_minutes(self, now: Optional[datetime] = None) -> float:
        delta = self.effective_end(now) - self.start
        return max(delta.total_seconds() / 60.0, 0.0)


@dataclass
class VendorPenalty:
    vendor: str
    minutes_over_sla: float
    amount: float


@dataclass
class LossResult:
    profile: str
    outage_title: str
    provider: str
    severity: str
    duration_minutes: float
    ongoing: bool
    lost_ticket_sales: float
    idle_labor: float
    operational_delays: float
    vendor_penalties: float
    vendor_penalty_detail: list[VendorPenalty]
    peak_minutes: float

    @property
    def total(self) -> float:
        return (
            self.lost_ticket_sales
            + self.idle_labor
            + self.operational_delays
            + self.vendor_penalties
        )

    @property
    def per_minute(self) -> float:
        if self.duration_minutes <= 0:
            return 0.0
        return self.total / self.duration_minutes

    def to_dict(self) -> dict:
        data = asdict(self)
        data["total"] = round(self.total, 2)
        data["per_minute"] = round(self.per_minute, 2)
        return data


# --------------------------------------------------------------------------- #
# Loading profiles
# --------------------------------------------------------------------------- #
def load_profiles(path: str | Path) -> dict[str, AirlineProfile]:
    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)

    profiles: dict[str, AirlineProfile] = {}
    for key, cfg in (raw or {}).get("profiles", {}).items():
        cfg = dict(cfg)
        contracts = [VendorContract(**c) for c in cfg.pop("vendor_contracts", [])]
        profiles[key] = AirlineProfile(key=key, vendor_contracts=contracts, **cfg)

    if not profiles:
        raise ValueError(f"No profiles found in {path}")
    return profiles


def load_outage_file(path: str | Path) -> Outage:
    """Load a sample/replay outage from a JSON file."""
    import json

    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)

    return Outage(
        provider=data["provider"],
        service=data.get("service", ""),
        title=data.get("title", "Sample outage"),
        start=parse_iso(data["start"]),
        end=parse_iso(data["end"]) if data.get("end") else None,
        severity=data.get("severity", "major"),
        region=data.get("region", ""),
        source_id=Path(path).stem,
    )


def parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# --------------------------------------------------------------------------- #
# Calculation
# --------------------------------------------------------------------------- #
def is_peak(moment: datetime, tz_name: str) -> bool:
    local_hour = moment.astimezone(ZoneInfo(tz_name)).hour
    return any(lo <= local_hour < hi for lo, hi in PEAK_WINDOWS)


def calculate_loss(
    profile: AirlineProfile,
    outage: Outage,
    now: Optional[datetime] = None,
    prior_downtime_minutes: Optional[dict[str, float]] = None,
) -> LossResult:
    """Calculate the financial damage of one outage for one airline profile.

    prior_downtime_minutes maps vendor name -> downtime already consumed this
    month, so a second outage in the same month can push a vendor over its SLA.
    """
    impact = SEVERITY_IMPACT.get(outage.severity.lower(), 1.0)
    end = outage.effective_end(now)
    total_minutes = max((end - outage.start).total_seconds() / 60.0, 0.0)

    base_sales_per_min = (
        profile.online_bookings_per_hour / 60.0
        * profile.avg_ticket_price
        * profile.booking_conversion_loss_rate
    )
    labor_per_min = (
        profile.employees_affected
        * profile.avg_hourly_labor_cost
        * profile.productivity_loss_rate
        / 60.0
    )
    delay_per_min = (
        profile.flights_per_hour
        * profile.flights_delayed_rate
        * profile.delay_cost_per_flight_hour
        / 60.0
    )

    sales = labor = delays = 0.0
    peak_minutes = 0.0

    # Walk the outage minute by minute so peak hours are weighted properly.
    cursor = outage.start
    remaining = total_minutes
    while remaining > 0:
        step = min(1.0, remaining)
        peak = is_peak(cursor, profile.timezone)
        multiplier = profile.peak_hour_multiplier if peak else 1.0
        if peak:
            peak_minutes += step

        sales += base_sales_per_min * multiplier * impact * step
        labor += labor_per_min * impact * step
        delays += delay_per_min * multiplier * impact * step

        cursor += timedelta(minutes=step)
        remaining -= step

    penalties, detail = _vendor_penalties(
        profile, total_minutes, impact, prior_downtime_minutes or {}
    )

    return LossResult(
        profile=profile.name,
        outage_title=outage.title,
        provider=outage.provider,
        severity=outage.severity,
        duration_minutes=round(total_minutes, 2),
        ongoing=outage.ongoing,
        lost_ticket_sales=round(sales, 2),
        idle_labor=round(labor, 2),
        operational_delays=round(delays, 2),
        vendor_penalties=round(penalties, 2),
        vendor_penalty_detail=detail,
        peak_minutes=round(peak_minutes, 2),
    )


def _vendor_penalties(
    profile: AirlineProfile,
    outage_minutes: float,
    impact: float,
    prior: dict[str, float],
) -> tuple[float, list[VendorPenalty]]:
    # Minor blips (impact < 0.2) are treated as not counting against SLAs.
    if impact < 0.2:
        return 0.0, []

    total = 0.0
    detail: list[VendorPenalty] = []
    for contract in profile.vendor_contracts:
        used_before = prior.get(contract.name, 0.0)
        budget_left = max(contract.allowed_downtime_minutes - used_before, 0.0)
        over = max(outage_minutes - budget_left, 0.0)
        if over <= 0:
            continue
        amount = contract.penalty_per_breach + over * contract.penalty_per_minute_over_sla
        total += amount
        detail.append(VendorPenalty(contract.name, round(over, 2), round(amount, 2)))
    return total, detail


# --------------------------------------------------------------------------- #
# Business case helper (for IT teams justifying reliability spend)
# --------------------------------------------------------------------------- #
def reliability_roi(
    expected_annual_outage_minutes: float,
    cost_per_minute: float,
    downtime_reduction_pct: float,
    investment_cost: float,
) -> dict:
    """Simple ROI: money saved by reducing downtime vs. what the fix costs."""
    annual_loss = expected_annual_outage_minutes * cost_per_minute
    savings = annual_loss * (downtime_reduction_pct / 100.0)
    net = savings - investment_cost
    return {
        "annual_expected_loss": round(annual_loss, 2),
        "annual_savings": round(savings, 2),
        "net_benefit": round(net, 2),
        "roi_pct": round(net / investment_cost * 100.0, 1) if investment_cost else None,
        "payback_months": round(investment_cost / (savings / 12.0), 1) if savings > 0 else None,
    }
