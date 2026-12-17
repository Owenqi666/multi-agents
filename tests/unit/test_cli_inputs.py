import json
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest
from test_web_archive import _schema

from multi_agent.cli.main import main
from multi_agent.cli.snapshot import freeze_repository
from multi_agent.store import ReviewStore


@pytest.fixture
def cli_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            ["git", "-C", str(repo), *args], text=True
        ).strip()

    git("init", "-q")
    git("config", "user.name", "Fixture")
    git("config", "user.email", "fixture@example.invalid")
    (repo / "code.py").write_text("value = 1\n")
    git("add", ".")
    git("commit", "-qm", "baseline")
    baseline = git("rev-parse", "HEAD")
    (repo / "code.py").write_text("value = 2\n")
    git("commit", "-qam", "candidate")
    candidate = git("rev-parse", "HEAD")
    requirement = tmp_path / "requirements.txt"
    requirement.write_text("Update the value")
    args = [
        "--data-dir",
        str(tmp_path / "data"),
        "freeze",
        "--repo",
        str(repo),
        "--baseline",
        baseline,
        "--candidate",
        candidate,
        "--requirements",
        str(requirement),
        "--acceptance",
        "value becomes 2",
    ]
    return repo, candidate, args


@pytest.mark.parametrize("version,wal", [(2, True), (21, False), (21, True)])
@pytest.mark.parametrize("action", ["show", "snapshot"])
def test_queries_read_committed_history_without_migrating_or_writing_sidecars(
    cli_repo, tmp_path, capsys, version, wal, action
):
    repo, head, args = cli_repo
    snap = freeze_repository(
        repo, args[args.index("--baseline") + 1], head, "Edit value", ("Update it.",)
    )
    source = tmp_path / "seed"
    directory = tmp_path / "frozen history"
    directory.mkdir()
    db = directory / "reviews.sqlite3"
    with closing(sqlite3.connect(source)) as conn:
        _schema(conn, version)
        conn.commit()
    with closing(sqlite3.connect(source)) as conn:
        if wal:
            assert conn.execute("PRAGMA journal_mode=WAL").fetchall() == [("wal",)]
            conn.execute("PRAGMA wal_autocheckpoint=0").fetchall()
            assert conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall() == [
                (0, 0, 0)
            ]
        with conn:
            conn.execute(
                "INSERT INTO snapshots VALUES (?,?)",
                (snap.snapshot_id, json.dumps(snap.to_dict())),
            )
        shutil.copyfile(source, db)
        if wal:
            shutil.copyfile(str(source) + "-wal", str(db) + "-wal")
            with closing(
                sqlite3.connect(db.as_uri() + "?immutable=1", uri=True)
            ) as main_db:
                assert main_db.execute("SELECT COUNT(*) FROM snapshots").fetchone() == (
                    0,
                )

    def files():
        return {f.name: f.read_bytes() for f in directory.iterdir()}

    before = files()
    options = [snap.snapshot_id] if action == "snapshot" else []
    assert main(["--data-dir", str(directory), action, *options]) == 0
    out = json.loads(capsys.readouterr().out)
    if action == "snapshot":
        assert (
            out["snapshot_id"] == snap.snapshot_id and out["input"]["candidate"] == head
        )
    else:
        assert out == {"rounds": []}
    assert files() == before


def test_reading_before_first_review_does_not_create_a_database(tmp_path, capsys):
    directory = tmp_path / "absent"
    prefix = ["--data-dir", str(directory)]
    assert main([*prefix, "show"]) == 0
    assert json.loads(capsys.readouterr().out) == {"rounds": []}
    for action in ("show", "snapshot"):
        assert main([*prefix, action, "unknown"]) == 2
        assert "unknown" in capsys.readouterr().err
    assert not directory.exists()


def test_query_sees_only_committed_rows_during_an_active_write(tmp_path, capsys):
    database = tmp_path / "reviews.sqlite3"
    with ReviewStore(database):
        pass
    prefix = ["--data-dir", str(tmp_path)]
    with closing(sqlite3.connect(database)) as writer:
        writer.execute("INSERT INTO snapshots VALUES ('pending', '{}')")
        assert main([*prefix, "show"]) == 0
        assert json.loads(capsys.readouterr().out) == {"rounds": []}
        assert main([*prefix, "snapshot", "pending"]) == 2
        assert "pending" in capsys.readouterr().err
        assert writer.in_transaction
        writer.rollback()


