from dataclasses import replace
from datetime import date

import pytest
from helpers import RUN_AT, apply_prepared, plan_today

from jmlguard.apply import AuditLog, BreakerTripped
from jmlguard.desired import GuardLimits
from jmlguard.guards import Breaker, evaluate
from jmlguard.hr import SnapshotInfo, dump_hr_csv
from jmlguard.plan import Action, Kind, Plan
from jmlguard.synth import truncate_export


def synthetic_plan(actions, active=100):
    return Plan(tuple(actions), date(2026, 11, 23), active)


def deactivations(n):
    return [Action(Kind.DEACTIVATE, f"E{i}", f"u{i}") for i in range(n)]


def test_a_normal_day_trips_nothing(env):
    assert plan_today(env).trips == []


def test_truncated_export_trips_row_drop_and_mass_deactivation_and_sends_no_writes(env):
    csv = truncate_export(dump_hr_csv(env.world.today_hr), 212)
    prepared = plan_today(env, csv)
    assert {t.breaker for t in prepared.trips} == {
        Breaker.ROW_DROP,
        Breaker.MASS_DEACTIVATION,
    }
    audit = AuditLog()
    with pytest.raises(BreakerTripped):
        apply_prepared(env, prepared, audit)
    methods = {r.method for r in env.fake.log}
    assert methods <= {"GET"}
    assert not [r for r in env.fake.log if r.method in ("POST", "PUT", "PATCH")]
    assert env.fake.write_count == 0
    assert [r.get("event") for r in audit.records] == ["leavers_planned"]  # no write records
    assert env.store.latest().as_of == env.world.yesterday  # the bad export is not a baseline


def test_accept_risk_applies_and_writes_the_reason_to_the_audit_log(env):
    csv = truncate_export(dump_hr_csv(env.world.today_hr), 212)
    prepared = plan_today(env, csv)
    audit = AuditLog()
    result = apply_prepared(env, prepared, audit, accept_risk="HR confirmed")
    assert result.applied > 0
    accepted = [r for r in audit.records if r.get("event") == "risk_accepted"]
    assert len(accepted) == 1
    assert accepted[0]["reason"] == "HR confirmed"
    assert {b["breaker"] for b in accepted[0]["breakers"]} == {"ROW_DROP", "MASS_DEACTIVATION"}
    assert audit.records[0] is accepted[0]  # recorded before the first write
    assert env.fake.write_count > 0


def test_truncation_message_names_the_numbers(env):
    prepared = plan_today(env, truncate_export(dump_hr_csv(env.world.today_hr), 212))
    messages = {t.breaker: t.message for t in prepared.trips}
    assert "212 rows" in messages[Breaker.ROW_DROP]
    assert "450 rows" in messages[Breaker.ROW_DROP]
    assert "limit is 13.1" in messages[Breaker.MASS_DEACTIVATION]
    kept = {e.employee_id for e in env.world.today_hr[:212]}
    yesterday = {e.employee_id for e in env.world.yesterday_hr}
    assert prepared.missing_vs_previous == len(yesterday - kept)


@pytest.mark.parametrize(
    "n, trips",
    [(5, False), (6, True)],
)
def test_mass_deactivation_floor_is_five_for_small_directories(n, trips):
    got = evaluate(
        synthetic_plan(deactivations(n), active=40),
        export_rows=40,
        previous=None,
        limits=GuardLimits(),
    )
    assert bool(got) is trips


def test_mass_deactivation_scales_to_three_percent_of_active_users():
    limits = GuardLimits()
    at_limit = evaluate(
        synthetic_plan(deactivations(30), 1000), export_rows=1, previous=None, limits=limits
    )
    over = evaluate(
        synthetic_plan(deactivations(31), 1000), export_rows=1, previous=None, limits=limits
    )
    assert at_limit == []
    assert [t.breaker for t in over] == [Breaker.MASS_DEACTIVATION]


def test_row_drop_is_ten_percent_against_the_last_snapshot():
    previous = SnapshotInfo(date(2026, 11, 22), 100, "x")
    empty = synthetic_plan([])
    limits = GuardLimits()
    assert evaluate(empty, export_rows=90, previous=previous, limits=limits) == []
    tripped = evaluate(empty, export_rows=89, previous=previous, limits=limits)
    assert [t.breaker for t in tripped] == [Breaker.ROW_DROP]
    assert evaluate(empty, export_rows=10, previous=None, limits=limits) == []
    assert evaluate(empty, export_rows=200, previous=previous, limits=limits) == []


def test_one_attribute_changing_on_over_twenty_percent_of_users_trips():
    def moves(n):
        return [
            Action(Kind.UPDATE, f"E{i}", f"u{i}", changes=(("location", "London", "Berlin"),))
            for i in range(n)
        ]

    limits = GuardLimits()
    assert evaluate(synthetic_plan(moves(20)), export_rows=1, previous=None, limits=limits) == []
    tripped = evaluate(synthetic_plan(moves(21)), export_rows=1, previous=None, limits=limits)
    assert [t.breaker for t in tripped] == [Breaker.MASS_ATTRIBUTE_CHANGE]
    assert "location changes on 21 users" in tripped[0].message


def test_mass_attribute_change_is_caught_on_the_real_directory(env):
    rows = [replace(e, location="Berlin") for e in env.world.today_hr]
    prepared = plan_today(env, dump_hr_csv(rows))
    assert Breaker.MASS_ATTRIBUTE_CHANGE in {t.breaker for t in prepared.trips}


def test_limits_come_from_the_mapping():
    strict = GuardLimits(mass_deactivation_min=1, mass_deactivation_pct=0)
    got = evaluate(synthetic_plan(deactivations(2)), export_rows=1, previous=None, limits=strict)
    assert [t.breaker for t in got] == [Breaker.MASS_DEACTIVATION]


def test_audit_time_is_the_injected_clock(env):
    audit = AuditLog()
    apply_prepared(env, plan_today(env), audit)
    assert {r["ts"] for r in audit.records} == {RUN_AT.isoformat()}
