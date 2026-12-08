import hashlib
import json
from pathlib import Path
from zipfile import ZipFile

import pytest


def test_wheel_excludes_the_registered_package_for_new_case_codes(
    tmp_path, monkeypatch
):
    scripts = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"
    monkeypatch.syspath_prepend(str(scripts))
    from locked_wheels import install_approved

    case = "C01"
    registration = {"case": case, "public_packages": ["example_feature"]}
    (tmp_path / "registration.json").write_text(
        json.dumps({"protocol": {"case_order": [registration]}})
    )
    wheel_dir = tmp_path / "trusted/public-wheels" / case
    wheel_dir.mkdir(parents=True)
    destination = tmp_path / "libs"
    for package in ["example_dependency", "example_feature"]:
        wheel = wheel_dir / (package + ".whl")
        with ZipFile(wheel, "w") as archive:
            archive.writestr(package + "/__init__.py", "VALUE = 1\n")
        record = {
            "file": str(wheel),
            "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
        }
        (wheel_dir / "approved.json").write_text(
            json.dumps({"case": case, "wheels": [record]})
        )
        if package == "example_feature":
            with pytest.raises(ValueError, match="Target implementation"):
                install_approved(tmp_path, case, destination)
            assert not (destination / package).exists()
        else:
            install_approved(tmp_path, case, destination)
            assert (destination / package / "__init__.py").is_file()
