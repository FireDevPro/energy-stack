"""Energy-stack notifier: sends the stack's alerts straight to Telegram.

Messages go to Chris from @EnergyStackBot, energy-stack's own bot. From
2026-10-20 to 2026-12-28 this service posted to the Chief's alert intake on
pi-lab instead; energy-stack left the intake on 2026-12-06 (Chris) and sends
its own alerts.

Two background tasks:
  1. Daily summary -- once a day at SUMMARY_HOUR (default 08:00 local), sends
     a formatted summary message: yesterday's usage, today's stats so far,
     HVAC scheduler activity, tomorrow's forecast.
  2. Alert checker -- runs every ALERT_CHECK_INTERVAL_S (default 300s), checks:
     - Any poller silent > POLLER_SILENT_MIN minutes (per-poller tolerance map),
       except comed-poller, which is tracked as an OUTAGE (FeedOutageTracker,
       Chris 2026-10-21): one "ComEd price feed down" alert (warn) the first
       tick its silence passes COMED_SILENT_TOL_MIN, nothing while it lasts,
       one "ComEd price feed back" alert (ok) the first tick data lands again.
       Both carry dedupe key silent:comed-poller so they pair up. A
       restart mid-outage emits one more down alert, never a silent miss.
     - ComEd price spikes as EPISODES (PriceSpikeTracker): one alert when the
       5-min price first reaches PRICE_SPIKE_THRESHOLD_C, one more when it
       climbs through each PRICE_SPIKE_BANDS_C band, one when it has been
       below the threshold for PRICE_SPIKE_END_READINGS consecutive readings
       (duration and peak in the text). A restart mid-episode emits one more
       start, never a silent miss.
     - Fridge/freezer power anomaly vs 14-day baseline
     - HVAC device failures per class from `hvac.device_status`: the newest
       N attempts of a class ALL failures (read 3, write 3, crash 1)
     - HVAC controller down-beacon: `hvac.heartbeat` controller_alive=false
       in the last 10 min (watchdog beacon; absence = healthy)
     - PJM `pjm.feed_status` per-feed freshness against per-feed SLAs
       (DA LMP daily, NSPL annually, peak forecast cooling-season-only, etc.)
     - PJM `pjm.feed_status` direct failure rows (one alert per feed with
       the actual error_type/error_msg from the poller).
     Dedupe: same alert won't re-fire within ALERT_DEDUPE_MIN.
     Mute: alerts whose key starts with any ALERT_MUTE_PREFIXES entry are
     logged (`alert_muted`) and never sent. Operator knob for known-broken
     inputs (e.g. Eagle meter link, PJM credentials) while they are fixed.

Environment variables:
    TELEGRAM_BOT_TOKEN          Bot token (@EnergyStackBot)
    TELEGRAM_CHAT_ID            Chat to send to
    PRICE_SPIKE_BANDS_C         Comma list of higher bands that re-alert once each (default "30,40")
    PRICE_SPIKE_END_READINGS    Consecutive readings below threshold that end an episode (default 2)
    SUMMARY_HOUR                Hour-of-day to send daily summary (default 8 = 8 AM);
                                -1 disables the daily summary entirely
    ALERT_CHECK_INTERVAL_S      Seconds between alert checks (default 300)
    POLLER_SILENT_MIN           Min minutes before flagging a silent poller (default 10)
    PRICE_SPIKE_THRESHOLD_C     Cents/kWh above which to alert (default 20)
    ALERT_DEDUPE_MIN            Don't repeat same alert within N min (default 30)
    ALERT_MUTE_PREFIXES         Comma-separated alert-key prefixes to suppress
                                (e.g. "silent:eagle-poller,pjm_feed_"); default none
    SCHEDULER_TZ                IANA tz (default America/Chicago)
    INFLUXDB_URL / TOKEN / ORG / BUCKET
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone, timedelta
from html import escape
from typing import Any, Sequence
from zoneinfo import ZoneInfo

import aiohttp
from influxdb_client import InfluxDBClient  # type: ignore[attr-defined]  # influxdb_client.__init__ exports via __getattr__; stubs lack __all__

from . import program_check


def log(level: str, msg: str, **fields: Any) -> None:
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "level": level, "msg": msg}
    rec.update(fields)
    print(json.dumps(rec, default=str), flush=True)


@dataclass(frozen=True)
class Config:
    bot_token: str
    chat_id: str
    summary_hour: int
    alert_check_interval_s: int
    poller_silent_min: int
    price_spike_threshold_c: float
    price_spike_bands_c: tuple[float, ...]
    price_spike_end_readings: int
    alert_dedupe_min: int
    alert_mute_prefixes: tuple[str, ...]
    tz_name: str
    program_check_window: tuple[date, date] | None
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
            bot_token=required("TELEGRAM_BOT_TOKEN"),
            chat_id=required("TELEGRAM_CHAT_ID"),
            summary_hour=int(os.environ.get("SUMMARY_HOUR", "8")),
            alert_check_interval_s=int(os.environ.get("ALERT_CHECK_INTERVAL_S", "300")),
            poller_silent_min=int(os.environ.get("POLLER_SILENT_MIN", "10")),
            price_spike_threshold_c=float(os.environ.get("PRICE_SPIKE_THRESHOLD_C", "20")),
            price_spike_bands_c=tuple(
                float(b) for b in os.environ.get("PRICE_SPIKE_BANDS_C", "30,40").split(",") if b.strip()
            ),
            price_spike_end_readings=int(os.environ.get("PRICE_SPIKE_END_READINGS", "2")),
            alert_dedupe_min=int(os.environ.get("ALERT_DEDUPE_MIN", "30")),
            alert_mute_prefixes=tuple(
                p.strip() for p in os.environ.get("ALERT_MUTE_PREFIXES", "").split(",") if p.strip()
            ),
            tz_name=os.environ.get("SCHEDULER_TZ", "America/Chicago"),
            program_check_window=parse_window(os.environ.get("PROGRAM_CHECK_FROM", ""),
                                              os.environ.get("PROGRAM_CHECK_TO", "")),
            influx_url=os.environ.get("INFLUXDB_URL", "http://influxdb:8086"),
            influx_token=required("INFLUXDB_TOKEN"),
            influx_org=required("INFLUXDB_ORG"),
            influx_bucket=required("INFLUXDB_BUCKET"),
        )


def parse_window(start: str, end: str) -> tuple[date, date] | None:
    """Inclusive local-date window; disabled (None) unless the start is set."""
    if not start.strip():
        return None
    return date.fromisoformat(start.strip()), date.fromisoformat(end.strip()) if end.strip() else date.max


# ---- Telegram client -------------------------------------------------------

def render(alert: "Alert") -> str:
    """The Telegram HTML for one alert. A titled alert is plain text and is
    escaped here; an untitled one carries its own HTML in `text`."""
    if not alert.title:
        return alert.text
    icon = SEVERITY_ICONS.get(alert.severity, "")
    return f"{icon} <b>{escape(alert.title, quote=False)}</b>\n{escape(alert.text, quote=False)}".strip()


async def send_telegram(cfg: Config, alert: "Alert") -> bool:
    """Send one alert to Chris. True on HTTP 200."""
    url = f"https://api.telegram.org/bot{cfg.bot_token}/sendMessage"
    payload = {"chat_id": cfg.chat_id, "text": render(alert), "parse_mode": "HTML",
               "disable_web_page_preview": True}
    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(url, json=payload,
                                     timeout=aiohttp.ClientTimeout(total=15)) as r:
                ok = r.status == 200
                if not ok:
                    body = await r.text()
                    log("warn", "telegram_send_failed", status=r.status, body=body[:300], key=alert.key)
                return ok
    except Exception as exc:
        # The URL holds the token, and some aiohttp errors quote the URL.
        log("warn", "telegram_send_error", error=str(exc).replace(cfg.bot_token, "***"),
            error_type=type(exc).__name__, key=alert.key)
        return False


# ---- Influx queries --------------------------------------------------------

def fetch_one(query_api: Any, flux: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for table in query_api.query(flux):
        for r in table.records:
            out.append(r.values)
    return out


def cost_proper_for_window(query_api: Any, bucket: str, start: str, end: str) -> float | None:
    """Hour-by-hour price-weighted cost: sum over hours of (mean_kw × hourly_avg_price_c) / 100.

    This is the honest answer vs `total_kwh × avg_price`. The approximation
    can be off 30-50% when load is concentrated in expensive hours.
    """
    # Use timeSrc:"_start" on aggregateWindow so the join keys align with
    # comed.prices hourly_avg (which is written at hour-start timestamp).
    flux = f'''
power_hourly = from(bucket: "{bucket}")
  |> range(start: {start}, stop: {end})
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and (r.channel == "em:1" or r.channel == "em:7"))
  |> aggregateWindow(every: 1h, fn: mean, createEmpty: false, timeSrc: "_start")
  |> pivot(rowKey: ["_time"], columnKey: ["channel"], valueColumn: "_value")
  |> map(fn: (r) => ({{ _time: r._time, _value: (r["em:1"] + r["em:7"]) / 1000.0 }}))

price_hourly = from(bucket: "{bucket}")
  |> range(start: {start}, stop: {end})
  |> filter(fn: (r) => r._measurement == "comed.prices"
                    and r._field == "price_cents_per_kwh"
                    and r.period_type == "hourly_avg")
  |> aggregateWindow(every: 1h, fn: last, createEmpty: false, timeSrc: "_start")

join(tables: {{ p: power_hourly, c: price_hourly }}, on: ["_time"])
  |> map(fn: (r) => ({{ _time: r._time, _value: r._value_p * r._value_c / 100.0 }}))
  |> sum()
'''
    try:
        rows = fetch_one(query_api, flux)
        if not rows:
            return None
        v = rows[0].get("_value")
        return float(v) if v is not None else None
    except Exception:
        return None


def yesterday_stats(query_api: Any, bucket: str, tz: ZoneInfo) -> dict[str, Any]:
    """Yesterday's total kWh + cost + top circuits."""
    now_local = datetime.now(tz)
    start_local = (now_local - timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    end_local = start_local + timedelta(days=1)
    # Convert to UTC ISO for Flux
    start = start_local.astimezone(timezone.utc).isoformat()
    end = end_local.astimezone(timezone.utc).isoformat()

    # Whole-home kWh from Refoss mains (em:1 + em:7), integrated power
    flux_kwh = f'''
from(bucket: "{bucket}")
  |> range(start: {start}, stop: {end})
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and (r.channel == "em:1" or r.channel == "em:7"))
  |> aggregateWindow(every: 1m, fn: mean, createEmpty: false)
  |> integral(unit: 1h)
  |> sum()
'''
    rows = fetch_one(query_api, flux_kwh)
    # integral over Wh basis -> /1000 for kWh.
    # Bind to a local so mypy can narrow `_kwh_val` after the truthy check
    # (two separate `.get()` calls don't share narrowing).
    _kwh_val = rows[0].get("_value") if rows else None
    total_kwh = (_kwh_val / 1000.0) if _kwh_val else 0.0

    # Average ComEd hourly_avg yesterday for reference
    flux_avg_price = f'''
from(bucket: "{bucket}")
  |> range(start: {start}, stop: {end})
  |> filter(fn: (r) => r._measurement == "comed.prices"
                    and r._field == "price_cents_per_kwh"
                    and r.period_type == "hourly_avg")
  |> mean()
'''
    rows = fetch_one(query_api, flux_avg_price)
    avg_price_c = (rows[0].get("_value") if rows and rows[0].get("_value") else 0.0) or 0.0

    # Proper cost: hour-by-hour integration. Falls back to avg_price approx if
    # the join produces nothing (e.g., partial-day or missing comed data).
    cost_proper = cost_proper_for_window(query_api, bucket, start, end)
    total_cost = cost_proper if (cost_proper is not None and cost_proper > 0) else (total_kwh * avg_price_c / 100.0)

    # Top 3 circuits by integrated kWh (excluding mains)
    flux_top = f'''
from(bucket: "{bucket}")
  |> range(start: {start}, stop: {end})
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and r.channel != "em:1" and r.channel != "em:7")
  |> aggregateWindow(every: 1m, fn: mean, createEmpty: false)
  |> integral(unit: 1h, column: "_value")
  |> group(columns: ["channel", "name"])
  |> sum()
  |> group()
  |> sort(columns: ["_value"], desc: true)
  |> limit(n: 5)
'''
    rows = fetch_one(query_api, flux_top)
    top_circuits = [
        {"name": r.get("name") or r.get("channel"), "wh": r.get("_value") or 0}
        for r in rows
    ]

    return {
        "total_kwh": total_kwh,
        "total_cost": total_cost,
        "avg_price_c": avg_price_c,
        "top_circuits": top_circuits,
        "date": start_local.date().isoformat(),
    }


def today_so_far(query_api: Any, bucket: str, tz: ZoneInfo) -> dict[str, Any]:
    """Today's running totals + current state."""
    now_local = datetime.now(tz)
    start_local = now_local.replace(hour=0, minute=0, second=0, microsecond=0)
    start = start_local.astimezone(timezone.utc).isoformat()

    # Current power (latest Refoss em:1 + em:7)
    flux_now = f'''
from(bucket: "{bucket}")
  |> range(start: -2m)
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and (r.channel == "em:1" or r.channel == "em:7"))
  |> last()
  |> sum()
'''
    rows = fetch_one(query_api, flux_now)
    current_w = (rows[0].get("_value") if rows else 0.0) or 0.0

    # Today's kWh integrated
    flux_today = f'''
from(bucket: "{bucket}")
  |> range(start: {start})
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and (r.channel == "em:1" or r.channel == "em:7"))
  |> aggregateWindow(every: 1m, fn: mean, createEmpty: false)
  |> integral(unit: 1h)
  |> sum()
'''
    rows = fetch_one(query_api, flux_today)
    today_wh = (rows[0].get("_value") if rows else 0.0) or 0.0
    today_kwh = today_wh / 1000.0

    # Latest ComEd 5-min
    flux_price = f'''
from(bucket: "{bucket}")
  |> range(start: -30m)
  |> filter(fn: (r) => r._measurement == "comed.prices"
                    and r._field == "price_cents_per_kwh"
                    and r.period_type == "5min")
  |> last()
'''
    rows = fetch_one(query_api, flux_price)
    current_price_c = (rows[0].get("_value") if rows else 0.0) or 0.0

    # Proper today cost: hour-by-hour price-weighted integral.
    # Fallback to approximation if integration query returns nothing.
    end_now = datetime.now(timezone.utc).isoformat()
    cost_proper = cost_proper_for_window(query_api, bucket, start, end_now)
    today_cost = cost_proper if (cost_proper is not None and cost_proper > 0) else (today_kwh * current_price_c / 100.0)

    return {
        "current_w": current_w,
        "today_kwh": today_kwh,
        "today_cost": today_cost,
        "current_price_c": current_price_c,
    }


def hvac_today_state(query_api: Any, bucket: str, tz: ZoneInfo) -> dict[str, Any]:
    """Today's day-type decision + last action + next action."""
    today_iso = datetime.now(tz).date().isoformat()
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -36h)
  |> filter(fn: (r) => r._measurement == "hvac.decisions"
                    and r.decision_for_date == "{today_iso}")
  |> last()
