"""Create a relocatable standard-library-only test interpreter and audit each arm's readable libraries."""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from cohort import digest, registered_case, save

PACKAGES = (
    ("packaging",),
    ("fastapi",),
    ("matplotlib",),
    ("xarray",),
    ("astropy",),
    ("hatch",),
    ("metaflow",),
    ("mesonbuild",),
    ("pytest", "_pytest"),
    ("sklearn",),
    ("mypy",),
    ("seaborn",),
)


def clean_python(root):
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    target = root / "public-interpreter"
    binary = target / "bin" / version
    if binary.is_file():
        return binary
    tmp = Path(tempfile.mkdtemp(prefix="public-interpreter-", dir=root))
    src = Path(sys.base_prefix).resolve()
    (tmp / "bin").mkdir()
    shutil.copy2(Path(sys.executable).resolve(), tmp / "bin" / version)
    shutil.copytree(
        src / "lib" / version,
        tmp / "lib" / version,
        ignore=shutil.ignore_patterns(
            "site-packages",
            "dist-packages",
            "ensurepip",
            "venv",
            "idlelib",
            "__pycache__",
            "test",
            "tests",
            "*.pyc",
            "*.pyo",
            "*.whl",
            "*.egg",
            "*.zip",
            "config-*",
            "*.a",
        ),
    )
    check = subprocess.check_output(
        [
            str(tmp / "bin" / version),
            "-ISB",
            "-c",
            "import ast,ssl,sqlite3,sys;print(sys.base_prefix)",
        ],
        text=True,
    )
    if Path(check.strip()).resolve() != tmp.resolve():
        raise RuntimeError(
            "Copied interpreter still resolves its original runtime prefix"
        )
    if any(p.is_symlink() for p in tmp.rglob("*")):
        raise RuntimeError("Public runtime contains a symbolic link")
    tmp.rename(target)
    return binary


def excluded_packages(root, case):
    entry = registered_case(root, case)
    if "public_packages" in entry:
        names = entry["public_packages"]
        if not names or any(
            not isinstance(n, str) or not n.isidentifier() for n in names
        ):
            raise ValueError("Invalid project import names in case registration")
        return set(names)
    # The original frozen twelve-case registration predates the per-case field.
    from cohort import CASES

    return set(PACKAGES[CASES.index(entry["instance_id"])])


def runtime_audit(root, case, libraries, binary):
    prefix = binary.parent.parent
    packages = excluded_packages(root, case)
    banned = {"pip", "ensurepip", *packages}
    for directory in (prefix, libraries):
        for path in directory.rglob("*"):
            parts = path.relative_to(directory).parts
            if (
                path.is_symlink()
                or banned.intersection(parts)
                or path.suffix in {".whl", ".egg", ".zip"}
                or path.is_file()
                and path.stem in packages
            ):
                raise RuntimeError(
                    f"Task implementation or uninspected archive in public runtime: {path}"
                )
    # Paths are used as deny rules on all model and test profiles, never as input
    # to model prompts. Exact known source copies are also read-probed separately.
    original = Path(sys.base_prefix).resolve()
    denies = [
        original,
        Path(sys.prefix).resolve(),
        Path("/opt/homebrew/lib"),
        Path("/opt/homebrew/Cellar"),
        Path("/usr/local/lib"),
        Path("/Library/Frameworks"),
        Path("/Library/Developer"),
        Path("/Applications/Xcode.app"),
        Path.home() / "Library/Python",
        Path.home() / ".local/lib",
        Path.home() / ".cache/pip",
        Path.home() / ".cache/uv",
    ]
    denies = [str(p.resolve()) for p in denies if p.exists()]
    leaves = sorted((original / "lib").glob("python*/ensurepip/_bundled/*.whl"))
    leaves.extend(
        (original / "lib").glob(
            "python*/site-packages/pip/_vendor/packaging/metadata.py"
        )
    )
    proof = {
        "case": case,
        "excluded_packages": sorted(banned),
        "public_runtime": str(prefix),
        "public_python_sha256": digest(binary.read_bytes()),
        "public_libraries": str(libraries),
        "denied_runtime_paths": sorted(set(denies)),
        "probe_paths": [str(p.resolve()) for p in leaves],
    }
    save(root / "trusted/cases" / case / "public-isolation.json", proof)
    return proof
