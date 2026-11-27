from collections import Counter
from dataclasses import replace

import pytest
from helpers import apply_prepared, make_env, plan_today

from jmlguard.desired import build_desired
from jmlguard.hr import dump_hr_csv
from jmlguard.models import Directory
from jmlguard.pipeline import read_directory
from jmlguard.plan import STAGE, Kind, PlanConflict, build_plan
from jmlguard.synth import PROTECTED


def test_planted_day_has_exactly_the_planted_actions(env):
    plan = plan_today(env).plan
    counts = plan.counts()
    assert counts["CREATE"] == 6
    assert counts["DEACTIVATE"] == 8
    assert counts["RENAME"] == 2
    assert counts["REACTIVATE"] == 1
    assert counts["UPDATE"] == 5
    assert counts["ORPHAN"] == 1
    assert counts["SET_MANAGER"] == 6  # the joiners only
    p = env.world.planted
    assert {a.external_id for a in plan.of_kind(Kind.CREATE)} == set(p["joiners"])
    assert {a.external_id for a in plan.of_kind(Kind.DEACTIVATE)} == set(p["leavers"])
    assert {a.external_id for a in plan.of_kind(Kind.RENAME)} == set(p["renames"])
    assert [a.external_id for a in plan.of_kind(Kind.REACTIVATE)] == list(p["rehire"])
    assert [a.external_id for a in plan.of_kind(Kind.ORPHAN)] == list(p["orphan"])
    # The future-dated leaver and the already-deactivated leavers are left alone.
    touched = {a.external_id for a in plan.actions}
    assert not touched & set(p["future_leaver"])
    assert not touched & set(p["historical_leavers"])


def test_each_department_mover_gets_one_update_one_group_remove_one_group_add(env):
    plan = plan_today(env).plan
    for eid in env.world.planted["movers"]:
        mine = [a for a in plan.actions if a.external_id == eid]
        kinds = Counter(a.kind for a in mine)
        assert kinds == {Kind.UPDATE: 1, Kind.GROUP_REMOVE: 1, Kind.GROUP_ADD: 1}
        update = next(a for a in mine if a.kind is Kind.UPDATE)
        assert [c[0] for c in update.changes] == ["department"]
        removed = next(a for a in mine if a.kind is Kind.GROUP_REMOVE).group
        added = next(a for a in mine if a.kind is Kind.GROUP_ADD).group
        assert removed.startswith("dept-") and added.startswith("dept-") and removed != added


def test_protected_accounts_get_no_action_at_all(env):
    plan = plan_today(env).plan
    protected = {ext for ext, _ in PROTECTED}
    assert len(protected) == 5
    assert not {a.external_id for a in plan.actions} & protected


def test_protected_accounts_are_untouched_even_when_hr_lists_them_as_terminated(env):
    ghost = replace(
        env.world.today_hr[0],
        employee_id="svc-backup",
        email="svc-backup@example.test",
        manager_id=None,
        status="terminated",
        end_date=env.world.as_of,
    )
    prepared = plan_today(env, dump_hr_csv([*env.world.today_hr, ghost]))
    assert "svc-backup" not in {a.external_id for a in prepared.plan.actions}
    apply_prepared(env, prepared)
    users = {u.external_id: u for u in env.fake.directory_users()}
    assert users["svc-backup"].active


def test_email_change_is_a_rename_on_the_same_scim_id(env):
    before = {u.external_id: u for u in env.fake.directory_users()}
    plan = plan_today(env).plan
    assert not {a.external_id for a in plan.of_kind(Kind.CREATE)} & set(
        env.world.planted["renames"]
    )
    for action in plan.of_kind(Kind.RENAME):
        assert action.user_id == before[action.external_id].id
        assert {"userName", "email", "familyName", "displayName"} == set(action.change_map())
    apply_prepared(env, plan_today(env))
    after = {u.external_id: u for u in env.fake.directory_users()}
    for eid in env.world.planted["renames"]:
        assert after[eid].id == before[eid].id
        assert after[eid].attrs["userName"] != before[eid].attrs["userName"]
    assert len(after) == len(set(u.id for u in after.values()))


def test_joiner_with_a_joiner_manager_is_created_after_and_linked_to_the_new_id(env):
    joiners = env.world.planted["joiners"]
    manager, report = joiners[0], joiners[1]
    prepared = plan_today(env)
    creates = [a.external_id for a in prepared.plan.of_kind(Kind.CREATE)]
    assert creates.index(manager) < creates.index(report)
    link = next(a for a in prepared.plan.of_kind(Kind.SET_MANAGER) if a.external_id == report)
    assert link.manager_external_id == manager
    apply_prepared(env, prepared)
    users = {u.external_id: u for u in env.fake.directory_users()}
    assert users[report].manager_id == users[manager].id
    assert users[manager].id != users[report].id


