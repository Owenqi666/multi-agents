"""Prepare target-free runtime dependencies and reproducible public build metadata."""

import json
import os
import re
import stat
import tempfile
import tomllib
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urlsplit

from cohort import digest, git, read, save
from public_runtime import PACKAGES

# Exact wheels for the macOS arm64 / CPython 3.12 public runner. Each entry also
# freezes the only package roots allowed to enter the arm-readable Python path.
F02_WHEELS = (
    (
        "annotated_doc-0.0.4-py3-none-any.whl",
        "571ac1dc6991c450b25a9c2d84a3705e2ae7a53467b5d111c24fa8baabbed320",
        ("annotated_doc",),
    ),
    (
        "annotated_types-0.7.0-py3-none-any.whl",
        "1f02e8b43a8fbbc3f3e0d4f0f4bfc8131bcb4eebe8849b8e5c773f3a1c582a53",
        ("annotated_types",),
    ),
    (
        "anyio-4.11.0-py3-none-any.whl",
        "0287e96f4d26d4149305414d4e3bc32f0dcd0862365a4bddea19d7a1ec38c4fc",
        ("anyio",),
    ),
    (
        "certifi-2025.11.12-py3-none-any.whl",
        "97de8790030bbd5c2d96b7ec782fc2f7820ef8dba6db909ccf95449f2d062d4b",
        ("certifi",),
    ),
    (
        "h11-0.16.0-py3-none-any.whl",
        "63cf8bbe7522de3bf65932fda1d9c2772064ffb3dae62d55932da54b31cb6c86",
        ("h11",),
    ),
    (
        "httpcore-1.0.9-py3-none-any.whl",
        "2d400746a40668fc9dec9810239072b40b4484b640a8c38fd654a024c7a1bf55",
        ("httpcore",),
    ),
    (
        "httpx-0.28.1-py3-none-any.whl",
        "d909fcccc110f8c7faf814ca82a9a4d816bc5a6dbfea25d6591d6985b8ba59ad",
        ("httpx",),
    ),
    (
        "idna-3.11-py3-none-any.whl",
        "771a87f49d9defaf64091e6e6fe9c18d4833f140bd19464795bc32d966ca37ea",
        ("idna",),
    ),
    (
        "pydantic-2.12.4-py3-none-any.whl",
        "92d3d202a745d46f9be6df459ac5a064fdaa3c1c4cd8adcfa332ccf3c05f871e",
        ("pydantic",),
    ),
    (
        "pydantic_core-2.41.5-cp312-cp312-macosx_11_0_arm64.whl",
        "070259a8818988b9a84a449a2a7337c7f430a22acc0859c6b110aa7212a6d9c0",
        ("pydantic_core",),
    ),
    (
        "sniffio-1.3.1-py3-none-any.whl",
        "2f6da418d1f1e0fddd844478f41680e794e6051915791a034ff65e5f100525a2",
        ("sniffio",),
    ),
    (
        "starlette-0.49.3-py3-none-any.whl",
        "b579b99715fdc2980cf88c8ec96d3bf1ce16f5a8051a7c2b84ef9b1cdecaea2f",
        ("starlette",),
    ),
    (
        "typing_extensions-4.15.0-py3-none-any.whl",
        "f0fa19c6845758ab08074a0cfa8b7aecb71c999ca73d62883bc25cc018c4e548",
        ("typing_extensions.py",),
    ),
    (
        "typing_inspection-0.4.2-py3-none-any.whl",
        "4ed1cacbdc298c220f1bd249ed5287caa16f34d44ef4e9c3d0cbad5b521545e7",
        ("typing_inspection",),
    ),
)


def cached_wheel(cache, spec):
    name, fingerprint, _ = spec
    project, version, _ = name.split("-", 2)
    index = f"https://pypi.org/pypi/{project}/{version}/json"
    path = cache / name
    if not path.exists():
        with urllib.request.urlopen(index, timeout=30) as response:
            metadata = json.load(response)
        (artifact,) = [entry for entry in metadata["urls"] if entry["filename"] == name]
        address = urlsplit(artifact["url"])
        if (address.scheme, address.hostname) != (
            "https",
            "files.pythonhosted.org",
        ) or artifact["digests"]["sha256"] != fingerprint:
            raise ValueError(f"PyPI release differs from the lock for {name}")
        with urllib.request.urlopen(artifact["url"], timeout=90) as response:
            raw = response.read(artifact["size"] + 1)
        if len(raw) != artifact["size"] or digest(raw) != fingerprint:
            raise ValueError(f"downloaded wheel differs from the lock for {name}")
        with tempfile.NamedTemporaryFile(dir=cache, delete=False) as tmp:
            tmp.write(raw)
        os.replace(tmp.name, path)
    if path.is_symlink() or digest(path.read_bytes()) != fingerprint:
        raise ValueError(f"invalid cached wheel {path}")
    return path, index


