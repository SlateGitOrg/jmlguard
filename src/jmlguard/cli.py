"""Command line: plan, apply, sla-report and a self-contained demo."""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console
from rich.table import Table

from jmlguard.apply import ApplyAborted, AuditLog, BreakerTripped, read_audit
from jmlguard.desired import DesiredError, Mapping, MappingError, load_mapping
from jmlguard.fakescim import FakeScim
from jmlguard.hr import HRFormatError, HRValidationError, SnapshotStore, dump_hr_csv
from jmlguard.pipeline import Prepared, keeps_baseline, prepare, run_apply
from jmlguard.plan import Kind, PlanConflict
from jmlguard.scim import ScimClient, ScimError
from jmlguard.sla import build_sla_report
from jmlguard.synth import SEED, demo_mapping, generate, seed_fake, truncate_export

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Keep a SCIM directory in step with an HR export, with circuit breakers.",
)

EXIT_INVALID = 2
EXIT_TRIPPED = 3
EXIT_ABORTED = 4

HRArg = Annotated[Path, typer.Argument(exists=True, dir_okay=False, help="HR export CSV.")]
ConfigOpt = Annotated[Path, typer.Option("--config", "-c", exists=True, help="Mapping YAML.")]
UrlOpt = Annotated[
    str, typer.Option("--scim-url", envvar="JMLGUARD_SCIM_URL", help="SCIM base URL, .../scim/v2")
]
TokenOpt = Annotated[
    str, typer.Option("--token-env", help="Environment variable holding the bearer token.")
]
AsOfOpt = Annotated[
    str | None, typer.Option("--as-of", help="Evaluate the export as of this date (YYYY-MM-DD).")
]
SnapshotOpt = Annotated[
    Path, typer.Option("--snapshots", help="SQLite file of accepted snapshots.")
]


def _open_client(url: str, token: str | None) -> ScimClient:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    http = httpx.Client(base_url=url.rstrip("/") + "/", headers=headers, timeout=30.0)
    return ScimClient(http)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_of(value: str | None) -> date:
    if value is None:
        return _utc_now().date()
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise typer.BadParameter(f"{value!r} is not a YYYY-MM-DD date") from exc


def _fail(console: Console, message: str, code: int) -> typer.Exit:
    console.print(f"[red]error:[/red] {message}")
    return typer.Exit(code)


def _counts_table(prepared: Prepared, title: str) -> Table:
    table = Table(title=title)
    table.add_column("action")
    table.add_column("count", justify="right")
    for kind, n in prepared.plan.counts().items():
        table.add_row(kind, str(n))
    return table


def _print_conflicts(console: Console, prepared: Prepared) -> None:
    for action in prepared.plan.of_kind(Kind.CONFLICT):
        console.print(f"[yellow]held back:[/yellow] {action.external_id}: {action.detail}")


def _trips_table(prepared: Prepared) -> Table:
    table = Table(title="Circuit breakers tripped")
    table.add_column("breaker")
    table.add_column("why", overflow="fold")
    for trip in prepared.trips:
        table.add_row(trip.breaker.value, trip.message)
    return table


def _load_all(
    console: Console,
    hr: Path,
    config: Path,
    url: str,
    token_env: str,
    snapshots: Path,
    as_of: date,
    read_only: bool = False,
) -> tuple[Prepared, ScimClient, SnapshotStore, Mapping]:
    store = SnapshotStore(snapshots, read_only=read_only)
    try:
        mapping = load_mapping(config)
        client = _open_client(url, os.environ.get(token_env))
        prepared = prepare(hr.read_text(encoding="utf-8"), mapping, client, store, as_of)
    except (HRFormatError, HRValidationError) as exc:
        store.close()
        issues = getattr(exc, "issues", [str(exc)])
        raise _fail(
            console, "the HR export was rejected:\n  " + "\n  ".join(issues), EXIT_INVALID
        ) from exc
    except (MappingError, DesiredError, PlanConflict) as exc:
        store.close()
        raise _fail(console, str(exc), EXIT_INVALID) from exc
    except (ScimError, httpx.HTTPError) as exc:
        store.close()
        raise _fail(console, f"could not read the directory: {exc}", EXIT_ABORTED) from exc
    return prepared, client, store, mapping


@app.command()
def plan(
    hr: HRArg,
    config: ConfigOpt,
    scim_url: UrlOpt,
    token_env: TokenOpt = "SCIM_TOKEN",
    as_of: AsOfOpt = None,
    snapshots: SnapshotOpt = Path(".jmlguard/snapshots.db"),
    as_json: Annotated[bool, typer.Option("--json", help="Print the plan as JSON.")] = False,
) -> None:
    """Show what would change, and whether a circuit breaker would refuse it. Writes nothing."""
    console = Console()
    day = _as_of(as_of)
    prepared, _client, store, _mapping = _load_all(
        console, hr, config, scim_url, token_env, snapshots, day, read_only=True
    )
    store.close()
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "asOf": day.isoformat(),
                    "counts": prepared.plan.counts(),
                    "actions": [a.to_dict() for a in prepared.plan.actions],
                    "breakers": [t.to_dict() for t in prepared.trips],
                },
                indent=2,
            )
        )
    else:
        console.print(_counts_table(prepared, f"Plan as of {day.isoformat()}"))
        _print_conflicts(console, prepared)
        if prepared.trips:
            console.print(_trips_table(prepared))
    if prepared.trips:
        raise typer.Exit(EXIT_TRIPPED)