'''
    rows = fetch_one(query_api, flux)
    day_type = rows[0].get("day_type") if rows else "unknown"

    # Last hvac.action today
    flux_actions = f'''
from(bucket: "{bucket}")
  |> range(start: -24h)
  |> filter(fn: (r) => r._measurement == "hvac.actions")
  |> last()
'''
    rows = fetch_one(query_api, flux_actions)
    last_action = rows[0] if rows else {}

    return {
        "day_type": day_type,
        "last_action_label": last_action.get("action_label", ""),
        "last_action_time": last_action.get("_time"),
    }


def tomorrow_forecast(query_api: Any, bucket: str) -> dict[str, Any]:
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -3h)
  |> filter(fn: (r) => r._measurement == "nws.forecast" and r.for_period == "tomorrow")
  |> last()
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
'''
    rows = fetch_one(query_api, flux)
    if not rows:
        return {}
    return rows[0]


def poller_last_writes(query_api: Any, bucket: str) -> dict[str, datetime | None]:
    """For each major continuous-data measurement, return the last-write timestamp (UTC).
    Excludes haven-ingest. Originally excluded because the CSV-watcher only ran on
    weekly drops; haven-ingest is now an API poller (5-min cadence), so it could be
    silence-checked. Left out for now to avoid noisy alerts when the HAVEN cloud has
    a transient blip; revisit if the alerting tolerance is lowered."""
    measurements = [
        ("comed.prices", "comed-poller"),
        ("eagle.meter", "eagle-poller"),
        ("refoss.channel", "refoss-poller"),
        ("nws.forecast", "nws-poller"),
        # Restored 2026-07-03: the TCC-backed poller writes hvac.thermostat
        # again (silenced 2026-06-24 during the controller rebuild). With the
        # controller in production this silence check is load-bearing — the
        # poller is the readback path for applied holds and manual-override
        # detection.
        ("hvac.thermostat", "thermostat-poller"),
        # ComfortNet HVAC bus sniffer: writes on every decoded furnace/AC frame.
        # Decoder hit rate is variable — coordinator R2R cycle is ~33s but only
        # ~12% of 0x82 GetStatusResponse frames are from src_node_type=0x02
        # (the rest are AC/thermostat traffic our decoders skip), so an idle
        # bus produces a furnace decode every ~4-5 min on average. Tolerance
        # set to 30 min in check_poller_silence to comfortably cover quiet
        # stretches without missing genuine silence.
        ("hvac.comfortnet", "comfortnet-publisher"),
        # pjm-dm2-poller: hourly main loop writes a heartbeat row regardless
        # of whether any feed fired. Tolerance is 130 min in check_poller_silence
        # — one missed cycle is fine, two consecutive misses fire. The query
        # range below is widened to -3h to keep two consecutive missed
        # heartbeats inside the lookback window.
        ("pjm.poller_heartbeat", "pjm-dm2-poller"),
    ]
    return {name: measurement_last_write(query_api, bucket, meas) for meas, name in measurements}


