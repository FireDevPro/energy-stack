"""Rev 4 controller config loader. Spec: rev 4 §Config is the experimental surface.

Every tunable is REQUIRED — no code defaults, so no seed can fossilize into a
fallback. temp_scale must match the TEMP_SCALE env (coherence check). Temps
must sit on the scale's grid (0.5 for C, 1.0 for F). config_id = sha256 of the
file bytes, stamped into telemetry for provenance.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import time
from typing import Any

import yaml

from .capacity import MODES, OFF, CapacityConfig, Window


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class ControllerConfig:
    temp_scale: str
    elevated_at: float
    scarcity_at: float
    hysteresis_cents: float
    elevated_offset: float
    scarcity_absolute: float
    heat_floor: float
    rh_max_pct: float
    rh_clear_pct: float
    hold_ttl_minutes: int
    release_confirm_buckets: int
    stale_release_minutes: int
    capacity: CapacityConfig
    config_id: str


def _require(mapping: dict[str, Any], key: str, ctx: str = "") -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise ConfigError(f"missing required config key: {ctx}{key}")
    return mapping[key]


def _on_grid(value: float, scale: str, name: str) -> float:
    step = 0.5 if scale == "C" else 1.0
    if round(value / step) * step != value:
        raise ConfigError(f"{name}={value} is off the {scale} grid (step {step})")
    return float(value)


def _hhmm(value: Any, name: str) -> time:
    # Quote times in YAML: an unquoted 03:00 is a YAML 1.1 sexagesimal int (180).
    if not isinstance(value, str):
        raise ConfigError(f"{name} must be a quoted \"HH:MM\" string, got {value!r}")
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise ConfigError(f"{name}: {exc}") from exc


def _mmdd(value: Any, name: str) -> tuple[int, int]:
    if not isinstance(value, str) or len(value.split("-")) != 2:
        raise ConfigError(f"{name} must be a quoted \"MM-DD\" string, got {value!r}")
    m, d = (int(x) for x in value.split("-"))
    if not (1 <= m <= 12 and 1 <= d <= 31):
        raise ConfigError(f"{name}={value!r} is not a month-day")
    return m, d


def _window(doc: dict[str, Any], key: str, scale: str) -> Window:
    w = _require(doc, key, "capacity_protocol.")
    ctx = f"capacity_protocol.{key}."
    return Window(start=_hhmm(_require(w, "start", ctx), ctx + "start"),
                  end=_hhmm(_require(w, "end", ctx), ctx + "end"),
                  cool=_on_grid(float(_require(w, "cool", ctx)), scale, ctx + "cool"))


def _capacity(doc: dict[str, Any], scale: str, heat_floor: float) -> CapacityConfig:
    """``mode: "off"`` needs nothing else; log_only/active require every key."""
    cap = _require(doc, "capacity_protocol")
    mode = _require(cap, "mode", "capacity_protocol.")
    if mode is False:          # YAML 1.1 reads a bare `off` as boolean false
        mode = OFF
    if mode not in MODES:
        raise ConfigError(f"capacity_protocol.mode must be one of {MODES}, got {mode!r}")
    if mode == OFF:
        return CapacityConfig(mode=OFF)
    ctx = "capacity_protocol."
    season = _require(cap, "season", ctx)
    cfg = CapacityConfig(
        mode=mode,
        season_start=_mmdd(_require(season, "start", ctx + "season."), ctx + "season.start"),
        season_end=_mmdd(_require(season, "end", ctx + "season."), ctx + "season.end"),
        weekdays_only=bool(_require(cap, "weekdays_only", ctx)),
        forecast_area=str(_require(cap, "forecast_area", ctx)),
        threshold_mw=float(_require(cap, "threshold_mw", ctx)),
        issued_by=_hhmm(_require(cap, "issued_by", ctx), ctx + "issued_by"),
        precool=_window(cap, "precool", scale),
        protect=_window(cap, "protect", scale),
    )
    assert cfg.precool is not None and cfg.protect is not None  # narrows for mypy
    if cfg.season_start > cfg.season_end:
        raise ConfigError("invariant: capacity_protocol season start <= end (same year)")
    if not (cfg.precool.start < cfg.precool.end <= cfg.protect.start < cfg.protect.end):
        raise ConfigError("invariant: capacity_protocol precool.start < precool.end <= protect.start < protect.end")
    if not (cfg.precool.cool < cfg.protect.cool):
        raise ConfigError("invariant: capacity_protocol precool.cool < protect.cool")
    min_gap = 2.5 if scale == "C" else 5.0   # CTK04 Auto changeover deadband (ISU 3000) headroom
    if cfg.precool.cool - heat_floor < min_gap:
        raise ConfigError(f"invariant: capacity_protocol precool.cool >= heat_floor + {min_gap}")
    if cfg.threshold_mw <= 0:
        raise ConfigError("invariant: capacity_protocol threshold_mw > 0")
    return cfg


def load_config(path: str, temp_scale_env: str) -> ControllerConfig:
    with open(path, "rb") as f:
        raw_bytes = f.read()
    doc = yaml.safe_load(raw_bytes)
    if not isinstance(doc, dict):
        raise ConfigError("config root must be a mapping")

    scale = str(_require(doc, "temp_scale"))
    if scale not in ("C", "F"):
        raise ConfigError(f"temp_scale must be C or F, got {scale!r}")
    if scale != temp_scale_env:
        raise ConfigError(
            f"TEMP_SCALE env ({temp_scale_env!r}) != yaml temp_scale ({scale!r})"
        )

    tiers = _require(doc, "price_tiers_cents")
    elevated_at = float(_require(tiers, "elevated_at", "price_tiers_cents."))
    scarcity_at = float(_require(tiers, "scarcity_at", "price_tiers_cents."))
    hysteresis = float(_require(tiers, "hysteresis_cents", "price_tiers_cents."))
    guard = _require(doc, "humidity_guard")
    rh_max = float(_require(guard, "rh_max_pct", "humidity_guard."))
    rh_clear = float(_require(guard, "rh_clear_pct", "humidity_guard."))

    heat_floor = _on_grid(float(_require(doc, "heat_floor")), scale, "heat_floor")
    cfg = ControllerConfig(
        temp_scale=scale,
        elevated_at=elevated_at,
        scarcity_at=scarcity_at,
        hysteresis_cents=hysteresis,
        elevated_offset=_on_grid(float(_require(doc, "elevated_offset")), scale, "elevated_offset"),
        scarcity_absolute=_on_grid(float(_require(doc, "scarcity_absolute")), scale, "scarcity_absolute"),
        heat_floor=heat_floor,
        rh_max_pct=rh_max,
        rh_clear_pct=rh_clear,
        hold_ttl_minutes=int(_require(doc, "hold_ttl_minutes")),
        release_confirm_buckets=int(_require(doc, "release_confirm_buckets")),
        stale_release_minutes=int(_require(doc, "stale_release_minutes")),
        capacity=_capacity(doc, scale, heat_floor),
        config_id=hashlib.sha256(raw_bytes).hexdigest(),
    )

    if not (0 < cfg.elevated_at < cfg.scarcity_at):
        raise ConfigError("invariant: 0 < elevated_at < scarcity_at")
    if cfg.hysteresis_cents <= 0:
        raise ConfigError("invariant: hysteresis_cents > 0")
    if cfg.elevated_offset <= 0:
        raise ConfigError("invariant: elevated_offset > 0 (warm-only)")
    if not (0 < cfg.rh_clear_pct < cfg.rh_max_pct):
        raise ConfigError("invariant: rh_clear_pct < rh_max_pct")
    if cfg.hold_ttl_minutes < 15 or cfg.release_confirm_buckets < 1 \
            or cfg.stale_release_minutes < 5:
        raise ConfigError("invariant: hold_ttl_minutes>=15, release_confirm_buckets>=1, stale_release_minutes>=5")
    return cfg
