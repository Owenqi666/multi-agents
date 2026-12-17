"""Trusted FeatureBench preparation and one-candidate official grading on a batch-private daemon."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from uuid import uuid4


def git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", repo, *args], text=True
    ).strip()


def hash_file(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, obj):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    tmp.replace(path)


def now():
    return datetime.now(UTC).isoformat()


def configure(root, *, needs_docker):
    from official_registry import EVALUATOR

    snapshot = root / "evaluator"
    if git(snapshot, "rev-parse", "HEAD") != EVALUATOR or git(
        snapshot, "status", "--porcelain", "--untracked-files=no"
    ):
        raise ValueError("Evaluator differs from the pinned clean checkout")
    allowed = {
        "DOCKER_DEFAULT_PLATFORM": "linux/amd64",
        "DOCKER_CONFIG": str(root / "dependencies/docker-config"),
        "HF_HOME": str(root / "dependencies/huggingface"),
        "HF_HUB_DISABLE_XET": "1",
        "XDG_CACHE_HOME": str(root / "dependencies/cache"),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if needs_docker:
        allowed["DOCKER_HOST"] = "unix://" + read(root / "vm/smoke.json")["unix_socket"]
    for key in (
        "DOCKER_CONTEXT",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
        "HF_TOKEN",
        "HUGGING_FACE_HUB_TOKEN",
        "FEATUREBENCH_IMAGE_PREFIX",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
    ):
        os.environ.pop(key, None)
    os.environ.update(allowed)
    os.environ["PATH"] = str(root / "tools/bin") + os.pathsep + os.environ["PATH"]
    sys.path.insert(0, str(snapshot))
    return allowed


def daemon(root):
    import docker

    recorded = read(root / "vm/smoke.json")
    c = docker.DockerClient(base_url="unix://" + recorded["unix_socket"], timeout=3600)
    if (
        c.info()["ID"] != recorded["engine_id"]
        or recorded["real_amd64_container_uname"] != "x86_64"
    ):
        raise RuntimeError("Private, verified Docker daemon required")
    return c


def ensure_image(c, r):
    import docker

    ref = r["docker_repository"] + "@" + r["image_digest"]
    try:
        image = c.images.get(ref)
    except docker.errors.ImageNotFound:
        for status in c.api.pull(ref, stream=True, decode=True, platform="linux/amd64"):
            if status.get("error"):
                raise RuntimeError(status["error"])
        image = c.images.get(ref)
    # Containerd image stores expose the manifest ID, classic stores expose its config ID.
    registered_ids = {r["image_digest"], r["config_digest"]}
    if image.id not in registered_ids or (
        image.attrs["Os"],
        image.attrs["Architecture"],
    ) != ("linux", "amd64"):
        raise ValueError(
            "Local Docker image differs from the registered manifest/config"
        )
    name = r["docker_repository"] + ":" + r["tag"]
    try:
        if c.images.get(name).id != image.id:
            raise ValueError("Existing tag disagrees with immutable manifest")
    except docker.errors.ImageNotFound:
        if not image.tag(r["docker_repository"], tag=r["tag"]):
            raise RuntimeError("Could not attach official evaluator tag")
    return image


def verify_ignored(repo, entries):
    names = subprocess.check_output(
        [
            "git",
            "-C",
            repo,
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
        ]
    )
    actual = {os.fsdecode(name) for name in names.split(b"\0") if name}
    if actual != {entry["path"] for entry in entries}:
        raise ValueError("Visible ignored inputs differ from exported file set")
    for entry in entries:
        path = repo / entry["path"]
        if (
            path.is_symlink()
            or not path.is_file()
            or not path.resolve().is_relative_to(repo)
            or hash_file(path) != entry["sha256"]
        ):
            raise ValueError("Visible ignored file identity changed")
        entry["kind"] = "regular"
        if path.suffix == ".pth":
            for line in path.read_text(encoding="utf8").splitlines():
                value = line.strip()
                if not value or value.startswith("#"):
                    continue
                q = Path(value)
                if not q.is_absolute():
                    valid = not value.startswith("import ") and not any(
                        c.isspace() for c in value
                    )
                else:
                    valid = any(
                        q.is_relative_to(base)
                        for base in (
                            "/testbed",
                            "/root/my_repo",
                            "/opt/miniconda3",
                            "/opt/conda",
                        )
                    )
                if not valid or ".." in q.parts or (q.is_absolute() and q.exists()):
                    raise ValueError(
                        "Ignored Python path file refers outside the isolated Linux environment"
                    )
            entry["path_file_policy"] = (
                "passive container filesystem paths only; no executable imports or host paths"
            )


def copy_from_container(container, remote, destination):
    import shutil

    wrapper = destination.with_suffix(".transfer")
    with wrapper.open("xb") as stream:
        chunks, _ = container.get_archive(remote)
        for chunk in chunks:
            stream.write(chunk)
    with tarfile.open(wrapper) as outer:
        (member,) = outer.getmembers()
        if not member.isfile() or member.name != Path(remote).name:
            raise ValueError("Unexpected transferred file in Docker archive wrapper")
        with destination.open("xb") as target:
            shutil.copyfileobj(outer.extractfile(member), target)
    wrapper.unlink()


def retained_inputs(container, repo, private, ignored, execute, case):
    if not ignored:
        return [], None
    # The official initializer makes its clean source tree the sole root commit.
    # Pre-build products/vendor caches outside that commit can contain pre-mask code.
    # Keep their raw bytes on the trusted side; the only public extras are passive PDM metadata.
    execute(
        "set -o pipefail; git ls-files --others --ignored --exclude-standard -z | "
        "tar --no-recursion --null -cf /tmp/wf-ignored.tar -T -"
    )
    archive = private / "ignored-inputs.tar"
    copy_from_container(container, "/tmp/wf-ignored.tar", archive)
    original_names = {os.fsdecode(n) for n in ignored}
    ledger, extras = [], []
    with tarfile.open(archive) as entries:
        for member in entries:
            path = Path(member.name)
            if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
                raise ValueError("Unsafe path in private ignored-input archive")
            row = {"path": member.name, "mode": member.mode, "size": member.size}
            if member.isfile():
                data = entries.extractfile(member)
                row.update(
                    kind="regular",
                    sha256=hashlib.file_digest(data, "sha256").hexdigest(),
                )
            elif member.issym() or member.islnk():
                row.update(
                    kind="symlink" if member.issym() else "hardlink",
                    link_target=member.linkname,
                )
            else:
                row.update(kind="other")
            publish = case == "F02" and path.as_posix() in {
                ".pdm-build/.gitignore",
                ".pdm-build/fastapi.pth",
            }
            if publish:
                if row["kind"] != "regular" or member.size > 65536:
                    raise ValueError("Cannot expose special/oversized build metadata")
                target = repo / path
                if not target.resolve().is_relative_to(repo):
                    raise ValueError("Unsafe path for supplemental initialized input")
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(entries.extractfile(member).read())
                target.chmod(member.mode & 0o777)
                extras.append(dict(row))
            row["disposition"] = (
                "visible passive environment metadata"
                if publish
                else "trusted only; ignored by official initial commit"
            )
            ledger.append(row)
    if original_names != {e["path"] for e in ledger} or len(ledger) != len(
        original_names
    ):
        raise ValueError("Ignored source archive membership mismatch")
    manifest = private / "ignored-inputs.json"
    save(manifest, ledger)
    return extras, {
        "archive": str(archive),
        "archive_sha256": hash_file(archive),
        "manifest": str(manifest),
        "manifest_sha256": hash_file(manifest),
        "files": len(ledger),
        "quarantined": len(ledger) - len(extras),
    }


def prepare(root, case, row, client):
    import pyarrow.parquet as pq
    from featurebench.infer.container import ContainerManager
    from featurebench.infer.models import TaskInstance
    from featurebench.infer.runtime import RuntimeHandler
    from featurebench.utils.identifiers import testbed_test_file
    from official_registry import DATA, EVALUATOR

    folder = root / "cases" / case
    folder.mkdir(parents=True, exist_ok=True)
    receipt = folder / "prepared.json"
    if receipt.exists():
        prior = read(receipt)
        identity = {
            "case": case,
            "image_digest": row["image_digest"],
            "image_config_id": row["config_digest"],
            "dataset_revision": DATA,
            "evaluator_revision": EVALUATOR,
            "black_box": True,
            "white_box": False,
            "full_official_initializer": True,
            "official_git_root_commits": 1,
        }
        if any(prior.get(k) != v for k, v in identity.items()):
            raise ValueError("Preparation receipt does not match this registered case")
        if (
            git(Path(prior["official_repository"]), "rev-parse", "HEAD")
            != prior["official_baseline"]
            or hash_file(Path(prior["problem_file"])) != prior["problem_sha256"]
        ):
            raise RuntimeError("Prepared baseline or problem changed")
        repo = Path(prior["official_repository"])
        if (
            git(repo, "rev-parse", "HEAD^{tree}") != prior["tree"]
            or git(repo, "status", "--porcelain=v1")
            or git(repo, "remote")
        ):
            raise ValueError("Official baseline tree or origin changed")
        if (repo / ".git/objects/info/alternates").exists() or git(
            repo, "rev-list", "--count", "HEAD"
        ) != "1":
            raise ValueError(
                "Unexpected upstream history or alternate object directory"
            )
        needed = "visible_ignored_files" not in prior or any(
            "kind" not in e for e in prior.get("visible_ignored_files", [])
        )
        extras = prior.setdefault("visible_ignored_files", [])
        verify_ignored(repo, extras)
        evidence = prior.get("ignored_files_evidence")
        if (
            hash_file(repo.parent / "blackbox.bundle") != prior["git_bundle_sha256"]
            or hash_file(Path(prior["log_file"])) != prior["log_sha256"]
            or (
                evidence
                and (
                    hash_file(Path(evidence["manifest"])) != evidence["manifest_sha256"]
                    or hash_file(Path(evidence["archive"]))
                    != evidence["archive_sha256"]
                )
            )
        ):
            raise ValueError("Preparation evidence differs from the original receipt")
        if needed:
            import shutil

            shutil.copyfile(receipt, folder / "prepared.before-file-kind.json")
            save(receipt, prior)
        return prior
    image = ensure_image(client, row)
    rows = pq.read_table(
        root / "data/fast.parquet", filters=[("instance_id", "=", row["instance_id"])]
    ).to_pylist()
    (raw,) = rows
    assert raw["instance_id"].endswith(".lv1")
    task = TaskInstance.from_dict(dict(raw, level=1))
    run = folder / ("init-" + uuid4().hex[:12])
    run.mkdir(mode=0o700)
    problem = folder / "problem.txt"
    problem.write_bytes(task.problem_statement.encode())
    started = now()
    start = time.monotonic()
    log = run / "official-init.log"
    cm = ContainerManager()
    con = cm.create_container(
        image_name=row["docker_repository"] + "@" + row["image_digest"],
        container_name="wf-init-" + uuid4().hex,
        working_dir="/testbed",
        labels={"workflow-batch": "wf-20261130"},
        docker_runtime_config=task.get_docker_runtime_config(),
    )

    def execute(cmd):
        r = con.exec_run(["bash", "-c", cmd], workdir="/testbed")
        if r.exit_code:
            raise RuntimeError(
                f"Official tree export verification failed ({r.exit_code}), see {run}"
            )
        return r.output

    try:
        con.reload()
        assert (
            con.image.id == image.id
            and not con.attrs["Mounts"]
            and not con.attrs["HostConfig"]["Privileged"]
        )
        if not RuntimeHandler(cm).initialize_runtime(con, task, log, white_box=False):
            raise RuntimeError(
                f"Official black-box initialization failed; inspect {log}"
            )
        hidden = {testbed_test_file(t) for t in task.fail_to_pass}
        assert all(
            not con.exec_run(["test", "!", "-e", p], workdir="/testbed").exit_code
            for p in hidden
        )
        baseline = execute("git rev-parse HEAD").decode().strip()
        tree = execute("git rev-parse HEAD^{tree}").decode().strip()
        assert execute("git rev-list --all --count").strip() == b"1" and not execute(
            "git status --porcelain=v1"
        )
        ignored = execute(
            "git ls-files --others --ignored --exclude-standard -z"
        ).split(b"\0")
        ignored = [s for s in ignored if s]
        if ignored:
            save(run / "ignored-paths.json", [os.fsdecode(s) for s in ignored])
        interior = execute("git ls-files --stage -z")
        if any(entry.startswith(b"160000 ") for entry in interior.split(b"\0")):
            raise ValueError(
                "Black-box tree contains nested Git histories; independent preparation required"
            )
        execute("git bundle create /tmp/wf-blackbox.bundle HEAD")
        bundle = run / "blackbox.bundle"
        copy_from_container(con, "/tmp/wf-blackbox.bundle", bundle)
        repo = run / "official-repository"
        subprocess.run(
            ["git", "clone", "--quiet", "--no-checkout", bundle, repo], check=True
        )
        subprocess.run(
            ["git", "-C", repo, "checkout", "--quiet", "--detach", baseline], check=True
        )
        subprocess.run(["git", "-C", repo, "remote", "remove", "origin"], check=True)
        assert (
            git(repo, "rev-list", "--count", "HEAD") == "1"
            and git(repo, "rev-parse", "HEAD^{tree}") == tree
        )
        assert not git(repo, "status", "--porcelain=v1") and not git(repo, "remote")
        for path in repo.rglob("*"):
            if path.is_symlink() and not path.resolve().is_relative_to(repo):
                raise RuntimeError("External symlink in initialized baseline")
        extras, quarantine = retained_inputs(con, repo, run, ignored, execute, case)
        assert not git(repo, "status", "--porcelain=v1")
        verify_ignored(repo, extras)
        facts = {
            "case": case,
            "official_repository": str(repo),
            "official_baseline": baseline,
            "tree": tree,
            "problem_file": str(problem),
            "problem_sha256": hash_file(problem),
            "black_box": True,
            "white_box": False,
            "image_digest": row["image_digest"],
            "image_config_id": row["config_digest"],
            "dataset_revision": DATA,
            "evaluator_revision": EVALUATOR,
            "full_official_initializer": True,
            "official_git_root_commits": 1,
            "official_ignored_files": len(ignored),
            "ignored_files_evidence": quarantine,
            "visible_ignored_files": extras,
            "hidden_paths_absent_count": len(hidden),
            "host_mounts": [],
            "remote_urls": [],
            "git_bundle_sha256": hash_file(bundle),
            "log_file": str(log),
            "log_sha256": hash_file(log),
            "started_utc": started,
            "finished_utc": now(),
            "seconds": time.monotonic() - start,
        }
        save(receipt, facts)
        return facts
    finally:
        con.remove(force=True)


def check_pure_baseline(root, case, patch):
    prepared = read(root / "cases" / case / "prepared.json")
    repo = Path(prepared["official_repository"])
    baseline = prepared["official_baseline"]
    if git(repo, "rev-parse", "HEAD") != baseline:
        raise ValueError("Pure registered baseline changed")
    if not patch:
        return {
            "baseline": baseline,
            "patch_present": False,
            "applicable": None,
            "protected_rules_touched": False,
        }
    with tempfile.TemporaryDirectory(
        dir=root / "cases" / case, prefix=".patch-check-"
    ) as temp:
        index = Path(temp) / "index"
        objects = Path(temp) / "objects"
        objects.mkdir()
        env = dict(
            os.environ,
            GIT_INDEX_FILE=str(index),
            GIT_OBJECT_DIRECTORY=str(objects),
            GIT_ALTERNATE_OBJECT_DIRECTORIES=str(repo / ".git/objects"),
        )
        common = ["git", "--no-optional-locks", "-C", str(repo)]
        subprocess.run([*common, "read-tree", baseline], env=env, check=True)
        check = subprocess.run(
            [
                *common,
                "apply",
                "--cached",
                "--check",
                "--binary",
                "--whitespace=nowarn",
                "-",
            ],
            input=patch,
            env=env,
            capture_output=True,
            check=False,
        )
        if check.returncode:
            raise ValueError(
                "Exported patch fails git apply --check on the pure official baseline"
            )
        subprocess.run(
            [*common, "apply", "--cached", "--binary", "--whitespace=nowarn", "-"],
            input=patch,
            env=env,
            capture_output=True,
            check=True,
        )
        diff = subprocess.check_output(
            [
                *common,
                "diff",
                "--cached",
                "--no-renames",
                "--name-only",
                "-z",
                baseline,
            ],
            env=env,
        )
        files = [os.fsdecode(f) for f in diff.split(b"\0") if f]
        if any(p == ".multi-agent" or p.startswith(".multi-agent/") for p in files):
            raise ValueError("Exported patch alters protected evaluation rules")
    return {
        "baseline": baseline,
        "patch_present": True,
        "applicable": True,
        "protected_rules_touched": False,
        "changed_file_count": len(files),
    }


def grade(root, case, row, client, predictions, run_name, *, recheck=None):
    from official_registry import DATA, EVALUATOR

    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", run_name):
        raise ValueError("Invalid private run label")
    folder = root / "grading" / run_name
    selected = []
    source = recheck() if recheck else predictions.read_bytes()
    for line in source.splitlines():
        item = json.loads(line)
        if item.get("instance_id") == row["instance_id"]:
            selected.append(item)
    (entry,) = selected
    if entry.get("n_attempt", 1) != 1 or not isinstance(entry.get("model_patch"), str):
        raise ValueError("Expected a first-attempt workbench-exported model_patch")
    if entry.get("success") is not bool(entry["model_patch"]):
        raise ValueError("Export success flag disagrees with patch existence")
    patch = entry["model_patch"].encode()
    if (folder / "score.json").exists():
        old = read(folder / "score.json")
        if (
            old["case"] != case
            or old["patch_sha256"] != hashlib.sha256(patch).hexdigest()
        ):
            raise ValueError("Run label already has a different sealed result")
        return old
    checked = check_pure_baseline(root, case, patch)
    folder.mkdir(parents=True, exist_ok=False)
    save(folder / "pure-baseline-check.json", checked)
    actual = folder / "predictions.jsonl"
    payload = (json.dumps(entry, ensure_ascii=False) + "\n").encode()
    actual.write_bytes(payload)

    def check_inputs():
        if recheck is not None:
            from whole_task_delivery import receipt_bytes

            if recheck() != source or receipt_bytes(actual) != payload:
                raise ValueError("Grading inputs changed during preparation")

    image = ensure_image(client, row)
    env = os.environ.copy()
    env["PYTHONPATH"] = str(root / "evaluator")
    fb = Path(sys.executable).parent / "fb"
    argv = [
        str(fb),
        "eval",
        "--data-version",
        DATA,
        "--split",
        "fast",
        "--include-failed",
        "--n-concurrent",
        "1",
        "-p",
        str(actual),
    ]
    t = time.monotonic()
    prep = {
        "case": case,
        "source_predictions": str(predictions),
        "source_predictions_sha256": hashlib.sha256(source).hexdigest(),
        "patch_sha256": hashlib.sha256(patch).hexdigest(),
        "predictions_sha256": hashlib.sha256(payload).hexdigest(),
        "argv": argv,
        "working_directory": str(folder),
        "pure_official_baseline_check": checked,
        "started_utc": now(),
        "evaluator_revision": EVALUATOR,
        "data_revision": DATA,
        "daemon_image_id": image.id,
        "image_digest": row["image_digest"],
    }
    check_inputs()
    save(folder / "started.json", prep)
    with (folder / "official-output.log").open("xb") as stdout:
        check_inputs()
        done = subprocess.run(
            argv,
            cwd=folder,
            env=env,
            stdout=stdout,
            stderr=subprocess.STDOUT,
            check=False,
        )
    report = folder / "eval_outputs" / row["instance_id"] / "attempt-1" / "report.json"
    value = read(report).get(row["instance_id"], {}) if report.is_file() else {}
    valid = (
        done.returncode == 0
        and value.get("featurebench_eval_completed") is True
        and not value.get("error")
    )
    scored = dict(
        prep,
        finished_utc=now(),
        grader_seconds=time.monotonic() - t,
        exit=done.returncode,
        report=str(report) if report.is_file() else None,
        report_sha256=hash_file(report) if report.is_file() else None,
        verdict_available=valid,
        resolved=value["resolved"] if valid else None,
        pass_rate=value["pass_rate"] if valid else None,
        regressions=len(value["tests_status"]["PASS_TO_PASS"]["failure"])
        if valid
        else None,
        applied=value["patch_successfully_applied"] if valid else None,
    )
    save(folder / "score.json", scored)
    return scored


def release(root, case, row, client):
    import docker

    image_ref = row["docker_repository"] + "@" + row["image_digest"]
    try:
        img = client.images.get(image_ref)
    except docker.errors.ImageNotFound:
        return {"case": case, "already_absent": True}
    if img.id not in {row["image_digest"], row["config_digest"]}:
        raise ValueError("Refusing to release changed image identity")
    if client.containers.list(all=True, filters={"ancestor": img.id}):
        raise RuntimeError("Image in use by container")
    # Only this private daemon and exact registered refs. Other Docker storage is left untouched.
    for ref in (row["docker_repository"] + ":" + row["tag"], image_ref):
        try:
            client.images.remove(ref, noprune=False)
        except docker.errors.ImageNotFound:
            pass
    return {"case": case, "released": image_ref, "time": now()}


def _completed_formal_grade(root, case, predictions, run_name, *, queued=False):
    """After waiting for the case lock, a sibling slot may already own the verdict."""
    arm = predictions.parent.name
    batch = root.parent
    if (
        root.name != "trusted"
        or predictions != batch / "runs" / case / arm / "predictions.jsonl"
    ):
        return None

    from grade_identity import grading_folders
    from score_identity import scan_scores

    slot = {"case_id": case, "arm": arm, "phase": "sealed"}
    names = [p.name for p in grading_folders(batch, slot)]
    if run_name not in names:
        return None
    result, attempts, errors = scan_scores(batch, slot, predictions)
    if errors:
        raise ValueError(", ".join(errors))
    # A competing supervisor can leave a later slot while this one waits.
    # Apply the same high-water mark used by the supervisor on a cold restart.
    if (
        queued
        and result is None
        and attempts
        and attempts[-1]["number"] >= names.index(run_name) + 1
    ):
        raise ValueError("Grader slot already consumed during lock wait")
    return result


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--trusted", type=Path, required=True)
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("register-digests")
    for name in ("prepare", "grade", "release"):
        p = sub.add_parser(name)
        p.add_argument("--case", required=True)
        if name == "grade":
            p.add_argument("--predictions", type=Path, required=True)
            p.add_argument("--run", required=True)
            p.add_argument("--handoff-sha256", help=argparse.SUPPRESS)
    args = ap.parse_args()
    root = args.trusted.resolve()
    interpreter = root / "dependencies/official-venv/bin/python"
    if Path(sys.prefix) != interpreter.parent.parent:
        os.execv(
            str(interpreter),
            [str(interpreter), "-B", str(Path(__file__).resolve()), *sys.argv[1:]],
        )
    from official_registry import register

    os.umask(0o077)
    configure(root, needs_docker=args.action != "register-digests")
    index = register(root)
    if args.action == "register-digests":
        print(root / "registered-images.json")
        return
    row = index["cases"][args.case]
    client = daemon(root)
    # Preparation, grade and removal for one image must not interleave.
    locks = root / "locks"
    locks.mkdir(exist_ok=True)
    with (locks / (args.case + ".lock")).open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == "prepare":
            answer = prepare(root, args.case, row, client)
            print(
                root / "cases" / args.case / "prepared.json",
                answer["official_baseline"],
            )
        elif args.action == "grade":
            predictions = args.predictions.resolve()
            recheck = None
            if args.handoff_sha256 is not None:
                from grade_identity import queued_prediction

                recheck = partial(
                    queued_prediction,
                    root,
                    args.case,
                    predictions,
                    args.run,
                    args.handoff_sha256,
                )
                recheck()
            settled = _completed_formal_grade(
                root, args.case, predictions, args.run, queued=recheck is not None
            )
            if settled is not None:
                print(settled["score"], True, settled["resolved"])
                return
            answer = grade(
                root, args.case, row, client, predictions, args.run, recheck=recheck
            )
            print(
                root / "grading" / args.run / "score.json",
                answer["verdict_available"],
                answer["resolved"],
            )
            if not answer["verdict_available"]:
                raise SystemExit(1)
        else:
            answer = release(root, args.case, row, client)
            save(root / "cases" / args.case / "image-release.json", answer)


if __name__ == "__main__":
    main()
