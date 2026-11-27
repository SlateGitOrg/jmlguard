"""Execute a plan against the directory, writing one audit record per action."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from jmlguard.guards import Trip
from jmlguard.models import Directory, DirectoryGroup, DirectoryUser
from jmlguard.plan import Action, Kind, Plan
from jmlguard.scim import (
    PreconditionFailed,
    ScimClient,
    ScimConflict,
    ScimError,
    ScimNotFound,
    build_user_patch,
    set_active_patch,
    set_manager_patch,
)

Clock = Callable[[], datetime]

# A failed write does not stop the run (a stuck CREATE must not hold back a leaver's
# deactivation). Only this many failures in a row that look like an outage do.
OUTAGE_LIMIT = 3


class BreakerTripped(RuntimeError):
    """The plan trips a circuit breaker and no --accept-risk reason was given."""

    def __init__(self, trips: list[Trip]):
        super().__init__("; ".join(f"{t.breaker}: {t.message}" for t in trips))
        self.trips = trips


class ApplyAborted(RuntimeError):
    """One or more writes failed. Every other write was still attempted (unless the directory
    stopped answering); rerunning the plan continues from what is left."""

    def __init__(
        self,
        action: Action,
        error: Exception,
        result: ApplyResult,
        failures: list[tuple[Action, Exception]] | None = None,
        stopped_early: bool = False,
    ):
        self.failures = failures or [(action, error)]
        message = f"{action.kind} {action.external_id} failed: {error}"
        if len(self.failures) > 1:
            message += f" (and {len(self.failures) - 1} more failed writes)"
        if stopped_early:
            message += "; stopped early because the directory stopped answering"
        super().__init__(message)
        self.action = action
        self.error = error
        self.result = result
        self.stopped_early = stopped_early


class AuditLog:
    """Append-only JSON Lines. With a path every record is flushed to disk as it is written."""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self.records: list[dict[str, Any]] = []
        if self.path and self.path.exists():
            self.records = read_audit(self.path)

    def append(self, record: dict[str, Any]) -> None:
        record = {"seq": len(self.records) + 1, **record}
        self.records.append(record)
        if self.path:
            with self.path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")


def read_audit(path: str | Path) -> list[dict[str, Any]]:
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


@dataclass(slots=True)
class ApplyResult:
    applied: int = 0
    skipped: int = 0
    reported: int = 0
    failed: int = 0
    ids: dict[str, str] = field(default_factory=dict)  # externalId -> SCIM id


class _Runner:
    def __init__(
        self, client: ScimClient, directory: Directory, audit: AuditLog, clock: Clock, run_id: str
    ):
        self.client = client
        self.audit = audit
        self.clock = clock
        self.run_id = run_id
        self.result = ApplyResult()
        for user in directory.users:
            if user.external_id:
                self.result.ids[user.external_id] = user.id
        self.groups: dict[str, str] = {g.display_name: g.id for g in directory.groups}

    def record(self, action: Action, status: str, before: Any, after: Any, **extra: Any) -> None:
        self.audit.append(
            {
                "ts": self.clock().isoformat(),
                "run": self.run_id,
                "kind": action.kind.value,
                "externalId": action.external_id,
                "userId": self.result.ids.get(action.external_id),
                "status": status,
                "action": action.to_dict(),
                "before": before,
                "after": after,
                **extra,
            }
        )
        if status == "applied":
            self.result.applied += 1
        elif status == "skipped":
            self.result.skipped += 1
        elif status == "reported":
            self.result.reported += 1
        elif status == "failed":
            self.result.failed += 1

    # -- helpers ---------------------------------------------------------------------------

    def _user(self, action: Action) -> DirectoryUser:
        """Re-read the target just before writing to it."""
        user_id = self.result.ids.get(action.external_id) or action.user_id
        if user_id is None:
            raise ScimNotFound(404, f"no SCIM id known for {action.external_id}")
        return self.client.get_user(user_id)

    def _patch_user(self, action: Action, build: Callable[[DirectoryUser], list | None]) -> None:
        """Read, decide from the fresh state, write with If-Match; retry once on a stale ETag."""
        for attempt in (1, 2):
            fresh = self._user(action)
            ops = build(fresh)
            if not ops:
                self.record(action, "skipped", fresh.view(), fresh.view(), reason="already_current")
                return
            try:
                after = self.client.patch_user(fresh.id, ops, if_match=fresh.etag)
            except PreconditionFailed:
                if attempt == 2:
                    raise
                continue
            self.record(action, "applied", fresh.view(), after.view())
            return

    # -- one method per action kind ----------------------------------------------------------

    def create(self, action: Action) -> None:
        existing = self.client.find_user_by_external_id(action.external_id)
        if existing is None:
            attrs = {attr: new for attr, _old, new in action.changes}
            try:
                created = self.client.create_user(attrs, action.external_id)
            except ScimConflict:
                # A retried POST after a lost response: the account exists, adopt it.
                existing = self.client.find_user_by_external_id(action.external_id)
                if existing is None:
                    raise
            else:
                self.result.ids[action.external_id] = created.id
                self.record(action, "applied", None, created.view())
                return
        self.result.ids[action.external_id] = existing.id
        self.record(action, "skipped", existing.view(), existing.view(), reason="already_exists")

    def set_active(self, action: Action, active: bool) -> None:
        extra = (
            {"effectiveDate": action.effective_date.isoformat()} if action.effective_date else {}
        )
        for attempt in (1, 2):
            fresh = self._user(action)
            if fresh.active == active:
                self.record(
                    action, "skipped", fresh.view(), fresh.view(), reason="already_current", **extra
                )
                return
            try:
                after = self.client.patch_user(fresh.id, set_active_patch(active), fresh.etag)
            except PreconditionFailed:
                if attempt == 2:
                    raise
                continue
            self.record(action, "applied", fresh.view(), after.view(), **extra)
            return

    def change_attrs(self, action: Action) -> None:
        wanted = action.change_map()

        def build(fresh: DirectoryUser) -> list | None:
            todo = {
                a: (fresh.attrs.get(a, ""), new)
                for a, (_old, new) in wanted.items()
                if fresh.attrs.get(a, "") != new
            }
            return build_user_patch(todo) if todo else None

        self._patch_user(action, build)

    def set_manager(self, action: Action) -> None:
        manager_ext = action.manager_external_id
        manager_id = None
        if manager_ext is not None:
            manager_id = self.result.ids.get(manager_ext)
            if manager_id is None:
                raise ScimNotFound(404, f"manager {manager_ext} has no SCIM id")

        def build(fresh: DirectoryUser) -> list | None:
            if fresh.manager_id == manager_id:
                return None
            return set_manager_patch(manager_id, fresh.manager_id is not None)

        self._patch_user(action, build)

    def _group(self, name: str, create: bool) -> DirectoryGroup | None:
        group_id = self.groups.get(name)
        if group_id:
            try:
                return self.client.get_group(group_id)
            except ScimNotFound:
                self.groups.pop(name, None)
        found = self.client.find_group(name)
        if found is None and create:
            try:
                found = self.client.create_group(name)
            except ScimConflict:
                found = self.client.find_group(name)
        if found:
            self.groups[name] = found.id
        return found

    def group_add(self, action: Action) -> None:
        user_id = self.result.ids.get(action.external_id)
        if user_id is None:
            raise ScimNotFound(404, f"no SCIM id known for {action.external_id}")
        assert action.group is not None
        for attempt in (1, 2):
            group = self._group(action.group, create=True)
            assert group is not None
            if user_id in group.member_ids:
                self.record(action, "skipped", _members(group), _members(group), reason="member")
                return
            ops = [{"op": "add", "path": "members", "value": [{"value": user_id}]}]
            try:
                after = self.client.patch_group(group.id, ops, if_match=group.etag)
            except PreconditionFailed:
                if attempt == 2:
                    raise
                continue
            self.record(action, "applied", _members(group), _members(after))
            return

    def group_remove(self, action: Action) -> None:
        user_id = self.result.ids.get(action.external_id)
        assert action.group is not None
        for attempt in (1, 2):
            group = self._group(action.group, create=False)
            if group is None or user_id is None or user_id not in group.member_ids:
                before = _members(group) if group else None
                self.record(action, "skipped", before, before, reason="not_a_member")
                return
            ops = [{"op": "remove", "path": f'members[value eq "{user_id}"]'}]
            try:
                after = self.client.patch_group(group.id, ops, if_match=group.etag)
            except PreconditionFailed:
                if attempt == 2:
                    raise
                continue
            self.record(action, "applied", _members(group), _members(after))
            return

    def run(self, action: Action) -> None:
        match action.kind:
            case Kind.CREATE:
                self.create(action)
            case Kind.REACTIVATE:
                self.set_active(action, True)
            case Kind.DEACTIVATE:
                self.set_active(action, False)
            case Kind.RENAME | Kind.UPDATE:
                self.change_attrs(action)
            case Kind.SET_MANAGER:
                self.set_manager(action)
            case Kind.GROUP_ADD:
                self.group_add(action)
            case Kind.GROUP_REMOVE:
                self.group_remove(action)
            case Kind.ORPHAN | Kind.CONFLICT:
                self.record(action, "reported", None, None, detail=action.detail)


def _members(group: DirectoryGroup) -> dict[str, Any]:
    return {"group": group.display_name, "members": sorted(group.member_ids)}


def apply_plan(
    plan: Plan,
    directory: Directory,
    client: ScimClient,
    audit: AuditLog,
    *,
    clock: Clock,
    run_id: str,
    trips: list[Trip] | None = None,
    accept_risk: str | None = None,
) -> ApplyResult:
    """Run the plan in order; a tripped plan is refused before any request without a reason."""
    trips = trips or []
    if trips and accept_risk:
        audit.append(
            {
                "ts": clock().isoformat(),
                "run": run_id,
                "event": "risk_accepted",
                "reason": accept_risk,
                "breakers": [t.to_dict() for t in trips],
            }
        )
    # Name every planned leaver in the audit log first, so the SLA report can show the ones
    # whose deactivation was refused, aborted or never reached.
    audit.append(
        {
            "ts": clock().isoformat(),
            "run": run_id,
            "event": "leavers_planned",
            "leavers": [
                {"externalId": a.external_id, "effectiveDate": a.effective_date.isoformat()}
                for a in plan.of_kind(Kind.DEACTIVATE)
                if a.effective_date
            ],
        }
    )
    if trips and not accept_risk:
        raise BreakerTripped(trips)
    runner = _Runner(client, directory, audit, clock, run_id)
    failures: list[tuple[Action, Exception]] = []
    outage = 0  # consecutive failures that look like the directory being down, not one bad write
    stopped_early = False
    for action in plan.actions:
        try:
            runner.run(action)
            outage = 0
        except ScimError as exc:
            runner.record(action, "failed", None, None, error=str(exc))
            failures.append((action, exc))
            outage = outage + 1 if exc.status == 0 or exc.status >= 500 else 0
            if outage >= OUTAGE_LIMIT:
                stopped_early = True
                break
    if failures:
        first_action, first_error = failures[0]
        raise ApplyAborted(first_action, first_error, runner.result, failures, stopped_early)
    return runner.result
