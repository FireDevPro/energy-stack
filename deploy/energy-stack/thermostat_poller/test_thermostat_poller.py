"""Tests for the thermostat poller.

Override detection was retired under the rev 4 spike-only controller
(plan 2026-07-05 Task 14): manual holds are first-class operator action,
and the `hvac.actions` row the detector compared against is days old or
absent under spike-only. These tests pin the removal:

- The module exposes no override machinery (classify_override,
  detect_and_write_override, fetch_last_action).
- Config carries no override_grace_min.
- A full poll cycle writes exactly one `hvac.thermostat` row (never
  `hvac.overrides`) and logs a `poll_ok` line with no override fields.

Run from this directory:
    python -m pytest . -q
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import signal
from pathlib import Path
from typing import Any

import pytest

from . import poller


# ---- Module surface: override machinery is gone ---------------------------


def test_override_machinery_removed() -> None:
    """Rev 4 retired override detection — none of its functions survive."""
    for name in ("classify_override", "detect_and_write_override", "fetch_last_action"):
        assert not hasattr(poller, name), f"{name} should have been removed"


def test_config_carries_no_override_grace() -> None:
    """OVERRIDE_GRACE_MIN config was retired with the detector."""
    field_names = {f.name for f in dataclasses.fields(poller.Config)}
    assert "override_grace_min" not in field_names


# ---- Poll cycle: hvac.thermostat only, no override fields ------------------


def _cfg(poll_interval: float = 3600.0) -> poller.Config:
    return poller.Config(
        device_id=4750378,
        email=None,
        password=None,
        poll_interval=poll_interval,
        influx_url="http://influx.test:8086",
        influx_token="tok",
        influx_org="org",
        influx_bucket="energy",
    )


class _FakeWriteApi:
    def __init__(self) -> None:
        self.records: list[Any] = []

    def write(self, bucket: str, record: Any) -> None:
        self.records.append(record)


class _FakeInflux:
    """Stands in for InfluxDBClient inside main_async."""

    def __init__(self) -> None:
        self.write_api_obj = _FakeWriteApi()

    def write_api(self, write_options: Any = None) -> _FakeWriteApi:
        return self.write_api_obj

    def close(self) -> None:
        pass


async def test_poll_cycle_writes_thermostat_row_without_override_fields(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """One poll cycle end-to-end (fakes at the Influx and device-read seams):
    exactly one hvac.thermostat write — no hvac.overrides row — and a
    poll_ok log line carrying no override_detected/override keys."""
    cfg = _cfg()
    fake_influx = _FakeInflux()
    monkeypatch.setattr(poller, "InfluxDBClient", lambda **_: fake_influx)
    monkeypatch.setattr(poller, "HEALTH_MARKER", tmp_path / "last_poll_ok")
    # poller's `import signal` binds the same module object — patching the
    # stdlib module keeps main_async from clobbering pytest's handlers.
    monkeypatch.setattr(signal, "signal", lambda *_: None)

    async def fake_read(c4: Any) -> dict[str, Any]:
        return {
            "indoor_temp_f": 74.0,
            "cool_setpoint_f": 71.0,
            "heat_setpoint_f": 67.0,
            "hvac_mode": "Cool",
            "hvac_state": "Off",
            "fan_mode": "Auto",
            "hold_mode": "TemporaryHold",
            "humidity_pct": 45.0,
        }

    monkeypatch.setattr(poller, "read_snapshot", fake_read)

    task = asyncio.ensure_future(poller.main_async(cfg))
    for _ in range(500):
        if fake_influx.write_api_obj.records:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    lines = [r.to_line_protocol() for r in fake_influx.write_api_obj.records]
    assert len(lines) == 1, lines
    assert lines[0].startswith("hvac.thermostat,")
    assert "override" not in lines[0]

    out = capsys.readouterr().out
    log_records = [json.loads(line) for line in out.splitlines() if line.strip()]
    poll_ok = [rec for rec in log_records if rec.get("msg") == "poll_ok"]
    assert poll_ok, log_records
    for rec in poll_ok:
        assert "override_detected" not in rec
        assert "override" not in rec


# ---- Transient read failure: retry once before declaring poll_failed -------


async def _run_one_cycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    reads: list[Any],
) -> tuple[_FakeInflux, Path]:
    """Drive main_async through one poll cycle. `reads` is consumed per
    read_snapshot call: an Exception instance is raised, anything else is
    returned as the snapshot."""
    cfg = _cfg()
    fake_influx = _FakeInflux()
    marker = tmp_path / "last_poll_ok"
    monkeypatch.setattr(poller, "InfluxDBClient", lambda **_: fake_influx)
    monkeypatch.setattr(poller, "HEALTH_MARKER", marker)
    monkeypatch.setattr(poller, "RETRY_DELAY_S", 0.0)
    monkeypatch.setattr(signal, "signal", lambda *_: None)

    async def fake_read(c4: Any) -> dict[str, Any]:
        item = reads.pop(0)
        if isinstance(item, Exception):
            raise item
        return dict(item)

    monkeypatch.setattr(poller, "read_snapshot", fake_read)

    task = asyncio.ensure_future(poller.main_async(cfg))
    for _ in range(500):
        if not reads:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    return fake_influx, marker


_SNAP = {
    "indoor_temp_f": 74.0, "cool_setpoint_f": 71.0, "heat_setpoint_f": 67.0,
    "hvac_mode": "Cool", "hvac_state": "Off", "fan_mode": "Auto",
    "hold_mode": "Off", "humidity_pct": 45.0,
}


async def test_timeout_then_success_retries_within_same_cycle(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """TCC times out ~11% of polls. A single TimeoutError must NOT cost the
    whole 10-min cycle: retry once, write the row, touch the marker."""
    fake_influx, marker = await _run_one_cycle(
        monkeypatch, tmp_path, [TimeoutError(), dict(_SNAP)])

    assert len(fake_influx.write_api_obj.records) == 1
    assert marker.exists()

    msgs = [json.loads(l)["msg"] for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert "poll_retry" in msgs
    assert "poll_ok" in msgs
    assert "poll_failed" not in msgs


async def test_timeout_twice_is_poll_failed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Exactly one retry. Two consecutive failures = poll_failed, no write,
    no marker touch (the healthcheck must see this)."""
    fake_influx, marker = await _run_one_cycle(
        monkeypatch, tmp_path, [TimeoutError(), TimeoutError()])

    assert fake_influx.write_api_obj.records == []
    assert not marker.exists()

    msgs = [json.loads(l)["msg"] for l in capsys.readouterr().out.splitlines() if l.strip()]
    assert msgs.count("poll_retry") == 1
    assert msgs.count("poll_failed") == 1
    assert "poll_ok" not in msgs