LAST_WRITE_LOOKBACK_H = 3


def measurement_last_write(query_api: Any, bucket: str, measurement: str) -> datetime | None:
    """Newest write to one measurement inside the LAST_WRITE_LOOKBACK_H window (UTC), or None."""
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -{LAST_WRITE_LOOKBACK_H}h)
  |> filter(fn: (r) => r._measurement == "{measurement}")
  |> last()
  |> keep(columns: ["_time"])
'''
    # |> last() returns ONE row per series. Multi-series measurements
    # like comed.prices (period_type=5min AND period_type=hourly_avg)
    # yield N rows where N = distinct series count. Take the MAX
    # `_time` across rows so a poller counts as "writing" if ANY of
    # its series is recent. Picking rows[0] arbitrarily would catch
    # a stale series like hourly_avg (written once per hour) and
    # produce false "silent for 27 min" alerts.
    rows = fetch_one(query_api, flux)
    times = [t for t in (r.get("_time") for r in rows) if t is not None]
    return max(times) if times else None


# ---- Daily summary ---------------------------------------------------------

def build_daily_summary(query_api: Any, bucket: str, tz: ZoneInfo) -> str:
    now_local = datetime.now(tz)
    yest = yesterday_stats(query_api, bucket, tz)
    today = today_so_far(query_api, bucket, tz)
    hvac = hvac_today_state(query_api, bucket, tz)
    tomorrow = tomorrow_forecast(query_api, bucket)

    lines: list[str] = []
    lines.append(f"<b>🏠 dePaola Home — Daily Summary</b>")
    lines.append(f"<i>{now_local.strftime('%a %b %d, %Y')}</i>")
    lines.append("")
    lines.append(f"<b>⚡ Yesterday ({yest['date']})</b>")
    lines.append(f"  • Used: {yest['total_kwh']:.1f} kWh · ${yest['total_cost']:.2f}")
    lines.append(f"  • Avg price: {yest['avg_price_c']:.2f}¢/kWh")
    if yest["top_circuits"]:
        lines.append(f"  • Top circuits:")
        for c in yest["top_circuits"][:3]:
            kwh = c["wh"] / 1000.0
            lines.append(f"      {c['name']}: {kwh:.1f} kWh")
    lines.append("")
    lines.append(f"<b>📊 Today so far</b>")
    lines.append(f"  • Used: {today['today_kwh']:.1f} kWh · ${today['today_cost']:.2f}")
    lines.append(f"  • Current draw: {today['current_w']/1000:.2f} kW")
    tier = "ELEVATED" if today["current_price_c"] > 7 else "NORMAL" if today["current_price_c"] > 3 else "LOW"
    lines.append(f"  • ComEd 5-min: {today['current_price_c']:.2f}¢/kWh ({tier})")
    lines.append("")
    lines.append(f"<b>🌡️ HVAC</b>")
    lines.append(f"  • Today's day-type: {hvac['day_type']}")
    if hvac["last_action_label"]:
        lines.append(f"  • Last action: {hvac['last_action_label']}")
    lines.append("")
    if tomorrow:
        high = tomorrow.get("high_f")
        dp = tomorrow.get("max_dewpoint_f")
        is_heat = bool(tomorrow.get("is_heat_advisory", 0))
        lines.append(f"<b>📅 Tomorrow forecast</b>")
        if high is not None:
            lines.append(f"  • High: {high:.0f}°F  Dewpoint: {dp:.0f}°F")
        if is_heat:
            lines.append(f"  • ⚠️ Heat Advisory active")
    return "\n".join(lines)


# ---- Alerts ----------------------------------------------------------------

@dataclass(frozen=True)
class Alert:
    key: str                 # dedupe key (unique per episode event for price spikes)
    text: str                # body: plain text under a title, Telegram HTML without one
    title: str = ""          # plain-text headline; empty when `text` is the whole message
    severity: str = "warn"   # warn, ok, info: picks the icon of a titled alert


SEVERITY_ICONS = {"warn": "⚠️", "ok": "✅", "info": "ℹ️"}

# A tracker alert Telegram has not taken after this long is dropped: by then it is
# stale news, and an unbounded queue only grows (2026-12-28: 76 undeliverable alerts
# retried every 5 minutes, about 21,000 refused posts a day).
PENDING_MAX_AGE = timedelta(hours=6)


class PriceSpikeTracker:
    """ComEd price spikes as episodes. update(price, now) returns the alerts
    this reading earns: start, band crossings (once each, ascending), end."""

    def __init__(self, threshold_c: float, bands_c: tuple[float, ...], end_readings: int) -> None:
        self.threshold_c = threshold_c
        self.bands_c = tuple(sorted(bands_c))
        self.end_readings = max(1, end_readings)
        self.active = False
        self.start_at: datetime | None = None
        self.peak = 0.0
        self.below = 0
        self.bands_hit: set[float] = set()

    def update(self, price: float | None, now: datetime) -> list[Alert]:
        if price is None:
            return []
        out: list[Alert] = []
        if not self.active:
            if price >= self.threshold_c:
                self.active = True
                self.start_at = now
                self.peak = price
                self.below = 0
                self.bands_hit = set()
                tag = now.strftime("%Y%m%dT%H%M%SZ")
                out.append(Alert(key=f"price_spike:start:{tag}", severity="warn",
                                 title=f"ComEd price spike: {price:.1f}¢/kWh",
                                 text="Defer big loads if possible."))
                out.extend(self._bands(price, tag))
            return out
        tag = (self.start_at or now).strftime("%Y%m%dT%H%M%SZ")
        if price >= self.threshold_c:
            self.below = 0
            self.peak = max(self.peak, price)
            out.extend(self._bands(price, tag))
            return out
        self.below += 1
        if self.below >= self.end_readings:
            minutes = int(((now - (self.start_at or now)).total_seconds()) // 60)
            out.append(Alert(key=f"price_spike:end:{tag}", severity="ok",
                             title=f"ComEd spike over: back to {price:.1f}¢/kWh",
                             text=f"Lasted {minutes // 60}h{minutes % 60:02d}m, peak {self.peak:.1f}¢."))
            self.active = False
            self.start_at = None
            self.below = 0
            self.bands_hit = set()
        return out

    def _bands(self, price: float, tag: str) -> list[Alert]:
        out: list[Alert] = []
        for b in self.bands_c:
            if price >= b and b not in self.bands_hit:
                self.bands_hit.add(b)
                out.append(Alert(key=f"price_spike:band:{b:g}:{tag}", severity="warn",
                                 title=f"ComEd price now {price:.1f}¢/kWh, above {b:g}¢",
                                 text=f"Peak so far {self.peak:.1f}¢."))
        return out


# ComEd's API answers every 60 s; 25 min of silence is ~25 missed polls, far
# past a backend hiccup, so the first tick past it is the outage being real.
COMED_SILENT_TOL_MIN = 25

# Pollers whose silence is an outage episode (FeedOutageTracker), not a
# re-ringing stateless alert. check_poller_silence skips them.
OUTAGE_TRACKED_POLLERS = frozenset({"comed-poller"})


class FeedOutageTracker:
    """One poller's silence as an OUTAGE (Chris, 2026-10-21, ComEd feed only).
    update(last_write, now) returns the alerts this tick earns: one down alert
    (severity warn) the first tick the silence passes the tolerance, nothing
    while it lasts, one recovery alert (severity ok) the first tick a fresh
    write lands. Both use key silent:<poller> so they pair up. State is
    in memory: a restart mid-outage emits one more down, never a silent miss."""

    def __init__(self, poller: str, label: str, tolerance_min: float, tz: ZoneInfo) -> None:
        self.poller = poller
        self.label = label
        self.tolerance_min = tolerance_min
        self.tz = tz
        self.down = False
        self.last_good: datetime | None = None   # newest write before the outage, if inside the look-back

    def _at(self, ts: datetime) -> str:
        return ts.astimezone(self.tz).strftime("%Y-%m-%d %H:%M %Z")

    def update(self, last_write: datetime | None, now: datetime) -> list[Alert]:
        key = f"silent:{self.poller}"
        if last_write is not None and (now - last_write).total_seconds() / 60 <= self.tolerance_min:
            if not self.down:
                return []
            self.down = False
            start, self.last_good = self.last_good, None
            if start is None:
                span = f"it began before the notifier's {LAST_WRITE_LOOKBACK_H}-hour look-back."
            else:
                gap = int((last_write - start).total_seconds() // 60)
                span = (f"silent from {self._at(start)}, about {gap // 60}h{gap % 60:02d}m "
                        f"(to within one check interval).")
            return [Alert(key=key, severity="ok", title=f"{self.label} back ({self.poller})",
                          text=f"Data resumed; newest point {self._at(last_write)}. The outage: {span}")]
        if self.down:
            return []
        self.down = True
        self.last_good = last_write
        if last_write is None:
            detail = (f"No data in the notifier's {LAST_WRITE_LOOKBACK_H}-hour look-back, "
                      f"so the outage began before that.")
        else:
            age_min = (now - last_write).total_seconds() / 60
            detail = (f"No data for {age_min:.0f} min (tolerance {self.tolerance_min:g} min); "
                      f"last data {self._at(last_write)}.")
        return [Alert(key=key, severity="warn", title=f"{self.label} down ({self.poller})",
                      text=f"{detail} One alert per outage: the next alert on this key is the recovery.")]


def check_comed_feed(query_api: Any, bucket: str, tracker: FeedOutageTracker, now: datetime) -> list[Alert]:
    """Feed the ComEd outage tracker the comed.prices last write. A failed query
    raises before the tracker moves, so an Influx hiccup is neither down nor back."""
    return tracker.update(measurement_last_write(query_api, bucket, "comed.prices"), now)


def check_poller_silence(query_api: Any, bucket: str, threshold_min: int) -> list[Alert]:
    last_writes = poller_last_writes(query_api, bucket)
    now = datetime.now(timezone.utc)
    out: list[Alert] = []
    for poller, last_ts in last_writes.items():
        if poller in OUTAGE_TRACKED_POLLERS:
            continue            # one down + one back per outage, from its FeedOutageTracker
        if last_ts is None:
            out.append(Alert(
                key=f"silent:{poller}",
                text=f"⚠️ <b>{poller}</b> has no data in the last hour."
            ))
            continue
        # last_ts is a datetime
        age_min = (now - last_ts).total_seconds() / 60
        # Per-poller tolerances. Each is roughly 2-3× the natural poll interval —
        # tolerates a single transient API failure without firing, alerts on two
        # consecutive misses (the "this is actually broken" signal).
        # Native intervals: comed 60s, refoss 30s, eagle 30s, nws 30 min, thermostat 10 min.
        # ComfortNet has no fixed interval (event-driven by bus traffic);
        # observed idle rate is one furnace decode every ~5 min.
        # comed-poller is not here: it is outage-tracked (COMED_SILENT_TOL_MIN).
        tol = {
            "refoss-poller": threshold_min,  # default 10 min for sub-minute pollers
            "eagle-poller": threshold_min,
            "nws-poller": 70,          # 30 min × 2 + buffer; one miss is fine, two = real
            "thermostat-poller": 30,   # 10 min × 3; tolerates two missed polls
            "comfortnet-publisher": 30,  # variable rate; ~5 min idle, faster when active
            "pjm-dm2-poller": 130,     # hourly heartbeat × 2 + 10 min slack
        }.get(poller, threshold_min)
        if age_min > tol:
            out.append(Alert(
                key=f"silent:{poller}",
                text=f"⚠️ <b>{poller}</b> silent for {age_min:.0f} min (tolerance {tol} min)."
            ))
    return out


def filter_muted(alerts: list[Alert], prefixes: Sequence[str]) -> list[Alert]:
    """Drop alerts whose key starts with any muted prefix. Muted alerts are
    logged so the suppression is visible in the container log."""
    kept: list[Alert] = []
    for a in alerts:
        if any(a.key.startswith(p) for p in prefixes):
            log("info", "alert_muted", key=a.key)
        else:
            kept.append(a)
    return kept


def check_price_spike(query_api: Any, bucket: str, tracker: PriceSpikeTracker, now: datetime) -> list[Alert]:
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -15m)
  |> filter(fn: (r) => r._measurement == "comed.prices"
                    and r._field == "price_cents_per_kwh"
                    and r.period_type == "5min")
  |> last()
'''
    rows = fetch_one(query_api, flux)
    if not rows:
        return []
    price = rows[0].get("_value")
    return tracker.update(price if price is None else float(price), now)


