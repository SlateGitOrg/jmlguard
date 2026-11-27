"""HR export loading, validation and the store of accepted snapshots."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import sqlite3
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from jmlguard.models import Employee

COLUMNS = (
    "employee_id",
    "email",
    "given_name",
    "family_name",
    "department",
    "title",
    "location",
    "manager_id",
    "status",
    "start_date",
    "end_date",
)
STATUSES = ("active", "terminated")


class HRFormatError(ValueError):
    """The file is not a readable HR export (missing column, bad date, bad status)."""


class HRValidationError(ValueError):
    """The export parsed but its content is inconsistent."""

    def __init__(self, issues: list[str]):
        super().__init__("; ".join(issues))
        self.issues = issues


def _date(value: str, line: int, column: str) -> date | None:
    value = value.strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise HRFormatError(f"line {line}: {column} {value!r} is not an ISO date") from exc


def parse_hr_csv(text: str) -> list[Employee]:
    """Parse the export. Order is preserved; nothing is validated beyond the format."""
    reader = csv.DictReader(io.StringIO(text))
    missing = [c for c in COLUMNS if c not in (reader.fieldnames or [])]
    if missing:
        raise HRFormatError(f"missing columns: {', '.join(missing)}")
    employees: list[Employee] = []
    for row in reader:
        line = reader.line_num
        status = (row["status"] or "").strip().lower()
        if status not in STATUSES:
            raise HRFormatError(f"line {line}: status {row['status']!r} is not one of {STATUSES}")
        start = _date(row["start_date"], line, "start_date")
        if start is None:
            raise HRFormatError(f"line {line}: start_date is required")
        manager = (row["manager_id"] or "").strip() or None
        employees.append(
            Employee(
                employee_id=row["employee_id"].strip(),
                email=row["email"].strip(),
                given_name=row["given_name"].strip(),
                family_name=row["family_name"].strip(),
                department=row["department"].strip(),
                title=row["title"].strip(),
                location=row["location"].strip(),
                manager_id=manager,
                status=status,
                start_date=start,
                end_date=_date(row["end_date"], line, "end_date"),
            )
        )
    return employees


def validate_employees(employees: list[Employee]) -> list[str]:
    """Return every consistency problem found; an empty list means the export is usable."""
    issues: list[str] = []
    seen_ids: dict[str, int] = {}
    seen_emails: dict[str, str] = {}
    for emp in employees:
        if not emp.employee_id:
            issues.append("a row has an empty employee_id")
            continue
        seen_ids[emp.employee_id] = seen_ids.get(emp.employee_id, 0) + 1
        key = emp.email.lower()
        if not key:
            issues.append(f"{emp.employee_id}: empty email")
        elif key in seen_emails and seen_emails[key] != emp.employee_id:
            issues.append(f"duplicate email {key} on {seen_emails[key]} and {emp.employee_id}")
        else:
            seen_emails[key] = emp.employee_id
        if emp.status == "terminated" and emp.end_date is None:
            issues.append(f"{emp.employee_id}: terminated without end_date")
        if emp.end_date is not None and emp.end_date < emp.start_date:
            issues.append(f"{emp.employee_id}: end_date before start_date")
    issues.extend(
        f"duplicate employee_id {eid} ({n} rows)" for eid, n in sorted(seen_ids.items()) if n > 1
    )

    manager_of = {e.employee_id: e.manager_id for e in employees}
    for emp in employees:
        if emp.manager_id is not None and emp.manager_id not in manager_of:
            issues.append(f"{emp.employee_id}: unknown manager {emp.manager_id}")
    issues.extend(_manager_cycles(manager_of))
    return issues


def _manager_cycles(manager_of: dict[str, str | None]) -> list[str]:
    issues: list[str] = []
    done: set[str] = set()
    for start in sorted(manager_of):
        path: list[str] = []
        on_path: set[str] = set()
        node: str | None = start
        while node is not None and node in manager_of and node not in done:
            if node in on_path:
                cycle = path[path.index(node) :]
                issues.append("manager cycle: " + " -> ".join([*cycle, node]))
                break
            on_path.add(node)
            path.append(node)
            node = manager_of[node]
        done.update(path)
    # Report each cycle once: keep the one that starts at its smallest id.
    unique: dict[str, str] = {}
    for issue in issues:
        members = issue.removeprefix("manager cycle: ").split(" -> ")[:-1]
        unique[",".join(sorted(members))] = issue
    return [unique[k] for k in sorted(unique)]


def load_hr(text: str) -> list[Employee]:
    """Parse and validate an export; raises HRValidationError listing every problem."""
    employees = parse_hr_csv(text)
    issues = validate_employees(employees)
    if issues:
        raise HRValidationError(issues)
    return employees


def dump_hr_csv(employees: list[Employee]) -> str:
    """Write rows in the order given, in the export format."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(COLUMNS)
    for e in employees:
        writer.writerow(
            [
                e.employee_id,
                e.email,
                e.given_name,
                e.family_name,
                e.department,
                e.title,
                e.location,
                e.manager_id or "",
                e.status,
                e.start_date.isoformat(),
                e.end_date.isoformat() if e.end_date else "",
            ]
        )
    return out.getvalue()


