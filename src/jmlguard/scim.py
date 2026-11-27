"""A SCIM 2.0 client on httpx: Users and Groups, paging, filters, PATCH, ETags and retries."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from jmlguard.models import USER_ATTRS, DirectoryGroup, DirectoryUser

CORE_USER = "urn:ietf:params:scim:schemas:core:2.0:User"
CORE_GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
ENTERPRISE = "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"
HR_EXT = "urn:jmlguard:params:scim:schemas:extension:hr:2.0:User"
PATCH_OP = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})

Sleeper = Callable[[float], None]

# Where each managed attribute lives in the SCIM resource, as a PATCH path.
ATTR_PATHS = {
    "userName": "userName",
    "givenName": "name.givenName",
    "familyName": "name.familyName",
    "displayName": "displayName",
    "email": "emails",
    "title": "title",
    "department": f"{ENTERPRISE}:department",
    "location": f"{HR_EXT}:location",
}
MANAGER_PATH = f"{ENTERPRISE}:manager"


class ScimError(Exception):
    """A request failed for good (after retries, for retryable statuses)."""

    def __init__(self, status: int, detail: str = ""):
        super().__init__(f"SCIM {status}: {detail}" if detail else f"SCIM {status}")
        self.status = status
        self.detail = detail


class ScimTransportError(ScimError):
    """No HTTP answer at all (timeout, connection refused, reset), after retries. Status is 0."""

    def __init__(self, detail: str = ""):
        super().__init__(0, detail)


class ScimNotFound(ScimError):
    pass


class ScimConflict(ScimError):
    pass


class PreconditionFailed(ScimError):
    pass


def _email_value(value: str) -> list[dict[str, Any]]:
    return [{"value": value, "type": "work", "primary": True}]


def user_to_scim(attrs: dict[str, str], external_id: str, active: bool = True) -> dict[str, Any]:
    """Build the JSON body for creating a user."""
    body: dict[str, Any] = {
        "schemas": [CORE_USER, ENTERPRISE, HR_EXT],
        "externalId": external_id,
        "userName": attrs["userName"],
        "name": {"givenName": attrs["givenName"], "familyName": attrs["familyName"]},
        "displayName": attrs["displayName"],
        "emails": _email_value(attrs["email"]),
        "title": attrs["title"],
        "active": active,
        ENTERPRISE: {"department": attrs["department"]},
        HR_EXT: {"location": attrs["location"]},
    }
    return body


def user_from_scim(body: dict[str, Any], etag: str | None = None) -> DirectoryUser:
    name = body.get("name") or {}
    emails = body.get("emails") or []
    primary = next((e for e in emails if e.get("primary")), emails[0] if emails else {})
    enterprise = body.get(ENTERPRISE) or {}
    manager = enterprise.get("manager") or {}
    attrs = {
        "userName": body.get("userName", ""),
        "givenName": name.get("givenName", ""),
        "familyName": name.get("familyName", ""),
        "displayName": body.get("displayName", ""),
        "email": primary.get("value", ""),
        "title": body.get("title", ""),
        "department": enterprise.get("department", ""),
        "location": (body.get(HR_EXT) or {}).get("location", ""),
    }
    assert set(attrs) == set(USER_ATTRS)
    return DirectoryUser(
        id=body["id"],
        external_id=body.get("externalId"),
        attrs=attrs,
        active=bool(body.get("active", True)),
        manager_id=manager.get("value"),
        etag=etag or (body.get("meta") or {}).get("version"),
    )


def group_from_scim(body: dict[str, Any], etag: str | None = None) -> DirectoryGroup:
    return DirectoryGroup(
        id=body["id"],
        display_name=body.get("displayName", ""),
        member_ids=frozenset(m["value"] for m in body.get("members") or []),
        etag=etag or (body.get("meta") or {}).get("version"),
    )


def build_user_patch(changes: dict[str, tuple[str, str]]) -> list[dict[str, Any]]:
    """PATCH operations for {attr: (old, new)}: add, replace or remove as the values require."""
    ops: list[dict[str, Any]] = []
    for attr in USER_ATTRS:
        if attr not in changes:
            continue
        old, new = changes[attr]
        path = ATTR_PATHS[attr]
        if not new:
            ops.append({"op": "remove", "path": path})
            continue
        value: Any = _email_value(new) if attr == "email" else new
        ops.append({"op": "add" if not old else "replace", "path": path, "value": value})
    return ops


def set_active_patch(active: bool) -> list[dict[str, Any]]:
    return [{"op": "replace", "path": "active", "value": active}]


def set_manager_patch(manager_id: str | None, had_manager: bool) -> list[dict[str, Any]]:
    if manager_id is None:
        return [{"op": "remove", "path": MANAGER_PATH}]
    return [
        {
            "op": "replace" if had_manager else "add",
            "path": MANAGER_PATH,
            "value": {"value": manager_id},
        }
    ]


def _retry_after(response: httpx.Response) -> float | None:
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None  # an HTTP-date; fall back to our own backoff


class ScimClient:
    """Thin SCIM client. All sleeping goes through the injected `sleeper`."""

    def __init__(
        self,
        http: httpx.Client,
        *,
        sleeper: Sleeper = time.sleep,
        max_retries: int = 3,
        backoff: float = 0.5,
        page_size: int = 100,
    ):
        self._http = http
        self._sleep = sleeper
        self._max_retries = max_retries
        self._backoff = backoff
        self.page_size = page_size

    # -- transport -------------------------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        if_match: str | None = None,
    ) -> httpx.Response:
        headers = {"Accept": "application/scim+json"}
        if if_match:
            headers["If-Match"] = if_match
        attempt = 0
        while True:
            try:
                response = self._http.request(
                    method, path, params=params, json=json, headers=headers
                )
            except httpx.TransportError as exc:
                if attempt >= self._max_retries:
                    raise ScimTransportError(f"{type(exc).__name__}: {exc}") from exc
                self._sleep(self._backoff * (2**attempt))
                attempt += 1
                continue
            if response.status_code in RETRY_STATUSES and attempt < self._max_retries:
                delay = _retry_after(response)
                self._sleep(delay if delay is not None else self._backoff * (2**attempt))
                attempt += 1
                continue
            break
        if response.is_success:
            return response
        detail = _detail(response)
        status = response.status_code
        if status == 404:
            raise ScimNotFound(status, detail)
        if status == 409:
            raise ScimConflict(status, detail)
        if status == 412:
            raise PreconditionFailed(status, detail)
        raise ScimError(status, detail)

    def _list(self, path: str, filter_: str | None) -> list[dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        start = 1
        while True:
            params: dict[str, Any] = {"startIndex": start, "count": self.page_size}
            if filter_:
                params["filter"] = filter_
            body = self._request("GET", path, params=params).json()
            resources = body.get("Resources") or []
            for resource in resources:
                found[resource["id"]] = resource
            start += len(resources)
            if not resources or start > int(body.get("totalResults", 0)):
                return list(found.values())

    # -- users -----------------------------------------------------------------------------

    def list_users(self, filter_: str | None = None) -> list[DirectoryUser]:
        return [user_from_scim(r) for r in self._list("Users", filter_)]

    def find_user_by_external_id(self, external_id: str) -> DirectoryUser | None:
        users = self.list_users(f'externalId eq "{_quote(external_id)}"')
        return users[0] if users else None

    def get_user(self, user_id: str) -> DirectoryUser:
        response = self._request("GET", f"Users/{user_id}")
        return user_from_scim(response.json(), response.headers.get("ETag"))

    def create_user(
        self, attrs: dict[str, str], external_id: str, active: bool = True
    ) -> DirectoryUser:
        response = self._request("POST", "Users", json=user_to_scim(attrs, external_id, active))
        return user_from_scim(response.json(), response.headers.get("ETag"))

    def patch_user(
        self, user_id: str, ops: list[dict[str, Any]], if_match: str | None = None
    ) -> DirectoryUser:
        response = self._request(
            "PATCH",
            f"Users/{user_id}",
            json={"schemas": [PATCH_OP], "Operations": ops},
            if_match=if_match,
        )
        return user_from_scim(response.json(), response.headers.get("ETag"))

    # -- groups ----------------------------------------------------------------------------

    def list_groups(self, filter_: str | None = None) -> list[DirectoryGroup]:
        return [group_from_scim(r) for r in self._list("Groups", filter_)]

    def find_group(self, display_name: str) -> DirectoryGroup | None:
        groups = self.list_groups(f'displayName eq "{_quote(display_name)}"')
        return groups[0] if groups else None

    def get_group(self, group_id: str) -> DirectoryGroup:
        response = self._request("GET", f"Groups/{group_id}")
        return group_from_scim(response.json(), response.headers.get("ETag"))

    def create_group(self, display_name: str) -> DirectoryGroup:
        response = self._request(
            "POST", "Groups", json={"schemas": [CORE_GROUP], "displayName": display_name}
        )
        return group_from_scim(response.json(), response.headers.get("ETag"))

    def patch_group(
        self, group_id: str, ops: list[dict[str, Any]], if_match: str | None = None
    ) -> DirectoryGroup:
        response = self._request(
            "PATCH",
            f"Groups/{group_id}",
            json={"schemas": [PATCH_OP], "Operations": ops},
            if_match=if_match,
        )
        return group_from_scim(response.json(), response.headers.get("ETag"))


def _quote(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _detail(response: httpx.Response) -> str:
    try:
        return str(response.json().get("detail", ""))
    except ValueError:
        return response.text[:200]