def check_fridge_anomalies(query_api: Any, bucket: str) -> list[Alert]:
    """Detect fridge/freezer circuits running significantly above their 14-day
    baseline. Common causes: door left open, compressor failure, defrost cycle
    stuck, refrigerant leak, blocked condenser/vents.

    Compares last 6h average power to last-14-days average (excluding the most
    recent 6h). Alert fires when recent > 1.5× baseline AND absolute jump > 50W.
    """
    flux = f'''
baseline = from(bucket: "{bucket}")
  |> range(start: -14d, stop: -6h)
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and r.name =~ /(?i)fridge|freezer/)
  |> group(columns: ["channel", "name"])
  |> mean()
  |> set(key: "_field", value: "baseline_w")

recent = from(bucket: "{bucket}")
  |> range(start: -6h)
  |> filter(fn: (r) => r._measurement == "refoss.channel"
                    and r._field == "power_w"
                    and r.name =~ /(?i)fridge|freezer/)
  |> group(columns: ["channel", "name"])
  |> mean()
  |> set(key: "_field", value: "recent_w")

union(tables: [baseline, recent])
  |> pivot(rowKey: ["channel", "name"], columnKey: ["_field"], valueColumn: "_value")
'''
    try:
        rows = fetch_one(query_api, flux)
    except Exception as exc:
        log("warn", "fridge_check_failed", error=str(exc))
        return []

    alerts: list[Alert] = []
    for r in rows:
        baseline = r.get("baseline_w")
        recent = r.get("recent_w")
        name = r.get("name") or r.get("channel") or "Unknown fridge"
        channel = r.get("channel", "?")
        if baseline is None or recent is None:
            continue
        # Skip offline fridges (baseline <5W means not really running)
        if baseline < 5:
            continue
        ratio = recent / baseline
        delta = recent - baseline
        if ratio > 1.5 and delta > 50:
            alerts.append(Alert(
                key=f"fridge_anomaly:{channel}",
                text=(
                    f"❄️ <b>{escape(str(name), quote=False)}</b> ({channel}) running "
                    f"<b>{ratio:.1f}× baseline</b>\n"
                    f"  • Last 6h avg: {recent:.0f} W\n"
                    f"  • 14-day baseline: {baseline:.0f} W\n"
                    f"  • Excess: +{delta:.0f} W\n"
                    f"  Possible: door open, compressor strain, blocked vents, defrost stuck."
                )
            ))
    return alerts


