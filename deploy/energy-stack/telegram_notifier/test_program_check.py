"""Frozen-program drift check: program logic, tracker, and the armed window."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from . import app, program_check as pc
from .app import CapacityDayAnnouncer, ProgramDriftTracker, check_program_drift, parse_window

TZ = ZoneInfo("America/Chicago")


def local(h: int, m: int = 0, day: int = 15) -> datetime:
    return datetime(2027, 6, day, h, m, tzinfo=TZ)


def row(t: datetime, cool: float = 23.0, heat: float = 20.0, hold: str = "Off",
        fan: str = "Follow Schedule", mode: str = "Auto") -> dict[str, Any]:
    return {"_time": t.astimezone(timezone.utc), "cool_setpoint_f": cool, "heat_setpoint_f": heat,
            "hold_mode": hold, "fan_mode": fan, "hvac_mode": mode}


def polls(start: datetime, n: int = 3, **kw: Any) -> list[dict[str, Any]]:
    return [row(start + timedelta(minutes=10 * i), **kw) for i in range(n)]


# ---- program logic ----------------------------------------------------------

def test_period_boundaries_and_overnight_sleep() -> None:
    assert pc.period_at(local(0, 30)).name == "Sleep"
    assert pc.period_at(local(4, 59)).name == "Sleep"
    assert pc.period_at(local(5, 0)).name == "Wake"
    assert pc.period_at(local(12, 59)).name == "Wake"
    assert pc.period_at(local(13, 0)).name == "Leave"
    assert pc.period_at(local(19, 0)).name == "Return"
    assert pc.period_at(local(22, 0)).name == "Sleep"


def test_celsius_display_rounding_matches_the_frozen_fahrenheit_program() -> None:
    # What the CTK04 shows in °C (0.5° steps) for each frozen period.
    for t, cool_c, heat_c in ((local(8), 23.0, 20.0), (local(15), 25.5, 19.0),
                              (local(20), 24.0, 20.0), (local(23), 23.0, 18.5)):
        assert pc.program_mismatch(row(t, cool=cool_c, heat=heat_c), TZ) is None


def test_fahrenheit_readings_also_match() -> None:
    assert pc.program_mismatch(row(local(15), cool=78.0, heat=66.0), TZ) is None


def test_half_degree_celsius_drift_is_caught() -> None:
    why = pc.program_mismatch(row(local(15), cool=26.0, heat=19.0), TZ)
    assert why is not None and why.startswith("Leave: cool 78.8°F (frozen 78°F)")


def test_evaluate_clean_program_reports_every_issue_as_clear() -> None:
    assert pc.evaluate(polls(local(8)), TZ) == {
        "permanent_hold": None, "fan_mode": None, "system_mode": None, "program": None}


def test_evaluate_needs_two_readings() -> None:
    assert pc.evaluate([row(local(8), cool=26.0)], TZ) == {}


def test_evaluate_program_drift_must_hold_on_every_reading() -> None:
    rows = polls(local(8), cool=24.0)
    assert pc.evaluate(rows, TZ)["program"] == "Wake: cool 75.2°F (frozen 73°F)"
    rows[0]["cool_setpoint_f"] = 23.0
    assert pc.evaluate(rows, TZ)["program"] is None


def test_evaluate_skips_readings_just_after_a_period_change() -> None:
    # 13:00-13:24 is grace: the thermostat may still show the Wake value.
    rows = polls(local(13, 0), n=3, cool=23.0, heat=20.0)
    assert "program" not in pc.evaluate(rows, TZ)


def test_evaluate_timed_hold_leaves_program_unassessed() -> None:
    out = pc.evaluate(polls(local(15), cool=29.0, hold="Hold Until"), TZ)
    assert "program" not in out and out["permanent_hold"] is None


def test_evaluate_permanent_hold_fan_and_mode() -> None:
    out = pc.evaluate(polls(local(15), cool=29.5, heat=24.0, hold="Permanent", fan="On", mode="Heat"), TZ)
    assert out["permanent_hold"] == "cool 85.1°F, heat 75.2°F"
    assert out["fan_mode"] == "fan 'On' (frozen: Follow Schedule)"
    assert out["system_mode"] == "system 'Heat' (frozen: Auto)"


def test_missing_fan_or_mode_readings_are_not_mismatches() -> None:
    rows = polls(local(8), n=3)
    rows[1]["fan_mode"] = None
    rows[1]["hvac_mode"] = ""
    out = pc.evaluate(rows, TZ)
    assert out["fan_mode"] is None and out["system_mode"] is None
    rows = polls(local(8), n=2)
    rows[0]["fan_mode"] = None
    assert "fan_mode" not in pc.evaluate(rows, TZ)


def test_both_fan_spellings_count_as_follow_schedule() -> None:
    assert pc.evaluate(polls(local(8), fan="FollowSchedule"), TZ)["fan_mode"] is None


# ---- tracker ----------------------------------------------------------------

def test_tracker_alerts_once_a_day_then_clears() -> None:
    t = ProgramDriftTracker(TZ)
    now = local(8)
    first = t.update({"fan_mode": "fan 'On'"}, now)
    assert [a.key for a in first] == ["program_drift:fan_mode:2027-06-15"]
    assert first[0].lane == "chris" and first[0].severity == "warn"
    assert t.update({"fan_mode": "fan 'On'"}, now + timedelta(hours=3)) == []
    assert len(t.update({"fan_mode": "fan 'On'"}, now + timedelta(days=1))) == 1
    cleared = t.update({"fan_mode": None}, now + timedelta(days=1, hours=1))
    assert [a.severity for a in cleared] == ["ok"]
    assert t.update({"fan_mode": None}, now + timedelta(days=1, hours=2)) == []


def test_tracker_missing_issue_is_not_a_clear() -> None:
    t = ProgramDriftTracker(TZ)
    t.update({"program": "Wake: cool 75.2°F"}, local(8))
    assert t.update({}, local(9)) == []
    assert "program" in t.alerted


# ---- armed window -----------------------------------------------------------

def test_parse_window() -> None:
    assert parse_window("", "") is None
    assert parse_window(" ", "2027-09-30") is None
    assert parse_window("2027-05-17", "2027-09-30") == (date(2027, 5, 17), date(2027, 9, 30))
    assert parse_window("2027-05-17", "") == (date(2027, 5, 17), date.max)


def test_check_is_inert_outside_the_window(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = MagicMock(return_value=polls(local(8), cool=26.0))
    monkeypatch.setattr(app, "fetch_one", fetch)
    t = ProgramDriftTracker(TZ)
    assert check_program_drift(MagicMock(), "energy", t, local(8), None) == []
    assert check_program_drift(MagicMock(), "energy", t, local(8),
                               (date(2027, 7, 1), date(2027, 9, 30))) == []
    fetch.assert_not_called()


def test_check_inside_the_window_alerts_on_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "fetch_one", lambda q, flux: polls(local(8), cool=24.0))
    alerts = check_program_drift(MagicMock(), "energy", ProgramDriftTracker(TZ), local(8, 30),
                                 (date(2027, 5, 17), date(2027, 9, 30)))
    assert [a.key for a in alerts] == ["program_drift:program:2027-06-15"]
    assert "Wake: cool 75.2°F (frozen 73°F)" in alerts[0].text


# ---- capacity day notice ----------------------------------------------------

def flag_row(day: int, flagged: bool = True, mw: float = 19480.0, mode: str = "active") -> dict[str, Any]:
    return {"_time": datetime(2027, 7, day, 0, 0, tzinfo=TZ).astimezone(timezone.utc),
            "flagged": flagged, "forecast_peak_mw": mw, "mode": mode}


def test_capacity_day_announced_once_the_evening_before() -> None:
    a = CapacityDayAnnouncer(TZ)
    evening = datetime(2027, 7, 13, 18, 5, tzinfo=TZ)
    first = a.update([flag_row(13, flagged=False), flag_row(14)], evening)
    assert [x.key for x in first] == ["capacity_day:2027-07-14"]
    assert first[0].title == "Capacity day tomorrow (Wed Jul 14)"
    assert "19.5 GW" in first[0].text and "pre-cools" in first[0].text
    assert a.update([flag_row(14)], evening + timedelta(minutes=5)) == []


def test_capacity_day_log_only_wording_and_past_days_ignored() -> None:
    a = CapacityDayAnnouncer(TZ)
    out = a.update([flag_row(12), flag_row(14, mode="log_only")], datetime(2027, 7, 13, 19, tzinfo=TZ))
    assert [x.key for x in out] == ["capacity_day:2027-07-14"]
    assert "Log-only" in out[0].text
