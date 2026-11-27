"""An in-process SCIM 2.0 service behind an httpx.MockTransport, with fault injection."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from jmlguard.models import DirectoryUser
from jmlguard.scim import (
    CORE_GROUP,
    ENTERPRISE,
    HR_EXT,
    ScimClient,
    user_from_scim,
    user_to_scim,
)

BASE_URL = "http://scim.test/scim/v2/"
PREFIX = "/scim/v2/"
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
ERROR_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:Error"
LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
_FILTER = re.compile(r'^(\w+) eq "((?:[^"\\]|\\.)*)"$')
_MEMBER_PATH = re.compile(r'^members\[value eq "((?:[^"\\]|\\.)*)"\]$')


@dataclass(frozen=True, slots=True)
class LoggedRequest:
    number: int
    method: str
    path: str
    status: int

    @property
    def is_write(self) -> bool:
        return self.method in WRITE_METHODS


@dataclass(slots=True)
class _WriteFault:
    at: int
    count: int
    status: int
    applied: bool


@dataclass(slots=True)
class _Throttle:
    at_request: int
    count: int
    retry_after: int


class FakeScim:
    """Users and groups in memory. Writes are numbered so a test can break the k-th one."""

    def __init__(self) -> None:
        self.users: dict[str, dict[str, Any]] = {}
        self.groups: dict[str, dict[str, Any]] = {}
        self.log: list[LoggedRequest] = []
        self._user_seq = 0
        self._group_seq = 0
        self._requests = 0
        self._writes = 0
        self._write_fault: _WriteFault | None = None
        self._throttles: list[_Throttle] = []

    # -- seeding and inspection (not logged, not counted) ---------------------------------

    def add_user(
        self,
        *,
        external_id: str | None,
        attrs: dict[str, str],
        active: bool = True,
        manager_id: str | None = None,
    ) -> str:
        self._user_seq += 1
        user_id = f"u-{self._user_seq:05d}"
        body = user_to_scim(attrs, external_id or "", active)
        if external_id is None:
            del body["externalId"]
        body["id"] = user_id
        body["meta"] = {"resourceType": "User", "version": 'W/"1"'}
        if manager_id:
            body[ENTERPRISE]["manager"] = {"value": manager_id}
        self.users[user_id] = body
        return user_id

    def set_manager(self, user_id: str, manager_id: str | None) -> None:
        ext = self.users[user_id].setdefault(ENTERPRISE, {})
        if manager_id is None:
            ext.pop("manager", None)
        else:
            ext["manager"] = {"value": manager_id}

    def add_group(self, display_name: str, member_ids: list[str] | None = None) -> str:
        self._group_seq += 1
        group_id = f"g-{self._group_seq:04d}"
        self.groups[group_id] = {
            "schemas": [CORE_GROUP],
            "id": group_id,
            "displayName": display_name,
            "members": [{"value": m} for m in member_ids or []],
            "meta": {"resourceType": "Group", "version": 'W/"1"'},
        }
        return group_id

    def directory_users(self) -> list[DirectoryUser]:
        return [user_from_scim(u) for u in self.users.values()]

    def snapshot(self) -> dict[str, Any]:
        """The directory with server-assigned ids and versions factored out.

        Users are keyed by externalId and groups by displayName; manager and group-member
        references are written as externalIds. Two runs that end in the same state give equal
        snapshots even if their accounts were created in a different order.
        """
        names = {uid: u.get("externalId") or uid for uid, u in self.users.items()}

        def clean(resource: dict[str, Any]) -> dict[str, Any]:
            out = copy.deepcopy(resource)
            out.pop("meta", None)
            out.pop("id", None)
            manager = (out.get(ENTERPRISE) or {}).get("manager")
            if manager:
                manager["value"] = names.get(manager["value"], manager["value"])
            if "members" in out:
                out["members"] = sorted(names.get(m["value"], m["value"]) for m in out["members"])
            for key in [k for k, v in out.items() if v == {}]:
                del out[key]
            return out

        return {
            "users": {
                names[uid]: clean(u)
                for uid, u in sorted(self.users.items(), key=lambda kv: names[kv[0]])
            },
            "groups": {
                g["displayName"]: clean(g)
                for g in sorted(self.groups.values(), key=lambda g: g["displayName"])
            },
        }

    # -- fault injection ------------------------------------------------------------------

    def fail_write(
        self, at: int, *, count: int = 1, status: int = 500, applied: bool = False
    ) -> None:
        """Make write number `at` (1-based) and the next `count - 1` writes answer `status`.

        With `applied=True` the change is made before the error is returned, which is what a
        timeout after the server committed looks like to a client.
        """
        self._write_fault = _WriteFault(at, count, status, applied)

    def clear_write_fault(self) -> None:
        """Stop injecting write failures, as if the outage had ended."""
        self._write_fault = None

    def throttle(self, *, at_request: int = 1, count: int = 1, retry_after: int = 2) -> None:
        """Answer requests `at_request` .. `at_request + count - 1` with 429 and Retry-After."""
        self._throttles.append(_Throttle(at_request, count, retry_after))

    @property
    def writes(self) -> list[LoggedRequest]:
        return [r for r in self.log if r.is_write]

    @property
    def write_count(self) -> int:
        return self._writes

    # -- HTTP -----------------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    def http_client(self) -> httpx.Client:
        return httpx.Client(transport=self.transport(), base_url=BASE_URL)

    def client(self, **kwargs: Any) -> ScimClient:
        return ScimClient(self.http_client(), **kwargs)

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self._requests += 1
        number = self._requests
        method = request.method
        path = urlparse(str(request.url)).path

        for throttle in self._throttles:
            if throttle.at_request <= number < throttle.at_request + throttle.count:
                response = httpx.Response(
                    429,
                    headers={"Retry-After": str(throttle.retry_after)},
                    json=_error(429, "too many requests"),
                )
                self.log.append(LoggedRequest(number, method, path, 429))
                return response

        fault = None
        if method in WRITE_METHODS:
            self._writes += 1
            wf = self._write_fault
            if wf and wf.at <= self._writes < wf.at + wf.count:
                fault = wf
        if fault is not None:
            if fault.applied:
                self._route(request)  # committed, but the caller never learns it
            response = httpx.Response(fault.status, json=_error(fault.status, "injected fault"))
        else:
            response = self._route(request)
        self.log.append(LoggedRequest(number, method, path, response.status_code))
        return response

    def _route(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        if not url.path.startswith(PREFIX):
            return _fail(404, "unknown path")
        parts = url.path[len(PREFIX) :].strip("/").split("/")
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        store: dict[str, dict[str, Any]]
        if parts[0] == "Users":
            store, kind = self.users, "User"
        elif parts[0] == "Groups":
            store, kind = self.groups, "Group"
        else:
            return _fail(404, "unknown resource type")
        body = json.loads(request.content) if request.content else None
        method = request.method

        if len(parts) == 1:
            if method == "GET":
                return self._list(store, query)
            if method == "POST":
                return self._create(store, kind, body)
            return _fail(405, "method not allowed")
        resource = store.get(parts[1])
        if resource is None:
            return _fail(404, f"{kind} {parts[1]} not found")
        if method == "GET":
            return _ok(200, resource)
        if method == "PATCH":
            return self._patch(store, kind, resource, body, request.headers.get("If-Match"))
        return _fail(405, "method not allowed")

    def _list(self, store: dict[str, dict[str, Any]], query: dict[str, str]) -> httpx.Response:
        items = list(store.values())
        if "filter" in query:
            match = _FILTER.match(query["filter"])
            if not match:
                return _fail(400, "unsupported filter", "invalidFilter")
            attr, value = match.group(1), re.sub(r"\\(.)", r"\1", match.group(2))
            items = [i for i in items if i.get(attr) == value]
        start = max(1, int(query.get("startIndex", 1)))
        count = max(0, int(query.get("count", len(items))))
        page = items[start - 1 : start - 1 + count]
        return httpx.Response(
            200,
            json={
                "schemas": [LIST_SCHEMA],
                "totalResults": len(items),
                "startIndex": start,
                "itemsPerPage": len(page),
                "Resources": page,
            },
        )

    def _name_taken(
        self, store: dict[str, dict[str, Any]], kind: str, name: str, skip: str | None
    ) -> bool:
        key = "userName" if kind == "User" else "displayName"
        return any(
            r.get(key, "").lower() == name.lower() for rid, r in store.items() if rid != skip
        )

    def _create(
        self, store: dict[str, dict[str, Any]], kind: str, body: dict[str, Any]
    ) -> httpx.Response:
        key = "userName" if kind == "User" else "displayName"
        if not body.get(key):
            return _fail(400, f"{key} is required", "invalidValue")
        if self._name_taken(store, kind, body[key], None):
            return _fail(409, f"{key} {body[key]!r} is already in use", "uniqueness")
        if kind == "User":
            self._user_seq += 1
            rid = f"u-{self._user_seq:05d}"
        else:
            self._group_seq += 1
            rid = f"g-{self._group_seq:04d}"
        resource = copy.deepcopy(body)
        resource["id"] = rid
        resource["meta"] = {"resourceType": kind, "version": 'W/"1"'}
        if kind == "Group":
            resource.setdefault("members", [])
        store[rid] = resource
        return _ok(201, resource)

    def _patch(
        self,
        store: dict[str, dict[str, Any]],
        kind: str,
        resource: dict[str, Any],
        body: dict[str, Any],
        if_match: str | None,
    ) -> httpx.Response:
        if if_match and if_match != resource["meta"]["version"]:
            return _fail(412, "the resource changed since it was read")
        updated = copy.deepcopy(resource)
        try:
            for op in body.get("Operations", []):
                _apply_op(updated, op)
        except ValueError as exc:
            return _fail(400, str(exc), "invalidPath")
        key = "userName" if kind == "User" else "displayName"
        if self._name_taken(store, kind, updated.get(key, ""), resource["id"]):
            return _fail(409, f"{key} {updated[key]!r} is already in use", "uniqueness")
        number = int(resource["meta"]["version"].strip('W/"')) + 1
        updated["meta"]["version"] = f'W/"{number}"'
        store[resource["id"]] = updated
        return _ok(200, updated)


def _apply_op(resource: dict[str, Any], op: dict[str, Any]) -> None:
    name = str(op.get("op", "")).lower()
    path = op.get("path")
    value = op.get("value")
    if name not in {"add", "replace", "remove"}:
        raise ValueError(f"unsupported op {name!r}")
    if not path:
        raise ValueError("a path is required")
    if path == "members" or path.startswith("members["):
        _apply_members(resource, name, path, value)
        return
    container, key = _locate(resource, path)
    if name == "remove":
        container.pop(key, None)
    else:
        container[key] = copy.deepcopy(value)


def _apply_members(resource: dict[str, Any], name: str, path: str, value: Any) -> None:
    members: list[dict[str, str]] = resource.setdefault("members", [])
    if name == "remove":
        match = _MEMBER_PATH.match(path)
        if match:
            gone = re.sub(r"\\(.)", r"\1", match.group(1))
            resource["members"] = [m for m in members if m["value"] != gone]
        elif path == "members" and value:
            gone_ids = {m["value"] for m in value}
            resource["members"] = [m for m in members if m["value"] not in gone_ids]
        else:
            resource["members"] = []
        return
    if path != "members":
        raise ValueError("a filter is only valid on remove")
    incoming = [{"value": m["value"]} for m in value or []]
    if name == "replace":
        resource["members"] = incoming
        return
    present = {m["value"] for m in members}
    members.extend(m for m in incoming if m["value"] not in present)


def _locate(resource: dict[str, Any], path: str) -> tuple[dict[str, Any], str]:
    if path.startswith("urn:"):
        schema, key = path.rsplit(":", 1)
        return resource.setdefault(schema, {}), key
    if "." in path:
        head, key = path.split(".", 1)
        return resource.setdefault(head, {}), key
    return resource, path


def _error(status: int, detail: str, scim_type: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"schemas": [ERROR_SCHEMA], "status": str(status), "detail": detail}
    if scim_type:
        body["scimType"] = scim_type
    return body


def _fail(status: int, detail: str, scim_type: str | None = None) -> httpx.Response:
    return httpx.Response(status, json=_error(status, detail, scim_type))


def _ok(status: int, resource: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=resource, headers={"ETag": resource["meta"]["version"]})


__all__ = ["BASE_URL", "ENTERPRISE", "HR_EXT", "FakeScim", "LoggedRequest"]
