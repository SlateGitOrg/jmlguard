from datetime import UTC, date, datetime

import pytest
from helpers import apply_prepared, plan_today

from jmlguard.apply import AuditLog, BreakerTripped
from jmlguard.hr import dump_hr_csv
from jmlguard.plan import Kind
from jmlguard.sla import LATE, OK, OVERDUE, PENDING, build_sla_report, business_days_between
from jmlguard.synth import truncate_export

HOLIDAYS = frozenset({date(2026, 11, 26)})


def test_friday_to_monday_is_one_business_day():
    assert business_days_between(date(2026, 11, 20), date(2026, 11, 23)) == 1


def test_a_holiday_does_not_count():
    # Wednesday 25th to Friday 27th, with Thursday 26th a holiday: only Friday counts.
    assert business_days_between(date(2026, 11, 25), date(2026, 11, 27), HOLIDAYS) == 1
    assert business_days_between(date(2026, 11, 25), date(2026, 11, 27)) == 2


def test_same_day_is_zero_and_backwards_is_zero():
    assert business_days_between(date(2026, 11, 23), date(2026, 11, 23)) == 0
    assert business_days_between(date(2026, 11, 24), date(2026, 11, 23)) == 0
    assert business_days_between(date(2026, 11, 21), date(2026, 11, 22)) == 0  # a weekend


def record(employee, effective, ts, status="applied"):
    return {
        "kind": "DEACTIVATE",
        "externalId": employee,
        "effectiveDate": effective,
        "ts": ts,
        "status": status,
    }


NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def report(records, holidays=HOLIDAYS):
    return build_sla_report(records, holidays=holidays, max_business_days=1, now=NOW)


def test_report_flags_the_late_deactivation_and_passes_the_others():
    rows = report(
        [
            record("E1", "2026-11-20", "2026-11-23T02:00:00+00:00"),
            record("E2", "2026-11-25", "2026-11-27T02:00:00+00:00"),
            record("E3", "2026-11-16", "2026-11-20T02:00:00+00:00"),
        ]
    )
    by_id = {r.employee_id: r for r in rows}
    assert (by_id["E1"].business_days, by_id["E1"].status) == (1, OK)
    assert (by_id["E2"].business_days, by_id["E2"].status) == (1, OK)
    assert (by_id["E3"].business_days, by_id["E3"].status) == (4, LATE)
    assert [r.employee_id for r in rows] == ["E3", "E1", "E2"]  # sorted by effective date


def test_a_planned_but_unapplied_deactivation_is_pending_then_overdue():
    rows = report(
        [
            record("E1", "2026-11-30", "t", status="failed"),
            record("E2", "2026-11-24", "t", status="failed"),
        ]
    )
    by_id = {r.employee_id: r for r in rows}
    assert by_id["E1"].status == PENDING and by_id["E1"].deactivated is None
    assert by_id["E2"].status == OVERDUE and by_id["E2"].business_days == 4


def test_a_failed_attempt_followed_by_a_success_is_measured_on_the_success():
    rows = report(
        [
            record("E1", "2026-11-20", "2026-11-23T02:00:00+00:00", status="failed"),
            record("E1", "2026-11-20", "2026-11-24T02:00:00+00:00"),
        ]
    )
    assert len(rows) == 1
    assert rows[0].deactivated == date(2026, 11, 24)
    assert rows[0].status == LATE


def test_other_audit_records_are_ignored():
    assert report([{"kind": "RENAME", "externalId": "E1", "status": "applied", "ts": "t"}]) == []


def test_report_from_a_real_apply_flags_the_planted_late_leaver(env):
    audit = AuditLog()
    apply_prepared(env, plan_today(env), audit)
    rows = build_sla_report(
        audit.records,
        holidays=env.mapping.sla.holidays,
        max_business_days=env.mapping.sla.max_business_days,
        now=datetime(2026, 11, 23, 12, 0, tzinfo=UTC),
    )
    assert len(rows) == 8
    late = [r for r in rows if r.status == LATE]
    assert [(r.employee_id, r.business_days) for r in late] == [("E0164", 3)]
    assert sum(r.status == OK for r in rows) == 7


def planned(*leavers, ts="2026-11-23T02:00:00+00:00"):
    return {
        "event": "leavers_planned",
        "ts": ts,
        "leavers": [{"externalId": e, "effectiveDate": d} for e, d in leavers],
    }


def test_a_leaver_planned_but_never_attempted_is_pending_or_overdue():
    # No DEACTIVATE record at all: the apply aborted earlier or a breaker refused the plan.
    rows = report([planned(("E1", "2026-11-30"), ("E2", "2026-11-24"))])
    by_id = {r.employee_id: r for r in rows}
    assert by_id["E1"].status == PENDING and by_id["E1"].deactivated is None
    assert by_id["E2"].status == OVERDUE and by_id["E2"].business_days == 4


def test_a_later_applied_deactivation_replaces_the_planned_entry():
    rows = report(
        [
            planned(("E1", "2026-11-20")),
            record("E1", "2026-11-20", "2026-11-24T02:00:00+00:00"),
        ]
    )
    assert [(r.employee_id, r.status, r.deactivated) for r in rows] == [
        ("E1", LATE, date(2026, 11, 24))
    ]


def test_a_leaver_found_already_deactivated_is_reported_not_dropped():
    skipped = record("E1", "2026-11-20", "2026-11-23T02:00:00+00:00", status="skipped")
    skipped["reason"] = "already_current"
    rows = report([planned(("E1", "2026-11-20")), skipped])
    assert [(r.employee_id, r.status, r.deactivated) for r in rows] == [
        ("E1", OK, date(2026, 11, 23))
    ]


def test_a_rehire_withdraws_a_leaver_who_was_never_deactivated():
    rehired = {"kind": "REACTIVATE", "externalId": "E1", "status": "applied", "ts": "t"}
    assert report([planned(("E1", "2026-11-20")), rehired]) == []


def test_a_breaker_refused_apply_leaves_its_leavers_on_the_report(env):
    audit = AuditLog()
    prepared = plan_today(env, truncate_export(dump_hr_csv(env.world.today_hr), 212))
    with pytest.raises(BreakerTripped):
        apply_prepared(env, prepared, audit)
    rows = report(audit.records)
    assert len(rows) == len(prepared.plan.of_kind(Kind.DEACTIVATE)) > 0
    assert all(r.deactivated is None for r in rows)