# ---- PJM feed-freshness deadman --------------------------------------------
#
# `pjm-dm2-poller` writes one `pjm.feed_status` row per feed attempt (success
# or failure). The container healthcheck is loop-liveness only — it does NOT
# track whether the data flowed. Per-feed freshness is alerted here, with
# per-feed tolerances tuned to each feed's natural cadence.


@dataclass(frozen=True)
class FeedSLA:
    """Per-feed freshness contract used by check_pjm_feed_freshness."""
    feed: str
    tolerance_hours: float
    in_season: Any  # callable: datetime (tz-aware local) -> bool
    description: str


def _always(_dt: datetime) -> bool:
    return True


def _cooling_season(dt: datetime) -> bool:
    """Jun–Sep local. Matches FEED_SCHEDULE['ops_sum_frcst_peak_rto']."""
    return dt.month in (6, 7, 8, 9)


def _annual_check_window(dt: datetime) -> bool:
    """Dec 1 through Jan 31 local. Annual NSPL fires Dec 1 03:00 CT;
    we check during that window so a missed fire alerts within days,
    not 13 months later. Outside this window the most-recent-success
    can legitimately be ~12 months old, so we suppress."""
    return dt.month == 12 or dt.month == 1


# Tolerances are tuned to the feed's MAXIMUM natural inter-fire gap
# (e.g. 17h for a 06:00+13:00 CT schedule because of the overnight gap,
# not the 7h same-day gap) plus a 1-2 hour buffer. A tolerance shorter
# than the natural max gap produces guaranteed false alarms whenever
# the longest gap straddles the alert window. Tuned per feed against
# FEED_SCHEDULE in pjm_dm2_poller/app.py.
PJM_FEED_SLAS: tuple[FeedSLA, ...] = (
    FeedSLA(
        feed="da_hrl_lmps",
        tolerance_hours=25,                      # fires daily at 17:00 CT
        in_season=_always,
        description="Day-ahead LMP (daily 17:00 CT)",
    ),
    FeedSLA(
        feed="load_frcstd_7_day",
        tolerance_hours=18,                      # fires 06:00 + 13:00 CT; max natural gap (13:00 -> next 06:00) is 17h, so 18h gives 1h buffer
        in_season=_always,
        description="7-day load forecast (06:00 + 13:00 CT)",
    ),
    FeedSLA(
        feed="hrl_load_metered",
        tolerance_hours=192,                     # fires Sundays 02:00 CT (8-day budget)
        in_season=_always,
        description="Weekly metered load (Sundays 02:00 CT)",
    ),
    FeedSLA(
        feed="ops_sum_frcst_peak_rto",
        tolerance_hours=18,                      # cooling season only; same 06+13 CT schedule as load_frcstd_7_day → same 17h overnight gap → 18h buffer
        in_season=_cooling_season,
        description="RTO peak forecast (cooling season, 06:00 + 13:00 CT)",
    ),
    FeedSLA(
        feed="annual_zonal_nspl",
        tolerance_hours=168,                     # 7 days within Dec/Jan window
        in_season=_annual_check_window,
        description="Annual NSPL (Dec 1 03:00 CT)",
    ),
)


