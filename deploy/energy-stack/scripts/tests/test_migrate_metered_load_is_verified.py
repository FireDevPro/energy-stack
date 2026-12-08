"""Tests for the one-off is_verified tag -> field migration plan."""
from __future__ import annotations

from datetime import datetime, timezone

from migrate_metered_load_is_verified import Row, plan


def _t(h: int) -> datetime:
    return datetime(2026, 7, 1, h, tzinfo=timezone.utc)


def test_plan_copies_rows_missing_from_new_schema():
    tagged = [Row(_t(1), "CE", "CE", 15000.0, True), Row(_t(2), "CE", "CE", 15100.0, True)]
    assert plan(tagged, set()) == tagged


def test_plan_skips_hours_the_fixed_poller_already_wrote():
    tagged = [Row(_t(1), "RTO", "RTO", 120000.0, False), Row(_t(2), "RTO", "RTO", 121000.0, False)]
    out = plan(tagged, {("RTO", "RTO", _t(1))})
    assert out == [tagged[1]]


def test_plan_prefers_verified_when_both_flags_exist_for_an_hour():
    unverified = Row(_t(1), "CE", "CE", 15000.0, False)
    verified = Row(_t(1), "CE", "CE", 15050.0, True)
    assert plan([unverified, verified], set()) == [verified]
    assert plan([verified, unverified], set()) == [verified]


def test_plan_keeps_zones_apart():
    rows = [Row(_t(1), "CE", "CE", 15000.0, True), Row(_t(1), "RTO", "RTO", 120000.0, False)]
    assert len(plan(rows, set())) == 2