@app.command()
def apply(
    hr: HRArg,
    config: ConfigOpt,
    scim_url: UrlOpt,
    audit_log: Annotated[Path, typer.Option("--audit-log", help="JSONL audit log to append to.")],
    token_env: TokenOpt = "SCIM_TOKEN",
    as_of: AsOfOpt = None,
    snapshots: SnapshotOpt = Path(".jmlguard/snapshots.db"),
    accept_risk: Annotated[
        str | None,
        typer.Option(
            "--accept-risk", help="Apply a plan that trips a breaker; the reason is audited."
        ),
    ] = None,
) -> None:
    """Apply the plan. Refused before any write if a circuit breaker is tripped."""
    console = Console()
    day = _as_of(as_of)
    snapshots.parent.mkdir(parents=True, exist_ok=True)
    prepared, client, store, _mapping = _load_all(
        console, hr, config, scim_url, token_env, snapshots, day
    )
    _print_conflicts(console, prepared)
    audit = AuditLog(audit_log)
    try:
        result = run_apply(
            prepared,
            client,
            store,
            audit,
            as_of=day,
            clock=_utc_now,
            run_id=uuid.uuid4().hex[:12],
            accept_risk=accept_risk,
        )
    except BreakerTripped:
        console.print(_trips_table(prepared))
        console.print("[red]refused:[/red] 0 writes sent. Review the export or pass --accept-risk.")
        raise typer.Exit(EXIT_TRIPPED) from None
    except ApplyAborted as exc:
        raise _fail(console, f"{exc}; rerun to continue", EXIT_ABORTED) from exc
    finally:
        store.close()
    console.print(f"applied {result.applied}, skipped {result.skipped}, reported {result.reported}")
    if keeps_baseline(prepared.trips, accept_risk):
        console.print("kept the previous snapshot as the baseline: this export tripped ROW_DROP")


@app.command("sla-report")
def sla_report(
    audit_log: Annotated[Path, typer.Argument(exists=True, dir_okay=False)],
    config: ConfigOpt,
    as_of: AsOfOpt = None,
) -> None:
    """Leaver SLA from the audit log: termination date to deactivation, in business days."""
    console = Console()
    try:
        mapping = load_mapping(config)
    except MappingError as exc:
        raise _fail(console, str(exc), EXIT_INVALID) from exc
    now = datetime.combine(_as_of(as_of), datetime.max.time(), tzinfo=UTC)
    rows = build_sla_report(
        read_audit(audit_log),
        holidays=mapping.sla.holidays,
        max_business_days=mapping.sla.max_business_days,
        now=now,
    )
    console.print(_sla_table(rows, mapping.sla.max_business_days))
    if any(r.status in ("LATE", "OVERDUE") for r in rows):
        raise typer.Exit(EXIT_TRIPPED)


def _sla_table(rows: list, max_days: int) -> Table:
    table = Table(title=f"Leaver SLA (limit {max_days} business day{'s' if max_days != 1 else ''})")
    for column in ("employee", "effective", "deactivated", "business days", "status"):
        table.add_column(column)
    for row in rows:
        table.add_row(
            row.employee_id,
            row.effective.isoformat(),
            row.deactivated.isoformat() if row.deactivated else "-",
            str(row.business_days),
            row.status,
        )
    return table


@app.command()
def demo(seed: Annotated[int, typer.Option(help="Seed for the synthetic world.")] = SEED) -> None:
    """Run the whole flow against an in-process fake SCIM service. No network, no files."""
    console = Console()
    mapping = demo_mapping()
    world = generate(seed)
    fake = FakeScim()
    seed_fake(world, fake, mapping)
    client = fake.client(sleeper=lambda _s: None)
    store = SnapshotStore()
    store.accept(world.yesterday, world.yesterday_hr)
    run_at = datetime(2026, 11, 23, 2, 0, tzinfo=UTC)
    today_csv = dump_hr_csv(world.today_hr)
    rows = len(world.today_hr)

    console.print(
        f"Directory: {len(fake.users)} users.\n"
        f"HR export for {world.as_of}: {rows} rows; "
        f"last accepted snapshot: {world.yesterday} ({len(world.yesterday_hr)} rows)."
    )
    prepared = prepare(today_csv, mapping, client, store, world.as_of)
    console.print(_counts_table(prepared, f"Plan for {world.as_of}"))
    console.print(f"Breakers tripped: {len(prepared.trips) or 'none'}\n")

    cut = 212
    console.print(f"A second export of the same day, truncated at row {cut} of {rows}:")
    broken = prepare(truncate_export(today_csv, cut), mapping, client, store, world.as_of)
    console.print(_trips_table(broken))
    try:
        run_apply(
            broken,
            client,
            store,
            AuditLog(),
            as_of=world.as_of,
            clock=lambda: run_at,
            run_id="truncated",
        )
    except BreakerTripped:
        console.print(f"Refused: {len(fake.writes)} writes sent to the directory.\n")

    audit = AuditLog()
    result = run_apply(
        prepared, client, store, audit, as_of=world.as_of, clock=lambda: run_at, run_id="demo"
    )
    again = prepare(today_csv, mapping, client, store, world.as_of)
    console.print(
        f"Applied the real export: {result.applied} changes written, {result.skipped} skipped. "
        f"Re-plan: {len(again.plan.writes)} changes, {again.plan.counts().get('ORPHAN', 0)} "
        f"orphan reported.\n"
    )
    report = build_sla_report(
        audit.records,
        holidays=mapping.sla.holidays,
        max_business_days=mapping.sla.max_business_days,
        now=run_at,
    )
    console.print(_sla_table(report, mapping.sla.max_business_days))
    store.close()
