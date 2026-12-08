---
date: 2026-11-20
owner: chris
status: draft
role-label: analysis
name: thermostat-local-control
related:
  - docs/COMFORTNET_USE_CASES.md
  - docs/THERMAL_MODEL_2026-11.md
  - docs/SERVICES.md
---

# Local Thermostat Control: the ComfortBridge Plan and the Alternatives (2026-11-20)

## Purpose

Every hold the controller pushes goes through Honeywell's Total Connect Comfort
(TCC) cloud. The goal is thermostat control with no cloud in the path.

This doc gathers the research in one place, because most of it had been lost:
the May 2026 research was never saved, and the June record was deleted with
the experiment apparatus. Nothing here is decided or bought, and nothing here
changes the running system.

## Summary

- **Preferred path:** swap the furnace's control board for Goodman's
  ComfortBridge board (part PCBKF204S) and replace the CTK04 with a Venstar
  ColorTouch T7900, driven through its local REST API. The T7900 is the only
  thermostat candidate Chris likes.
- **The research behind it is from May 2026 and has not been re-checked.**
  Price, availability and several technical points need confirming before
  anything is bought. See [Open before buying](#open-before-buying).
- **The alternatives are weaker.** A public "RedLINK controller" project is a
  TCC cloud client. Writing to the CT-485 bus is possible in principle but
  ends in replacing the CTK04 anyway.

## The equipment today

| Part | Model | Behaviour |
|---|---|---|
| Furnace | Amana AMVM971005CN | Modulating gas, 35–100% firing, 100,000 BTU/h input |
| Furnace control board | reports itself on the bus as `PCBKF202` | ComfortNet (2014-era design) |
| Blower | in the furnace | Variable speed |
| AC | Amana ASXC160481BE | Two-stage: reports 50% (stage 1) or 100% (stage 2) |
| Thermostat | Amana CTK04AE | Runs the system logic over the CT-485 bus; reaches TCC by RedLINK radio |

## Preferred path: ComfortBridge board + Venstar T7900

### What the May 2026 research found

Source: Chris's research from May 2026, relayed 2026-11-20. The original
write-up was not saved. None of this was re-verified on 2026-11-20.

- The plan is a board swap, not a new furnace: replace the 2014-era ComfortNet
  control board with Goodman's newer ComfortBridge board, which runs the
  system logic on the board itself.
- The part that fits the AMVM971005CN is the **PCBKF204S**.
- The board has Bluetooth built in. It is adjusted from Goodman's CoolCloud
  app without going through the internet.
- It works with any standard 24 V thermostat. That retires the CTK04, which
  Goodman has discontinued.
- In May 2026 it cost $288–394 depending on the retailer. Stock was spotty and
  one seller listed it as obsolete. Treat those prices as stale.
- Thermostat: the Venstar ColorTouch T7900, which has a local REST API.

### How it is meant to work

Chris, 2026-11-20: all the logic the CTK04 runs today moves onto the board.
The thermostat becomes a plain controller that only makes 24 V calls, and the
board decides how to run the modulating furnace and the AC. The thermostat
does not need to be wired as two-stage.

### The June 2026 record

A change-log entry dated 2026-06-03 recorded the same hardware path. It was
written while diagnosing five hours of continuous stage-2 cooling on a mild
evening (2026-06-02), and it deferred all changes until the experiment ended
on 2026-11-16. The entry was deleted on 2026-06-21 with the experiment
apparatus (#106). The full text is still in git:

```bash
git show acb195c^:docs/EXPERIMENT_CHANGE_LOG.md
```

Its deferred improvements and open items, quoted as written:

> **Deferred improvements (Category B — post-experiment, after 2026-11-16).**
>
> - *Current system (CTK04):* enable Advanced installer mode (ISU 3010); widen
>   the cool staging differential (ISU 3030) and/or lower Cool CPH (ISU 3140) to
>   hold Stage 1 longer on mild loads; choose setpoints that land on 0.5 °C
>   buckets (72.5 / 73.4 / 74.3 / 75.2 °F) to remove the ~0.9 °F overcool; soften
>   the Arm A evening setpoint steps. (DEHUM is currently inert — no humidity
>   setpoint configured — so it has no effect unless one is set.)
> - *Planned hardware path:* replace CTK04 + ComfortNet with a Venstar ColorTouch
>   T7900 + ComfortBridge board, wired conventional 2-stage (ODS=2AC, Y1/Y2) so
>   the **thermostat owns staging** (deadband/timer/turnoff — true down-staging,
>   real-error, °F-native, deterministic), with the Venstar **local API** driving
>   setpoints (dropping Control4/TCC). Board-side CFS (1–5 / Target-Runtime
>   default 30 min) was considered and rejected in favor of thermostat-side
>   staging.

> **Open items to verify before the hardware change.** ComfortBridge "cannot
> down-stage within a call" (forum-sourced, not OEM-verified); ODS=2AC routing to
> the ASXC160481BE; furnace heat modulation preserved in conventional wiring;
> ComfortNet / CTK04 official end-of-life (unconfirmed — no dated OEM source
> found).

**Where June and November differ.** The June entry wired two cooling stages so
that the *thermostat* would choose the AC stage, and it rejected the board's
own staging. Its reason was the forum claim, never checked against the
manufacturer, that the board cannot drop back to stage 1 within a call. The
November view is that the board should own all of it. Which one to use
depends on how the board really stages, which is the second open item below.

### Open before buying

1. **Availability and price now.** One seller already listed the board as
   obsolete in May 2026.
2. **How the board chooses firing rate and AC stage from a plain call**,
   including whether it can drop back to stage 1 within a call.
3. **Fit.** PCBKF204S for this furnace comes from the May research. The
   current board's `PCBKF202` identity is the same part family, which is
   consistent but is not confirmation.
4. **Whether furnace modulation survives** under 24 V thermostat wiring, and
   how the board's outdoor-unit setting (`ODS=2AC` in the June entry) applies
   to the ASXC160481BE.
5. **The effect on the ComfortNet sniffer.** It is not known whether a
   ComfortBridge board still talks to the outdoor unit over the same bus in a
   form the sniffer decodes. If it does not, the firing-rate and CFM data in
   `hvac.comfortnet` would change or stop. The thermal model and the gas
   estimate both depend on that data.
6. **Timed holds.** The controller relies on holds that the thermostat itself
   expires (30-minute TTL), so a controller failure cannot leave a hold in
   place. Check that the T7900's local API offers an equivalent. If it does
   not, the controller has to own expiry.
7. **CTK04 / ComfortNet end-of-life.** The May research says Goodman has
   discontinued the CTK04. The June entry found no dated manufacturer source.

## Other routes examined (2026-11-20)

- **`github.com/kasikci/redlink-controller`: not local.** It logs in to
  `mytotalconnectcomfort.com` and uses the same portal endpoints this stack
  already reaches through `aiosomecomfort`. Its "local server" is a web page
  in front of those cloud calls. It also polls every 60 s, truncates setpoints
  to whole degrees, and exposes an unauthenticated config endpoint on the LAN.
- **Writing to the CT-485 bus.** The sniffer already sits on the wire the
  thermostat uses to command the furnace and AC.
  - Known (`Promithius-DR/comfortnet`, `docs/decode-map.md`): the frame
    format, checksum, addresses and node types. The thermostat's commands are
    message type `0x03`; heat demand (`0x64`) and fan demand (`0x66`) are
    decoded. The coordinator probes empty addresses `0x05`–`0x0e` every
    cycle, so the network leaves room for another device.
  - Not known: the cool and dehumidify commands, how often a demand is
    repeated, what the equipment does when the repeats stop, and the joining
    procedure in practice. The first three are in the Pi's raw captures
    (since 2026-05-05) and could be catalogued read-only.
  - The CTK04 answers every status poll with the same fixed 17-byte block. A
    thermostat that does not report its state is unlikely to accept setpoint
    commands from another device. That is an inference; it has not been
    tested.
  - The catch: the CTK04 keeps sending its own demands, so a second device
    issuing different ones would fight it. This route ends in replacing the
    CTK04 with a home-built controller, or in a bridge in the thermostat's
    data wires that rewrites demand values. It also means lifting the
    read-only rule in [COMFORTNET_USE_CASES.md](COMFORTNET_USE_CASES.md).
- **The RedLINK gateway's traffic.** Not looked at. A read-only look from the
  network side would show whether a local stand-in for the cloud is
  conceivable.
- **The RedLINK radio itself.** Proprietary 900 MHz. No public implementation
  that can command a thermostat was known to us on 2026-11-20.

## Why it matters, in numbers

The TCC dependency has been cheap so far. Jul 4 – Nov 19, 2026: 80 failed hold
pushes, all recovered by retry, for about $0.50 of lost savings over the
season ([thermal model doc, ops note](THERMAL_MODEL_2026-11.md#ops-note-thermostat-push-failures-jul-4--nov-19)).
The case for local control is independence from a cloud service and a
discontinued thermostat. It is not a cost saving.
