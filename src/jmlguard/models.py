"""Plain data types shared by every module."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

# The attributes jmlguard manages on a user. Everything else on a directory user is left alone.
USER_ATTRS = (
    "userName",
    "givenName",
    "familyName",
    "displayName",
    "email",
    "title",
    "department",
    "location",
)
# Changes to these are reported as RENAME, the rest as UPDATE.
IDENTITY_ATTRS = ("userName", "givenName", "familyName", "displayName", "email")
PROFILE_ATTRS = ("title", "department", "location")


@dataclass(frozen=True, slots=True)
class Employee:
    """One row of the HR export."""

    employee_id: str
    email: str
    given_name: str
    family_name: str
    department: str
    title: str
    location: str
    manager_id: str | None
    status: str
    start_date: date
    end_date: date | None


@dataclass(frozen=True, slots=True)
class DirectoryUser:
    """A SCIM user, reduced to what the planner compares."""

    id: str
    external_id: str | None
    attrs: dict[str, str]
    active: bool
    manager_id: str | None
    etag: str | None = None

    def view(self) -> dict[str, Any]:
        """A JSON-friendly picture of the user, used in audit records."""
        return {
            "id": self.id,
            "externalId": self.external_id,
            "active": self.active,
            "manager": self.manager_id,
            **{key: self.attrs.get(key, "") for key in USER_ATTRS},
        }


@dataclass(frozen=True, slots=True)
class DirectoryGroup:
    id: str
    display_name: str
    member_ids: frozenset[str]
    etag: str | None = None


@dataclass(frozen=True, slots=True)
class Directory:
    """A read of the whole directory at one moment."""

    users: tuple[DirectoryUser, ...]
    groups: tuple[DirectoryGroup, ...] = field(default=())
