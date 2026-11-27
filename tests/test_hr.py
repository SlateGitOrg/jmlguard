from datetime import date

import pytest

from jmlguard.hr import (
    HRFormatError,
    HRValidationError,
    SnapshotStore,
    dump_hr_csv,
    load_hr,
    parse_hr_csv,
    validate_employees,
)

HEADER = (
    "employee_id,email,given_name,family_name,department,title,location,manager_id,status,"
    "start_date,end_date\n"
)


def row(eid, email=None, manager="", status="active", start="2024-01-02", end=""):
    email = email or f"{eid.lower()}@example.test"
    return f"{eid},{email},A,B,Data,Analyst,London,{manager},{status},{start},{end}\n"


def test_parses_a_valid_export():
    text = HEADER + row("E1") + row("E2", manager="E1")
    employees = load_hr(text)
    assert [e.employee_id for e in employees] == ["E1", "E2"]
    assert employees[1].manager_id == "E1"
    assert employees[0].manager_id is None
    assert employees[0].start_date == date(2024, 1, 2)


def test_roundtrips_through_dump():
    text = HEADER + row("E1") + row("E2", manager="E1", status="terminated", end="2026-03-01")
    assert dump_hr_csv(parse_hr_csv(text)) == text


def test_duplicate_ids_and_emails_are_reported():
    text = HEADER + row("E1", "x@example.test") + row("E1", "y@example.test")
    text += row("E3", "X@example.test")
    issues = validate_employees(parse_hr_csv(text))
    assert any("duplicate employee_id E1" in i for i in issues)
    assert any("duplicate email x@example.test" in i for i in issues)


def test_unknown_manager_is_rejected():
    with pytest.raises(HRValidationError) as err:
        load_hr(HEADER + row("E1", manager="E9"))
    assert err.value.issues == ["E1: unknown manager E9"]


def test_manager_cycle_is_reported_once():
    text = HEADER + row("E1", manager="E3") + row("E2", manager="E1") + row("E3", manager="E2")
    issues = validate_employees(parse_hr_csv(text))
    assert len(issues) == 1
    assert issues[0].startswith("manager cycle: ")
    assert {"E1", "E2", "E3"} == set(issues[0].removeprefix("manager cycle: ").split(" -> "))


def test_self_manager_is_a_cycle():
    issues = validate_employees(parse_hr_csv(HEADER + row("E1", manager="E1")))
    assert issues == ["manager cycle: E1 -> E1"]


def test_terminated_needs_an_end_date_and_dates_must_order():
    text = HEADER + row("E1", status="terminated") + row("E2", end="2023-01-01")
    issues = validate_employees(parse_hr_csv(text))
    assert "E1: terminated without end_date" in issues
    assert "E2: end_date before start_date" in issues


def test_format_errors():
    with pytest.raises(HRFormatError, match="missing columns: end_date"):
        parse_hr_csv(HEADER.replace(",end_date", "") + "E1,a@b,A,B,D,T,L,,active,2024-01-01\n")
    with pytest.raises(HRFormatError, match="not an ISO date"):
        parse_hr_csv(HEADER + row("E1", start="02/01/2024"))
    with pytest.raises(HRFormatError, match="status"):
        parse_hr_csv(HEADER + row("E1", status="gone"))


def test_snapshot_store_keeps_the_latest_baseline(world):
    store = SnapshotStore()
    assert store.latest() is None
    first = store.accept(world.yesterday, world.yesterday_hr)
    assert first.row_count == 450
    store.accept(world.as_of, world.today_hr)
    latest = store.latest()
    assert latest.as_of == world.as_of and latest.row_count == 455
    assert "E0259" in store.employee_ids(world.yesterday)
    assert "E0259" not in store.employee_ids(world.as_of)
    # Same rows, same digest regardless of order.
    again = store.accept(world.yesterday, list(reversed(world.yesterday_hr)))
    assert again.digest == first.digest
    store.close()
