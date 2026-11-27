"""Mapping configuration and the desired directory state derived from the HR export."""

from __future__ import annotations

import re
import string
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from jmlguard.models import USER_ATTRS, Employee

EMPLOYEE_FIELDS = frozenset(
    {
        "employee_id",
        "email",
        "given_name",
        "family_name",
        "department",
        "title",
        "location",
        "manager_id",
        "status",
    }
)
DEFAULT_ATTRIBUTES = {
    "givenName": "{given_name}",
    "familyName": "{family_name}",
    "displayName": "{given_name} {family_name}",
    "email": "{email}",
    "title": "{title}",
    "department": "{department}",
    "location": "{location}",
}
GROUP_KINDS = ("department", "location", "title_contains")


class MappingError(ValueError):
    """The mapping YAML is invalid."""


class DesiredError(ValueError):
    """The HR data cannot be turned into a consistent desired state."""


@dataclass(frozen=True, slots=True)
class GroupRule:
    kind: str
    name: str
    text: str | None = None

    @property
    def prefix(self) -> str:
        """The literal start of every group name this rule can produce."""
        return self.name.split("{", 1)[0]


@dataclass(frozen=True, slots=True)
class Protection:
    external_ids: frozenset[str] = frozenset()
    external_id_prefixes: tuple[str, ...] = ()
    user_name_prefixes: tuple[str, ...] = ()

    def covers(self, external_id: str | None, user_name: str | None = None) -> bool:
        if external_id is not None:
            if external_id in self.external_ids:
                return True
            if any(external_id.startswith(p) for p in self.external_id_prefixes):
                return True
        if user_name is not None:
            lowered = user_name.lower()
            return any(lowered.startswith(p.lower()) for p in self.user_name_prefixes)
        return False


@dataclass(frozen=True, slots=True)
class GuardLimits:
    mass_deactivation_min: int = 5
    mass_deactivation_pct: float = 3.0
    row_drop_pct: float = 10.0
    attribute_change_pct: float = 20.0


@dataclass(frozen=True, slots=True)
class SlaPolicy:
    max_business_days: int = 1
    holidays: frozenset[date] = frozenset()


@dataclass(frozen=True, slots=True)
class Mapping:
    username_template: str = "{email}"
    attributes: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_ATTRIBUTES))
    group_rules: tuple[GroupRule, ...] = ()
    protection: Protection = Protection()
    guards: GuardLimits = GuardLimits()
    sla: SlaPolicy = SlaPolicy()

    def is_managed_group(self, name: str) -> bool:
        """Groups jmlguard may add users to and remove them from."""
        for rule in self.group_rules:
            if rule.kind == "title_contains":
                if name == rule.name:
                    return True
            elif name.startswith(rule.prefix):
                return True
        return False


def _check_template(template: str, where: str, extra: frozenset[str] = frozenset()) -> None:
    try:
        names = {n for _, n, _, _ in string.Formatter().parse(template) if n}
    except ValueError as exc:
        raise MappingError(f"{where}: bad template {template!r}: {exc}") from exc
    unknown = names - EMPLOYEE_FIELDS - extra
    if unknown:
        raise MappingError(f"{where}: unknown field(s) {sorted(unknown)} in {template!r}")


def mapping_from_dict(raw: dict[str, Any]) -> Mapping:
    """Validate a parsed YAML document into a Mapping."""
    if not isinstance(raw, dict):
        raise MappingError("the mapping must be a YAML mapping")
    unknown_keys = set(raw) - {"username", "attributes", "groups", "protected", "guards", "sla"}
    if unknown_keys:
        raise MappingError(f"unknown top-level keys: {sorted(unknown_keys)}")

    username = str(raw.get("username", "{email}"))
    _check_template(username, "username")

    attributes = dict(DEFAULT_ATTRIBUTES)
    for key, template in (raw.get("attributes") or {}).items():
        if key not in USER_ATTRS or key == "userName":
            raise MappingError(f"attributes: {key!r} is not mappable (userName uses `username`)")
        _check_template(str(template), f"attributes.{key}")
        attributes[key] = str(template)

    rules: list[GroupRule] = []
    for i, item in enumerate(raw.get("groups") or []):
        kind = item.get("kind")
        name = str(item.get("name", ""))
        if kind not in GROUP_KINDS:
            raise MappingError(f"groups[{i}]: kind must be one of {GROUP_KINDS}")
        if kind == "title_contains":
            if not item.get("text") or not name:
                raise MappingError(f"groups[{i}]: title_contains needs `text` and `name`")
            rules.append(GroupRule(kind, name, str(item["text"])))
        else:
            if "{value}" not in name or not name.split("{", 1)[0]:
                raise MappingError(
                    f"groups[{i}]: name needs a literal prefix and a {{value}} placeholder"
                )
            rules.append(GroupRule(kind, name))

    prot = raw.get("protected") or {}
    protection = Protection(
        external_ids=frozenset(str(v) for v in prot.get("external_ids") or []),
        external_id_prefixes=tuple(str(v) for v in prot.get("external_id_prefixes") or []),
        user_name_prefixes=tuple(str(v) for v in prot.get("user_name_prefixes") or []),
    )

    guards_raw = raw.get("guards") or {}
    guards = GuardLimits(
        mass_deactivation_min=int(guards_raw.get("mass_deactivation_min", 5)),
        mass_deactivation_pct=float(guards_raw.get("mass_deactivation_pct", 3.0)),
        row_drop_pct=float(guards_raw.get("row_drop_pct", 10.0)),
        attribute_change_pct=float(guards_raw.get("attribute_change_pct", 20.0)),
    )

    sla_raw = raw.get("sla") or {}
    try:
        holidays = frozenset(date.fromisoformat(str(d)) for d in sla_raw.get("holidays") or [])
    except ValueError as exc:
        raise MappingError(f"sla.holidays: {exc}") from exc
    sla = SlaPolicy(int(sla_raw.get("max_business_days", 1)), holidays)

    return Mapping(username, attributes, tuple(rules), protection, guards, sla)