def latest_pjm_feed_successes(query_api: Any, bucket: str) -> dict[str, datetime]:
    """{feed: latest_success_timestamp_utc}. Missing keys = no successful
    row in the last 400 days (covers the annual NSPL feed).

    Raises on query failure — callers (see check_pjm_feed_freshness)
    should catch and decline to alert on transient Influx errors."""
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -400d)
  |> filter(fn: (r) => r._measurement == "pjm.feed_status"
                    and r.success == "true"
                    and r._field == "points_written")
  |> group(columns: ["feed"])
  |> last()
  |> keep(columns: ["feed", "_time"])
'''
    rows = fetch_one(query_api, flux)
    out: dict[str, datetime] = {}
    for r in rows:
        feed = r.get("feed")
        ts = r.get("_time")
        if not feed or ts is None:
            continue
        if isinstance(ts, datetime):
            out[feed] = ts
        else:
            try:
                out[feed] = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
            except ValueError:
                continue
    return out


def check_pjm_feed_freshness(query_api: Any, bucket: str, tz: ZoneInfo) -> list[Alert]:
    """Per-feed staleness deadman on `pjm.feed_status`. Fires when a feed
    that has fired successfully before goes longer than its tolerance
    without another success — caught by comparing the most recent success
    timestamp against the feed's per-feed tolerance.

    The previous "never reported success" branch (no success row in 400d
    → loud alert) was removed: it could not distinguish a feed that is
    genuinely broken from a feed that just hasn't had its first scheduled
    fire window yet since deploy. Genuine failures are now covered by
    `check_pjm_feed_failures`, which fires on actual `success=false` rows
    written by the poller. A feed with no `pjm.feed_status` rows of any
    kind has not been attempted yet, so this function stays silent on it.

    On Influx query failure: logs warn and returns no alerts. A blip in
    the query layer should not look like "every feed lost its history" —
    that would fire a flood of false alerts on a transient blip and then
    dedup-suppress the real alerts when they recur."""
    try:
        last_success = latest_pjm_feed_successes(query_api, bucket)
    except Exception as exc:
        log("warn", "pjm_freshness_check_skipped",
            error=str(exc), error_type=type(exc).__name__)
        return []
    now_utc = datetime.now(timezone.utc)
    now_local = now_utc.astimezone(tz)
    alerts: list[Alert] = []

    for sla in PJM_FEED_SLAS:
        if not sla.in_season(now_local):
            continue
        last_ts = last_success.get(sla.feed)
        if last_ts is None:
            # No success row found. Could be: (a) feed never attempted
            # (cold-start, no row of any kind) or (b) feed attempted but
            # only failures. Both are handled by check_pjm_feed_failures
            # for failure rows, or by silence for cold-start. This
            # function only owns the "had history, went stale" case.
            continue
        age_hours = (now_utc - last_ts).total_seconds() / 3600
        if age_hours > sla.tolerance_hours:
            alerts.append(Alert(
                key=f"pjm_feed_stale:{sla.feed}",
                text=(
                    f"📊 <b>PJM feed stale</b>\n"
                    f"  • Feed: <code>{sla.feed}</code>\n"
                    f"  • {sla.description}\n"
                    f"  • Last success: {age_hours:.1f} h ago "
                    f"(tolerance {sla.tolerance_hours:.0f} h)\n"
                    f"  • Check <code>pjm-dm2-poller</code> logs for auth or schema errors."
                ),
            ))
    return alerts


def latest_pjm_feed_failures(query_api: Any, bucket: str, lookback_min: int) -> list[dict[str, Any]]:
    """Return one dict per feed with the most recent `success=false` row
    within the last `lookback_min` minutes. Each dict carries the fields
    `feed`, `error_type`, `error_msg`, and `_time`.

    Pivot collapses the per-field rows the poller writes (points_written,
    error_type, error_msg) into one row per (_time, feed) so the alert
    can include the actual error context. Without pivot we'd get three
    rows per failure with one field each.

    Raises on query failure — callers should catch and decline to alert
    on transient Influx errors, same contract as latest_pjm_feed_successes."""
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -{lookback_min}m)
  |> filter(fn: (r) => r._measurement == "pjm.feed_status"
                    and r.success == "false")
  |> pivot(rowKey: ["_time", "feed"], columnKey: ["_field"], valueColumn: "_value")
  |> group(columns: ["feed"])
  |> last(column: "_time")
'''
    rows = fetch_one(query_api, flux)
    out: list[dict[str, Any]] = []
    for r in rows:
        if not r.get("feed"):
            continue
        out.append({
            "feed": r.get("feed"),
            "error_type": r.get("error_type") or "",
            "error_msg": r.get("error_msg") or "",
            "_time": r.get("_time"),
        })
    return out


def check_pjm_feed_failures(query_api: Any, bucket: str,
                            lookback_min: int = 10) -> list[Alert]:
    """Direct failure alert: any `pjm.feed_status` row written with
    `success=false` in the last `lookback_min` minutes fires an alert
    naming the feed, the exception type, and a truncated error message.

    Real-time signal — fires the first time the alert loop runs after
    a feed_status row lands. No SLA tolerance, no in-season gate: a
    failure is a failure regardless of season.

    Dedup key `pjm_feed_failed:{feed}` so each feed deduplicates
    independently and a recurring failure on one feed doesn't suppress
    a new failure on another."""
    try:
        failures = latest_pjm_feed_failures(query_api, bucket, lookback_min)
    except Exception as exc:
        log("warn", "pjm_failure_check_skipped",
            error=str(exc), error_type=type(exc).__name__)
        return []
    alerts: list[Alert] = []
    for f in failures:
        feed = f["feed"]
        err_type = f["error_type"] or "Exception"
        err_msg = (f["error_msg"] or "").strip()
        msg_line = f"  • Error: <code>{escape(err_type, quote=False)}</code>"
        if err_msg:
            msg_line += f": {escape(err_msg[:200], quote=False)}"
        alerts.append(Alert(
            key=f"pjm_feed_failed:{feed}",
            text=(
                f"📊 <b>PJM feed fetch failed</b>\n"
                f"  • Feed: <code>{feed}</code>\n"
                f"{msg_line}"
            ),
        ))
    return alerts


