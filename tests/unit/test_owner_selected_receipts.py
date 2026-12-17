"""Selection registration and readback use the same host record boundary."""

import hashlib
import os
from pathlib import Path

import pytest

from multi_agent.cli.owner_selected_review import registered_attempts, selected_requests

REJECTION = b'{"request_id":"req","kind":"rejected_public_selection"}\n'


@pytest.mark.parametrize("when", ["registration", "readback"])
@pytest.mark.parametrize("replacement", ["link", "directory-link", "fifo"])
def test_no_selection_is_read_through_an_alias_or_a_stream(
    tmp_path, monkeypatch, when, replacement
):
    root = tmp_path.resolve()
    folder = root / "run-1"
    receipts = folder / "public-tests"
    receipts.mkdir(parents=True)
    path = receipts / "request.json"
    path.write_bytes(REJECTION)
    refs = selected_requests(folder)
    assert refs[0]["sha256"] == hashlib.sha256(REJECTION).hexdigest()
    attempts = [{"attempt": 1, "selected_requests": refs}]
    assert registered_attempts(root, attempts) == attempts

    if replacement == "directory-link":
        target = receipts.rename(root / "other")
        receipts.symlink_to(target, target_is_directory=True)
    elif replacement == "link":
        target = path.rename(root / "other.json")
        path.symlink_to(target)
    else:
        path.unlink()
        os.mkfifo(path)
        original = Path.read_bytes

        def read_bytes(candidate):
            if candidate == path:
                pytest.fail("attempted a blocking read of an owner receipt pipe")
            return original(candidate)

        monkeypatch.setattr(Path, "read_bytes", read_bytes)
    with pytest.raises(ValueError):
        if when == "registration":
            selected_requests(folder)
        else:
            registered_attempts(root, attempts)


def test_registration_rejects_an_ambiguous_owner_record(tmp_path):
    directory = tmp_path / "public-tests"
    directory.mkdir()
    (directory / "request.json").write_bytes(b'{"request_id":"other",' + REJECTION[1:])
    with pytest.raises(ValueError):
        selected_requests(tmp_path)
