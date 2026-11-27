"""The steps the CLI strings together: read, plan, check breakers, apply, remember."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from jmlguard.apply import ApplyResult, AuditLog, Clock, apply_plan
from jmlguard.desired import DesiredState, Mapping, build_desired
from jmlguard.guards import Breaker, Trip, evaluate
from jmlguard.hr import SnapshotInfo, SnapshotStore, load_hr
from jmlguard.models import Directory, Employee
from jmlguard.plan import Plan, build_plan
from jmlguard.scim import ScimClient


@dataclass(frozen=True, slots=True)
class Prepared:
    employees: list[Employee]
    desired: DesiredState
    directory: Directory
    plan: Plan
    trips: list[Trip]
    previous: SnapshotInfo | None
    missing_vs_previous: int | None


def read_directory(client: ScimClient) -> Directory:
    return Directory(tuple(client.list_users()), tuple(client.list_groups()))


def prepare(
    hr_text: str,
    mapping: Mapping,
    client: ScimClient,
    store: SnapshotStore,
    as_of: date,
) -> Prepared:
    """Validate the export, read the directory, plan, and evaluate the circuit breakers."""
    employees = load_hr(hr_text)
    desired = build_desired(employees, mapping, as_of)
    directory = read_directory(client)
    plan = build_plan(desired, directory, mapping, as_of)
    previous = store.latest()
    trips = evaluate(
        plan, export_rows=desired.export_rows, previous=previous, limits=mapping.guards
    )
    missing = None
    if previous is not None:
        missing = len(store.employee_ids(previous.as_of) - {e.employee_id for e in employees})
    return Prepared(employees, desired, directory, plan, trips, previous, missing)


def run_apply(
    prepared: Prepared,
    client: ScimClient,
    store: SnapshotStore,
    audit: AuditLog,
    *,
    as_of: date,
    clock: Clock,
    run_id: str,
    accept_risk: str | None = None,
) -> ApplyResult:
    """Apply a prepared plan; on success the export becomes the next drift baseline.

    The one exception is a run forced through a ROW_DROP breaker with `accept_risk`: that export
    is known to be truncated, so the previous baseline stays and ROW_DROP keeps its reference.
    """
    result = apply_plan(
        prepared.plan,
        prepared.directory,
        client,
        audit,
        clock=clock,
        run_id=run_id,
        trips=prepared.trips,
        accept_risk=accept_risk,
    )
    if not keeps_baseline(prepared.trips, accept_risk):
        store.accept(as_of, prepared.employees)
    return result


def keeps_baseline(trips: list[Trip], accept_risk: str | None) -> bool:
    """True when the export was applied over a ROW_DROP trip and must not become the baseline."""
    return bool(accept_risk) and any(t.breaker is Breaker.ROW_DROP for t in trips)
