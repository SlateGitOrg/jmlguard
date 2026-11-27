from datetime import date
from pathlib import Path

import pytest

from jmlguard.desired import (
    DesiredError,
    MappingError,
    build_desired,
    derive_groups,
    is_active,
    load_mapping,
    mapping_from_dict,
    slug,
)
from jmlguard.models import Employee
from jmlguard.synth import DEMO_MAPPING, demo_mapping

EXAMPLE = Path(__file__).parent.parent / "examples" / "mapping.yaml"


def emp(eid="E1", **kw):
    base = dict(
        employee_id=eid,
        email=f"{eid.lower()}@example.test",
        given_name="Ada",
        family_name="Adler",
        department="IT Operations",
        title="Senior Support Manager",
        location="New York",
        manager_id=None,
        status="active",
        start_date=date(2024, 1, 1),
        end_date=None,
    )
    base.update(kw)
    return Employee(**base)


def test_example_mapping_file_matches_the_demo_mapping():
    assert load_mapping(EXAMPLE) == demo_mapping()


def test_username_attributes_and_groups_are_derived():
    mapping = demo_mapping()
    desired = build_desired([emp()], mapping, date(2026, 11, 23))
    user = desired.users["E1"]
    assert user.attrs == {
        "userName": "e1@example.test",
        "givenName": "Ada",
        "familyName": "Adler",
        "displayName": "Ada Adler",
        "email": "e1@example.test",
        "title": "Senior Support Manager",
        "department": "IT Operations",
        "location": "New York",
    }
    assert user.groups == {"dept-it-operations", "loc-new-york", "managers"}


def test_title_rule_is_case_insensitive_and_only_matches_the_text():
    mapping = demo_mapping()
    assert "managers" in derive_groups(emp(title="regional MANAGER"), mapping)
    assert "managers" not in derive_groups(emp(title="Engineer"), mapping)


def test_username_template_can_use_other_fields():
    raw = {**DEMO_MAPPING, "username": "{given_name}.{family_name}@corp.test"}
    desired = build_desired([emp()], mapping_from_dict(raw), date(2026, 11, 23))
    assert desired.users["E1"].attrs["userName"] == "ada.adler@corp.test"


def test_active_follows_the_dates():
    today = date(2026, 11, 23)
    assert is_active(emp(), today)
    assert not is_active(emp(start_date=date(2026, 11, 24)), today)
    assert is_active(emp(status="terminated", end_date=date(2026, 11, 24)), today)
    assert not is_active(emp(status="terminated", end_date=today), today)


def test_pending_joiners_are_not_provisioned_but_are_known_to_hr():
    desired = build_desired([emp(start_date=date(2027, 1, 4))], demo_mapping(), date(2026, 11, 23))
    assert desired.users == {}
    assert desired.hr_ids == {"E1"}


def test_protected_ids_never_become_desired_users():
    desired = build_desired([emp("svc-backup"), emp("E2")], demo_mapping(), date(2026, 11, 23))
    assert set(desired.users) == {"E2"}


def test_two_people_deriving_the_same_username_is_an_error():
    raw = {**DEMO_MAPPING, "username": "{given_name}@corp.test"}
    with pytest.raises(DesiredError, match="derived for both E1 and E2"):
        build_desired([emp("E1"), emp("E2")], mapping_from_dict(raw), date(2026, 11, 23))


@pytest.mark.parametrize(
    "patch, message",
    [
        ({"username": "{nope}"}, "unknown field"),
        ({"attributes": {"userName": "{email}"}}, "not mappable"),
        ({"groups": [{"kind": "department", "name": "{value}"}]}, "literal prefix"),
        ({"groups": [{"kind": "region", "name": "r-{value}"}]}, "kind must be"),
        ({"surprise": 1}, "unknown top-level"),
    ],
)
def test_invalid_mappings_are_rejected(patch, message):
    with pytest.raises(MappingError, match=message):
        mapping_from_dict({**DEMO_MAPPING, **patch})


def test_protection_matches_ids_prefixes_and_user_names():
    raw = {**DEMO_MAPPING, "protected": {"user_name_prefixes": ["root@"], "external_ids": ["X1"]}}
    prot = mapping_from_dict(raw).protection
    assert prot.covers("X1") and not prot.covers("X2")
    assert prot.covers(None, "ROOT@corp.test")
    assert not prot.covers("svc-1")


def test_slug():
    assert slug("Customer Success") == "customer-success"
    assert slug("  R&D / Labs ") == "r-d-labs"
