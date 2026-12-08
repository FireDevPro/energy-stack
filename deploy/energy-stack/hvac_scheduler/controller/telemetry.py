"""Rev 4 telemetry: hvac.actions rows (field contract preserved for live
consumers: telegram-notifier filters `error`, thermostat-poller filtered
`dry_run` pre-retirement), hvac.arm_mode liveness rows (watchdog contract),
and decision-trace JSON lines.
Whitelisted imports only: influx_adapter.write_point, arm_calendar.current_arm_at.
"""
from __future__ import annotations

import json
from datetime import datetime, time, timezone
from typing import Any
from zoneinfo import ZoneInfo

from ..arm_calendar import current_arm_at
from ..influx_adapter import write_point

_TRANSITION_REASONS = {
    "REV4_UPGRADED_TO_ELEVATED", "REV4_UPGRADED_TO_SCARCITY",
    "REV4_DOWNGRADED_TO_ELEVATED", "REV4_RELEASED_TO_NORMAL",
    "REV4_RELEASED_STALE_BACKSTOP", "REV4_ZOMBIE_RELEASED",
    "REV4_ENGAGED", "REV4_ENGAGED_OVER_MANUAL", "REV4_CORRECTED",
    "REV4_WARM_ONLY_RELEASE", "REV4_SPIKE_END_RELEASE", "REV4_HUMIDITY_RELEASE",
    "REV4_CAPACITY_PRECOOL", "REV4_CAPACITY_PROTECT", "REV4_ENGAGED_ON_CAPACITY",
    "REV4_CAPACITY_AT_PROGRAM_RELEASE",
}


def _log(level: str, msg: str, **fields: Any) -> None:
    rec: dict[str, Any] = {"ts": datetime.now(timezone.utc).isoformat(),
                           "level": level, "msg": msg}
    rec.update(fields)
    print(json.dumps(rec, default=str), flush=True)