def install_wheels(root, case, libraries, wheels):
    """Install pinned allowlisted modules only. Keep wheels and build tools private."""
    cache = root / "trusted/public-wheel-cache"
    cache.mkdir(exist_ok=True, parents=True)
    forbidden = {
        "pip",
        "ensurepip",
        "_vendor",
        "vendor",
        "vendored",
        *PACKAGES[int(case[1:]) - 1],
    }
    frozen_files = {}
    receipts = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        archives = list(pool.map(lambda spec: cached_wheel(cache, spec), wheels))
    for (filename, fingerprint, modules), (archive, source) in zip(
        wheels, archives, strict=True
    ):
        written = {}
        with zipfile.ZipFile(archive) as wheel:
            for member in wheel.infolist():
                p = Path(member.filename)
                if (
                    p.is_absolute()
                    or ".." in p.parts
                    or stat.S_ISLNK(member.external_attr >> 16)
                ):
                    raise ValueError(f"unsafe wheel member {p}")
                if p.parts[0] not in modules or member.is_dir():
                    continue
                if (
                    forbidden.intersection(p.parts)
                    or p.stem in forbidden
                    or p.suffix.lower() in {".whl", ".egg", ".zip", ".pth", ".pyc"}
                ):
                    raise ValueError(f"forbidden arm-visible wheel member {p}")
                data = wheel.read(member)
                output = libraries / p
                output.parent.mkdir(exist_ok=True, parents=True)
                if output.exists() and (
                    output.is_symlink() or output.read_bytes() != data
                ):
                    raise ValueError(f"public wheel target differs: {output}")
                if not output.exists():
                    output.write_bytes(data)
                written[p.as_posix()] = digest(data)
        if {Path(n).parts[0] for n in written} != set(modules):
            raise ValueError(f"missing package roots in {filename}")
        frozen_files.update(written)
        receipts.append(
            {
                "filename": filename,
                "sha256": fingerprint,
                "pypi_release": source,
                "runtime_roots": list(modules),
                "file_count": len(written),
            }
        )
    hashes = root / "trusted/cases" / case / "public-library-hashes.json"
    save(hashes, {**(read(hashes) if hashes.exists() else {}), **frozen_files})
    return receipts


def enhance(root, repo, case, libraries):
    """Return extra protected baseline paths; every arm receives the same files."""
    if case not in {"F02", "F09"}:
        return []
    evidence = {
        "case": case,
        "masked_baseline": git(repo, "rev-parse", "HEAD").decode().strip(),
        "model_calls": 0,
        "wheels": [],
        "passive_files": [],
    }
    passive = []
    if case == "F02":
        evidence["wheels"] = install_wheels(root, case, libraries, F02_WHEELS)
        evidence["basis"] = [
            "pyproject.toml project.dependencies",
            "pyproject.toml project.optional-dependencies.standard (httpx for TestClient)",
        ]
    else:
        # A masked repository has no upstream tags. Preserve a truthful local
        # version based on the latest release in the public source changelog.
        # Only these four build metadata values enter the baseline. The business
        # implementation and the pytest runner both come from the masked tree.
        project = tomllib.loads((repo / "pyproject.toml").read_text())
        path = project["tool"]["setuptools_scm"]["write_to"]
        if path != "src/_pytest/_version.py" or (repo / path).exists():
            raise ValueError(
                "pytest SCM build metadata layout differs from the registered source"
            )
        changelog = (repo / "doc/en/changelog.rst").read_text()
        match = re.search(
            r"^pytest (\d+\.\d+\.\d+) \(\d{4}-\d{2}-\d{2}\)$", changelog, re.MULTILINE
        )
        if not match:
            raise ValueError("pytest release version missing from visible changelog")
        release = match[1]
        local = "masked.g" + evidence["masked_baseline"][:12]
        version = release + "+" + local
        version_tuple = (*map(int, release.split(".")), local)
        data = (
            "# Generated benchmark build metadata for this masked source.\n"
            f"version = __version__ = {version!r}\nversion_tuple = __version_tuple__ = {version_tuple!r}\n"
        ).encode()
        (repo / path).write_bytes(data)
        passive = [path]
        evidence.update(
            basis="pyproject.toml [tool.setuptools_scm].write_to; first dated release in doc/en/changelog.rst",
            declared_release=release,
            local_version=version,
            passive_files=[{"path": path, "sha256": digest(data)}],
        )
    save(root / "trusted/cases" / case / "public-dependencies.json", evidence)
    return passive