def load_mapping(source: str | Path) -> Mapping:
    """Load a mapping from a YAML file path."""
    try:
        raw = yaml.safe_load(Path(source).read_text())
    except yaml.YAMLError as exc:
        raise MappingError(f"invalid YAML: {exc}") from exc
    return mapping_from_dict(raw or {})


def slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")


def _fields(emp: Employee) -> dict[str, str]:
    return {
        "employee_id": emp.employee_id,
        "email": emp.email,
        "given_name": emp.given_name,
        "family_name": emp.family_name,
        "department": emp.department,
        "title": emp.title,
        "location": emp.location,
        "manager_id": emp.manager_id or "",
        "status": emp.status,
    }


def derive_attrs(emp: Employee, mapping: Mapping) -> dict[str, str]:
    """The SCIM attributes this employee should have."""
    fields = _fields(emp)
    attrs = {"userName": mapping.username_template.format_map(fields).strip().lower()}
    for key in USER_ATTRS:
        if key == "userName":
            continue
        attrs[key] = mapping.attributes[key].format_map(fields).strip()
    return attrs


def derive_groups(emp: Employee, mapping: Mapping) -> frozenset[str]:
    """The managed groups this employee should belong to."""
    groups: set[str] = set()
    for rule in mapping.group_rules:
        if rule.kind == "department" and emp.department:
            groups.add(rule.name.replace("{value}", slug(emp.department)))
        elif rule.kind == "location" and emp.location:
            groups.add(rule.name.replace("{value}", slug(emp.location)))
        elif rule.kind == "title_contains" and rule.text:
            if rule.text.lower() in emp.title.lower():
                groups.add(rule.name)
    return frozenset(groups)


def is_active(emp: Employee, as_of: date) -> bool:
    """Dates decide: started, and not yet past the end date."""
    return emp.start_date <= as_of and (emp.end_date is None or emp.end_date > as_of)


@dataclass(frozen=True, slots=True)
class DesiredUser:
    external_id: str
    attrs: dict[str, str]
    active: bool
    groups: frozenset[str]
    manager_external_id: str | None
    effective_date: date | None


@dataclass(frozen=True, slots=True)
class DesiredState:
    users: dict[str, DesiredUser]
    # Every non-protected employee id in the export, including ones that have not started yet.
    hr_ids: frozenset[str]
    export_rows: int


def build_desired(employees: list[Employee], mapping: Mapping, as_of: date) -> DesiredState:
    """Turn an export into the state the directory should converge to."""
    users: dict[str, DesiredUser] = {}
    hr_ids: set[str] = set()
    names: dict[str, str] = {}
    for emp in employees:
        if mapping.protection.covers(emp.employee_id):
            continue
        hr_ids.add(emp.employee_id)
        if emp.start_date > as_of:
            continue  # pending joiner: nothing to provision yet
        attrs = derive_attrs(emp, mapping)
        user_name = attrs["userName"]
        if not user_name:
            raise DesiredError(f"{emp.employee_id}: the userName template produced an empty name")
        if user_name in names:
            raise DesiredError(
                f"userName {user_name!r} derived for both {names[user_name]} and {emp.employee_id}"
            )
        names[user_name] = emp.employee_id
        users[emp.employee_id] = DesiredUser(
            external_id=emp.employee_id,
            attrs=attrs,
            active=is_active(emp, as_of),
            groups=derive_groups(emp, mapping),
            manager_external_id=emp.manager_id,
            effective_date=emp.end_date,
        )
    return DesiredState(users, frozenset(hr_ids), len(employees))
