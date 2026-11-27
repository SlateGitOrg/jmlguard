"""Shared helpers for the test suite."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

from jmlguard.apply import ApplyResult, AuditLog
from jmlguard.desired import Mapping
from jmlguard.fakescim import FakeScim
from jmlguard.hr import SnapshotStore, dump_hr_csv
from jmlguard.pipeline import Prepared, prepare, run_apply
from jmlguard.scim import ScimClient
from jmlguard.synth import SynthWorld, demo_mapping, seed_fake

RUN_AT = datetime(2026, 11, 23, 2, 0, tzinfo=UTC)


@dataclass
class Env:
    world: SynthWorld
    mapping: Mapping
    fake: FakeScim
    client: ScimClient
    store: SnapshotStore
    sleeps: list[float]


def make_env(world: SynthWorld, *, max_retries: int = 2) -> Env:
    mapping = demo_mapping()
    fake = FakeScim()
    seed_fake(world, fake, mapping)
    sleeps: list[float] = []
    client = fake.client(sleeper=sleeps.append, max_retries=max_retries)
    store = SnapshotStore()
    store.accept(world.yesterday, world.yesterday_hr)
    return Env(world, mapping, fake, client, store, sleeps)


def plan_today(env: Env, csv: str | None = None) -> Prepared:
    text = csv if csv is not None else dump_hr_csv(env.world.today_hr)
    return prepare(text, env.mapping, env.client, env.store, env.world.as_of)


def apply_prepared(
    env: Env,
    prepared: Prepared,
    audit: AuditLog | None = None,
    accept_risk: str | None = None,
    client: ScimClient | None = None,
) -> ApplyResult:
    return run_apply(
        prepared,
        client or env.client,
        env.store,
        audit or AuditLog(),
        as_of=env.world.as_of,
        clock=lambda: RUN_AT,
        run_id="test",
        accept_risk=accept_risk,
    )
