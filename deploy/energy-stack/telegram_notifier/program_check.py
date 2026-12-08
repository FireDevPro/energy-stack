"""Frozen-program drift check: is the thermostat still running the Arm A program?

The CTK04's weekly program can't be read over TCC, so drift is inferred from
the ``hvac.thermostat`` poller (every ~10 min). While the thermostat follows its
program (``hold_mode == "Off"``), its setpoints must equal the frozen program's
values for the current period. Four issues are checked:

- ``program``: following the program, but setpoints differ from the frozen values
- ``permanent_hold``: a Permanent hold (the controller only ever sets timed holds)
- ``fan_mode``: home-screen fan not on Follow Schedule
- ``system_mode``: system not in Auto changeover

Each must hold on every reading in the window (at least two polls), so one
odd read never alerts. Timed holds ("Hold Until") are skipped for the program
check; those are the Arm B controller's.

Source of truth: ``docs/THERMOSTAT_ARM_A_SCHEDULE.md`` as frozen 2026-05-26
(recoverable from git ``acb195c^``), adopted for 2027 in
``docs/DESIGN_2027_PLANNING.md``. Changing a value here is a protocol change.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class Period:
    name: str
    start_min: int      # minutes after local midnight
    heat_f: float
    cool_f: float


# Same program all seven days.
FROZEN_PROGRAM: tuple[Period, ...] = (
    Period("Wake", 5 * 60, 68.0, 73.0),
    Period("Leave", 13 * 60, 66.0, 78.0),
    Period("Return", 19 * 60, 68.0, 75.0),
    Period("Sleep", 22 * 60, 65.0, 73.0),
)
REQUIRED_FAN_MODES = frozenset({"FollowSchedule", "Follow Schedule"})
REQUIRED_SYSTEM_MODE = "Auto"

# The thermostat displays °C in 0.5° steps since June 2026 (the field is still
# named *_f): 73°F reads 23.0°C = 73.4°F, 65°F reads 18.5°C = 65.3°F. 0.75°F
# absorbs that rounding but catches any real 0.5°C (0.9°F) change.
TOLERANCE_F = 0.75
# After a period boundary, allow one poll (10 min) plus slack before checking.
GRACE_MIN = 25
MIN_READINGS = 2


def to_f(v: float) -> float:
    """Setpoint in °F whatever unit the thermostat displays (no setpoint is below 45°F)."""
    return v if v >= 45 else v * 9 / 5 + 32


def period_at(local: datetime) -> Period:
    m = local.hour * 60 + local.minute
    current = FROZEN_PROGRAM[-1]            # before Wake: still Sleep from last night
    for p in FROZEN_PROGRAM:
        if m >= p.start_min:
            current = p
    return current


def in_grace(local: datetime) -> bool:
    m = local.hour * 60 + local.minute
    return any(0 <= m - p.start_min < GRACE_MIN for p in FROZEN_PROGRAM)


def program_mismatch(row: dict[str, Any], tz: ZoneInfo) -> str | None:
    """Why this reading disagrees with the frozen program, or None if it matches."""
    p = period_at(row["_time"].astimezone(tz))
    bad = []
    for label, field, want in (("cool", "cool_setpoint_f", p.cool_f), ("heat", "heat_setpoint_f", p.heat_f)):
        got = row.get(field)
        if got is None:
            continue
        got_f = to_f(float(got))
        if abs(got_f - want) > TOLERANCE_F:
            bad.append(f"{label} {got_f:.1f}°F (frozen {want:g}°F)")
    return f"{p.name}: " + ", ".join(bad) if bad else None


def evaluate(rows: Iterable[dict[str, Any]], tz: ZoneInfo) -> dict[str, str | None]:
    """Issue -> detail if present on every reading, None if not. An issue that
    can't be assessed (too few readings, or a timed hold hiding the program) is
    left out, so a poller gap never reads as "cleared"."""
    rows = sorted(rows, key=lambda r: r["_time"])
    if len(rows) < MIN_READINGS:
        return {}
    last = rows[-1]
    out: dict[str, str | None] = {}

    out["permanent_hold"] = None
    if all(r.get("hold_mode") == "Permanent" for r in rows):
        cool, heat = last.get("cool_setpoint_f"), last.get("heat_setpoint_f")
        out["permanent_hold"] = (
            f"cool {to_f(float(cool)):.1f}°F, heat {to_f(float(heat)):.1f}°F"
            if cool is not None and heat is not None else "setpoints unknown")

    fans = [r["fan_mode"] for r in rows if r.get("fan_mode")]    # a missing field is not a mismatch
    if len(fans) >= MIN_READINGS:
        out["fan_mode"] = (f"fan {fans[-1]!r} (frozen: Follow Schedule)"
                           if all(f not in REQUIRED_FAN_MODES for f in fans) else None)

    modes = [r["hvac_mode"] for r in rows if r.get("hvac_mode")]
    if len(modes) >= MIN_READINGS:
        out["system_mode"] = (f"system {modes[-1]!r} (frozen: {REQUIRED_SYSTEM_MODE})"
                              if all(m != REQUIRED_SYSTEM_MODE for m in modes) else None)

    following = [r for r in rows if r.get("hold_mode") == "Off" and not in_grace(r["_time"].astimezone(tz))]
    if len(following) >= MIN_READINGS:
        reasons = [program_mismatch(r, tz) for r in following]
        out["program"] = reasons[-1] if all(reasons) else None
    return out
