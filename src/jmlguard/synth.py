"""Seeded HR exports and a matching directory, with the day's changes planted on purpose.

The world is synthetic. `generate()` builds yesterday's HR state (450 employees), today's export
(455 rows) and the planted differences between them; `seed_fake()` loads a FakeScim with the
directory as it stood after yesterday's sync, plus five protected accounts.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import date, timedelta

from jmlguard.desired import Mapping, derive_attrs, derive_groups, mapping_from_dict
from jmlguard.fakescim import FakeScim
from jmlguard.hr import dump_hr_csv
from jmlguard.models import Employee

SEED = 31
AS_OF = date(2026, 11, 23)
EMPLOYEES = 450
MAX_DEPTH = 6

DEPARTMENTS = [
    "Engineering",
    "Product",
    "Design",
    "Data",
    "Security",
    "IT Operations",
    "Finance",
    "People",
    "Legal",
    "Marketing",
    "Sales",
    "Customer Success",
    "Support",
    "Executive",
]
LOCATIONS = ["London", "New York", "Austin", "Berlin", "Singapore", "Sydney"]
GIVEN = (
    "Ada Ben Cara Dev Elin Femi Gus Hana Ivo Jun Kai Lena Milo Nia Omar Pia Quin Rosa Sam Tess "
    "Uma Vik Wren Xan Yara Zoe Aria Boaz Cleo Dmitri Esme Finn Gia Hugo Isla Jonah Kira Leo "
    "Mara Noor"
).split()
FAMILY = (
    "Adler Brandt Castro Dube Ekwu Frost Garza Hale Ibarra Jensen Kovac Lund Mori Novak Ortiz "
    "Pillai Quist Rossi Sato Tran Ueda Varga Weiss Xu Yilmaz Zhou Abbott Bianchi Chaudhry Doyle "
    "Eriksen Fontaine Grant Haas Imai Joshi Keane Lopez Mbeki Nakamura"
).split()
IC_TITLES = {
    "Engineering": ["Software Engineer", "Site Reliability Engineer", "QA Engineer"],
    "Product": ["Product Analyst", "Associate Product Owner"],
    "Design": ["Product Designer", "Design Researcher"],
    "Data": ["Data Analyst", "Analytics Engineer"],
    "Security": ["Security Analyst", "Detection Engineer"],
    "IT Operations": ["Systems Administrator", "Service Desk Analyst"],
    "Finance": ["Accountant", "Financial Analyst"],
    "People": ["Recruiter", "People Partner"],
    "Legal": ["Paralegal", "Contracts Specialist"],
    "Marketing": ["Content Specialist", "Demand Analyst"],
    "Sales": ["Account Executive", "Sales Engineer"],
    "Customer Success": ["Success Associate", "Onboarding Specialist"],
    "Support": ["Support Engineer", "Support Associate"],
    "Executive": ["Executive Assistant"],
}
PROTECTED = [
    ("svc-backup", "svc-backup@example.test"),
    ("svc-monitor", "svc-monitor@example.test"),
    ("svc-deploy", "svc-deploy@example.test"),
    ("bg-admin-1", "bg-admin-1@example.test"),
    ("bg-admin-2", "bg-admin-2@example.test"),
]

DEMO_MAPPING = {
    "username": "{email}",
    "attributes": {
        "givenName": "{given_name}",
        "familyName": "{family_name}",
        "displayName": "{given_name} {family_name}",
        "email": "{email}",
        "title": "{title}",
        "department": "{department}",
        "location": "{location}",
    },
    "groups": [
        {"kind": "department", "name": "dept-{value}"},
        {"kind": "location", "name": "loc-{value}"},
        {"kind": "title_contains", "text": "Manager", "name": "managers"},
    ],
    "protected": {
        "external_ids": ["bg-admin-1", "bg-admin-2"],
        "external_id_prefixes": ["svc-"],
        "user_name_prefixes": [],
    },
    "guards": {
        "mass_deactivation_min": 5,
        "mass_deactivation_pct": 3,
        "row_drop_pct": 10,
        "attribute_change_pct": 20,
    },
    "sla": {"max_business_days": 1, "holidays": ["2026-11-26", "2026-12-25"]},
}


def demo_mapping() -> Mapping:
    return mapping_from_dict(DEMO_MAPPING)


@dataclass(frozen=True, slots=True)
class SynthWorld:
    as_of: date
    yesterday: date
    yesterday_hr: list[Employee]
    today_hr: list[Employee]
    planted: dict[str, tuple[str, ...]]


def depth_map(employees: list[Employee]) -> dict[str, int]:
    manager = {e.employee_id: e.manager_id for e in employees}
    depths: dict[str, int] = {}

    def depth(eid: str) -> int:
        if eid not in depths:
            parent = manager[eid]
            depths[eid] = 0 if parent is None else depth(parent) + 1
        return depths[eid]

    for eid in manager:
        depth(eid)
    return depths


def export_order(employees: list[Employee]) -> list[Employee]:
    """Managers before their reports, as an HR system lists a hierarchy: (depth, id)."""
    depths = depth_map(employees)
    return sorted(employees, key=lambda e: (depths[e.employee_id], e.employee_id))


def truncate_export(csv_text: str, rows: int) -> str:
    """Keep the header and the first `rows` data rows, as a job that died part way would."""
    lines = csv_text.splitlines(keepends=True)
    return "".join(lines[: rows + 1])


def _build_tree(rng: random.Random) -> list[tuple[str, str | None, int]]:
    nodes: list[tuple[str, str | None, int]] = []
    for i in range(1, EMPLOYEES + 1):
        eid = f"E{i:04d}"
        if i <= MAX_DEPTH + 1:  # a chain so the tree reaches full depth
            nodes.append((eid, None if i == 1 else f"E{i - 1:04d}", i - 1))
            continue
        parents = [n for n in nodes if n[2] < MAX_DEPTH]
        parent = rng.choice(parents)
        nodes.append((eid, parent[0], parent[2] + 1))
    return nodes


def _make_email(given: str, family: str, taken: set[str]) -> str:
    base = f"{given}.{family}".lower()
    email, n = f"{base}@example.test", 1
    while email in taken:
        n += 1
        email = f"{base}{n}@example.test"
    taken.add(email)
    return email


def _title(rng: random.Random, dept: str, depth: int, has_reports: bool) -> str:
    if not has_reports:
        return rng.choice(IC_TITLES[dept])
    if depth == 0:
        return "Chief Executive Officer"
    if depth == 1:
        return f"VP of {dept}"
    if depth == 2:
        return f"Director of {dept}"
    return f"Senior {dept} Manager" if depth >= 4 else f"{dept} Manager"


def generate(seed: int = SEED, as_of: date = AS_OF) -> SynthWorld:
    """Build the world. The same seed always gives the same employees, ids and planted changes."""
    rng = random.Random(seed)
    nodes = _build_tree(rng)
    has_reports = {m for _, m, _ in nodes if m}
    real_depts = [d for d in DEPARTMENTS if d != "Executive"]
    taken: set[str] = set()
    names: set[tuple[str, str]] = set()
    dept_of: dict[str, str] = {}
    base: list[Employee] = []
    for eid, manager, depth in nodes:
        if manager is None:
            dept = "Executive"
        elif dept_of[manager] != "Executive" and rng.random() < 0.8:
            dept = dept_of[manager]
        else:
            dept = rng.choice(real_depts)
        dept_of[eid] = dept
        while True:
            given, family = rng.choice(GIVEN), rng.choice(FAMILY)
            if (given, family) not in names:
                names.add((given, family))
                break
        start = date(2015, 1, 1) + timedelta(days=rng.randrange(0, 4000))
        base.append(
            Employee(
                employee_id=eid,
                email=_make_email(given, family, taken),
                given_name=given,
                family_name=family,
                department=dept,
                title=_title(rng, dept, depth, eid in has_reports),
                location=rng.choice(LOCATIONS),
                manager_id=manager,
                status="active",
                start_date=start,
                end_date=None,
            )
        )
    by_id = {e.employee_id: e for e in base}
    depths = {n[0]: n[2] for n in nodes}

    leaves = sorted(e.employee_id for e in base if e.employee_id not in has_reports)
    rng.shuffle(leaves)
    take = iter(leaves)

    def pick(n: int) -> list[str]:
        return [next(take) for _ in range(n)]

    movers, renames = pick(5), pick(2)
    leavers, future_leaver = pick(8), pick(1)
    historical, rehire, orphan = pick(12), pick(1), pick(1)

    yesterday_hr = {e.employee_id: e for e in base}
    for eid in historical:
        end = date(2026, 1, 5) + timedelta(days=rng.randrange(0, 290))
        yesterday_hr[eid] = replace(by_id[eid], status="terminated", end_date=end)
    yesterday_hr[rehire[0]] = replace(
        by_id[rehire[0]], status="terminated", end_date=date(2026, 10, 30)
    )

    today = dict(yesterday_hr)
    del today[orphan[0]]
    today[rehire[0]] = by_id[rehire[0]]
    leaver_ends = [as_of, as_of, as_of - timedelta(days=1)]
    leaver_ends += [as_of - timedelta(days=3)] * 4 + [as_of - timedelta(days=5)]
    for eid, end in zip(leavers, leaver_ends, strict=True):
        today[eid] = replace(by_id[eid], status="terminated", end_date=end)
    today[future_leaver[0]] = replace(
        by_id[future_leaver[0]], status="terminated", end_date=as_of + timedelta(days=7)
    )
    for eid in movers:
        old = by_id[eid]
        new_dept = rng.choice([d for d in real_depts if d != old.department])
        today[eid] = replace(old, department=new_dept)
    for eid in renames:
        old = by_id[eid]
        family = rng.choice([f for f in FAMILY if f != old.family_name])
        email = _make_email(old.given_name, family, taken)
        today[eid] = replace(old, family_name=family, email=email)

    managers = sorted(eid for eid in has_reports if depths[eid] <= MAX_DEPTH - 2 and eid != "E0001")
    joiner_managers = rng.sample(managers, 5)
    joiners: list[Employee] = []
    for i in range(6):
        eid = f"E{EMPLOYEES + 1 + i:04d}"
        # Joiner 1 reports to joiner 0, who is the only joiner that manages anyone.
        manager = f"E{EMPLOYEES + 1:04d}" if i == 1 else joiner_managers[max(i - 1, 0)]
        dept = rng.choice(real_depts)
        while True:
            given, family = rng.choice(GIVEN), rng.choice(FAMILY)
            if (given, family) not in names:
                names.add((given, family))
                break
        title = f"Senior {dept} Manager" if i == 0 else rng.choice(IC_TITLES[dept])
        joiners.append(
            Employee(
                employee_id=eid,
                email=_make_email(given, family, taken),
                given_name=given,
                family_name=family,
                department=dept,
                title=title,
                location=rng.choice(LOCATIONS),
                manager_id=manager,
                status="active",
                start_date=as_of - timedelta(days=rng.randrange(0, 3)),
                end_date=None,
            )
        )
    for joiner in joiners:
        today[joiner.employee_id] = joiner

    planted = {
        "joiners": tuple(j.employee_id for j in joiners),
        "leavers": tuple(sorted(leavers)),
        "future_leaver": tuple(future_leaver),
        "movers": tuple(sorted(movers)),
        "renames": tuple(sorted(renames)),
        "rehire": tuple(rehire),
        "orphan": tuple(orphan),
        "historical_leavers": tuple(sorted(historical)),
    }
    return SynthWorld(
        as_of=as_of,
        yesterday=as_of - timedelta(days=1),
        yesterday_hr=export_order(list(yesterday_hr.values())),
        today_hr=export_order(list(today.values())),
        planted=planted,
    )


def seed_fake(world: SynthWorld, fake: FakeScim, mapping: Mapping | None = None) -> None:
    """Load the directory as it stood after yesterday's sync, plus the protected accounts."""
    mapping = mapping or demo_mapping()
    ids: dict[str, str] = {}
    members: dict[str, list[str]] = {}
    for emp in sorted(world.yesterday_hr, key=lambda e: e.employee_id):
        uid = fake.add_user(
            external_id=emp.employee_id,
            attrs=derive_attrs(emp, mapping),
            active=emp.status == "active",
        )
        ids[emp.employee_id] = uid
        for group in derive_groups(emp, mapping):
            members.setdefault(group, []).append(uid)
    for emp in world.yesterday_hr:
        if emp.manager_id:
            fake.set_manager(ids[emp.employee_id], ids[emp.manager_id])
    admins: list[str] = []
    for external_id, user_name in PROTECTED:
        local = external_id
        uid = fake.add_user(
            external_id=external_id,
            attrs={
                "userName": user_name,
                "givenName": local,
                "familyName": "account",
                "displayName": local,
                "email": user_name,
                "title": "",
                "department": "IT Operations",
                "location": "",
            },
        )
        admins.append(uid)
    for name in sorted(members):
        fake.add_group(name, members[name])
    fake.add_group("platform-admins", admins)
    fake.log.clear()


__all__ = [
    "AS_OF",
    "DEMO_MAPPING",
    "SEED",
    "SynthWorld",
    "demo_mapping",
    "dump_hr_csv",
    "export_order",
    "generate",
    "seed_fake",
    "truncate_export",
]
