"""2027 A/B design planning from the 2026 season: effect size, washout, power.

There was no A/B run in 2026. The comparison was deferred to 2027 so the project
could be set up properly. 2026 cooling data is therefore Arm B only (the spike
controller ran from 2026-07-06), plus program-only weeks before that. Nothing
here is an observed A-vs-B effect.

Method. Both arms are simulated on the same 2026 weather and prices with the
1R1C model and the rev 4.1 controller emulator (``controller_sim``):

- Arm A = thermostat program, controller off.
- Arm B = same program, controller on.

Unmodelled day-to-day noise (occupancy, model error) is the daily residual of
measured HVAC $ against a replay of the actual setpoint history. It is
resampled in 7-day circular blocks and added to the simulated outcomes.

Outputs:

1. Effect size per Arm A program, and how concentrated it is on spike days.
2. Washout, two ways.
   - Model: switch arms at every Monday 00:00 and measure carryover into the
     48 h washout and the 12-day analysis window.
   - Measured, Jul 6 - Sep 30: is HVAC energy higher the day after a real
     hold, adjusted for weather?
   The model has no thermal-mass node, so it cannot show slow mass recharge.
   The measured check covers that gap.
3. Power for two designs.
   - The documented 14-day alternating blocks with a 48 h washout. Every phase
     and order on the 2026 calendar is tried, with two estimators.
   - Spike-day randomisation as an alternative. Each day is pre-assigned A/B
     by coin flip ("daily coin flip"); analysis uses only days on which Arm B
     would have held, which in 2026 was almost every day.
     Prices don't depend on the arm, so selecting days this way is valid.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from . import controller_sim as ctl
from . import counterfactual as cf
from . import data
from .model import Params

SEASON = ("2026-06-01", "2026-09-30")  # 2026-06-01 is a Monday, like the 2027 Monday-00:00 switch grid
LIVE = ("2026-07-06", "2026-09-30")  # real controller live, config unchanged
BLOCK_DAYS = 14
WASHOUT_DAYS = 2
NOISE_BLOCK_DAYS = 7
# The Arm A schedule frozen on 2026-05-26 (THERMOSTAT_ARM_A_SCHEDULE.md, deleted in #106;
# see git acb195c^). It is built on the DTOD windows: Wake 5am 73F, Leave 1pm 78F
# (= Mid-Day Peak 1-7pm), Return 7pm 75F, Sleep 10pm 73F.
ORIGINAL_ARM_A_F: dict[int, float] = {h: 78.0 if 13 <= h < 19 else 75.0 if 19 <= h < 22 else 73.0 for h in range(24)}

ARM_A_PROGRAMS: dict[str, dict[int, float]] = {
    "original 4-period Arm A (2026-05-26 freeze)": ORIGINAL_ARM_A_F,
    "current program": cf.OBSERVED_PROGRAM_F,
    "3-period 23.0/25.5": cf.three_period_program(24.0, 23.0, 3, 25.5),
}


@dataclass
class Ctx:
    p: Params
    w: pd.DataFrame
    price: pd.Series
    rh: pd.Series
    actions: pd.DataFrame
    idx: pd.DatetimeIndex
    curve: cf.PowerCurve
    off: dict[int, float]


def context(p: Params, w: pd.DataFrame) -> Ctx:
    ci = data.controller_inputs()
    price = ci["price"].set_index("_time")["_value"].sort_index()
    price = price[~price.index.duplicated()]
    rh = ci["rh"].set_index("_time")["_value"].sort_index()
    idx = pd.DatetimeIndex(w.loc[SEASON[0]:SEASON[1]].index)
    return Ctx(p, w, price, rh, ci["actions"], idx, cf.power_curve(w), cf.tstat_offset_by_hour(w))


def sim(c: Ctx, setpoint_f: pd.Series) -> pd.DataFrame:
    tr = cf.run(c.p, c.w, *SEASON, setpoint_f, c.curve, c.off)
    tr["bill"] = tr["cost_usd"] + tr["delivery_usd"]
    return tr


def daily(tr: pd.DataFrame) -> pd.Series:
    return tr["bill"].resample("D").sum()


def covariates(c: Ctx) -> pd.DataFrame:
    """Daily weather covariates for adjusted estimators (no outcome information)."""
    m = c.w.loc[SEASON[0]:SEASON[1]]
    out = m["out_f"].interpolate(limit_direction="both")
    return pd.DataFrame({
        "cdh": ((out - 65).clip(lower=0) * 0.25).resample("D").sum() / 24,  # degree-days above 65F
        "solar": (m["solar"].fillna(0) * 0.25 / 1000).resample("D").sum(),
        "out_max": out.resample("D").max(),
    })


def measured_daily(c: Ctx, start: str, stop: str) -> pd.DataFrame:
    m = c.w.loc[start:stop]
    kwh = m["hvac_kw"] * 0.25
    bill = kwh * m["price_cents_per_kwh"] / 100 + kwh * cf.delivery_cents_per_kwh(pd.DatetimeIndex(m.index)) / 100
    return pd.DataFrame({"bill": bill.resample("D").sum(min_count=80), "kwh": kwh.resample("D").sum(min_count=80)})


@dataclass
class Arms:
    a_run: ctl.ControllerRun
    b_run: ctl.ControllerRun
    tr_a: pd.DataFrame
    tr_b: pd.DataFrame

    @property
    def spike_days(self) -> pd.DatetimeIndex:
        h = self.b_run.hold_5min
        days = h[h].index.normalize().unique()
        return pd.DatetimeIndex(days)


def arms(c: Ctx, prog: dict[int, float]) -> Arms:
    a = ctl.run_controller(prog, c.price, c.rh, c.idx, enabled=False)
    b = ctl.run_controller(prog, c.price, c.rh, c.idx, enabled=True)
    return Arms(a, b, sim(c, a.setpoint_f_15min), sim(c, b.setpoint_f_15min))


# ---------------------------------------------------------------- effect size

def effect_summary(ar: Arms) -> dict[str, float]:
    da, db = daily(ar.tr_a), daily(ar.tr_b)
    d = (db - da).sort_values()
    total = float(d.sum())
    spike = ar.spike_days
    return {
        "days": len(d),
        "bill_a_usd": float(da.sum()), "bill_b_usd": float(db.sum()),
        "effect_usd": total, "effect_pct": 100 * total / float(da.sum()),
        "effect_per_day_usd": total / len(d),
        "daily_bill_a_mean": float(da.mean()), "daily_bill_a_sd": float(da.std()),
        "spike_days": len(spike),
        "effect_on_spike_days_pct": 100 * float(d.reindex(spike).sum()) / total if total else float("nan"),
        "top5_days_pct": 100 * float(d.head(5).sum()) / total if total else float("nan"),
        "top10_days_pct": 100 * float(d.head(10).sum()) / total if total else float("nan"),
        "hold_h": float(ar.b_run.hold_5min.sum() / 12),
        "h_above_80_a": float((ar.tr_a.house_f > 80).sum() * 0.25),
        "h_above_80_b": float((ar.tr_b.house_f > 80).sum() * 0.25),
    }


# ---------------------------------------------------------------- washout

def washout_model(c: Ctx, ar: Arms) -> pd.DataFrame:
    """Switch arms at each Monday 00:00 and compare with running the new arm all along."""
    tz = c.idx.tz
    end = pd.Timestamp(SEASON[1], tz=tz) + pd.Timedelta(days=1)
    q = pd.Timedelta(minutes=15)
    rows = []
    hold = ar.b_run.hold_5min
    eff = ar.tr_b["bill"] - ar.tr_a["bill"]
    for m in pd.date_range(pd.Timestamp(SEASON[0], tz=tz) + pd.Timedelta(days=7), end - pd.Timedelta(days=1), freq="W-MON"):
        w48 = m + pd.Timedelta(hours=24 * WASHOUT_DAYS)
        blk_end = min(m + pd.Timedelta(days=BLOCK_DAYS), end)
        for frm, to_ in (("B", "A"), ("A", "B")):
            sp_from = (ar.b_run if frm == "B" else ar.a_run).setpoint_f_15min
            sp_to = (ar.a_run if to_ == "A" else ar.b_run).setpoint_f_15min
            tr_to = ar.tr_a if to_ == "A" else ar.tr_b
            tr = sim(c, sp_from.where(sp_from.index < m, sp_to))
            diff = tr["bill"] - tr_to["bill"]
            dtemp = tr["house_f"] - tr_to["house_f"]
            rows.append({
                "switch": m.date().isoformat(), "dir": f"{frm}->{to_}",
                "dT_at_switch_f": float(dtemp.loc[m - q]),
                "dT_max_after_f": float(dtemp.loc[m:blk_end - q].abs().max()),
                "dT_48h_f": float(dtemp.loc[w48 - q]) if w48 < end else float("nan"),
                "carry_washout_usd": float(diff.loc[m:w48 - q].sum()),
                "carry_analysis_usd": float(diff.loc[w48:blk_end - q].sum()),
                "block_effect_usd": float(eff.loc[w48:blk_end - q].sum()),
                "hold_in_6h_before": bool(hold.loc[m - pd.Timedelta(hours=6):m - pd.Timedelta(minutes=5)].any()),
                "hold_in_48h_before": bool(hold.loc[m - pd.Timedelta(hours=48):m - pd.Timedelta(minutes=5)].any()),
            })
    return pd.DataFrame(rows)


def _ols(y: np.ndarray, x: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """OLS coefficients and HC1 standard errors."""
    beta, *_ = np.linalg.lstsq(x, y, rcond=None)
    e = y - x @ beta
    n, k = x.shape
    xtx_inv = np.linalg.inv(x.T @ x)
    meat = x.T @ (x * (e ** 2)[:, None])
    cov = xtx_inv @ meat @ xtx_inv * n / (n - k)
    return beta, np.sqrt(np.diag(cov))


def washout_measured(c: Ctx) -> dict[str, Any]:
    """Does measured HVAC energy rise the day after a real hold? Jul 6 - Sep 30, weather-adjusted."""
    md = measured_daily(c, *LIVE)
    grid = pd.date_range(pd.Timestamp(LIVE[0], tz=c.idx.tz), pd.Timestamp(LIVE[1], tz=c.idx.tz) + pd.Timedelta(hours=23, minutes=55), freq="5min")
    hold_h = ctl.actual_hold_5min(c.actions, grid).resample("D").sum() / 12
    cov = covariates(c)
    d = pd.concat([md, cov, hold_h.rename("hold_h")], axis=1).loc[LIVE[0]:LIVE[1]]
    d["hold_prev_h"] = d["hold_h"].shift(1)
    d["cdh_prev"] = d["cdh"].shift(1)
    d["solar_prev"] = d["solar"].shift(1)
    d["hold_prev2_h"] = d["hold_h"].shift(2)
    d["cdh_prev2"] = d["cdh"].shift(2)
    d["solar_prev2"] = d["solar"].shift(2)
    d["morning_kwh"] = (c.w.loc[LIVE[0]:LIVE[1], "hvac_kw"].between_time("00:00", "11:45") * 0.25).resample("D").sum(min_count=40)
    d = d.dropna()
    out: dict[str, Any] = {"n_days": len(d), "days_with_hold": int((d.hold_h > 0).sum()),
                           "days_after_hold": int((d.hold_prev_h > 0).sum())}
    for ycol in ("kwh", "morning_kwh"):
        for label, extra in (("today_weather", []), ("plus_prev_day_weather", ["cdh_prev", "solar_prev"])):
            x = np.column_stack([np.ones(len(d)), d.cdh, d.solar, *(d[c] for c in extra), d.hold_h, d.hold_prev_h])
            beta, se = _ols(d[ycol].to_numpy(float), x)
            out[f"{ycol}:{label}"] = {"per_prev_hold_h": float(beta[-1]), "se": float(se[-1]),
                                      "per_same_day_hold_h": float(beta[-2]), "se_same": float(se[-2]),
                                      "mean_y": float(d[ycol].mean())}
    x = np.column_stack([np.ones(len(d)), d.cdh, d.solar, d.cdh_prev, d.solar_prev, d.cdh_prev2, d.solar_prev2,
                         d.hold_h, d.hold_prev_h, d.hold_prev2_h])
    beta, se = _ols(d["kwh"].to_numpy(float), x)
    out["kwh:lags_0_1_2"] = {"same_day": float(beta[7]), "se_same": float(se[7]), "lag1": float(beta[8]),
                             "se_lag1": float(se[8]), "lag2": float(beta[9]), "se_lag2": float(se[9])}
    out["corr_hold_prev_vs_cdh_prev"] = float(np.corrcoef(d.hold_prev_h, d.cdh_prev)[0, 1])
    return out


# ---------------------------------------------------------------- noise

def residual_noise(c: Ctx) -> pd.Series:
    """Daily measured-minus-replayed HVAC $ over the season, de-meaned (the bias cancels in A-B)."""
    rep = sim(c, c.w["cool_setpoint_f"])
    r = (measured_daily(c, *SEASON)["bill"] - daily(rep)).dropna()
    return r - r.mean()


def noise_draw(resid: np.ndarray, n: int, rng: np.random.Generator) -> np.ndarray:
    """Circular block bootstrap of the residual series."""
    out = np.empty(0)
    while len(out) < n:
        s = rng.integers(len(resid))
        out = np.r_[out, np.take(resid, range(s, s + NOISE_BLOCK_DAYS), mode="wrap")]
    return out[:n]


# ---------------------------------------------------------------- designs

def _est_blocks(y: np.ndarray, arm_b: np.ndarray, block: np.ndarray, analysis: np.ndarray,
                cov: np.ndarray) -> tuple[float, float]:
    """E1: mean of B-block means minus mean of A-block means. E2: weather-adjusted daily OLS."""
    means_a: list[float] = []
    means_b: list[float] = []
    for b in np.unique(block[analysis]):
        sel = analysis & (block == b)
        if sel.sum() < 3:  # partial trailing block
            continue
        (means_b if arm_b[sel][0] else means_a).append(y[sel].mean())
    e1 = float(np.mean(means_b) - np.mean(means_a)) if means_a and means_b else float("nan")
    x = np.column_stack([np.ones(analysis.sum()), arm_b[analysis], cov[analysis]])
    beta, *_ = np.linalg.lstsq(x, y[analysis], rcond=None)
    return e1, float(beta[1])


def block_design(ar: Arms, cov: pd.DataFrame, resid: np.ndarray, draws: int, rng: np.random.Generator,
                 block_days: int = BLOCK_DAYS, washout_days: int = WASHOUT_DAYS) -> pd.DataFrame:
    da, db = daily(ar.tr_a).to_numpy(), daily(ar.tr_b).to_numpy()
    n = len(da)
    cv = cov.reindex(daily(ar.tr_a).index)[["cdh", "solar"]].to_numpy()
    rows = []
    for phase in range(block_days):
        k = np.arange(n) + phase
        block, day_in = k // block_days, k % block_days
        analysis = day_in >= washout_days
        for first in ("A", "B"):
            arm_b = (block % 2 == 0) if first == "B" else (block % 2 == 1)
            y0 = np.where(arm_b, db, da)
            truth = float((db - da)[analysis].mean())
            for _ in range(draws):
                e1, e2 = _est_blocks(y0 + noise_draw(resid, n, rng), arm_b, block, analysis, cv)
                rows.append({"phase": phase, "first": first, "truth": truth, "e1": e1, "e2": e2})
    return pd.DataFrame(rows)


def spike_day_design(c: Ctx, ar: Arms, cov: pd.DataFrame, resid: np.ndarray, reps: int,
                     rng: np.random.Generator) -> pd.DataFrame:
    """Each day coin-flipped A/B; analysis on days Arm B would hold. Closed-loop sim per replicate.

    e3 adds the previous day's arm as a covariate (crossover-design first-order
    carryover) and reports today's-arm + previous-day-arm coefficients: the effect
    of running B continuously, which is the estimand.
    """
    days = daily(ar.tr_a).index
    n = len(days)
    spike = days.isin(ar.spike_days)
    cv = cov.reindex(days)[["cdh", "solar"]].to_numpy()
    sp_a, sp_b = ar.a_run.setpoint_f_15min, ar.b_run.setpoint_f_15min
    day_of = sp_a.index.normalize()
    truth = float((daily(ar.tr_b) - daily(ar.tr_a))[spike].mean())
    rows = []
    for _ in range(reps):
        arm_b = rng.random(n) < 0.5
        b_days = days[arm_b]
        y0 = daily(sim(c, sp_a.where(~day_of.isin(b_days), sp_b))).to_numpy()
        y = y0 + noise_draw(resid, n, rng)
        sel = spike
        e1 = float(y[sel & arm_b].mean() - y[sel & ~arm_b].mean())
        x = np.column_stack([np.ones(sel.sum()), arm_b[sel], cv[sel]])
        beta, *_ = np.linalg.lstsq(x, y[sel], rcond=None)
        prev_b = np.r_[False, arm_b[:-1]]
        sel3 = sel & (np.arange(n) > 0)
        x3 = np.column_stack([np.ones(sel3.sum()), arm_b[sel3], prev_b[sel3], cv[sel3]])
        beta3, *_ = np.linalg.lstsq(x3, y[sel3], rcond=None)
        rows.append({"truth": truth, "e1": e1, "e2": float(beta[1]), "e3": float(beta3[1] + beta3[2]),
                     "n_b": int((sel & arm_b).sum()), "n_a": int((sel & ~arm_b).sum()),
                     "noiseless_e1": float(y0[sel & arm_b].mean() - y0[sel & ~arm_b].mean())})
    return pd.DataFrame(rows)


def power_table(est: pd.Series, truth: float, scale: float, seasons: int = 1) -> dict[str, float]:
    """Season-total $ terms. ``scale`` converts the per-day estimate to a season total."""
    sd = float(est.std()) * scale / np.sqrt(seasons)
    eff = truth * scale
    z = abs(eff) / sd if sd > 0 else float("inf")
    from scipy.stats import norm
    return {"effect_usd": eff, "bias_usd": (float(est.mean()) - truth) * scale, "sd_usd": sd,
            "ci95_halfwidth_usd": 1.96 * sd, "mde80_usd": 2.80 * sd,
            "power_two_sided_05": float(norm.cdf(z - 1.96) + norm.cdf(-z - 1.96))}
