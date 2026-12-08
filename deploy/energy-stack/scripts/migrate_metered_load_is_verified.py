"""One-off migration: move ``is_verified`` on ``pjm.metered_load`` from tag to field.

Background (2026-12-08). ``pjm-dm2-poller`` used to write ``is_verified`` as a
tag. Tags are part of the series key, so when PJM re-served an hour with a
different verification flag the old row stayed in a parallel series instead of
being replaced. PJM briefly served "verified" ``zone=RTO`` rows of 2.9-39.7 GW
on 19 days between June and October 2026. Those 448 rows were deleted by hand
on 2026-12-08, after a full backup to ``~/backups/pjm_metered_load_2026-12-08.csv.gz``
on pi-lab. The poller now writes ``is_verified`` as a bool field.

This script handles the rest of the tagged history (2026 only; the 2021-2025
history from ``backfill_pjm.py`` never had the tag):

1. Read every ``pjm.metered_load`` ``mw`` row that still has an ``is_verified`` tag.
2. Skip hours the new-schema series already holds. Those were re-fetched by
   the fixed poller after deploy and are fresher.
3. Write the rest in the new schema: tags ``zone``/``load_area``; fields
   ``mw`` and ``is_verified`` (bool).
4. ``--delete-tagged``: delete the tagged series. Run it only after step 3 has
   been verified.

Run AFTER the fixed poller is deployed, or the old poller keeps writing
tagged rows. Dry run by default.

Usage:
    python migrate_metered_load_is_verified.py                  # report only
    python migrate_metered_load_is_verified.py --write          # copy to new schema
    python migrate_metered_load_is_verified.py --delete-tagged  # then drop tagged series

Environment (matches parse_comed_bill.py):
    INFLUX_URL    (default http://localhost:8086)
    INFLUX_TOKEN  (required)
    INFLUX_ORG    (default depaola-home)
    INFLUX_BUCKET (default energy)
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass
from datetime import datetime

MEASUREMENT = "pjm.metered_load"
START = "2026-01-01T00:00:00Z"


@dataclass(frozen=True)
class Row:
    time: datetime
    zone: str
    load_area: str
    mw: float
    is_verified: bool


def plan(tagged: list[Row], new_schema_keys: set[tuple[str, str, datetime]]) -> list[Row]:
    """Tagged rows that still need copying: one per (zone, load_area, time),
    skipping keys the new-schema series already has. If both a verified and an
    unverified tagged row exist for one hour, the verified one wins."""
    best: dict[tuple[str, str, datetime], Row] = {}
    for r in tagged:
        key = (r.zone, r.load_area, r.time)
        if key in new_schema_keys:
            continue
        if key not in best or (r.is_verified and not best[key].is_verified):
            best[key] = r
    return sorted(best.values(), key=lambda r: (r.zone, r.time))


def _read(query_api, bucket: str, tagged: bool) -> list[Row]:
    cond = "exists r.is_verified" if tagged else "not exists r.is_verified"
    flux = f'''from(bucket: "{bucket}") |> range(start: {START})
  |> filter(fn: (r) => r._measurement == "{MEASUREMENT}" and r._field == "mw" and {cond})'''
    rows = []
    for table in query_api.query(flux):
        for rec in table.records:
            v = rec.values
            rows.append(Row(rec.get_time(), v.get("zone", ""), v.get("load_area", ""),
                            float(rec.get_value()), v.get("is_verified") == "true"))
    return rows


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--write", action="store_true", help="copy tagged rows into the new schema")
    ap.add_argument("--delete-tagged", action="store_true", help="delete the tagged series (after --write)")
    args = ap.parse_args(argv)

    from influxdb_client import InfluxDBClient, Point, WritePrecision  # type: ignore[attr-defined]
    from influxdb_client.client.write_api import SYNCHRONOUS

    url = os.environ.get("INFLUX_URL", "http://localhost:8086")
    token = os.environ.get("INFLUX_TOKEN")
    org = os.environ.get("INFLUX_ORG", "depaola-home")
    bucket = os.environ.get("INFLUX_BUCKET", "energy")
    if not token:
        print("INFLUX_TOKEN is required", file=sys.stderr)
        return 2

    with InfluxDBClient(url=url, token=token, org=org, timeout=120_000) as client:
        q = client.query_api()
        tagged = _read(q, bucket, tagged=True)
        new_keys = {(r.zone, r.load_area, r.time) for r in _read(q, bucket, tagged=False)}
        todo = plan(tagged, new_keys)
        by_zone: dict[str, int] = {}
        for r in todo:
            by_zone[r.zone] = by_zone.get(r.zone, 0) + 1
        print(f"tagged rows: {len(tagged)}; new-schema rows since {START}: {len(new_keys)}; "
              f"to copy: {len(todo)} {by_zone}")

        if args.write and todo:
            points = [
                Point(MEASUREMENT).tag("zone", r.zone).tag("load_area", r.load_area)
                .field("mw", r.mw).field("is_verified", r.is_verified).time(r.time, WritePrecision.S)
                for r in todo
            ]
            w = client.write_api(write_options=SYNCHRONOUS)
            for i in range(0, len(points), 5000):
                w.write(bucket=bucket, org=org, record=points[i:i + 5000])
            print(f"wrote {len(points)} points")

        if args.delete_tagged:
            remaining = plan(_read(q, bucket, tagged=True),
                             {(r.zone, r.load_area, r.time) for r in _read(q, bucket, tagged=False)})
            if remaining:
                print(f"refusing to delete: {len(remaining)} tagged hours have no new-schema copy "
                      f"(run --write first)", file=sys.stderr)
                return 1
            d = client.delete_api()
            for flag in ("true", "false"):
                d.delete(START, "2100-01-01T00:00:00Z",
                         f'_measurement="{MEASUREMENT}" AND is_verified="{flag}"', bucket=bucket, org=org)
            print("deleted tagged series")
    return 0


if __name__ == "__main__":
    sys.exit(main())
