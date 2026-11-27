"""Leaver SLA report: how long after the termination date did the account get deactivated."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

OK = "OK"
LATE = "LATE"
PENDING = "PENDING"
OVERDUE = "OVERDUE"


def is_business_day(day: date, holidays: frozenset[date]) -> bool:
    return day.weekday() < 5 and day not in holidays


def business_days_between(start: date, end: date, holidays: frozenset[date] = frozenset()) -> int:
    """Business days in (start, end]: the days after `start` up to and including `end`."""
    count = 0
    day = start + timedelta(days=1)
    while day <= end:
        if is_business_day(day, holidays):
            count += 1
        day += timedelta(days=1)
    return count


@dataclass(frozen=True, slots=True)
class SlaRow:
    employee_id: str
    effective: date
    deactivated: date | None
    business_days: int
    status: str


def _day(ts: str) -> date:
    stamp = datetime.fromisoformat(ts)
    return stamp.date()  # the audit log is written in UTC; the date is taken as recorded


def build_sla_report(
    records: Iterable[dict[str, Any]],
    *,
    holidays: frozenset[date],
    max_business_days: int,
    now: datetime,
) -> list[SlaRow]:
    """One row per leaver the audit log knows about, sorted by effective date then employee id.

    A leaver is known from a `leavers_planned` event (written at the start of every apply, also a
    refused or aborted one) or from any DEACTIVATE record. A deactivation that was applied is OK
    or LATE. One found already done when jmlguard looked (`already_current`) is measured to that
    day, an upper bound. One planned but never applied (failed, aborted before it, refused by a
    breaker) is PENDING until the SLA passes (measured to `now`), then OVERDUE. A later applied
    REACTIVATE withdraws a leaver who was never deactivated.
    """
    applied: dict[str, tuple[date, date]] = {}
    open_: dict[str, date] = {}
    for rec in records:
        if rec.get("event") == "leavers_planned":
            for leaver in rec.get("leavers", []):
                open_.setdefault(leaver["externalId"], date.fromisoformat(leaver["effectiveDate"]))
            continue
        employee = rec.get("externalId")
        if rec.get("kind") == "REACTIVATE" and rec.get("status") == "applied":
            open_.pop(employee, None)
            continue
        if rec.get("kind") != "DEACTIVATE" or not rec.get("effectiveDate"):
            continue
        effective = date.fromisoformat(rec["effectiveDate"])
        if rec["status"] == "applied" or (
            rec["status"] == "skipped" and rec.get("reason") == "already_current"
        ):
            day = _day(rec["ts"])
            if employee not in applied or day < applied[employee][1]:
                applied[employee] = (effective, day)
        elif rec["status"] == "failed":
            open_.setdefault(employee, effective)

    rows: list[SlaRow] = []
    for employee, (effective, done) in applied.items():
        days = business_days_between(effective, done, holidays)
        rows.append(
            SlaRow(employee, effective, done, days, OK if days <= max_business_days else LATE)
        )
    for employee, effective in open_.items():
        if employee in applied:
            continue
        days = business_days_between(effective, now.date(), holidays)
        rows.append(
            SlaRow(
                employee, effective, None, days, PENDING if days <= max_business_days else OVERDUE
            )
        )
    return sorted(rows, key=lambda r: (r.effective, r.employee_id))
