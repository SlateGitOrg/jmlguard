from collections import Counter

from jmlguard.hr import dump_hr_csv, load_hr
from jmlguard.synth import depth_map, export_order, generate, truncate_export


def test_sizes_and_shape(world):
    assert len(world.yesterday_hr) == 450
    assert len(world.today_hr) == 455
    assert len({e.department for e in world.yesterday_hr}) == 14
    assert len({e.location for e in world.yesterday_hr}) == 6
    assert max(depth_map(world.yesterday_hr).values()) == 6


def test_the_generator_is_deterministic_and_seed_sensitive(world):
    assert dump_hr_csv(generate(31).today_hr) == dump_hr_csv(world.today_hr)
    assert dump_hr_csv(generate(32).today_hr) != dump_hr_csv(world.today_hr)


def test_both_exports_pass_validation(world):
    assert len(load_hr(dump_hr_csv(world.yesterday_hr))) == 450
    assert len(load_hr(dump_hr_csv(world.today_hr))) == 455


def test_planted_counts(world):
    p = world.planted
    assert [len(p[k]) for k in ("joiners", "leavers", "future_leaver", "movers", "renames")] == [
        6,
        8,
        1,
        5,
        2,
    ]
    assert len(p["rehire"]) == len(p["orphan"]) == 1
    today = {e.employee_id: e for e in world.today_hr}
    assert p["orphan"][0] not in today
    assert today[p["rehire"][0]].status == "active"
    assert today[p["future_leaver"][0]].end_date > world.as_of
    assert Counter(today[i].status for i in p["leavers"]) == {"terminated": 8}
    joiner_managers = {today[j].manager_id for j in p["joiners"]}
    assert p["joiners"][0] in joiner_managers  # one joiner manages another


def test_exports_list_managers_before_their_reports(world):
    seen = set()
    for e in world.today_hr:
        assert e.manager_id is None or e.manager_id in seen
        seen.add(e.employee_id)
    assert export_order(list(reversed(world.today_hr))) == world.today_hr


def test_truncate_keeps_whole_rows(world):
    csv = dump_hr_csv(world.today_hr)
    cut = truncate_export(csv, 212)
    assert len(cut.splitlines()) == 213
    assert len(load_hr(cut)) == 212  # a prefix of a hierarchy export is still consistent
