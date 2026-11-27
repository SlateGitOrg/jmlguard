import pytest
from helpers import RUN_AT, apply_prepared, make_env, plan_today

from jmlguard.apply import ApplyAborted, AuditLog, read_audit
from jmlguard.fakescim import BASE_URL
from jmlguard.plan import Kind


def directory_after(world, *, fault=None, rerun=False, max_retries=2):
    env = make_env(world, max_retries=max_retries)
    try:
        if fault:
            env.fake.fail_write(**fault)
        try:
            apply_prepared(env, plan_today(env))
        except ApplyAborted:
            if not rerun:
                raise
        env.fake.clear_write_fault()
        if rerun:
            apply_prepared(env, plan_today(env))
        return env.fake.snapshot(), env.fake.directory_users(), plan_today(env).plan
    finally:
        env.store.close()


@pytest.fixture(scope="module")
def clean(world):
    return directory_after(world)


def test_clean_run_converges(clean):
    snapshot, users, replan = clean
    assert replan.is_empty
    ids = [u.external_id for u in users]
    assert len(ids) == len(set(ids))


def test_audit_records_before_and_after_for_each_action(env):
    audit = AuditLog()
    prepared = plan_today(env)
    apply_prepared(env, prepared, audit)
    planned = audit.records[0]
    assert planned["event"] == "leavers_planned" and len(planned["leavers"]) == 8
    audit.records = audit.records[1:]
    assert len(audit.records) == len(prepared.plan.actions)
    deact = next(r for r in audit.records if r["kind"] == "DEACTIVATE")
    assert deact["before"]["active"] is True and deact["after"]["active"] is False
    assert deact["status"] == "applied" and deact["effectiveDate"]
    rename = next(r for r in audit.records if r["kind"] == "RENAME")
    assert rename["before"]["userName"] != rename["after"]["userName"]
    assert rename["before"]["id"] == rename["after"]["id"]
    create = next(r for r in audit.records if r["kind"] == "CREATE")
    assert create["before"] is None and create["after"]["externalId"] == create["externalId"]
    orphan = next(r for r in audit.records if r["kind"] == "ORPHAN")
    assert orphan["status"] == "reported"
    assert [r["seq"] for r in audit.records] == list(range(2, len(audit.records) + 2))


def test_audit_log_is_jsonl_on_disk(env, tmp_path):
    path = tmp_path / "audit.jsonl"
    apply_prepared(env, plan_today(env), AuditLog(path))
    on_disk = read_audit(path)
    assert len(on_disk) == len(path.read_text().splitlines())
    assert on_disk[0]["ts"] == RUN_AT.isoformat()
    again = AuditLog(path)  # reopening continues the sequence
    again.append({"event": "note"})
    assert read_audit(path)[-1]["seq"] == len(on_disk) + 1


def test_target_is_reread_and_a_change_made_elsewhere_is_not_rewritten(env):
    prepared = plan_today(env)
    victim = next(a for a in prepared.plan.of_kind(Kind.DEACTIVATE))
    # Someone deactivates the account between planning and applying.
    env.fake.users[victim.user_id]["active"] = False
    audit = AuditLog()
    apply_prepared(env, prepared, audit)
    record = next(
        r
        for r in audit.records
        if r.get("externalId") == victim.external_id and r.get("kind") == "DEACTIVATE"
    )
    assert record["status"] == "skipped" and record["reason"] == "already_current"
    patched = [r for r in env.fake.writes if victim.user_id in r.path]
    assert patched == []


def test_stale_etag_is_retried_with_a_fresh_read(env):
    prepared = plan_today(env)
    target = prepared.plan.of_kind(Kind.UPDATE)[0]
    real_get = env.client.get_user
    calls = {"n": 0}

    def get_then_bump(user_id):
        user = real_get(user_id)
        if user_id == target.user_id and calls["n"] == 0:
            calls["n"] += 1
            res = env.fake.users[user_id]
            res["meta"]["version"] = 'W/"99"'  # a concurrent writer got in after our read
        return user

    env.client.get_user = get_then_bump
    audit = AuditLog()
    apply_prepared(env, prepared, audit)
    assert calls["n"] == 1
    assert plan_today(env).plan.is_empty
    assert any(r.status == 412 for r in env.fake.log)


