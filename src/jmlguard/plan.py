"""Diff desired state against the directory and produce an ordered, convergent plan."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from typing import Any

from jmlguard.desired import DesiredState, DesiredUser, Mapping
from jmlguard.models import IDENTITY_ATTRS, PROFILE_ATTRS, Directory


class Kind(StrEnum):
    CREATE = "CREATE"
    REACTIVATE = "REACTIVATE"
    RENAME = "RENAME"
    UPDATE = "UPDATE"
    SET_MANAGER = "SET_MANAGER"
    GROUP_ADD = "GROUP_ADD"
    GROUP_REMOVE = "GROUP_REMOVE"
    DEACTIVATE = "DEACTIVATE"
    ORPHAN = "ORPHAN"
    CONFLICT = "CONFLICT"  # report only: a change held back because it clashes with another account


# Execution order: bring people in, fix who they are, who they report to and what they can reach,
# and only then take accounts away.
STAGE = {kind: rank for rank, kind in enumerate(Kind)}


class PlanConflict(ValueError):
    """The directory and the export cannot be reconciled by any ordering of writes."""


@dataclass(frozen=True, slots=True)
class Action:
    kind: Kind
    external_id: str
    user_id: str | None = None
    changes: tuple[tuple[str, str, str], ...] = ()  # (attribute, old, new)
    group: str | None = None
    manager_external_id: str | None = None
    effective_date: date | None = None
    detail: str = ""

    @property
    def mutating(self) -> bool:
        return self.kind not in (Kind.ORPHAN, Kind.CONFLICT)

    def change_map(self) -> dict[str, tuple[str, str]]:
        return {attr: (old, new) for attr, old, new in self.changes}

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"kind": self.kind.value, "externalId": self.external_id}
        if self.user_id:
            out["userId"] = self.user_id
        if self.changes:
            out["changes"] = {a: {"old": o, "new": n} for a, o, n in self.changes}
        if self.group:
            out["group"] = self.group
        if self.kind is Kind.SET_MANAGER:
            out["managerExternalId"] = self.manager_external_id
        if self.detail:
            out["detail"] = self.detail
        if self.effective_date:
            out["effectiveDate"] = self.effective_date.isoformat()
        return out


@dataclass(frozen=True, slots=True)
class Plan:
    actions: tuple[Action, ...]
    as_of: date
    active_users: int  # managed, active directory users when the plan was made

    @property
    def writes(self) -> tuple[Action, ...]:
        """The actions that change the directory (everything except ORPHAN and CONFLICT reports)."""
        return tuple(a for a in self.actions if a.mutating)

    @property
    def is_empty(self) -> bool:
        return not self.writes

    def counts(self) -> dict[str, int]:
        counter = Counter(a.kind.value for a in self.actions)
        return {kind.value: counter[kind.value] for kind in Kind if counter[kind.value]}

    def of_kind(self, kind: Kind) -> tuple[Action, ...]:
        return tuple(a for a in self.actions if a.kind is kind)


def _diff(old: dict[str, str], new: dict[str, str], attrs: tuple[str, ...]) -> tuple:
    return tuple((a, old.get(a, ""), new[a]) for a in attrs if old.get(a, "") != new[a])


def build_plan(desired: DesiredState, directory: Directory, mapping: Mapping, as_of: date) -> Plan:
    """Compare by externalId (never by email) and list what must change, in execution order."""
    protection = mapping.protection
    by_ext: dict[str, Any] = {}
    managed = []
    for user in directory.users:
        if protection.covers(user.external_id, user.attrs.get("userName")):
            continue
        managed.append(user)
        if user.external_id:
            if user.external_id in by_ext:
                raise PlanConflict(f"two directory users share externalId {user.external_id!r}")
            by_ext[user.external_id] = user
    id_to_ext = {u.id: u.external_id for u in directory.users}

    groups_of: dict[str, set[str]] = {}
    for group in directory.groups:
        if mapping.is_managed_group(group.display_name):
            for member in group.member_ids:
                groups_of.setdefault(member, set()).add(group.display_name)

    creating = {e for e, d in desired.users.items() if d.active and e not in by_ext}
    provisioned = set(by_ext) | creating

    def wanted_manager(d: DesiredUser) -> str | None:
        m = d.manager_external_id
        return m if m in provisioned else None

    actions: list[Action] = []
    for ext in sorted(desired.users):
        d = desired.users[ext]
        cur = by_ext.get(ext)
        if cur is None:
            if d.active:
                changes = tuple((a, "", v) for a, v in sorted(d.attrs.items()))
                actions.append(Action(Kind.CREATE, ext, changes=changes))
                if wanted_manager(d):
                    actions.append(
                        Action(Kind.SET_MANAGER, ext, manager_external_id=wanted_manager(d))
                    )
                actions.extend(Action(Kind.GROUP_ADD, ext, group=g) for g in sorted(d.groups))
            continue

        if d.active and not cur.active:
            actions.append(Action(Kind.REACTIVATE, ext, cur.id))
        if not d.active:
            if cur.active:
                actions.append(
                    Action(Kind.DEACTIVATE, ext, cur.id, effective_date=d.effective_date)
                )
            continue

        renamed = _diff(cur.attrs, d.attrs, IDENTITY_ATTRS)
        if renamed:
            actions.append(Action(Kind.RENAME, ext, cur.id, changes=renamed))
        updated = _diff(cur.attrs, d.attrs, PROFILE_ATTRS)
        if updated:
            actions.append(Action(Kind.UPDATE, ext, cur.id, changes=updated))

        current_manager = id_to_ext.get(cur.manager_id) if cur.manager_id else None
        if cur.manager_id and current_manager is None:
            current_manager = f"?{cur.manager_id}"  # points at nobody we know: force a fix
        if current_manager != wanted_manager(d):
            actions.append(
                Action(Kind.SET_MANAGER, ext, cur.id, manager_external_id=wanted_manager(d))
            )

        have = groups_of.get(cur.id, set())
        actions.extend(
            Action(Kind.GROUP_ADD, ext, cur.id, group=g) for g in sorted(d.groups - have)
        )
        actions.extend(
            Action(Kind.GROUP_REMOVE, ext, cur.id, group=g) for g in sorted(have - d.groups)
        )

    for user in managed:
        if user.external_id is None or user.external_id not in desired.hr_ids:
            actions.append(Action(Kind.ORPHAN, user.external_id or "", user.id))

    actions = _hold_back_name_clashes(directory, actions)

    depth = {ext: _create_depth(ext, desired, creating) for ext in creating}
    actions.sort(
        key=lambda a: (
            STAGE[a.kind],
            depth.get(a.external_id, 0) if a.kind is Kind.CREATE else 0,
            a.external_id,
            a.user_id or "",
            a.group or "",
        )
    )
    active = sum(1 for u in managed if u.active)
    return Plan(tuple(actions), as_of, active)


def _create_depth(ext: str, desired: DesiredState, creating: set[str]) -> int:
    """How many joiners sit above this one: managers are created before their reports."""
    depth, seen = 0, {ext}
    manager = desired.users[ext].manager_external_id
    while manager in creating and manager not in seen:
        depth += 1
        seen.add(manager)
        manager = desired.users[manager].manager_external_id
    return depth


def _hold_back_name_clashes(directory: Directory, actions: list[Action]) -> list[Action]:
    """Hold back the changes that would give two accounts the same userName.

    Only the CREATE or RENAME that introduces the clashing name is dropped (with the joiner's
    own manager link and group changes, and other people's links to that joiner) and reported as
    a CONFLICT. Everyone else's changes still run, including leavers' deactivations.
    """
    held: dict[str, str] = {}  # externalId of the held-back account -> why
    kept = list(actions)
    while True:
        final = {u.id: u.attrs.get("userName", "").lower() for u in directory.users}
        introduced: dict[str, list[Action]] = {}
        for a in kept:
            if a.kind is Kind.RENAME and "userName" in a.change_map():
                name = a.change_map()["userName"][1].lower()
                final[a.user_id or ""] = name
                introduced.setdefault(name, []).append(a)
            elif a.kind is Kind.CREATE:
                name = a.change_map()["userName"][1].lower()
                final[f"new:{a.external_id}"] = name
                introduced.setdefault(name, []).append(a)
        counts = Counter(n for n in final.values() if n)
        clashing = {n for n, c in counts.items() if c > 1 and n in introduced}
        if not clashing:
            break
        drop = {
            (a.kind, a.external_id): f"userName {n!r} is already held by another account"
            for n in sorted(clashing)
            for a in introduced[n]
        }
        for (_kind, ext), why in drop.items():
            held.setdefault(ext, why)
        kept = [a for a in kept if (a.kind, a.external_id) not in drop]
        # a joiner held back takes its dependent actions with it
        creates = {a.external_id for a in kept if a.kind is Kind.CREATE}
        gone = {ext for (kind, ext) in drop if kind is Kind.CREATE} - creates
        kept = [
            a
            for a in kept
            if not (
                (a.kind in (Kind.SET_MANAGER, Kind.GROUP_ADD) and a.external_id in gone)
                or (a.kind is Kind.SET_MANAGER and a.manager_external_id in gone)
            )
        ]
    report = [
        Action(Kind.CONFLICT, ext, detail=f"change held back: {why}")
        for ext, why in sorted(held.items())
    ]
    return kept + report
