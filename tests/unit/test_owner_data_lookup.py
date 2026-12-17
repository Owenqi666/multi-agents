"""Reading no fixture data should cost no per-file hashing."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from multi_agent.cli import owner_data_inputs as data
from multi_agent.cli.owner_selected_tests import _test_roots
from multi_agent.core.workspaces import WorkspaceFile


def test_empty_observation_skips_path_hashes(monkeypatch):
    paths = {f"tests/archive/{i}.json" for i in range(1000)}
    calls = []

    def counted(value):
        calls.append(value)
        return hashlib.sha256(value)

    monkeypatch.setattr(data, "hashlib", SimpleNamespace(sha256=counted))
    assert data.decode_data_reads([], paths) == {"application": [], "test": []}
    assert len(calls) == 0
    for invalid in (None, {}, (), False, [None], [""]):
        with pytest.raises(ValueError):
            data.decode_data_reads(invalid, paths)
    assert len(calls) == 0
    digest = hashlib.sha256(b"tests/archive/201.json").hexdigest()
    assert data.decode_data_reads(
        [b"T".hex() + digest, b"A".hex() + digest], paths
    ) == {"application": ["tests/archive/201.json"], "test": ["tests/archive/201.json"]}


def test_observed_paths_match_test_scope():
    files = tuple(
        WorkspaceFile(directory + name, "100644", "0" * 40, b"")
        for directory in (
            "",
            "test/",
            "tests/",
            "app/tests/",
            "app/src/",
            "tests/sub/",
            "proj/test/nested/",
            "src/mytests/",
            "tést/",
        )
        for name in (
            "a.json",
            "a.JSON",
            ".json",
            "p.jsonl",
            "Δ.csv",
            "config.yaml",
            "fees.YML",
            "notes.txt",
            "data.tsv",
            "file.snap",
            "file.py",
            "file.txt.py",
            "file.py.txt",
            "config.toml",
        )
    )
    expected = {
        f.path
        for f in files
        if Path(f.path).suffix.lower() in data.DATA_SUFFIXES and _test_roots({f.path})
    }
    assert len(expected) == 50
    assert data.observed_paths(files) == expected