@dataclass(frozen=True, slots=True)
class SnapshotInfo:
    as_of: date
    row_count: int
    digest: str


_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
    as_of TEXT PRIMARY KEY,
    row_count INTEGER NOT NULL,
    digest TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS snapshot_rows (
    as_of TEXT NOT NULL REFERENCES snapshots(as_of),
    employee_id TEXT NOT NULL,
    row TEXT NOT NULL,
    PRIMARY KEY (as_of, employee_id)
);
"""


class SnapshotStore:
    """SQLite store of accepted HR snapshots, used for drift checks against the next export."""

    def __init__(self, path: str | Path = ":memory:", *, read_only: bool = False):
        if read_only:
            # Never creates the file: a missing store reads as "no snapshot yet".
            target = Path(path)
            if target.is_file():
                self._db = sqlite3.connect(f"{target.resolve().as_uri()}?mode=ro", uri=True)
            else:
                self._db = sqlite3.connect(":memory:")
                self._db.executescript(_SCHEMA)
            return
        self._db = sqlite3.connect(str(path))
        self._db.executescript(_SCHEMA)

    def __enter__(self) -> SnapshotStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._db.close()

    def accept(self, as_of: date, employees: list[Employee]) -> SnapshotInfo:
        """Record an export as the new baseline. Re-accepting a date replaces it."""
        rows = sorted((e.employee_id, json.dumps(_row(e), sort_keys=True)) for e in employees)
        digest = hashlib.sha256("\n".join(r for _, r in rows).encode()).hexdigest()
        with self._db:
            self._db.execute("DELETE FROM snapshot_rows WHERE as_of = ?", (as_of.isoformat(),))
            self._db.execute("DELETE FROM snapshots WHERE as_of = ?", (as_of.isoformat(),))
            self._db.execute(
                "INSERT INTO snapshots VALUES (?, ?, ?)", (as_of.isoformat(), len(rows), digest)
            )
            self._db.executemany(
                "INSERT INTO snapshot_rows VALUES (?, ?, ?)",
                [(as_of.isoformat(), eid, row) for eid, row in rows],
            )
        return SnapshotInfo(as_of, len(rows), digest)

    def latest(self) -> SnapshotInfo | None:
        row = self._db.execute(
            "SELECT as_of, row_count, digest FROM snapshots ORDER BY as_of DESC LIMIT 1"
        ).fetchone()
        return SnapshotInfo(date.fromisoformat(row[0]), row[1], row[2]) if row else None

    def employee_ids(self, as_of: date) -> set[str]:
        cur = self._db.execute(
            "SELECT employee_id FROM snapshot_rows WHERE as_of = ?", (as_of.isoformat(),)
        )
        return {r[0] for r in cur}


def _row(e: Employee) -> dict[str, str | None]:
    return {
        "employee_id": e.employee_id,
        "email": e.email,
        "given_name": e.given_name,
        "family_name": e.family_name,
        "department": e.department,
        "title": e.title,
        "location": e.location,
        "manager_id": e.manager_id,
        "status": e.status,
        "start_date": e.start_date.isoformat(),
        "end_date": e.end_date.isoformat() if e.end_date else None,
    }
