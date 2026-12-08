"""Freeze the offline uv executable and source roots needed by Hatch's public fixtures."""

import os
import tempfile
from pathlib import Path

from cohort import digest, read, save

UV_SHA256 = "b2859884b9693e7ffe7ba8c3ad912b78fa2b77b3519bb58a82b6f8fedb983f23"
RUNNER = '''"""Run the selected Hatch tests using the repository-owned Hatchling backend."""
import json
import os
import runpy
import sys
from pathlib import Path

root = Path.cwd()
config = json.loads((root / ".multi-agent/public.json").read_bytes())
tool_dir = Path(config["test_libraries"]) / "test-tools"
sys.path.insert(0, str(root / "backend/src"))
os.environ.update(
    PATH=str(tool_dir) + os.pathsep + os.environ["PATH"],
    UV_OFFLINE="1",
    UV_NO_CONFIG="1",
    UV_PYTHON_DOWNLOADS="never",
    UV_CACHE_DIR=str(Path(os.environ["TMPDIR"]) / "public-uv-cache"),
)
runpy.run_path(str(root / ".multi-agent/public_check.py"), run_name="__main__")
'''


def configure(root: Path, repo: Path, libraries: Path, conf: Path) -> str:
    if not (repo / "backend/src/hatchling/cli").is_dir():
        raise ValueError(
            "Hatch public tests require the repository's Hatchling backend"
        )
    frozen = root / "trusted/public-wheels/F06/tools/uv"
    if frozen.is_symlink() or not frozen.is_file():
        raise ValueError("Expected the frozen native uv executable")
    data = frozen.read_bytes()
    if digest(data) != UV_SHA256:
        raise ValueError("Hatch fixture uv executable differs from its pinned digest")
    tool = libraries / "test-tools/uv"
    tool.parent.mkdir(exist_ok=True)
    if tool.exists():
        if tool.is_symlink() or digest(tool.read_bytes()) != UV_SHA256:
            raise ValueError("Unexpected existing Hatch fixture executable")
    else:
        with tempfile.NamedTemporaryFile(dir=tool.parent, delete=False) as tmp:
            tmp.write(data)
        os.chmod(tmp.name, 0o555)
        os.replace(tmp.name, tool)
    if not os.access(tool, os.X_OK):
        raise ValueError("Hatch fixture uv lacks executable permission")
    hashes = root / "trusted/cases/F06/public-library-hashes.json"
    save(hashes, {**read(hashes), tool.relative_to(libraries).as_posix(): UV_SHA256})
    runner = conf / "hatch_public.py"
    runner.write_text(RUNNER)
    return runner.relative_to(repo).as_posix()
