"""CTK04 Thermostat → InfluxDB poller via a ThermostatClient device seam.

The device client is the direct Total Connect Comfort (aiosomecomfort)
``TCCClient`` (see tcc_client.py). When TCC creds are absent the poller
keeps the inert ``StubThermostatClient`` (fail-loud on a read) so a
credential-less deploy stays in the known not-yet-wired state.

Reads thermostat state every THERMOSTAT_POLL_INTERVAL seconds (default 600 s =
10 min, the TCC rate-limit floor) and writes:

  Measurement `hvac.thermostat`:
    Tags:   thermostat_id (str)  -- carries the TCC device id (cfg.device_id)
    Fields: indoor_temp_f, indoor_temp_f_hires, humidity_pct, cool_setpoint_f,
            heat_setpoint_f, hvac_mode (str), hvac_state (str), fan_mode (str),
            hold_mode (str)

    indoor_temp_f_hires == indoor_temp_f under TCC: TCC exposes only the single
    whole-display-unit DispTemperature; there is no separate finer value. (The
    Control4 "hi-res" came from the Director's separate TEMPERATURE_C variable,
    which no longer exists.) Non-load-bearing; Ecowitt is the canonical finer
    indoor source. The field is retained for schema continuity.

Independent of hvac-scheduler: this poller owns its own TCC device client
(aiosomecomfort manages its own session; no persisted token file).

Environment variables:
    TCC_DEVICE_ID               Honeywell TCC device id (default 4750378).
    TCC_USERNAME                TCC account username. When unset (with
                                TCC_PASSWORD) the poller stays inert (Stub).
    TCC_PASSWORD                TCC account password.
    THERMOSTAT_POLL_INTERVAL    Seconds between polls (default 600)
    INFLUXDB_URL                Default http://influxdb:8086
    INFLUXDB_TOKEN              Admin or write token
    INFLUXDB_ORG                InfluxDB organization
    INFLUXDB_BUCKET             Target bucket
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from influxdb_client import InfluxDBClient, Point  # type: ignore[attr-defined]  # stubs lack __all__
from influxdb_client.client.write_api import SYNCHRONOUS

from .tcc_client import TCCClient

HEALTH_MARKER = Path("/tmp/last_poll_ok")
# TCC times out (aiosomecomfort's 30 s limit) on ~11% of polls, independently
# per call. One in-cycle retry after a short pause turns a 20-min data gap
# into a ~1-min delay; two consecutive timeouts (~1%) still surface as
# poll_failed. Not config: operational constant, not an experimental knob.
RETRY_DELAY_S = 45.0
# A cycle that still fails (a write while InfluxDB is down, e.g. at boot, when
# Docker restarts containers without compose's depends_on ordering) is retried
# after 60 s, doubling per consecutive failure up to the poll interval. A short
# outage costs ~1 min instead of a whole 10-min reading; a long one never polls
# TCC faster than once a minute.
FAILED_CYCLE_RETRY_S = 60.0


def next_wait_s(consecutive_failures: int, poll_interval: float) -> float:
    if consecutive_failures <= 0:
        return poll_interval
    return min(FAILED_CYCLE_RETRY_S * 2.0 ** (consecutive_failures - 1), poll_interval)



def log(level: str, msg: str, **fields: Any) -> None:
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "level": level, "msg": msg}
    rec.update(fields)
    print(json.dumps(rec, default=str), flush=True)


@dataclass(frozen=True)
class Config:
    # Honeywell Total Connect Comfort device id (the aiosomecomfort DeviceID).
    device_id: int
    # TCC credentials. Optional: when both are absent the poller keeps the
    # inert StubThermostatClient (fail-loud on a device call) rather than
    # constructing a TCCClient with no creds. Real values land via SOPS/.env
    # at go-active.
    email: str | None
    password: str | None
    poll_interval: float
    influx_url: str
    influx_token: str
    influx_org: str
    influx_bucket: str

    @staticmethod
    def from_env() -> "Config":
        def required(name: str) -> str:
            v = os.environ.get(name)
            if not v:
                log("error", "missing_env", var=name)
                sys.exit(2)
            return v
        return Config(
            device_id=int(os.environ.get("TCC_DEVICE_ID", "4750378")),
            email=os.environ.get("TCC_USERNAME"),
            password=os.environ.get("TCC_PASSWORD"),
            poll_interval=float(os.environ.get("THERMOSTAT_POLL_INTERVAL", "600")),
            influx_url=os.environ.get("INFLUXDB_URL", "http://influxdb:8086"),
            influx_token=required("INFLUXDB_TOKEN"),
            influx_org=required("INFLUXDB_ORG"),
            influx_bucket=required("INFLUXDB_BUCKET"),
        )


# ---- Thermostat device seam -----------------------------------------------
#
# The concrete device I/O (the prior Control4 Director client) is
# demolished. ``ThermostatClient`` is the thin read-only interface the
# poller talks to; ``StubThermostatClient`` is the not-yet-wired
# implementation that raises ``NotImplementedError`` for every method.
# The Control4 -> TCC swap fills this seam with an aiosomecomfort-backed
# client at rebuild / go-active. ``read_snapshot`` is typed to the
# interface and its body is unchanged.


class ClimateDevice(Protocol):
    """The per-thermostat read surface the poller invokes via
    ``ThermostatClient.call_with_reauth``. Exactly the methods
    ``read_snapshot`` calls — nothing more. All methods are async."""

    async def get_current_temperature_f(self) -> float: ...
    async def get_cool_setpoint_f(self) -> float: ...
    async def get_heat_setpoint_f(self) -> float: ...
    async def get_hvac_mode(self) -> str: ...
    async def get_hvac_state(self) -> str: ...
    async def get_fan_mode(self) -> str: ...
    async def get_hold_mode(self) -> str: ...
    async def get_humidity(self) -> float: ...


class ThermostatClient(Protocol):
    """The device-client seam the poller talks to. Concrete impls
    (Control4 -> TCC swap) own auth/token lifecycle; the poller only
    needs to fetch the climate device and run a read with reauth-on-401."""

    async def get_climate(self) -> ClimateDevice: ...

    async def call_with_reauth(
        self, coro_fn: Callable[[], Awaitable[Any]]
    ) -> Any: ...


_SWAP_PENDING = "Control4->TCC swap pending: no device client wired"


class StubThermostatClient:
    """Not-yet-wired ``ThermostatClient``. Every method raises
    ``NotImplementedError`` — this is the seam the aiosomecomfort/TCC read
    client fills at rebuild / go-active. The poll loop still constructs
    and threads this client; the per-cycle try/except in ``main_async``
    logs ``poll_failed`` and survives until the real client is wired."""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    async def get_climate(self) -> ClimateDevice:
        raise NotImplementedError(_SWAP_PENDING)

    async def call_with_reauth(
        self, coro_fn: Callable[[], Awaitable[Any]]
    ) -> Any:
        raise NotImplementedError(_SWAP_PENDING)


async def read_snapshot(c4: ThermostatClient) -> dict[str, Any]:
    climate = await c4.get_climate()
    snap: dict[str, Any] = {}
    snap["indoor_temp_f"] = await c4.call_with_reauth(climate.get_current_temperature_f)
    # TCC exposes only the single whole-display-unit DispTemperature; there is
    # no separate finer value, so indoor_temp_f_hires collapses to the whole
    # reading in write_snapshot. (The Control4 "hi-res" came from the
    # Director's separate TEMPERATURE_C variable, which no longer exists.
    # Ecowitt is the canonical finer indoor source.)
    snap["cool_setpoint_f"] = await c4.call_with_reauth(climate.get_cool_setpoint_f)
    snap["heat_setpoint_f"] = await c4.call_with_reauth(climate.get_heat_setpoint_f)
    snap["hvac_mode"] = await c4.call_with_reauth(climate.get_hvac_mode)
    snap["hvac_state"] = await c4.call_with_reauth(climate.get_hvac_state)
    snap["fan_mode"] = await c4.call_with_reauth(climate.get_fan_mode)
    snap["hold_mode"] = await c4.call_with_reauth(climate.get_hold_mode)
    snap["humidity_pct"] = await c4.call_with_reauth(climate.get_humidity)
    return snap


def write_snapshot(write_api: Any, cfg: Config, snap: dict[str, Any]) -> None:
    # `p: Any` lets the Point()/.tag()/.field() chain (untyped in
    # influxdb_client stubs) flow through without per-call ignores.
    # TCC has no finer-than-whole value: indoor_temp_f_hires == indoor_temp_f
    # (the one deliberate behavior change; non-load-bearing, Ecowitt canonical).
    indoor_f_hires = float(snap.get("indoor_temp_f") or 0)
    p: Any = (
        Point("hvac.thermostat")  # type: ignore[no-untyped-call]
        .tag("thermostat_id", str(cfg.device_id))
        .field("indoor_temp_f", float(snap.get("indoor_temp_f") or 0))
        .field("indoor_temp_f_hires", indoor_f_hires)
        .field("humidity_pct", float(snap.get("humidity_pct") or 0))
        .field("cool_setpoint_f", float(snap.get("cool_setpoint_f") or 0))
        .field("heat_setpoint_f", float(snap.get("heat_setpoint_f") or 0))
        .field("hvac_mode", str(snap.get("hvac_mode") or ""))
        .field("hvac_state", str(snap.get("hvac_state") or ""))
        .field("fan_mode", str(snap.get("fan_mode") or ""))
        .field("hold_mode", str(snap.get("hold_mode") or ""))
    )
    write_api.write(bucket=cfg.influx_bucket, record=p)


async def main_async(cfg: Config) -> int:
    log("info", "startup",
        device_id=cfg.device_id,
        poll_interval_s=cfg.poll_interval,
        bucket=cfg.influx_bucket)

    influx = InfluxDBClient(url=cfg.influx_url, token=cfg.influx_token, org=cfg.influx_org)
    write_api = influx.write_api(write_options=SYNCHRONOUS)
    # Construct the real TCC client when creds are present; otherwise keep the
    # inert StubThermostatClient (fail-loud on a device call) so a credential-
    # less deploy stays in the known not-yet-wired state rather than crashing.
    c4: ThermostatClient
    if cfg.email and cfg.password:
        c4 = TCCClient(cfg.email, cfg.password, cfg.device_id)
    else:
        log("warn", "tcc_creds_absent_using_stub",
            message="TCC_USERNAME/TCC_PASSWORD unset; thermostat reads inert")
        c4 = StubThermostatClient(cfg)

    stop = asyncio.Event()

    def handle_stop(signum: int, _frame: Any) -> None:
        log("info", "signal_received", signum=signum)
        stop.set()
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    failures = 0
    try:
        while not stop.is_set():
            try:
                try:
                    snap = await read_snapshot(c4)
                except Exception as exc:
                    log("warn", "poll_retry", error=str(exc), error_type=type(exc).__name__)
                    await asyncio.sleep(RETRY_DELAY_S)
                    snap = await read_snapshot(c4)
                write_snapshot(write_api, cfg, snap)
                log("info", "poll_ok",
                    indoor_temp_f=snap.get("indoor_temp_f"),
                    humidity_pct=snap.get("humidity_pct"),
                    cool_setpoint_f=snap.get("cool_setpoint_f"),
                    heat_setpoint_f=snap.get("heat_setpoint_f"),
                    hvac_mode=snap.get("hvac_mode"),
                    hvac_state=snap.get("hvac_state"),
                    fan_mode=snap.get("fan_mode"),
                    hold_mode=snap.get("hold_mode"))
                HEALTH_MARKER.touch()
                failures = 0
            except Exception as exc:
                failures += 1
                log("error", "poll_failed", error=str(exc), error_type=type(exc).__name__,
                    retry_in_s=next_wait_s(failures, cfg.poll_interval))
            try:
                await asyncio.wait_for(stop.wait(), timeout=next_wait_s(failures, cfg.poll_interval))
            except asyncio.TimeoutError:
                pass
    finally:
        log("info", "shutdown")
        influx.close()  # type: ignore[no-untyped-call]  # stubs lack annotation on InfluxDBClient.close
    return 0


def main() -> int:
    cfg = Config.from_env()
    return asyncio.run(main_async(cfg))


if __name__ == "__main__":
    sys.exit(main())
