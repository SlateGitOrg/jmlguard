"""Random HR exports against random directory states: one apply must converge."""

from datetime import UTC, date, datetime

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jmlguard.apply import ApplyAborted, AuditLog, apply_plan
from jmlguard.desired import build_desired, derive_attrs, derive_groups
from jmlguard.fakescim import FakeScim
from jmlguard.models import Employee
from jmlguard.pipeline import read_directory
from jmlguard.plan import build_plan
from jmlguard.synth import demo_mapping

AS_OF = date(2026, 11, 23)
DEPARTMENTS = ["Data", "Legal", "IT Operations"]
LOCATIONS = ["London", "Berlin"]
TITLES = ["Analyst", "Team Manager", "Lead"]
MANAGED_GROUPS = [
    "dept-data",
    "dept-legal",
    "dept-it-operations",
    "loc-london",
    "loc-berlin",
    "managers",
]
STALE_GROUPS = ["dept-retired", "loc-atlantis"]
MAPPING = demo_mapping()


def clock():
    return datetime(2026, 11, 23, 2, 0, tzinfo=UTC)


def draw_employees(data, n):
    employees = []
    for i in range(n):
        shape = data.draw(st.sampled_from(["active", "terminated", "future_end", "pending"]))
        start, end, status = date(2024, 1, 1), None, "active"
        if shape == "terminated":
            status, end = "terminated", date(2026, 11, data.draw(st.integers(1, 23)))
        elif shape == "future_end":
            status, end = "terminated", date(2026, 11, data.draw(st.integers(24, 30)))
        elif shape == "pending":
            start = date(2026, 12, data.draw(st.integers(1, 20)))
        # Any employee can be anyone's manager, so self-management and cycles occur, and some
        # managers are not in the export at all.
        manager = data.draw(st.none() | st.sampled_from([*(f"E{j}" for j in range(n)), "E-gone"]))
        employees.append(
            Employee(
                employee_id=f"E{i}",
                email=f"e{i}@example.test",
                given_name=data.draw(st.sampled_from(["Ada", "Ben"])),
                family_name=data.draw(st.sampled_from(["Adler", "Brandt"])),
                department=data.draw(st.sampled_from(DEPARTMENTS)),
                title=data.draw(st.sampled_from(TITLES)),
                location=data.draw(st.sampled_from(LOCATIONS)),
                manager_id=manager,
                status=status,
                start_date=start,
                end_date=end,
            )
        )
    return employees


def build_directory(data, employees):
    fake = FakeScim()
    ids = {}
    for emp in employees:
        if not data.draw(st.booleans()):
            continue
        attrs = derive_attrs(emp, MAPPING)
        for key in ("givenName", "familyName", "title", "department", "location"):
            if data.draw(st.booleans()):
                attrs[key] = "stale"
        if data.draw(st.booleans()):
            attrs["userName"] = attrs["email"] = f"old-{emp.employee_id.lower()}@example.test"
        ids[emp.employee_id] = fake.add_user(
            external_id=emp.employee_id, attrs=attrs, active=data.draw(st.booleans())
        )
    extras = []
    for k in range(data.draw(st.integers(0, 2))):
        attrs = derive_attrs(employees[0], MAPPING)
        attrs["userName"] = attrs["email"] = f"orphan{k}@example.test"
        extras.append(fake.add_user(external_id=f"X{k}", attrs=attrs))
    protected_attrs = {**derive_attrs(employees[0], MAPPING), "userName": "svc-1@example.test"}
    protected = fake.add_user(external_id="svc-1", attrs=protected_attrs, active=False)
    everyone = [*ids.values(), *extras, protected]
    for uid in ids.values():
        choice = data.draw(st.sampled_from(["none", "other", "bogus"]))
        if choice == "other":
            fake.set_manager(uid, data.draw(st.sampled_from(everyone)))
        elif choice == "bogus":
            fake.set_manager(uid, "u-bogus")
    for name in [*MANAGED_GROUPS, *STALE_GROUPS, "vpn-users"]:
        members = [uid for uid in everyone if data.draw(st.booleans())]
        if members or data.draw(st.booleans()):
            fake.add_group(name, members)
    return fake, ids


def converge(fake, employees):
    client = fake.client(sleeper=lambda _s: None, max_retries=0)
    directory = read_directory(client)
    desired = build_desired(employees, MAPPING, AS_OF)
    plan = build_plan(desired, directory, MAPPING, AS_OF)
    apply_plan(plan, directory, client, AuditLog(), clock=clock, run_id="prop")
    return desired


@settings(
    max_examples=100,
    deadline=None,
    derandomize=True,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(st.data())
def test_random_states_converge_after_one_apply(data):
    employees = draw_employees(data, data.draw(st.integers(1, 8)))
    fake, _ids = build_directory(data, employees)
    protected_before = fake.snapshot()["users"]["svc-1"]
    unmanaged_before = {
        g["displayName"]: sorted(m["value"] for m in g["members"])
        for g in fake.groups.values()
        if g["displayName"] == "vpn-users"
    }

    if data.draw(st.booleans()):
        # An interrupted run: one write fails (before or after the server committed) and the
        # run may stop early; the rerun must still converge.
        fake.fail_write(
            at=data.draw(st.integers(1, 6)),
            count=data.draw(st.integers(1, 3)),
            applied=data.draw(st.booleans()),
        )
        try:
            converge(fake, employees)
        except ApplyAborted:
            pass
        fake.clear_write_fault()

    desired = converge(fake, employees)

    client = fake.client(sleeper=lambda _s: None)
    replan = build_plan(desired, read_directory(client), MAPPING, AS_OF)
    assert replan.is_empty, replan.writes

    users = fake.directory_users()
    external_ids = [u.external_id for u in users]
    assert len(external_ids) == len(set(external_ids))
    by_ext = {u.external_id: u for u in users}
    memberships = {
        g["displayName"]: {m["value"] for m in g["members"]} for g in fake.groups.values()
    }
    emp_by_id = {e.employee_id: e for e in employees}
    for ext, want in desired.users.items():
        if not want.active and ext not in by_ext:
            continue
        user = by_ext[ext]
        assert user.active is want.active
        if want.active:
            assert user.attrs == want.attrs
            assert {
                g
                for g, m in memberships.items()
                if user.id in m and g in MANAGED_GROUPS + STALE_GROUPS
            } == derive_groups(emp_by_id[ext], MAPPING)
    id_to_ext = {u.id: u.external_id for u in users}
    for ext, want in desired.users.items():
        if want.active:
            manager = want.manager_external_id
            expected = manager if manager in by_ext else None
            assert id_to_ext.get(by_ext[ext].manager_id) == expected
    assert fake.snapshot()["users"]["svc-1"] == protected_before
    assert {
        g["displayName"]: sorted(m["value"] for m in g["members"])
        for g in fake.groups.values()
        if g["displayName"] == "vpn-users"
    } == {k: v for k, v in unmanaged_before.items()}

    # A second apply of the (empty) plan writes nothing.
    writes_before = fake.write_count
    converge(fake, employees)
    assert fake.write_count == writes_before
