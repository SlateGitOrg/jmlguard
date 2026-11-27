import json
import re

import pytest
from helpers import make_env
from typer.testing import CliRunner

from jmlguard import cli
from jmlguard.apply import read_audit
from jmlguard.hr import dump_hr_csv
from jmlguard.synth import truncate_export

runner = CliRunner()
ANSI = re.compile(r"\x1b\[[0-9;]*m")


def text(result):
    return " ".join(ANSI.sub("", result.output).split())


@pytest.fixture
def files(tmp_path, world, monkeypatch):
    env = make_env(world)
    monkeypatch.setattr(cli, "_open_client", lambda url, token: env.client)
    csv = dump_hr_csv(world.today_hr)
    (tmp_path / "today.csv").write_text(csv)
    (tmp_path / "cut.csv").write_text(truncate_export(csv, 212))
    yield tmp_path, env
    env.store.close()


def base(tmp_path, name):
    return [
        str(tmp_path / name),
        "--config", "examples/mapping.yaml",
        "--scim-url", "http://scim.test/scim/v2",
        "--as-of", "2026-11-23",
        "--snapshots", str(tmp_path / "snap.db"),
    ]  # fmt: skip


def seed_baseline(tmp_path, world):
    from jmlguard.hr import SnapshotStore

    with SnapshotStore(tmp_path / "snap.db") as store:
        store.accept(world.yesterday, world.yesterday_hr)


def test_demo_runs_and_shows_the_three_stages():
    result = runner.invoke(cli.app, ["demo"])
    out = text(result)
    assert result.exit_code == 0
    assert "CREATE │ 6" in out and "DEACTIVATE │ 8" in out
    assert "MASS_DEACTIVATION" in out and "ROW_DROP" in out
    assert "Refused: 0 writes sent" in out
    assert "Re-plan: 0 changes" in out
    assert "E0164 │ 2026-11-18 │ 2026-11-23 │ 3 │ LATE" in out


def test_plan_prints_counts_and_exits_zero(files, world):
    tmp_path, _env = files
    seed_baseline(tmp_path, world)
    result = runner.invoke(cli.app, ["plan", *base(tmp_path, "today.csv")])
    assert result.exit_code == 0, result.output
    assert "REACTIVATE │ 1" in text(result)


def test_plan_json_lists_actions(files, world):
    tmp_path, _env = files
    seed_baseline(tmp_path, world)
    result = runner.invoke(cli.app, ["plan", *base(tmp_path, "today.csv"), "--json"])
    body = json.loads(result.output)
    assert body["counts"]["CREATE"] == 6
    assert body["breakers"] == []
    assert body["actions"][0]["kind"] == "CREATE"


def test_plan_of_a_truncated_export_exits_3(files, world):
    tmp_path, _env = files
    seed_baseline(tmp_path, world)
    result = runner.invoke(cli.app, ["plan", *base(tmp_path, "cut.csv")])
    assert result.exit_code == cli.EXIT_TRIPPED
    assert "ROW_DROP" in text(result)


def test_apply_refuses_then_accepts_with_a_reason_and_sla_report_reads_the_log(files, world):
    tmp_path, env = files
    seed_baseline(tmp_path, world)
    audit = str(tmp_path / "audit.jsonl")
    refused = runner.invoke(cli.app, ["apply", *base(tmp_path, "cut.csv"), "--audit-log", audit])
    assert refused.exit_code == cli.EXIT_TRIPPED
    assert "0 writes sent" in text(refused)
    assert env.fake.write_count == 0

    accepted = runner.invoke(
        cli.app,
        [
            "apply",
            *base(tmp_path, "cut.csv"),
            "--audit-log",
            audit,
            "--accept-risk",
            "HR confirmed",
        ],
    )
    assert accepted.exit_code == 0, accepted.output
    records = read_audit(audit)
    assert records[0]["event"] == "leavers_planned"  # the refused run still named its leavers
    assert [r["reason"] for r in records if r.get("event") == "risk_accepted"] == ["HR confirmed"]

    report = runner.invoke(
        cli.app, ["sla-report", audit, "--config", "examples/mapping.yaml", "--as-of", "2026-11-23"]
    )
    assert "Leaver SLA" in text(report)


def test_invalid_export_exits_2_and_names_the_problem(files, tmp_path):
    tmp_path, _env = files
    (tmp_path / "bad.csv").write_text(
        (tmp_path / "today.csv").read_text().replace(",E0001,", ",E0999,", 1)
    )
    result = runner.invoke(cli.app, ["plan", *base(tmp_path, "bad.csv")])
    assert result.exit_code == cli.EXIT_INVALID
    assert "unknown manager E0999" in text(result)


def test_plan_writes_nothing_not_even_the_snapshot_store(files):
    tmp_path, _env = files
    store_dir = tmp_path / "state"
    args = [
        "plan",
        str(tmp_path / "today.csv"),
        "--config", "examples/mapping.yaml",
        "--scim-url", "http://scim.test/scim/v2",
        "--as-of", "2026-11-23",
        "--snapshots", str(store_dir / "snap.db"),
    ]  # fmt: skip
    result = runner.invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    assert not store_dir.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == ["cut.csv", "today.csv"]


def test_plan_leaves_an_existing_snapshot_store_unchanged(files, world):
    tmp_path, _env = files
    seed_baseline(tmp_path, world)
    before = (tmp_path / "snap.db").read_bytes()
    runner.invoke(cli.app, ["plan", *base(tmp_path, "today.csv")])
    assert (tmp_path / "snap.db").read_bytes() == before


def test_apply_over_a_row_drop_keeps_the_previous_baseline(files, world):
    from jmlguard.hr import SnapshotStore

    tmp_path, _env = files
    seed_baseline(tmp_path, world)
    audit = str(tmp_path / "audit.jsonl")
    forced = runner.invoke(
        cli.app,
        [
            "apply",
            *base(tmp_path, "cut.csv"),
            "--audit-log",
            audit,
            "--accept-risk",
            "HR confirmed",
        ],
    )
    assert forced.exit_code == 0, forced.output
    assert "kept the previous snapshot as the baseline" in text(forced)
    with SnapshotStore(tmp_path / "snap.db") as store:
        latest = store.latest()
    assert latest is not None
    assert (latest.as_of, latest.row_count) == (world.yesterday, len(world.yesterday_hr))