class InfluxTelemetry:
    def __init__(self, *, write_api: Any, bucket: str, unit: str, config_id: str,
                 tz_name: str) -> None:
        self.write_api = write_api
        self.bucket = bucket
        self.unit = unit
        self.config_id = config_id
        self.tz = ZoneInfo(tz_name)

    def trace(self, **kw: Any) -> None:
        # ALWAYS emits (spec §Telemetry: the per-tick trace continues 24/7 —
        # a silent healthy controller is indistinguishable from a hung one).
        # Transitions at info, holds at debug; nothing is suppressed.
        reason = kw.get("reason_code", "")
        level = "info" if reason in _TRANSITION_REASONS else "debug"
        _log(level, "decision_trace.rev4_tick", **kw)

    def write_action(self, *, tier: str, action_label: str, dry_run: bool,
                     commanded_cool: float, commanded_heat: float,
                     schedule_cool: float, applied: bool,
                     hold_expires_at: str, snapshot_before: Any,
                     setpoint_reason: str, humidity_gated: bool) -> None:
        # No `error` field: failure reporting lives in hvac.device_status
        # (spec §Telemetry). An hvac.actions row is purely the decision/action
        # record. Why an action didn't apply is recovered by joining
        # hvac.device_status on timestamp; applied=false with dry_run=true is
        # shadow mode, with dry_run=false is a real failure.
        tags = {"unit": self.unit, "tier": tier, "action_label": action_label,
                "dry_run": "true" if dry_run else "false"}
        fields: dict[str, float | int | bool | str] = {
            "commanded_cool": float(commanded_cool),
            "commanded_heat": float(commanded_heat),
            "baseline_cool": float(schedule_cool),
            "schedule_cool": float(schedule_cool),
            "drift": float(commanded_cool) - float(schedule_cool),
            "humidity_gated": int(humidity_gated),
            "setpoint_reason": setpoint_reason,
            "applied": int(applied),
            "config_id": self.config_id,
            "hold_expires_at": hold_expires_at or "",
            "actual_indoor_temp": float(snapshot_before.indoor_temp or 0),
            "actual_cool_before": float(snapshot_before.cool_setpoint),
            "actual_heat_before": float(snapshot_before.heat_setpoint),
            "actual_humidity": float(snapshot_before.humidity or 0),
        }
        write_point(self.write_api, self.bucket, "hvac.actions",
                    tags=tags, fields=fields)

    def write_device_status(self, *, op: str, success: bool, tier: str,
                            dry_run: bool, error_type: str = "",
                            error_msg: str = "") -> None:
        """One row per device attempt, success or failure. Spec §Telemetry.

        Mirrors `pjm.feed_status`: `op` and `success` are tags so the alert
        reader can count consecutive failures OF A KIND; `error_type` and
        `error_msg` stay separate fields (never concatenated — the old
        `f"{type(exc).__name__}: {exc}"` path produced `"TimeoutError: "`
        with the message half empty).

        A failure writing this row is logged and swallowed: monitoring must
        never fail the control cycle, and a failing Influx write must never
        mask the device error it was trying to report.
        """
        try:
            write_point(self.write_api, self.bucket, "hvac.device_status",
                        tags={"unit": self.unit, "op": op,
                              "success": "true" if success else "false",
                              "tier": tier,
                              "dry_run": "true" if dry_run else "false"},
                        fields={"error_type": error_type,
                                "error_msg": error_msg[:200],
                                "config_id": self.config_id})
        except Exception as exc:
            _log("warn", "device_status_write_failed", op=op,
                 error=str(exc), error_type=type(exc).__name__)

    def write_price_overlay(self, *, prev_tier: str, new_tier: str,
                            current_price_cents: float, baseline_cool: float,
                            commanded_cool: float, triggered_at_utc: str) -> None:
        # Tier transitions only (rev 3 field contract preserved incl.
        # triggered_at_utc — see app.py's writer + SERVICES.md).
        write_point(self.write_api, self.bucket, "hvac.price_overlay",
                    tags={"prev_tier": prev_tier, "new_tier": new_tier,
                          "unit": self.unit},
                    fields={"current_price_cents": float(current_price_cents),
                            "baseline_cool": float(baseline_cool),
                            "commanded_cool": float(commanded_cool),
                            "triggered_at_utc": triggered_at_utc})

    def write_capacity_flag(self, *, flag: Any, mode: str) -> None:
        """One row per in-season weekday, stamped at that day's local midnight,
        so a re-derivation after a restart overwrites rather than duplicates.
        Written the evening before (once the forecast cutoff passes). Rev 5."""
        write_point(self.write_api, self.bucket, "hvac.capacity_flag",
                    tags={"mode": mode},
                    fields={"flagged": bool(flag.flagged), "reason": flag.reason,
                            "forecast_peak_mw": float(flag.forecast_peak_mw or 0.0),
                            "issued_at": flag.issued_at_utc,
                            "config_id": self.config_id},
                    time=datetime.combine(flag.day, time(0), tzinfo=self.tz))

    def write_arm_mode(self, now_ct: datetime, scheduler_mode: str) -> None:
        # current_arm_at requires NAIVE CT (rev 3: app.py stripped tzinfo too).
        arm = current_arm_at(now_ct.replace(tzinfo=None))
        if arm is None:
            write_point(self.write_api, self.bucket, "hvac.arm_mode",
                        tags={"scheduler_mode": scheduler_mode},
                        fields={"mode_actual": "outside-window"}, time=now_ct)
            return
        # `experiment` mode (arm-gated A/B) is the retained 2027 layer; rev 4
        # runs shadow|production only, so every in-window row is off-protocol.
        write_point(self.write_api, self.bucket, "hvac.arm_mode",
                    tags={"scheduler_mode": scheduler_mode, "arm": arm},
                    fields={"mode_actual": f"off-protocol-{scheduler_mode}"},
                    time=now_ct)