# Per-class consecutive-failure thresholds (spec §Telemetry). Constants, not
# env vars. Read/write are TCC network I/O: transient and self-healing, and
# consecutive-of-a-kind cleanly separates blips from outages — measured over
# 12.3 days, 109 failed ticks, none reaching 3 consecutive, while a sustained
# outage fails every tick and so trips in ~3 min. A crash is a code fault and
# does not self-heal, so one is enough.
DEVICE_FAILURE_THRESHOLDS = {"read": 3, "write": 3, "crash": 1}


def check_device_status_failures(query_api: Any, bucket: str) -> list[Alert]:
    """Alert when the newest N attempts of a class are ALL failures.

    The controller writes a row per attempt (success AND failure), so a single
    success between failures breaks the run — which is exactly what keeps
    self-healing blips from alerting.

    `_field` is pre-filtered to one key before `group()`; grouping mixed field
    types is a Flux runtime error.
    """
    alerts: list[Alert] = []
    for op, threshold in DEVICE_FAILURE_THRESHOLDS.items():
        flux = f'''
from(bucket: "{bucket}")
  |> range(start: -1h)
  |> filter(fn: (r) => r._measurement == "hvac.device_status"
                    and r.op == "{op}"
                    and r._field == "error_type")
  |> group()
  |> sort(columns: ["_time"], desc: true)
  |> limit(n: {threshold})
'''
        try:
            rows = fetch_one(query_api, flux)
        except Exception as exc:
            log("warn", "device_status_check_skipped", op=op,
                error=str(exc), error_type=type(exc).__name__)
            continue
        if len(rows) < threshold:
            continue
        if not all(r.get("success") == "false" for r in rows[:threshold]):
            continue
        newest = rows[0]
        err_type = newest.get("error_type") or "Exception"
        err_msg = (newest.get("error_msg") or "").strip()
        detail = f"<code>{escape(err_type, quote=False)}</code>"
        if err_msg:
            detail += f": {escape(err_msg[:200], quote=False)}"
        alerts.append(Alert(
            key=f"hvac_device:{op}",
            text=(f"🌡️ <b>HVAC device {op} failing</b> — "
                  f"{threshold} consecutive.\n  • {detail}"),
        ))
    return alerts


def check_controller_down(query_api: Any, bucket: str) -> list[Alert]:
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -10m)
  |> filter(fn: (r) => r._measurement == "hvac.heartbeat" and r._field == "controller_alive")
  |> filter(fn: (r) => r._value == false)
  |> last()
'''
    rows = fetch_one(query_api, flux)
    if not rows:
        return []
    return [Alert(
        key="controller_down",
        text=("🛑 <b>HVAC controller DOWN</b> — watchdog beacon active.\n"
              "Device may be carrying a stale hold; it reverts to its program "
              "within the hold TTL. Check <code>docker compose ps hvac-scheduler</code>."),
    )]


# ---- Frozen thermostat program ---------------------------------------------

PROGRAM_ISSUE_TITLES = {
    "program": "Thermostat program has drifted from the frozen Arm A schedule",
    "permanent_hold": "Thermostat is on a Permanent hold",
    "fan_mode": "Thermostat fan is not on Follow Schedule",
    "system_mode": "Thermostat system mode is not Auto",
}


class ProgramDriftTracker:
    """One alert per issue per local day while it lasts, and one when it clears."""

    def __init__(self, tz: ZoneInfo) -> None:
        self.tz = tz
        self.alerted: dict[str, date] = {}

    def update(self, issues: dict[str, str | None], now: datetime) -> list[Alert]:
        today = now.astimezone(self.tz).date()
        out: list[Alert] = []
        for issue, detail in issues.items():
            if detail:
                if self.alerted.get(issue) != today:
                    self.alerted[issue] = today
                    out.append(Alert(
                        key=f"program_drift:{issue}:{today.isoformat()}", severity="warn",
                        title=PROGRAM_ISSUE_TITLES[issue],
                        text=(f"{detail}.\nRestore it on the thermostat. During the experiment "
                              "this is a protocol deviation to log.")))
            elif issue in self.alerted:
                del self.alerted[issue]
                out.append(Alert(
                    key=f"program_drift:{issue}:ok:{now.strftime('%Y%m%dT%H%M%SZ')}",
                    severity="ok", title=f"Resolved: {PROGRAM_ISSUE_TITLES[issue].lower()}",
                    text="The thermostat matches the frozen program again."))
        return out


PROGRAM_LOOKBACK_MIN = 35   # three to four 10-minute thermostat polls


def check_program_drift(query_api: Any, bucket: str, tracker: ProgramDriftTracker, now: datetime,
                        window: tuple[date, date] | None) -> list[Alert]:
    if window is None or not (window[0] <= now.astimezone(tracker.tz).date() <= window[1]):
        return []
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -{PROGRAM_LOOKBACK_MIN}m)
  |> filter(fn: (r) => r._measurement == "hvac.thermostat")
  |> filter(fn: (r) => r._field == "cool_setpoint_f" or r._field == "heat_setpoint_f" or
                       r._field == "hold_mode" or r._field == "fan_mode" or r._field == "hvac_mode")
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
'''
    rows = fetch_one(query_api, flux)
    return tracker.update(program_check.evaluate(rows, tracker.tz), now)


# ---- Capacity day notice (rev 5 controller) ---------------------------------

class CapacityDayAnnouncer:
    """One notice per flagged day, sent once the controller writes
    the flag row (the evening before, after the forecast cutoff)."""

    def __init__(self, tz: ZoneInfo) -> None:
        self.tz = tz
        self.announced: set[date] = set()

    def update(self, rows: list[dict[str, Any]], now: datetime) -> list[Alert]:
        today = now.astimezone(self.tz).date()
        self.announced = {d for d in self.announced if d >= today}
        out: list[Alert] = []
        for r in sorted(rows, key=lambda r: r["_time"]):
            day = r["_time"].astimezone(self.tz).date()
            if day < today or day in self.announced or not r.get("flagged"):
                continue
            self.announced.add(day)
            when = "today" if day == today else "tomorrow" if day == today + timedelta(days=1) else "on"
            peak = float(r.get("forecast_peak_mw") or 0) / 1000
            log_only = r.get("mode") != "active"
            out.append(Alert(
                key=f"capacity_day:{day.isoformat()}", severity="info",
                title=f"Capacity day {when} ({day.strftime('%a %b %-d')})",
                text=(f"ComEd-zone forecast peak {peak:.1f} GW. "
                      + ("Log-only: the controller is recording what it would do, not changing the thermostat."
                         if log_only else
                         "The thermostat pre-cools from 3am to 1pm and holds warmer 3-6pm."))))
        return out


