"""Expand only preregistered third-party public-test wheels and check installed identities."""

from pathlib import Path
from zipfile import ZipFile

from cohort import digest, read, save
from public_runtime import excluded_packages

EXCLUDE = {"__pycache__", "tests", "test", ".git", ".github"}
ARCHIVES = {".whl", ".zip", ".egg", ".pyc", ".pyo", ".tar", ".gz"}


def install_approved(root, case, libraries):
    folder = root / "trusted/public-wheels" / case
    lock = read(folder / "approved.json")
    if lock["case"] != case:
        raise ValueError("Wrong public dependency case")
    targets = excluded_packages(root, case) | {"ensurepip", "pip"}
    hashes = {}
    for entry in lock["wheels"]:
        wheel = Path(entry["file"])
        if not wheel.resolve().is_relative_to(
            (root / "trusted/public-wheels").resolve()
        ):
            raise ValueError("Public wheel outside frozen input directory")
        if digest(wheel.read_bytes()) != entry["sha256"]:
            raise ValueError("Public dependency changed after registration")
        with ZipFile(wheel) as z:
            for member in z.infolist():
                name = Path(member.filename)
                if (
                    name.is_absolute()
                    or ".." in name.parts
                    or (member.external_attr >> 16) & 0o170000 == 0o120000
                ):
                    raise ValueError("Unsafe public wheel member")
                if (
                    member.is_dir()
                    or (
                        EXCLUDE.intersection(name.parts)
                        and name.as_posix()
                        not in {
                            "numpy/_core/tests/__init__.py",
                            "numpy/_core/tests/_natype.py",
                        }
                    )
                    or name.suffix.lower() in ARCHIVES
                ):
                    continue
                if set(name.parts).intersection(targets) or name.stem in targets:
                    raise ValueError(f"Target implementation in {wheel.name}: {name}")
                if name.parts[0].endswith(".data"):
                    if len(name.parts) < 3 or name.parts[1] not in (
                        "purelib",
                        "platlib",
                    ):
                        continue
                    name = Path(*name.parts[2:])
                if name.suffix == ".pth":
                    raise ValueError(f"Unreviewed .pth file in {wheel.name}")
                data = z.read(member)
                dest = libraries / name
                expected = digest(data)
                if dest.exists():
                    if digest(dest.read_bytes()) != expected:
                        raise ValueError(f"Conflicting public dependency member {name}")
                else:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                hashes[str(name)] = expected
    save(root / "trusted/cases" / case / "extra-library-hashes.json", hashes)