def test_cli_freeze_snapshot_and_real_module_entry(cli_repo, tmp_path, capsys):
    _, candidate, args = cli_repo
    evidence = tmp_path / "tests.json"
    evidence.write_text(
        json.dumps(
            {
                "required_commands": [["not-executed", "--flag"]],
                "results": [
                    {
                        "commit": candidate,
                        "command": ["not-executed", "--flag"],
                        "exit_code": 0,
                        "log": "user provided",
                    }
                ],
            }
        )
    )
    assert main([*args, "--tests", str(evidence)]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["test_evidence_source"] == "user_supplied"
    assert result["test_records"] == 1
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "multi_agent",
            *args[:2],
            "snapshot",
            result["snapshot_id"],
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert process.returncode == 0, process.stderr
    frozen = json.loads(process.stdout)
    assert frozen["input"]["candidate"] == candidate
    assert frozen["input"]["required_tests"] == [["not-executed", "--flag"]]
    assert main([*args, "--tests", str(evidence)]) == 0
    assert json.loads(capsys.readouterr().out)["snapshot_id"] == result["snapshot_id"]


@pytest.mark.parametrize(
    "value",
    [
        {"results": [], "required_commands": [], "extra": True},
        {"results": [], "required_commands": ["shell string"]},
        {
            "results": [
                {"commit": "x", "command": ["x"], "exit_code": True, "log": ""}
            ],
            "required_commands": [],
        },
        {
            "results": [{"commit": "x", "command": ["x"], "exit_code": 0, "log": ""}],
            "required_commands": [],
        },
    ],
)
def test_cli_rejects_invalid_evidence(cli_repo, tmp_path, capsys, value):
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(value))
    assert main([*cli_repo[2], "--tests", str(path)]) == 2
    assert capsys.readouterr().out == ""


def test_data_directory_must_be_outside_actual_repository(cli_repo, tmp_path, capsys):
    repo, _, args = cli_repo
    nested = repo / "src"
    nested.mkdir()
    link = tmp_path / "linked-output"
    link.symlink_to(repo, target_is_directory=True)
    for data in (repo / "out", link / "out"):
        invalid = list(args)
        invalid[1] = str(data)
        invalid[4] = str(nested)
        assert main(invalid) == 2
        assert "outside" in capsys.readouterr().err
    assert not (repo / "out").exists()


def test_diff_only_cannot_claim_test_evidence(tmp_path, capsys):
    diff = tmp_path / "input.diff"
    diff.write_text("diff --git a/x b/x\n")
    requirement = tmp_path / "requirement"
    requirement.write_text("Review pasted patch")
    args = [
        "--data-dir",
        str(tmp_path / "data"),
        "freeze",
        "--diff",
        str(diff),
        "--requirements",
        str(requirement),
        "--acceptance",
        "Check patch",
    ]
    assert main(args) == 0
    output = json.loads(capsys.readouterr().out)
    assert output["report_only"] is True
    assert output["repository"] is None
    assert output["test_records"] == 0
    assert main([*args, "--tests", "does-not-exist"]) == 2
    assert "cannot include" in capsys.readouterr().err


def test_repository_requires_two_commits(cli_repo, capsys):
    args = list(cli_repo[2])
    index = args.index("--candidate")
    del args[index : index + 2]
    assert main(args) == 2
    assert "both" in capsys.readouterr().err


def test_data_directory_cannot_use_external_git_metadata(cli_repo, tmp_path, capsys):
    repo, _, args = cli_repo
    external = tmp_path / "external.git"
    subprocess.run(
        ["git", "-C", str(repo), "init", "--separate-git-dir", str(external)],
        check=True,
        capture_output=True,
    )
    args[1] = str(external / "data")
    assert main(args) == 2
    assert "Git metadata" in capsys.readouterr().err
    assert not (external / "data").exists()