def test_actions_run_in_stage_order_with_deactivations_last(env):
    plan = plan_today(env).plan
    ranks = [STAGE[a.kind] for a in plan.actions]
    assert ranks == sorted(ranks)
    kinds = [a.kind for a in plan.actions]
    assert kinds[0] is Kind.CREATE
    last_write = max(i for i, k in enumerate(kinds) if k is Kind.DEACTIVATE)
    assert all(k in (Kind.DEACTIVATE, Kind.ORPHAN) for k in kinds[kinds.index(Kind.DEACTIVATE) :])
    assert last_write < kinds.index(Kind.ORPHAN)
    assert kinds.index(Kind.REACTIVATE) > max(i for i, k in enumerate(kinds) if k is Kind.CREATE)


def test_planning_is_deterministic(env):
    assert plan_today(env).plan == plan_today(env).plan


def legacy_attrs(user_name):
    return {
        "userName": user_name,
        "givenName": "Old",
        "familyName": "Account",
        "displayName": "Old Account",
        "email": user_name,
        "title": "",
        "department": "",
        "location": "",
    }


def test_an_account_with_the_right_email_but_another_external_id_is_not_adopted(env):
    joiner = next(e for e in env.world.today_hr if e.employee_id == env.world.planted["joiners"][2])
    env.fake.add_user(external_id="legacy-1", attrs=legacy_attrs(joiner.email))
    plan = plan_today(env).plan
    held = plan.of_kind(Kind.CONFLICT)
    assert [a.external_id for a in held] == [joiner.employee_id]
    assert "already held" in held[0].detail
    assert not [a for a in plan.actions if a.external_id == joiner.employee_id and a.mutating]
    assert len(plan.of_kind(Kind.CREATE)) == 5 and len(plan.of_kind(Kind.DEACTIVATE)) == 8
    assert plan.is_empty is False


def test_a_rehire_under_a_new_id_clashing_with_a_leaver_holds_back_only_that_joiner(env):
    """A joiner whose userName a deactivated leaver holds must not block anyone else."""
    joiner_id = env.world.planted["joiners"][2]
    joiner = next(e for e in env.world.today_hr if e.employee_id == joiner_id)
    leaver_id = env.world.planted["historical_leavers"][0]
    leaver = next(u for u in env.fake.directory_users() if u.external_id == leaver_id)
    assert not leaver.active
    env.fake.users[leaver.id]["userName"] = joiner.email
    prepared = plan_today(env)
    kinds = prepared.plan.counts()
    assert kinds["CONFLICT"] == 1 and kinds["CREATE"] == 5 and kinds["DEACTIVATE"] == 8
    apply_prepared(env, prepared)
    again = plan_today(env).plan  # nothing else is left to write; the clash is reported every night
    assert again.is_empty and again.counts() == {"ORPHAN": 1, "CONFLICT": 1}
    env.fake.users[leaver.id]["userName"] = "someone.else@example.test"  # a person fixes it
    assert {a.external_id for a in plan_today(env).plan.writes} == {joiner_id}


def test_a_held_back_manager_takes_the_reports_link_with_it(env):
    joiners = set(env.world.planted["joiners"])
    report_id, manager_id = next(
        (e.employee_id, e.manager_id)
        for e in env.world.today_hr
        if e.employee_id in joiners and e.manager_id in joiners
    )
    manager = next(e for e in env.world.today_hr if e.employee_id == manager_id)
    env.fake.add_user(external_id="legacy-1", attrs=legacy_attrs(manager.email))
    plan = plan_today(env).plan
    assert [a.external_id for a in plan.of_kind(Kind.CONFLICT)] == [manager_id]
    assert not [a for a in plan.of_kind(Kind.SET_MANAGER) if a.manager_external_id == manager_id]
    assert any(a.kind is Kind.CREATE and a.external_id == report_id for a in plan.actions)


def test_after_apply_the_plan_is_empty_and_external_ids_are_unique(env):
    apply_prepared(env, plan_today(env))
    again = plan_today(env)
    assert again.plan.is_empty
    assert again.plan.writes == ()
    assert again.plan.counts() == {"ORPHAN": 1}
    ids = [u.external_id for u in env.fake.directory_users()]
    assert len(ids) == len(set(ids)) == 455 + 6


def test_unmanaged_groups_are_never_edited(env):
    apply_prepared(env, plan_today(env))
    admins = next(g for g in env.fake.groups.values() if g["displayName"] == "platform-admins")
    assert len(admins["members"]) == 5


def test_a_user_pointing_at_an_unknown_manager_is_repointed():
    from jmlguard.synth import generate

    env = make_env(generate(31))
    try:
        victim = next(u for u in env.fake.directory_users() if u.external_id == "E0010")
        env.fake.set_manager(victim.id, "u-does-not-exist")
        plan = plan_today(env).plan
        fixes = [a for a in plan.of_kind(Kind.SET_MANAGER) if a.external_id == "E0010"]
        assert len(fixes) == 1 and fixes[0].manager_external_id is not None
    finally:
        env.store.close()


def test_duplicate_external_ids_in_the_directory_refuse_the_plan(env):
    users = list(read_directory(env.client).users)
    clone = replace(users[0], id="u-dup")
    desired = build_desired(env.world.today_hr, env.mapping, env.world.as_of)
    with pytest.raises(PlanConflict, match="share externalId"):
        build_plan(desired, Directory((*users, clone)), env.mapping, env.world.as_of)