# ---- Failed cycle (e.g. InfluxDB down at boot): retry soon, back off ---------


def test_next_wait_backs_off_from_a_minute_to_the_poll_interval() -> None:
    waits = [poller.next_wait_s(n, 600.0) for n in range(7)]
    assert waits == [600.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0]
    assert poller.next_wait_s(1, 30.0) == 30.0


class _RefusingThenOkWriteApi(_FakeWriteApi):
    def __init__(self, refusals: int) -> None:
        super().__init__()
        self.refusals = refusals

    def write(self, bucket: str, record: Any) -> None:
        if self.refusals > 0:
            self.refusals -= 1
            raise ConnectionRefusedError("[Errno 111] Connection refused")
        super().write(bucket, record)


async def test_write_refused_at_boot_is_retried_without_waiting_a_full_interval(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The 2026-12-08 reboot: the first write hit a not-yet-listening InfluxDB
    and the next attempt waited 10 min. It must come back on the short retry."""
    cfg = _cfg()
    fake_influx = _FakeInflux()
    fake_influx.write_api_obj = _RefusingThenOkWriteApi(refusals=1)
    marker = tmp_path / "last_poll_ok"
    monkeypatch.setattr(poller, "InfluxDBClient", lambda **_: fake_influx)
    monkeypatch.setattr(poller, "HEALTH_MARKER", marker)
    monkeypatch.setattr(poller, "FAILED_CYCLE_RETRY_S", 0.01)
    monkeypatch.setattr(signal, "signal", lambda *_: None)

    async def fake_read(c4: Any) -> dict[str, Any]:
        return dict(_SNAP)

    monkeypatch.setattr(poller, "read_snapshot", fake_read)

    task = asyncio.ensure_future(poller.main_async(cfg))
    for _ in range(300):
        if fake_influx.write_api_obj.records:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert len(fake_influx.write_api_obj.records) == 1
    assert marker.exists()
    recs = [json.loads(l) for l in capsys.readouterr().out.splitlines() if l.strip()]
    failed = [r for r in recs if r["msg"] == "poll_failed"]
    assert len(failed) == 1 and failed[0]["retry_in_s"] == 0.01
    assert any(r["msg"] == "poll_ok" for r in recs)
