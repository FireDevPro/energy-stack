"""Capacity protocol (rev 5): protect the PJM/ComEd capacity hours on flagged days.

ComEd sets next year's capacity obligation from the house's average demand in
~10 summer hours (PJM's 5 system peaks + ComEd's 5 zone peaks). Those hours
can't be known in advance, but a day-before forecast flag caught every 2026
peak day. On a flagged day the controller runs a fixed protocol:

    precool  03:00-13:00  hold cool at ``precool.cool`` (below the program)
    (program 13:00-15:00)
    protect  15:00-18:00  hold cool at ``protect.cool`` (above the program)

It runs in BOTH experiment arms (docs/DESIGN_2027_PLANNING.md, decided
2026-12-08), so the A/B comparison still measures only the price controller.

Flag rule, for local day D: weekday, inside the season, and the peak of the
latest PJM ComEd-zone load forecast issued by ``issued_by`` local time on D-1 is
at least ``threshold_mw``. The cutoff makes the flag a pure function of data
that existed the evening before, so a restart re-derives the same answer.

Pure logic only (no I/O) except ``fetch_forecast_rows``.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

OFF, LOG_ONLY, ACTIVE = "off", "log_only", "active"
MODES = (OFF, LOG_ONLY, ACTIVE)
PRECOOL, PROTECT = "precool", "protect"


@dataclass(frozen=True)
class Window:
    start: time
    end: time
    cool: float

    def contains(self, t: time) -> bool:
        return self.start <= t < self.end


@dataclass(frozen=True)
class CapacityConfig:
    mode: str
    season_start: tuple[int, int] = (6, 1)     # (month, day), inclusive
    season_end: tuple[int, int] = (9, 30)
    weekdays_only: bool = True
    forecast_area: str = "COMED"
    threshold_mw: float = 19000.0
    issued_by: time = time(18, 0)
    precool: Window | None = None
    protect: Window | None = None


@dataclass(frozen=True)
class CapacityFlag:
    day: date
    flagged: bool
    reason: str                       # flagged | below_threshold | no_forecast | weekend | out_of_season
    forecast_peak_mw: float | None = None
    issued_at_utc: str = ""


def in_season(cfg: CapacityConfig, day: date) -> bool:
    return cfg.season_start <= (day.month, day.day) <= cfg.season_end


def cutoff_utc(cfg: CapacityConfig, day: date, tz: ZoneInfo) -> datetime:
    """Latest issue time usable for ``day``: ``issued_by`` local on the day before."""
    return datetime.combine(day - timedelta(days=1), cfg.issued_by, tzinfo=tz).astimezone(timezone.utc)


def needs_forecast(cfg: CapacityConfig, day: date) -> bool:
    return in_season(cfg, day) and not (cfg.weekdays_only and day.weekday() >= 5)


def evaluate_flag(cfg: CapacityConfig, day: date, rows: list[tuple[str, float]], tz: ZoneInfo) -> CapacityFlag:
    """``rows``: (issued-at ISO, forecast MW) for every forecast hour falling on ``day``."""
    if not in_season(cfg, day):
        return CapacityFlag(day, False, "out_of_season")
    if cfg.weekdays_only and day.weekday() >= 5:
        return CapacityFlag(day, False, "weekend")
    cut = cutoff_utc(cfg, day, tz)
    usable = [(datetime.fromisoformat(i).astimezone(timezone.utc), mw) for i, mw in rows]
    usable = [(i, mw) for i, mw in usable if i <= cut]
    if not usable:
        return CapacityFlag(day, False, "no_forecast")
    latest = max(i for i, _ in usable)
    peak = max(mw for i, mw in usable if i == latest)
    flagged = peak >= cfg.threshold_mw
    return CapacityFlag(day, flagged, "flagged" if flagged else "below_threshold",
                        forecast_peak_mw=peak, issued_at_utc=latest.isoformat())


def protocol_setpoint(cfg: CapacityConfig, flag: CapacityFlag | None,
                      now_local: datetime) -> tuple[float | None, str]:
    """(cool setpoint, phase) the protocol calls for now, or (None, "")."""
    if flag is None or not flag.flagged or flag.day != now_local.date():
        return None, ""
    t = now_local.time()
    if cfg.precool is not None and cfg.precool.contains(t):
        return cfg.precool.cool, PRECOOL
    if cfg.protect is not None and cfg.protect.contains(t):
        return cfg.protect.cool, PROTECT
    return None, ""


def flux_forecast_rows(bucket: str, area: str, day: date, tz: ZoneInfo) -> str:
    start = datetime.combine(day, time(0), tzinfo=tz).astimezone(timezone.utc)
    stop = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz).astimezone(timezone.utc)
    return f'''
from(bucket: "{bucket}")
  |> range(start: {start:%Y-%m-%dT%H:%M:%SZ}, stop: {stop:%Y-%m-%dT%H:%M:%SZ})
  |> filter(fn: (r) => r._measurement == "pjm.load_forecast" and r._field == "forecast_load_mw")
  |> filter(fn: (r) => r.forecast_area == "{area}")
  |> keep(columns: ["_time", "_value", "evaluated_at_iso"])
'''


def fetch_forecast_rows(query_api: Any, bucket: str, area: str, day: date,
                        tz: ZoneInfo) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for table in query_api.query(flux_forecast_rows(bucket, area, day, tz)):
        for rec in table.records:
            issued, value = rec.values.get("evaluated_at_iso"), rec.get_value()
            if issued and value is not None:
                out.append((str(issued), float(value)))
    return out