def check_capacity_day(query_api: Any, bucket: str, announcer: CapacityDayAnnouncer,
                       now: datetime) -> list[Alert]:
    flux = f'''
from(bucket: "{bucket}")
  |> range(start: -1d, stop: 3d)
  |> filter(fn: (r) => r._measurement == "hvac.capacity_flag")
  |> filter(fn: (r) => r._field == "flagged" or r._field == "forecast_peak_mw")
  |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")
'''
    return announcer.update(fetch_one(query_api, flux), now)


# ---- Main loop -------------------------------------------------------------

async def daily_summary_loop(cfg: Config, query_api: Any, tz: ZoneInfo, stop: asyncio.Event) -> None:
    if cfg.summary_hour < 0:
        log("info", "daily_summary_disabled", summary_hour=cfg.summary_hour)
        return
    log("info", "daily_summary_loop_starting", summary_hour=cfg.summary_hour)
    while not stop.is_set():
        now_local = datetime.now(tz)
        next_run = now_local.replace(hour=cfg.summary_hour, minute=0, second=0, microsecond=0)
        if next_run <= now_local:
            next_run += timedelta(days=1)
        sleep_s = (next_run - now_local).total_seconds()
        log("info", "daily_summary_sleep_until", next_run=next_run.isoformat(), sleep_s=int(sleep_s))
        try:
            await asyncio.wait_for(stop.wait(), timeout=sleep_s)
            return  # stop fired
        except asyncio.TimeoutError:
            pass
        # Fire summary
        try:
            text = build_daily_summary(query_api, cfg.influx_bucket, tz)
            ok = await send_telegram(cfg, Alert(key=f"daily_summary:{now_local.date().isoformat()}", text=text))
            log("info", "daily_summary_sent", ok=ok)
        except Exception as exc:
            log("error", "daily_summary_failed", error=str(exc), error_type=type(exc).__name__)


async def alert_loop(cfg: Config, query_api: Any, stop: asyncio.Event) -> None:
    from pathlib import Path
    health_marker = Path("/tmp/last_tick_ok")
    tz = ZoneInfo(cfg.tz_name)
    log("info", "alert_loop_starting", interval_s=cfg.alert_check_interval_s)
    last_sent: dict[str, datetime] = {}
    tracker = PriceSpikeTracker(cfg.price_spike_threshold_c, cfg.price_spike_bands_c, cfg.price_spike_end_readings)
    comed_feed = FeedOutageTracker("comed-poller", "ComEd price feed", COMED_SILENT_TOL_MIN, tz)
    program = ProgramDriftTracker(tz)
    capacity_days = CapacityDayAnnouncer(tz)
    # Tracker alerts are one-shot (the tracker has already moved on), so they wait here
    # until Telegram takes them or PENDING_MAX_AGE passes, outside the dedupe window (a
    # short outage's down and back share a key); the stateless checks simply re-emit next tick.
    pending: list[tuple[datetime, Alert]] = []      # (when it was raised, the alert)

    def run_check(name: str, fn: Any, *args: Any) -> list[Alert]:
        try:
            return list(fn(*args))
        except Exception as exc:   # one failing check must not cost the others their tick
            log("error", "alert_check_failed", check=name, error=str(exc), error_type=type(exc).__name__)
            return []

    while not stop.is_set():
        try:
            now = datetime.now(timezone.utc)
            raised: list[Alert] = []
            raised.extend(run_check("price_spike", check_price_spike, query_api, cfg.influx_bucket, tracker, now))
            raised.extend(filter_muted(run_check("comed_feed", check_comed_feed, query_api, cfg.influx_bucket,
                                                 comed_feed, now), cfg.alert_mute_prefixes))
            raised.extend(filter_muted(run_check("program_drift", check_program_drift, query_api, cfg.influx_bucket,
                                                 program, now, cfg.program_check_window), cfg.alert_mute_prefixes))
            raised.extend(filter_muted(run_check("capacity_day", check_capacity_day, query_api, cfg.influx_bucket,
                                                 capacity_days, now), cfg.alert_mute_prefixes))
            pending.extend((now, a) for a in raised)
            alerts: list[Alert] = []
            alerts.extend(run_check("poller_silence", check_poller_silence, query_api, cfg.influx_bucket, cfg.poller_silent_min))
            alerts.extend(run_check("device_status", check_device_status_failures, query_api, cfg.influx_bucket))
            alerts.extend(run_check("controller_down", check_controller_down, query_api, cfg.influx_bucket))
            alerts.extend(run_check("fridge", check_fridge_anomalies, query_api, cfg.influx_bucket))
            alerts.extend(run_check("pjm_freshness", check_pjm_feed_freshness, query_api, cfg.influx_bucket, tz))
            alerts.extend(run_check("pjm_failures", check_pjm_feed_failures, query_api, cfg.influx_bucket))

            still_pending: list[tuple[datetime, Alert]] = []
            for raised_at, a in pending:
                if await send_telegram(cfg, a):
                    last_sent[a.key] = now
                    log("info", "alert_sent", key=a.key)
                elif now - raised_at >= PENDING_MAX_AGE:
                    log("error", "alert_dropped_undelivered", key=a.key, raised_at=raised_at.isoformat())
                else:
                    still_pending.append((raised_at, a))
            pending = still_pending

            for a in filter_muted(alerts, cfg.alert_mute_prefixes):
                if a.key in last_sent and (now - last_sent[a.key]).total_seconds() < cfg.alert_dedupe_min * 60:
                    continue
                ok = await send_telegram(cfg, a)
                if ok:
                    last_sent[a.key] = now
                    log("info", "alert_sent", key=a.key)
        except Exception as exc:
            log("error", "alert_loop_failed", error=str(exc), error_type=type(exc).__name__)
        try:
            health_marker.touch()
        except Exception:
            pass
        try:
            await asyncio.wait_for(stop.wait(), timeout=cfg.alert_check_interval_s)
            return
        except asyncio.TimeoutError:
            pass


async def main_async(cfg: Config) -> int:
    tz = ZoneInfo(cfg.tz_name)
    log("info", "startup",
        summary_hour=cfg.summary_hour,
        alert_check_interval_s=cfg.alert_check_interval_s,
        poller_silent_min=cfg.poller_silent_min,
        price_spike_threshold_c=cfg.price_spike_threshold_c,
        price_spike_bands_c=cfg.price_spike_bands_c,
        program_check_window=[d.isoformat() for d in cfg.program_check_window] if cfg.program_check_window else None)

    influx = InfluxDBClient(url=cfg.influx_url, token=cfg.influx_token, org=cfg.influx_org)
    query_api = influx.query_api()

    stop = asyncio.Event()

    def handle_stop(signum: int, _frame: Any) -> None:
        log("info", "signal_received", signum=signum)
        stop.set()
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    await asyncio.gather(
        daily_summary_loop(cfg, query_api, tz, stop),
        alert_loop(cfg, query_api, stop),
    )

    log("info", "shutdown")
    influx.close()  # type: ignore[no-untyped-call]  # influxdb_client.InfluxDBClient.close() lacks annotations in upstream stubs
    return 0


def main() -> int:
    cfg = Config.from_env()
    return asyncio.run(main_async(cfg))


if __name__ == "__main__":
    sys.exit(main())
