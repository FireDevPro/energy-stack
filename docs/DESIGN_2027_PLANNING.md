---
date: 2026-12-08
owner: chris
status: draft (planning input for the 2027 OSF pre-registration)
role-label: analysis
---

# 2027 A/B design planning: effect size, washout, power

Input for the 2027 OSF pre-registration. It checks the documented design (14-day
A/B alternating blocks, 48 h washout; see [`PROJECT.md`](PROJECT.md) and
`arm_calendar.py`) against what the 2026 season can tell us.

**There was no A/B run in 2026.** The comparison was deferred to 2027 so the
project could be set up properly. 2026 cooling data is therefore Arm B only (the
spike controller ran from 2026-07-06), plus program-only weeks before that.
Nothing here is an observed A-vs-B effect. That suits a pre-registration: the
design is planned from simulation and from single-arm data, before any
comparison data exists.

Reproduce: `python -m tools.thermal_model design` (code:
[`tools/thermal_model/design2027.py`](../tools/thermal_model/design2027.py);
full output in `.data/results/design2027.json`).

## Method

- **Both arms simulated on identical 2026 weather and prices (Jun 1 – Sep 30).**
  The tools are the 1R1C house model (τ 48 h) and the rev 4.1 controller
  emulator. On Jul 6 – Sep 30 the emulator matches the real hold log at 97%
  recall and precision.
  - Arm A = thermostat program.
  - Arm B = same program + spike controller.
  - Outcome = HVAC $ (ComEd supply + DTOD delivery).
- **Real-world noise added.** Day-to-day noise the model doesn't capture
  (occupancy, model error) comes from measured HVAC $ minus a replay of the
  actual setpoint history: SD $0.71/day, lag-1 autocorrelation 0.57. It is
  resampled in 7-day blocks.
- **Designs tested on every calendar phase and arm order.**
  - Blocks of 14, 10 or 7 days, each with a 1- or 2-day washout.
  - A daily coin flip.

  Each was run with 100–400 noise draws, using two estimators:
  - **e1:** unadjusted mean of B blocks minus mean of A blocks.
  - **e2:** weather-adjusted daily regression (arm + degree-days + solar), on
    washout-excluded days.
- **Washout checked two ways.**
  - Model: switch arms at every Monday 00:00 and compare with running the new
    arm all along.
  - Measured, Jul 6 – Sep 30: regress daily HVAC kWh on today's and previous
    days' hold hours, controlling for today's and previous days' weather.

Season totals below are for Jun 1 – Sep 30 (122 days), the window the 2026 data
covers.

## Results

### 1. The Arm A program sets the effect size

| Arm A program | A season $ | B season $ | Modelled effect | Comfort cost in B |
|---|---|---|---|---|
| **Original 4-period Arm A** (frozen 2026-05-26: 73°F 10pm–1pm, 78°F 1–7pm, 75°F 7–10pm) | $354 | $269 | **−$85 (−24%)** | 10 h above 80°F |
| Current program (drifted warmer: ~75°F, 79°F 1–7pm, ~76°F evening) | $340 | $241 | **−$99 (−29%)** | 52 h above 80°F |
| 3-period 23.0 → 25.5°C (thermal-model optimizer candidate) | $287 | $236 | **−$51 (−18%)** | 16 h above 80°F |

- **The original Arm A is the designed baseline.** It was frozen on
  2026-05-26 in `THERMOSTAT_ARM_A_SCHEDULE.md` (deleted in #106; recover it
  from git `acb195c^`).
  - Its periods follow ComEd's DTOD windows: the 1–7pm setback is exactly the
    Mid-Day Peak window, and the 73°F nights fall inside the overnight window.
  - All setpoints stay within ASHRAE 55.
- **The thermostat ran a drifted version in summer 2026**, about 2°F warmer
  outside the peak window.

- Holds happened on **114 of 122 days**; the real 2026 log had 79 of 82
  measured days. The effect is spread across the season.
- It is still lumpy: the top 5 days carry 52–62% of it and the top 10 carry
  71–79%.