@pytest.mark.parametrize("applied", [False, True], ids=["lost-before-commit", "lost-after-commit"])
def test_a_500_at_any_single_write_converges_on_rerun_to_the_clean_result(world, clean, applied):
    clean_snapshot, _users, _replan = clean
    env = make_env(world)
    total = (apply_prepared(env, plan_today(env)).applied, env.fake.write_count)[1]
    env.store.close()
    assert total >= 50
    for k in range(1, total + 1):
        snapshot, users, replan = directory_after(
            world, fault={"at": k, "count": 3, "applied": applied}, rerun=True
        )
        assert snapshot == clean_snapshot, f"write {k} (applied={applied})"
        ids = [u.external_id for u in users]
        assert len(ids) == len(set(ids)), f"duplicate account after write {k}"
        assert replan.is_empty


def test_a_failed_write_is_audited_and_the_rest_of_the_plan_still_runs(world):
    env = make_env(world)
    env.fake.fail_write(10, count=3)  # one action fails on all three of its attempts
    audit = AuditLog()
    prepared = plan_today(env)
    with pytest.raises(ApplyAborted) as err:
        apply_prepared(env, prepared, audit)
    assert err.value.result.failed == 1 and err.value.result.applied == 50
    assert not err.value.stopped_early
    failed = [r for r in audit.records if r.get("status") == "failed"]
    assert len(failed) == 1 and "injected fault" in failed[0]["error"]
    # Every leaver was still deactivated even though an earlier write failed.
    assert len([r for r in audit.records if r.get("kind") == "DEACTIVATE"]) == 8
    env.store.close()


def test_a_persistently_failing_create_does_not_block_leaver_deactivation(world):
    env = make_env(world)
    prepared = plan_today(env)
    first_create = prepared.plan.of_kind(Kind.CREATE)[0]
    env.fake.fail_write(1, count=3)  # the first write is a CREATE and fails every attempt
    with pytest.raises(ApplyAborted) as err:
        apply_prepared(env, prepared, AuditLog())
    assert err.value.action == first_create
    users = {u.external_id: u for u in env.fake.directory_users()}
    assert all(not users[a.external_id].active for a in prepared.plan.of_kind(Kind.DEACTIVATE))
    env.store.close()


def test_an_outage_stops_the_run_after_three_failures_in_a_row(world):
    env = make_env(world)
    env.fake.fail_write(1, count=1000)
    with pytest.raises(ApplyAborted) as err:
        apply_prepared(env, plan_today(env), AuditLog())
    assert err.value.stopped_early and len(err.value.failures) == 3
    assert env.fake.write_count == 3 * 3  # three actions, each tried three times
    env.store.close()


def test_a_transport_error_mid_apply_is_audited_as_a_failed_write(world):
    import httpx

    from jmlguard.scim import ScimClient

    env = make_env(world)
    calls = {"writes": 0}
    inner = env.fake.transport()

    def flaky(request: httpx.Request) -> httpx.Response:
        if request.method in ("POST", "PATCH", "PUT"):
            calls["writes"] += 1
            if calls["writes"] >= 4:
                raise httpx.ConnectTimeout("timed out", request=request)
        return inner.handle_request(request)

    http = httpx.Client(base_url=BASE_URL, transport=httpx.MockTransport(flaky))
    client = ScimClient(http, sleeper=lambda _s: None, max_retries=1)
    audit = AuditLog()
    with pytest.raises(ApplyAborted) as err:
        apply_prepared(env, plan_today(env), audit, client=client)
    assert err.value.stopped_early and err.value.error.status == 0
    failed = [r for r in audit.records if r.get("status") == "failed"]
    assert len(failed) == 3 and "ConnectTimeout" in failed[0]["error"]
    env.store.close()


def test_a_transient_500_is_absorbed_by_the_retry(world, clean):
    env = make_env(world)
    env.fake.fail_write(7, count=1, applied=True)  # committed, then a 500: the retry replays it
    apply_prepared(env, plan_today(env))
    assert env.fake.snapshot() == clean[0]
    assert plan_today(env).plan.is_empty
    env.store.close()


def test_apply_does_not_record_a_baseline_when_it_aborts(world):
    env = make_env(world)
    env.fake.fail_write(5, count=3)
    with pytest.raises(ApplyAborted):
        apply_prepared(env, plan_today(env))
    assert env.store.latest().as_of == world.yesterday
    env.store.close()


def test_a_missing_group_is_created_on_demand(env):
    for gid in [g for g, v in env.fake.groups.items() if v["displayName"] == "dept-legal"]:
        members = env.fake.groups[gid]["members"]
        del env.fake.groups[gid]
        assert isinstance(members, list)
    apply_prepared(env, plan_today(env))
    assert plan_today(env).plan.is_empty
    assert any(g["displayName"] == "dept-legal" for g in env.fake.groups.values())
