"""Circuit breakers: refuse a plan that looks like the input is wrong, not like a normal day."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

from jmlguard.desired import GuardLimits
from jmlguard.hr import SnapshotInfo
from jmlguard.plan import Kind, Plan


class Breaker(StrEnum):
    MASS_DEACTIVATION = "MASS_DEACTIVATION"
    ROW_DROP = "ROW_DROP"
    MASS_ATTRIBUTE_CHANGE = "MASS_ATTRIBUTE_CHANGE"


@dataclass(frozen=True, slots=True)
class Trip:
    breaker: Breaker
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"breaker": self.breaker.value, "message": self.message}


def evaluate(
    plan: Plan,
    *,
    export_rows: int,
    previous: SnapshotInfo | None,
    limits: GuardLimits,
) -> list[Trip]:
    """Return the breakers this plan trips; an empty list means it may be applied."""
    trips: list[Trip] = []

    # A truncated export shows up as accounts missing from HR (ORPHAN), not as terminations, so
    # both count as "accounts that are about to lose their place in the directory".
    leaving = len(plan.of_kind(Kind.DEACTIVATE)) + len(plan.of_kind(Kind.ORPHAN))
    allowed = max(
        limits.mass_deactivation_min, limits.mass_deactivation_pct / 100 * plan.active_users
    )
    if leaving > allowed:
        trips.append(
            Trip(
                Breaker.MASS_DEACTIVATION,
                f"{leaving} accounts would be deactivated or are missing from HR "
                f"({len(plan.of_kind(Kind.DEACTIVATE))} deactivations, "
                f"{len(plan.of_kind(Kind.ORPHAN))} absent); limit is {allowed:.1f} "
                f"(max of {limits.mass_deactivation_min} and "
                f"{limits.mass_deactivation_pct:g}% of {plan.active_users} active users)",
            )
        )

    if previous is not None and previous.row_count > 0:
        drop = (previous.row_count - export_rows) / previous.row_count * 100
        if drop > limits.row_drop_pct:
            trips.append(
                Trip(
                    Breaker.ROW_DROP,
                    f"export has {export_rows} rows, {drop:.1f}% fewer than the "
                    f"{previous.row_count} rows accepted on {previous.as_of.isoformat()} "
                    f"(limit {limits.row_drop_pct:g}%)",
                )
            )

    per_attr: Counter[str] = Counter()
    for action in plan.actions:
        if action.kind in (Kind.RENAME, Kind.UPDATE):
            for attr, _old, _new in action.changes:
                per_attr[attr] += 1
    cap = limits.attribute_change_pct / 100 * plan.active_users
    for attr, n in sorted(per_attr.items()):
        if n > cap:
            trips.append(
                Trip(
                    Breaker.MASS_ATTRIBUTE_CHANGE,
                    f"{attr} changes on {n} users; limit is {cap:.1f} "
                    f"({limits.attribute_change_pct:g}% of {plan.active_users} active users)",
                )
            )
    return trips