- **The modelled effect is probably optimistic.** The measured data shows a
  next-day rebound that the model doesn't have (section 2): about 1.3 kWh per
  hold-hour, or roughly 370 kWh over 2026's 282 hold-hours. At morning and
  overnight prices that is about **$30–35 a season** the model doesn't
  subtract. Realistic planning effects:

  | Arm A program | Realistic effect |
  |---|---|
  | Original 4-period | −$50 to −$55 |
  | Current program | about −$65 |
  | 3-period | −$20 to −$35 |
- Choosing the Arm A program is the biggest single decision for the study.
  - With the 3-period program, Arm A is the better comfort baseline and the
    controller's marginal value is smaller.
  - The pre-registration should fix the Arm A program explicitly.

### 2. Washout: one day is what the data shows; two days is a margin

- **Model:** the temperature difference at a Monday-00:00 switch is at most
  1.06°F, and it is zero by +48 h at all 34 switches. Carryover cost reaching
  the analysis window is $0.00 against a median block effect of $1–3. The
  1R1C model has no thermal-mass node, so it can't show slow mass recharge.
  The measured check covers that gap.
- **Measured** (n = 82 days), kWh per hold-hour, with three days of weather:

  | Hold hours on | kWh per hold-hour (SE) |
  |---|---|
  | Same day | −0.96 (0.60) |
  | Previous day | **+1.32 (0.57)** |
  | Two days before | +0.30 (0.48) |

  Previous-day holds also add about +1.8 kWh to the next morning (00:00–12:00).
  Hold hours track heat (r = 0.65 with the previous day's degree-days), so
  part of this may be heat-wave persistence rather than the hold itself.
  Single-arm data can't separate the two; 2027 will.
- **Per floor, overnight (00:00–06:00), Jul 6 – Sep 30.** Controls: tonight's
  outdoor temperature plus the previous two days' degree-days and solar. Units
  are per hold-hour.

  | Measure | 1 night later (SE) | 2 nights later (SE) |
  |---|---|---|
  | Overnight HVAC kWh | **+1.63 (0.33)** | −0.41 (0.38) |
  | 2F hall °F | +0.17 (0.08) | +0.16 (0.09) |
  | 1F office °F | +0.07 (0.11) | +0.19 (0.13) |
  | Basement (`ch8`, from Jul 15) °F | −0.03 (0.09) | +0.20 (0.11) |

  - **Energy:** the AC works off stored heat during the first night and is
    back to normal by the second. A typical 2.3 h hold day costs about 3.8 kWh
    extra that night, at cheap overnight prices.
  - **Temperature:** it may linger a second night, about 0.2°F per hold-hour,
    with the basement lagging. This is near the noise floor, because
    back-to-back hold days make the two lags hard to separate.
- Reading: carryover is real. **For cost it lasts one night.** House
  temperature, especially the basement, may lag a further day. So the documented 48 h washout is adequate, and two weeks are not
  needed *for washout*.

### 3. Power and precision (season totals, weather-adjusted e2, one season)

| Design | Original 4-period: CI ± / power | Current: CI ± / power | 3-period: CI ± / power |
|---|---|---|---|
| 14-day blocks, 2-day washout (**documented plan**) | $88 / 47% | $88 / 59% | $75 / 26% |
| 10-day blocks, 2-day washout | $70 / 67% | $84 / 63% | $67 / 32% |
| 7-day blocks, 2-day washout | $75 / 61% | $79 / 69% | $68 / 31% |
| 7-day blocks, 1-day washout | $65 / 73% | $65 / 84% | $59 / 40% |
| Daily coin flip, carryover-adjusted | — | $98 / 51% | $82 / 23% |

Power = chance of a two-sided p < 0.05 at the modelled effect ($85, $99 or
$51). Simulation noise is about ±$5 on the CI widths, so treat neighbouring
rows that differ by less than that as equal.
The realistic effects are smaller (section 1), so treat these as upper bounds.

- **Two seasons** (2027 + 2028) roughly halve the variance:
  - current program: 87% (14d/2d) to 98% (7d/1d);
  - 3-period program: 48% to 70%.
- **The weather-adjusted estimator matters more than block length.**
  Unadjusted block means (e1) need about twice the CI width: ±$143 against
  ±$87 for 14-day blocks with the current program. The covariates must be
  fixed in the pre-registration.
- **Shorter blocks help** because weather is autocorrelated over days. More,
  shorter blocks give more independent A/B contrasts.
- **The daily coin flip only looks good until carryover is handled.**
  - Unadjusted, it overstates savings by $15 in the model alone, and real
    rebound (section 2) would add more.
  - Adjusting with the previous day's arm (the standard crossover fix)
    removes the bias, but its CI is then the widest of all.
  - It also switches the controller 60 times a season.

## Decisions so far (2026-12-08)

| Item | Decision |
|---|---|
| Structure | 2027 primary experiment (reported) + 2028 follow-up (reported with the cross-year comparison). Both OSF-registered; 2028 declared in the 2027 registration |
| Comparator | Designed original 4-period schedule (see below); typical home = model-based secondary |
| Blocks | **7-day**, switch Mon 00:00 CT; exclude day 1 (cost/energy) or days 1–2 (temperature/comfort); 2-day sensitivity for all |
| Arm B release / rebound | No change unless the model shows a clear gain before the freeze |
| Control path | TCC cloud through 2028; local control after the follow-up |
| Capacity protection | **Decided 2026-12-08:** shared protocol in **both** arms on flagged days (ComEd-zone forecast ≥ 19 GW the day before, weekdays), flag days kept in the primary analysis and also reported separately. Built 2026-12-08 (controller rev 5, `capacity_protocol.mode: log_only`); the flag rule replays the 2026 forecasts to the same 13 days. Switch to `active` before arm 1 |
| Thermostat control sensing | Proposed: average two RedLINK sensors (C7189R1004): the existing 2F primary bedroom (door closed) + a new one in the 1F kitchen hallway (open to the living room, tees to the foyer). Install this winter so the model can be refit and Arm A setpoints checked before the freeze; frozen through 2028. The CTK04 install guide (Honeywell 69-2688, Rev. 10-15) confirms up to 6 wireless sensors and that "if multiple sensors are used, the thermostat will respond to an average". Add via MENU > INSTALLER OPTIONS > (date code) > WIRELESS DEVICE MANAGER > ADD DEVICE. The guide doesn't say whether the thermostat's own built-in sensor joins the average, or what the display shows: check on the device after pairing |
| Sensors to add before arm 1 | WH31 beside each RedLINK sensor (control-temperature proxy at 0.18°F resolution), attic and supply-air probes (WN34-type; ingest change needed), second CT set under investigation. The office (desk) is already covered by the gateway |

## Capacity protection as a shared protocol (decided 2026-12-08)

The capacity charge is set by ~10 hours a year, which fall wherever the calendar
puts them, so the A/B design can't test it. Running it in both arms keeps it out
of the comparison. Excluding the flag days instead would remove **58% of the
controller's effect** (13 days carry $49 of $85) and halve the z-score
(2.63 → 1.31).

Simulated on 2026 with the original Arm A. Protocol on flagged weekdays:
72.5°F 3am–1pm, program 1–3pm, 79.7°F (26.5°C) 3–6pm, then the program.

| | Season $ | HVAC kW in the 10 capacity hours | h > 80°F |
|---|---|---|---|
| A | $354 | 0.09 | 0 |
| B | $269 | 0.39 | 10 |
| A + protocol | $341 | 0.00 | 0 |
| B + protocol | $268 | 0.00 | 11 |

- **A/B with the protocol in both arms:** effect −$73, 95% CI ±$55, z 2.59.
  Without it: −$85, ±$63, z 2.66.
- **The controller can push cooling into capacity hours.** It does so when
  released holds recover at 4–5pm. The protocol prevents that.
- **Value:** about $116 a year per kW removed from the capacity hours (billing
  factors, loss factor 1.05). The model under-predicts hot-afternoon load by
  ~30%, so the real kW and value are likely higher than shown.

## Thermostat drift in 2026 (found 2026-12-08)

The thermostat's own log (`hvac.thermostat`) shows how far the house left the
frozen Arm A settings:

| From | What | Frozen value |
|---|---|---|
| 2026-06 | Display switched to °C (0.5° steps). June–July program = 23.0 / 25.5 / 24.0°C, i.e. Arm A rounded | 73 / 78 / 75°F |
| 2026-07-17 | Fan mode **On** (continuous blower) | Follow Schedule (Auto, Circulate 1–7pm) |
| 2026-07-31 | Program 24.0 / 26.0 / 24.5°C (about +1°F) | 73 / 78 / 75°F |
| 2026-11-18 7pm | Permanent hold, heat 24.0°C, cool 29.5°C (winter) | — |

Before the freeze: reprogram the schedule, return the fan to Follow Schedule
(or decide on purpose that continuous fan is part of the design, which adds
blower energy and re-evaporates coil moisture), and clear the Permanent hold.
The notifier's frozen-program check alerts on all four kinds of drift once
armed (`PROGRAM_CHECK_FROM`).

## Continuous fan: what 2026 shows (2026-12-08)

Rationale (Chris): the basement runs ~3°F cooler, and a floor-level basement
return feeds the trunk just before the filter, so a continuously running blower
should carry that cooler air upstairs while the compressor is idle.

Data: 15-min, Jun 1 – Sep 30, compressor off for at least the past hour.
Fan Auto/Circulate before 2026-07-17, On from 2026-07-21.

| | Result |
|---|---|
| Blower at fan-only | 25% speed, ~550 CFM, ~67 W (26 W standby). About 1 kWh/day extra, ~$10–15/season |
| 2F minus 1F | −1.0°F with the fan On vs 0.0°F before; hour- and weather-adjusted −0.9°F (SE 0.17) |
| Within the pre-period (Circulate, 1–7pm) | fan-running intervals were *not* more mixed (−0.2 vs −1.0°F, on hotter days) |
| Above grade minus basement | 4.2°F with the fan On (Jul 21 – Aug 3) vs 5.7°F on the four fan-Auto days with basement data (n = 37, different weather) |
| Return air (Haven) | 77.0°F, warmer than both floors (75.6°F) and the basement (71.8°F) |

Reading:
- The direction fits the idea (upstairs cooler, basement gap smaller), but
  the fan change coincided with the program change (07-31), later-summer sun
  and weather, and the within-period contrast disagrees. 2026 can't separate
  them, and AC energy can't be attributed to the fan at all.
- The Haven return reading being warmest of all is either sensor placement or
  offset, or a sign the mixed return isn't cool. It can't be used to infer
  how much basement air the return carries.
- **The planned supply-air probe answers it directly.** With the compressor
  off, cooling delivered = 1.08 × 550 CFM × (room − supply) BTU/h. Each 1°F
  is ~590 BTU/h, worth ~50 W of compressor power at a typical EER of 12,
  against ~41 W of extra blower. So the fan pays for itself only if supply
  air runs ≳1°F below the rooms it reaches, before counting latent effects
  (a fan running after the compressor stops can re-evaporate coil water).

Proposal: a fan test in May 2027, before arm 1, with the new sensors in place.
Alternate fan On / Follow Schedule in 2–3-day blocks for about three weeks;
measure supply-minus-room temperature, 2F−1F, the basement gap, indoor dew
point, and weather-adjusted AC runtime. Freeze the winner in **both** arms.
A shared fan setting doesn't bias the A/B; it only has to be identical in
both arms and in 2028.

## Comparator decision (2026-12-08)

**Arm A is a well-designed schedule, not a "typical home".** The study is
meant for an OSF-registered research audience, not only the ComEd
Hourly Pricing community. So the comparison is set up to survive the main
criticism of residential smart-control studies: inflated savings against weak
baselines.

- **Primary (experimental):** the designed original 4-period schedule (ASHRAE
  55, EPA guidance, ComEd DTOD windows) against the same schedule plus the
  spike controller. The estimand is what price awareness adds on top of good
  practice.
- **Secondary (model-based, pre-registered):** a typical-home baseline with
  and without the controller. "Typical" must be anchored to a documented
  default: the thermostat's factory program, ENERGY STAR / DOE guidance or
  EIA RECS setpoints. It is reported as modelled and calibrated against the
  2027 A/B result. The model's pre-registered prediction of the A/B effect is
  the check on whether its typical-home numbers can be trusted.

What the model suggests for the typical-home case (Jun – Sep 2026):

| Setup | Cost | With controller | Controller effect |
|---|---|---|---|
| Constant 72–76°F, no schedule | $534–689 | $363–482 | −$171 to −$207 (30–32%) |
| Designed schedule | $354 | $269 | −$85 (24%) |

The controller saves a similar *share* either way. Most of the extra dollars in
a typical home come from the schedule itself, which needs no controller.

## Recommendations for the pre-registration

1. **Arm A program:** decide first, because it halves or doubles the expected
   effect. Then freeze the program and the controller config.
   - **Decided 2026-12-08: the original 4-period schedule** (see the
     comparator decision above).
   - **The thermostat must be reprogrammed back to it before the freeze**,
     because it currently runs the drifted version.
2. **Block length: 7-day blocks** switching Monday 00:00 CT. Primary analysis
   excludes **1 washout day** for cost and energy outcomes, and **2** for
   temperature and comfort outcomes, given the basement and second-night signal.
   A pre-registered sensitivity analysis excludes 2 days for every outcome. The data supports a 1-day washout, and the 2-day version guards against
   carryover too small to detect. The CI is about 25% tighter than 14-day
   blocks.
   - Keeping 14-day blocks is defensible, but it costs precision and buys
     nothing on washout.
3. **Primary estimator: weather-adjusted daily regression** (arm + degree-days
   above 65°F + daily solar), with the covariates and their sources fixed in
   advance, CIs from a block bootstrap, and unadjusted block means reported as
   secondary.
4. **Frame it as estimation, not a pass/fail test.** This was already the
   archived design's stance. Expected one-season 95% CI: about ±$60–90 for the
   current program, ±$55–75 for the 3-period.
5. **Two-year structure (decided 2026-12-08):** 2027 is the primary
   experiment, reported on its own. 2028 is a follow-up, reported together
   with the comparison between the two years.
   - **The 2027 registration declares the 2028 follow-up and the pooled
     two-year analysis now.** The pooled estimate (about ±$47–67 with the
     current program, from the tables above) and the year-to-year comparison
     are then planned, not post hoc.
   - **2028 gets its own OSF registration before its first arm.** Anything
     learned in 2027 is stated there as a change.
   - **Keep the Arm A program, controller config, block design and estimator
     identical across both years**, so the years can be compared. A change
     between years would confound the replication with the change.
   - A 2027 CI that crosses zero would not end the study. It is the first of
     two planned estimates.
6. **Calendar:** first arm Mon 2027-05-31.
   - Jun – Sep holds about 17–18 weekly blocks.
   - Running into October adds little, since the controller rarely acts.

## Caveats

- **One season.** Weather, price spikes and hold frequency are 2026's. 2026
  had holds almost every day; a calmer price year means a smaller effect and
  less power.
- **Model.** 1R1C, with the $ replay running ~8% low (see
  [`THERMAL_MODEL_2026-11.md`](THERMAL_MODEL_2026-11.md)). The rebound
  isn't modelled, so the effect is optimistic.
- **Measured carryover** is observational (single arm) and partly confounded
  with heat persistence.
- **Scope.** The emulator assumes every push succeeds and every price is fresh.
  Manual holds aren't modelled. Capacity (5CP/PLC) dollars aren't included;
  they are a separate outcome.
