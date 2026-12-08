"""Rev 5 capacity protocol: config, flag rule, protocol windows, hold decisions,
and the wired loop through a whole flagged day."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from .controller import capacity as cap
from .controller.config import ConfigError, ControllerConfig, load_config
from .controller.holds import decide
from .controller.loop import ControllerLoop
from .test_rev4_loop import Dev, Feed, Tel

UTC = timezone.utc
CT = ZoneInfo("America/Chicago")

BASE = (
    "temp_scale: C\n"
    "price_tiers_cents: {elevated_at: 10, scarcity_at: 20, hysteresis_cents: 2}\n"
    "elevated_offset: 1.5\nscarcity_absolute: 29.5\nheat_floor: 18.5\n"
    "humidity_guard: {rh_max_pct: 61, rh_clear_pct: 58}\n"
    "hold_ttl_minutes: 30\nrelease_confirm_buckets: 2\nstale_release_minutes: 30\n"
)
CAP = (
    "capacity_protocol:\n"
    "  mode: {mode}\n"
    "  season: {{start: \"06-01\", end: \"09-30\"}}\n"
    "  weekdays_only: true\n"
    "  forecast_area: COMED\n"
    "  threshold_mw: 19000\n"
    "  issued_by: \"18:00\"\n"
    "  precool: {{start: \"03:00\", end: \"13:00\", cool: 22.5}}\n"
    "  protect: {{start: \"15:00\", end: \"18:00\", cool: 26.5}}\n"
)


def _load(tmp_path: Path, text: str) -> ControllerConfig:
    p = tmp_path / "c.yaml"
    p.write_text(text, encoding="utf-8")
    return load_config(str(p), temp_scale_env="C")


def _cfg(tmp_path: Path, mode: str = "active") -> ControllerConfig:
    return _load(tmp_path, BASE + CAP.format(mode=mode))


# ---- config -----------------------------------------------------------------

def test_full_block_parses(tmp_path: Path) -> None:
    c = _cfg(tmp_path).capacity
    assert c.mode == "active" and c.threshold_mw == 19000 and c.issued_by == time(18, 0)
    assert c.season_start == (6, 1) and c.season_end == (9, 30)
    assert c.precool == cap.Window(time(3), time(13), 22.5)
    assert c.protect == cap.Window(time(15), time(18), 26.5)


def test_section_is_required(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="capacity_protocol"):
        _load(tmp_path, BASE)


def test_off_needs_nothing_else_and_bare_yaml_off_is_accepted(tmp_path: Path) -> None:
    assert _load(tmp_path, BASE + 'capacity_protocol: {mode: "off"}\n').capacity.mode == "off"
    assert _load(tmp_path, BASE + "capacity_protocol: {mode: off}\n").capacity.mode == "off"


def test_log_only_and_active_require_every_key(tmp_path: Path) -> None:
    for key in ("season", "weekdays_only", "forecast_area", "threshold_mw", "issued_by",
                "precool", "protect"):
        text = "\n".join(l for l in (BASE + CAP.format(mode="log_only")).splitlines()
                         if not l.startswith(f"  {key}:")) + "\n"
        with pytest.raises(ConfigError, match=key):
            _load(tmp_path, text)


def test_unknown_mode_and_unquoted_time_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="mode"):
        _cfg(tmp_path, mode="on")
    with pytest.raises(ConfigError, match="quoted"):
        _load(tmp_path, BASE + CAP.format(mode="active").replace('issued_by: "18:00"', "issued_by: 18:00"))


def test_invariants(tmp_path: Path) -> None:
    full = BASE + CAP.format(mode="active")
    with pytest.raises(ConfigError, match="precool.cool < protect.cool"):
        _load(tmp_path, full.replace("cool: 26.5", "cool: 22.0"))
    with pytest.raises(ConfigError, match="heat_floor"):
        _load(tmp_path, full.replace("cool: 22.5", "cool: 20.5"))
    with pytest.raises(ConfigError, match="protect.start"):
        _load(tmp_path, full.replace('end: "13:00"', 'end: "16:00"'))
    with pytest.raises(ConfigError, match="grid"):
        _load(tmp_path, full.replace("cool: 22.5", "cool: 22.3"))


def test_live_and_example_configs_load() -> None:
    here = Path(__file__).parent
    for f in ("commissioning-controller.yaml", "commissioning-controller.example.yaml"):
        c = load_config(str(here / f), temp_scale_env="C").capacity
        assert c.mode == "log_only" and c.threshold_mw == 19000


# ---- flag rule --------------------------------------------------------------

def _iso(local: datetime) -> str:
    return local.astimezone(UTC).isoformat()


WED = date(2027, 7, 14)
SAT = date(2027, 7, 17)


def test_flag_uses_latest_issue_before_the_cutoff(tmp_path: Path) -> None:
    c = _cfg(tmp_path).capacity
    morning = _iso(datetime(2027, 7, 13, 6, 0, tzinfo=CT))
    afternoon = _iso(datetime(2027, 7, 13, 13, 0, tzinfo=CT))
    same_day = _iso(datetime(2027, 7, 14, 6, 0, tzinfo=CT))      # after the cutoff: ignored
    rows = [(morning, 19500.0), (afternoon, 18800.0), (afternoon, 18900.0), (same_day, 22000.0)]
    f = cap.evaluate_flag(c, WED, rows, CT)
    assert not f.flagged and f.reason == "below_threshold"
    assert f.forecast_peak_mw == 18900.0 and f.issued_at_utc == afternoon


def test_flag_threshold_is_inclusive(tmp_path: Path) -> None:
    c = _cfg(tmp_path).capacity
    f = cap.evaluate_flag(c, WED, [(_iso(datetime(2027, 7, 13, 13, tzinfo=CT)), 19000.0)], CT)
    assert f.flagged and f.reason == "flagged"


def test_flag_weekend_season_and_missing_forecast(tmp_path: Path) -> None:
    c = _cfg(tmp_path).capacity
    rows = [(_iso(datetime(2027, 7, 16, 13, tzinfo=CT)), 25000.0)]
    assert cap.evaluate_flag(c, SAT, rows, CT).reason == "weekend"
    assert cap.evaluate_flag(c, date(2027, 10, 1), rows, CT).reason == "out_of_season"
    assert cap.evaluate_flag(c, WED, [], CT).reason == "no_forecast"
    assert not cap.needs_forecast(c, SAT) and cap.needs_forecast(c, WED)


def test_cutoff_is_the_evening_before_in_local_time(tmp_path: Path) -> None:
    c = _cfg(tmp_path).capacity
    assert cap.cutoff_utc(c, WED, CT) == datetime(2027, 7, 13, 23, 0, tzinfo=UTC)   # 18:00 CDT


# ---- protocol windows -------------------------------------------------------

def test_protocol_windows_and_boundaries(tmp_path: Path) -> None:
    c = _cfg(tmp_path).capacity
    flag = cap.CapacityFlag(WED, True, "flagged", 19500.0)

    def at(h: int, m: int = 0) -> tuple[float | None, str]:
        return cap.protocol_setpoint(c, flag, datetime(2027, 7, 14, h, m, tzinfo=CT))
    assert at(2, 59) == (None, "")
    assert at(3) == (22.5, "precool")
    assert at(12, 59) == (22.5, "precool")
    assert at(13) == (None, "")
    assert at(15) == (26.5, "protect")
    assert at(17, 59) == (26.5, "protect")
    assert at(18) == (None, "")
    assert cap.protocol_setpoint(c, flag, datetime(2027, 7, 15, 4, tzinfo=CT)) == (None, "")
    assert cap.protocol_setpoint(c, cap.CapacityFlag(WED, False, "below_threshold"),
                                 datetime(2027, 7, 14, 4, tzinfo=CT)) == (None, "")


# ---- hold decisions with a protocol ----------------------------------------

@dataclass
class Snap:
    schedule_cool: float | None = 23.0
    cool_setpoint: float = 23.0
    hold_active: bool = False
    hold_until_minutes: int | None = None


@dataclass
class Own:
    value: float
    until_minutes: int
    expiry_utc: str


NOW = datetime(2027, 7, 14, 9, 0, tzinfo=UTC)
NOW_L = NOW.astimezone(CT)


def _d(tmp_path: Path, tier: str = "normal", snap: Snap | None = None, own: Own | None = None,
       hum: bool = False, protocol: float = 22.5,
       phase: str = "precool") -> tuple[str, float | None, int | None, str]:
    return decide(tier, snap or Snap(), own, _cfg(tmp_path), NOW, NOW_L, hum,
                  protocol=protocol, protocol_phase=phase)


def test_precool_pushes_below_the_program(tmp_path: Path) -> None:
    kind, cool, until, reason = _d(tmp_path)
    assert (kind, cool, reason) == ("push", 22.5, "REV4_CAPACITY_PRECOOL")
    assert until is not None


def test_protect_pushes_above_the_program(tmp_path: Path) -> None:
    kind, cool, _, reason = _d(tmp_path, snap=Snap(25.5, 25.5), protocol=26.5, phase="protect")
    assert (kind, cool, reason) == ("push", 26.5, "REV4_CAPACITY_PROTECT")


def test_price_tiers_offset_from_the_protocol(tmp_path: Path) -> None:
    snap = Snap(25.5, 25.5)
    assert _d(tmp_path, "elevated", snap, protocol=26.5, phase="protect")[1:4:2] == (28.0, "REV4_ENGAGED_ON_CAPACITY")
    assert _d(tmp_path, "scarcity", snap, protocol=26.5, phase="protect")[1] == 29.5
    assert _d(tmp_path, "elevated")[1] == 24.0            # precool 22.5 + 1.5


def test_humidity_gates_price_warmth_but_the_protocol_stands(tmp_path: Path) -> None:
    kind, cool, _, reason = _d(tmp_path, "elevated", Snap(25.5, 25.5), hum=True, protocol=26.5, phase="protect")
    assert (kind, cool, reason) == ("push", 26.5, "REV4_CAPACITY_PROTECT")


def test_own_hold_is_kept_extended_and_corrected(tmp_path: Path) -> None:
    snap = Snap(23.0, 22.5, hold_active=True, hold_until_minutes=255)
    fresh = Own(22.5, 255, (NOW + timedelta(minutes=20)).isoformat())
    assert _d(tmp_path, snap=snap, own=fresh)[0] == "none"
    expiring = Own(22.5, 255, (NOW + timedelta(minutes=4)).isoformat())
    assert _d(tmp_path, snap=snap, own=expiring)[::3] == ("push", "REV4_EXTENDED")
    assert _d(tmp_path, "elevated", snap=snap, own=fresh)[:2] == ("push", 24.0)


def test_manual_holds_are_only_overridden_warmward(tmp_path: Path) -> None:
    warm_manual = Snap(23.0, 24.0, hold_active=True, hold_until_minutes=600)
    assert _d(tmp_path, snap=warm_manual)[3] == "REV4_MANUAL_HOLD_RESPECTED"
    cool_manual = Snap(25.5, 24.0, hold_active=True, hold_until_minutes=600)
    assert _d(tmp_path, snap=cool_manual, protocol=26.5, phase="protect")[:2] == ("push", 26.5)


def test_protocol_equal_to_program_needs_no_hold(tmp_path: Path) -> None:
    assert _d(tmp_path, snap=Snap(22.5, 22.5))[0] == "none"
    snap = Snap(22.5, 22.5, hold_active=True, hold_until_minutes=255)
    own = Own(22.5, 255, (NOW + timedelta(minutes=20)).isoformat())
    assert _d(tmp_path, snap=snap, own=own)[::3] == ("release", "REV4_CAPACITY_AT_PROGRAM_RELEASE")


def test_no_protocol_is_rev4_unchanged(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    rev4 = decide("elevated", Snap(25.5, 25.5), None, cfg, NOW, NOW_L, False)
    assert decide("elevated", Snap(25.5, 25.5), None, cfg, NOW, NOW_L, False,
                  protocol=None) == rev4 == ("push", 27.0, rev4[2], "REV4_ENGAGED")


# ---- the wired loop through a flagged day ----------------------------------

@dataclass
class Forecast:
    peak: float = 19500.0
    calls: list[date] = field(default_factory=list)
    fail: bool = False

    def forecast_rows(self, day: date) -> list[tuple[str, float]]:
        self.calls.append(day)
        if self.fail:
            raise OSError("influx down")
        issued = datetime.combine(day - timedelta(days=1), time(13), tzinfo=CT)
        return [(issued.astimezone(UTC).isoformat(), self.peak)]


@dataclass
class CapTel(Tel):
    flags: list[dict[str, Any]] = field(default_factory=list)

    def write_capacity_flag(self, **kw: Any) -> None:
        self.flags.append(kw)


@dataclass
class ProgramDev(Dev):
    """Dev whose program follows the frozen Arm A cool schedule (°C)."""
    def program_at(self, local: datetime) -> float:
        h = local.hour
        return 25.5 if 13 <= h < 19 else 24.0 if 19 <= h < 22 else 23.0


def _wired(tmp_path: Path, dev: Any, mode: str = "active", forecast: Forecast | None = None,
           scheduler_mode: str = "production") -> ControllerLoop:
    cfg = _cfg(tmp_path, mode=mode)
    return ControllerLoop(cfg=cfg, price_source=Feed(out=None), climate=dev, telemetry=CapTel(),
                          mode=scheduler_mode, tz_name="America/Chicago", data_dir=str(tmp_path),
                          capacity_source=forecast or Forecast())


def _tick(loop: ControllerLoop, dev: Any, local: datetime) -> None:
    if isinstance(dev, ProgramDev):
        dev.schedule_cool = dev.program_at(local)
        if not dev.hold_active:
            dev.cool_setpoint = dev.schedule_cool
    asyncio.run(loop.tick(local.astimezone(UTC)))


def test_flagged_day_end_to_end(tmp_path: Path) -> None:
    dev = ProgramDev()
    loop = _wired(tmp_path, dev)
    day = WED
    timeline: list[tuple[str, float | str]] = []
    t = datetime.combine(day, time(2, 0), tzinfo=CT)
    while t < datetime.combine(day, time(19, 0), tzinfo=CT):
        n_push, n_rel = len(dev.pushes), dev.releases
        _tick(loop, dev, t)
        if len(dev.pushes) > n_push and (not timeline or timeline[-1][1] != dev.pushes[-1][0]):
            timeline.append((t.strftime("%H:%M"), dev.pushes[-1][0]))
        if dev.releases > n_rel:
            timeline.append((t.strftime("%H:%M"), "release"))
        t += timedelta(minutes=5)
    assert timeline == [("03:00", 22.5), ("13:00", "release"), ("15:00", 26.5), ("18:00", "release")]
    assert all(p[1] == 18.5 for p in dev.pushes)          # heat floor on every push
    labels = {a["action_label"] for a in loop.telemetry.actions}
    assert labels == {"CAPACITY", "RELEASE"}
    assert {a["setpoint_reason"] for a in loop.telemetry.actions} >= {
        "REV4_CAPACITY_PRECOOL", "REV4_CAPACITY_PROTECT"}


def test_unflagged_day_never_touches_the_device(tmp_path: Path) -> None:
    from .test_rev4_loop import NeverClimate
    loop = _wired(tmp_path, NeverClimate(), forecast=Forecast(peak=18000.0))
    asyncio.run(loop.tick(datetime.combine(WED, time(4), tzinfo=CT).astimezone(UTC)))
    assert loop.telemetry.traces[-1]["capacity_flag"] is False


def test_log_only_traces_but_never_touches_the_device(tmp_path: Path) -> None:
    from .test_rev4_loop import NeverClimate
    loop = _wired(tmp_path, NeverClimate(), mode="log_only")
    asyncio.run(loop.tick(datetime.combine(WED, time(4), tzinfo=CT).astimezone(UTC)))
    tr = loop.telemetry.traces[-1]
    assert (tr["capacity_flag"], tr["capacity_phase"], tr["capacity_cool"]) == (True, "precool", 22.5)
    assert loop.telemetry.flags[-1]["mode"] == "log_only"


def test_tomorrows_flag_is_written_the_evening_before_and_once(tmp_path: Path) -> None:
    from .test_rev4_loop import NeverClimate
    fc = Forecast()
    loop = _wired(tmp_path, NeverClimate(), mode="log_only", forecast=fc)
    tue = date(2027, 7, 13)
    for hh, mm in ((17, 59), (18, 0), (18, 1), (22, 0)):
        asyncio.run(loop.tick(datetime.combine(tue, time(hh, mm), tzinfo=CT).astimezone(UTC)))
    assert [f["flag"].day for f in loop.telemetry.flags] == [tue, WED]
    assert fc.calls == [tue, WED]                          # cached: one query per day


def test_weekend_and_off_season_skip_the_query(tmp_path: Path) -> None:
    from .test_rev4_loop import NeverClimate
    fc = Forecast()
    loop = _wired(tmp_path, NeverClimate(), mode="log_only", forecast=fc)
    asyncio.run(loop.tick(datetime.combine(SAT, time(10), tzinfo=CT).astimezone(UTC)))
    asyncio.run(loop.tick(datetime(2027, 12, 8, 12, tzinfo=UTC)))
    assert fc.calls == [] and loop.telemetry.flags == []


def test_forecast_read_failure_means_no_protocol_and_a_retry(tmp_path: Path) -> None:
    from .test_rev4_loop import NeverClimate
    fc = Forecast(fail=True)
    loop = _wired(tmp_path, NeverClimate(), forecast=fc)
    now = datetime.combine(WED, time(4), tzinfo=CT).astimezone(UTC)
    asyncio.run(loop.tick(now))
    assert loop.telemetry.traces[-1]["capacity_flag"] is None
    fc.fail = False
    asyncio.run(loop.tick(now + timedelta(minutes=1)))
    assert loop.telemetry.traces[-1]["capacity_phase"] == "precool"


def test_shadow_mode_decides_but_never_writes(tmp_path: Path) -> None:
    dev = ProgramDev()
    loop = _wired(tmp_path, dev, scheduler_mode="shadow")
    _tick(loop, dev, datetime.combine(WED, time(4), tzinfo=CT))
    assert dev.pushes == []
    row = loop.telemetry.actions[-1]
    assert row["action_label"] == "CAPACITY" and row["dry_run"] is True and not row["applied"]
