import httpx
import pytest

from jmlguard.fakescim import FakeScim
from jmlguard.scim import (
    PreconditionFailed,
    ScimConflict,
    ScimError,
    ScimNotFound,
    build_user_patch,
    set_manager_patch,
)

ATTRS = {
    "userName": "a@example.test",
    "givenName": "A",
    "familyName": "B",
    "displayName": "A B",
    "email": "a@example.test",
    "title": "Analyst",
    "department": "Data",
    "location": "London",
}


def seeded(n: int) -> FakeScim:
    fake = FakeScim()
    for i in range(n):
        fake.add_user(external_id=f"E{i}", attrs={**ATTRS, "userName": f"u{i}@example.test"})
    return fake


def test_paging_fetches_455_users_in_5_pages_once_each():
    fake = seeded(455)
    users = fake.client(page_size=100).list_users()
    pages = [r for r in fake.log if r.method == "GET"]
    assert len(pages) == 5
    assert len(users) == 455
    assert len({u.id for u in users}) == 455


def test_paging_survives_a_server_that_caps_the_page_size(monkeypatch):
    fake = seeded(25)
    original = fake._list

    def capped(store, query):
        return original(store, {**query, "count": str(min(int(query["count"]), 10))})

    monkeypatch.setattr(fake, "_list", capped)
    users = fake.client(page_size=100).list_users()
    assert len(users) == 25
    assert len([r for r in fake.log if r.method == "GET"]) == 3


def test_429_with_retry_after_sleeps_that_long_and_retries_once():
    fake = seeded(1)
    fake.throttle(at_request=1, count=1, retry_after=2)
    sleeps: list[float] = []
    users = fake.client(sleeper=sleeps.append).list_users()
    assert sleeps == [2]
    assert len(users) == 1
    assert [r.status for r in fake.log] == [429, 200]


def test_5xx_without_retry_after_backs_off_exponentially_then_gives_up():
    fake = seeded(1)
    fake.fail_write(1, count=10, status=503)
    sleeps: list[float] = []
    client = fake.client(sleeper=sleeps.append, max_retries=3, backoff=0.5)
    uid = fake.directory_users()[0].id
    with pytest.raises(ScimError) as err:
        client.patch_user(uid, [{"op": "replace", "path": "title", "value": "x"}])
    assert err.value.status == 503
    assert sleeps == [0.5, 1.0, 2.0]
    assert len(fake.writes) == 4  # first try plus 3 retries


def test_filter_by_external_id_and_missing_resources():
    fake = seeded(5)
    client = fake.client()
    assert client.find_user_by_external_id("E3").external_id == "E3"
    assert client.find_user_by_external_id("nope") is None
    with pytest.raises(ScimNotFound):
        client.get_user("u-99999")


def test_external_id_with_quotes_is_escaped_in_the_filter():
    fake = FakeScim()
    fake.add_user(external_id='we"ird', attrs=ATTRS)
    assert fake.client().find_user_by_external_id('we"ird') is not None


def test_patch_replace_add_and_remove_change_the_resource():
    fake = seeded(1)
    client = fake.client()
    user = client.list_users()[0]
    ops = build_user_patch(
        {"title": ("Analyst", "Lead"), "location": ("London", ""), "department": ("Data", "Ops")}
    )
    updated = client.patch_user(user.id, ops)
    assert updated.attrs["title"] == "Lead"
    assert updated.attrs["department"] == "Ops"
    assert updated.attrs["location"] == ""
    again = client.patch_user(user.id, build_user_patch({"location": ("", "Berlin")}))
    assert again.attrs["location"] == "Berlin"


def test_build_user_patch_picks_the_operation_from_the_values():
    ops = build_user_patch(
        {"title": ("", "Lead"), "department": ("Data", "Ops"), "location": ("London", "")}
    )
    by_path = {o["path"].rsplit(":", 1)[-1]: o["op"] for o in ops}
    assert by_path == {"title": "add", "department": "replace", "location": "remove"}
    assert set_manager_patch(None, True)[0]["op"] == "remove"
    assert set_manager_patch("u1", False)[0]["op"] == "add"
    assert set_manager_patch("u1", True)[0]["op"] == "replace"


def test_if_match_rejects_a_stale_etag_and_accepts_a_fresh_one():
    fake = seeded(1)
    client = fake.client()
    user = client.get_user(fake.directory_users()[0].id)
    client.patch_user(user.id, [{"op": "replace", "path": "title", "value": "B"}], user.etag)
    with pytest.raises(PreconditionFailed):
        client.patch_user(user.id, [{"op": "replace", "path": "title", "value": "C"}], user.etag)
    fresh = client.get_user(user.id)
    assert fresh.attrs["title"] == "B"
    client.patch_user(user.id, [{"op": "replace", "path": "title", "value": "C"}], fresh.etag)


def test_duplicate_username_is_a_conflict():
    fake = seeded(2)
    client = fake.client()
    with pytest.raises(ScimConflict):
        client.create_user({**ATTRS, "userName": "U0@example.test"}, "E-new")


def test_group_membership_add_and_remove():
    fake = seeded(2)
    client = fake.client()
    a, b = [u.id for u in client.list_users()]
    group = client.create_group("dept-data")
    group = client.patch_group(
        group.id, [{"op": "add", "path": "members", "value": [{"value": a}, {"value": b}]}]
    )
    assert group.member_ids == {a, b}
    group = client.patch_group(group.id, [{"op": "remove", "path": f'members[value eq "{a}"]'}])
    assert group.member_ids == {b}
    assert client.find_group("dept-data").id == group.id


def test_http_errors_that_are_not_retryable_surface_immediately():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "bad token"})

    from jmlguard.scim import ScimClient

    client = ScimClient(
        httpx.Client(transport=httpx.MockTransport(handler), base_url="http://x/"),
        sleeper=lambda s: pytest.fail("must not sleep"),
    )
    with pytest.raises(ScimError, match="bad token"):
        client.list_users()


def test_a_transport_error_is_retried_then_raised_as_a_scim_error():
    import httpx

    from jmlguard.scim import ScimClient, ScimTransportError

    attempts = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        raise httpx.ReadTimeout("slow", request=request)

    sleeps: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://scim.test/")
    client = ScimClient(http, sleeper=sleeps.append, max_retries=2, backoff=0.5)
    with pytest.raises(ScimTransportError) as err:
        client.get_user("u-1")
    assert isinstance(err.value, ScimError) and err.value.status == 0
    assert "ReadTimeout" in str(err.value)
    assert len(attempts) == 3 and sleeps == [0.5, 1.0]


def test_a_transport_error_that_clears_is_absorbed():
    import httpx

    from jmlguard.scim import ScimClient

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json={"totalResults": 0, "Resources": []})

    http = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://scim.test/")
    assert ScimClient(http, sleeper=lambda _s: None).list_users() == []
    assert len(calls) == 2
