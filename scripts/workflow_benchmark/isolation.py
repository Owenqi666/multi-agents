"""Native tool boundaries for one registered W/S/O arm. No provider is invoked by setup."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import sys
import tempfile
from pathlib import Path


def protected(job):
    from subprocess import check_output

    repo = Path(job["repo"]).resolve()
    raw = check_output(
        [
            "git",
            "--no-optional-locks",
            "-C",
            str(repo),
            "show",
            job["baseline"] + ":.multi-agent/rules.yaml",
        ]
    )
    rules = json.loads(raw)
    result = [".git", ".multi-agent"]
    for spec in rules["protected_paths"]:
        p = Path(spec.removesuffix("/**"))
        if (
            p.is_absolute()
            or ".." in p.parts
            or p == Path(".")
            or any(c in str(p) for c in "*?[")
        ):
            raise ValueError(
                f"unsupported protected path in frozen public rules: {spec}"
            )
        if str(p) not in result:
            result.append(str(p))
    return result


def runtime_denials(job):
    """Extra host interpreter/distribution roots that native minimal permissions may expose."""
    roots = [Path(p) for p in job.get("forbidden_runtime_paths", [])]
    for pattern in (
        "/Library/Developer/CommandLineTools/Library/Frameworks/Python*.framework",
        "/Applications/Xcode.app/Contents/Developer/Library/Frameworks/Python*.framework",
        "/Library/Frameworks/Python*.framework",
        "/opt/homebrew/Cellar/python*",
        "/opt/homebrew/lib/python*",
        "/usr/local/lib/python*",
        "/usr/local/Cellar/python*",
    ):
        roots.extend(Path("/").glob(pattern[1:]))
    allowed = {Path(p).resolve() for p in job.get("runtime_read_paths", [])}
    if job.get("visible_command"):
        allowed.add(Path(job["visible_command"][0]).resolve().parent.parent)
    out = []
    for p in roots:
        p = p.resolve()
        if p in allowed or any(a.is_relative_to(p) for a in allowed):
            raise ValueError(f"host interpreter deny overlaps public runtime: {p}")
        out.append(str(p))
    return sorted(set(out))


def _publish(path, contents, mode):
    """Complete immutable data first. A competing publisher must agree on every byte."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=".prepare-")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(contents)
            out.flush()
            os.fsync(out.fileno())
            os.fchmod(out.fileno(), mode)
        try:
            os.link(temp, path)
        except FileExistsError:
            import stat

            info = path.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != mode
                or path.read_bytes() != contents
            ):
                raise ValueError(f"existing provider setup differs for {path}")
    finally:
        os.unlink(temp)


def provider_bins(job):
    """Prepare private native entrypoints; retry-safe prior to any model dispatch."""
    state = Path(job["state_dir"]).resolve()
    folder = state / "provider-tools"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink() or folder.resolve() != folder:
        raise ValueError("provider folder must be private and local to this job")
    repo = Path(job["repo"]).resolve()
    root = Path(__file__).resolve()
    native = {}
    anchor = folder / "setup.json"
    for provider in ("codex", "claude"):
        key = provider + "_bin"
        supplied = Path(job[key]).resolve(strict=True)
        if supplied == folder / provider:
            if not anchor.is_file():
                raise ValueError("wrapped binary has no original setup record")
            supplied = Path(
                json.loads(anchor.read_bytes())["native"][provider]
            ).resolve(strict=True)
        native[provider] = str(supplied)
    module = folder / "isolation-policy.py"
    source_bytes = root.read_bytes()
    policy = {
        "state": str(state),
        "repo": str(repo),
        "protected": protected(job),
        "forbidden": runtime_denials(job),
    }
    # The deadline is selected by the outer reservation and does not enter a provider wrapper.
    identity = {
        k: v
        for k, v in job.items()
        if k
        not in ("codex_bin", "claude_bin", "isolated_workbench_entry", "deadline_epoch")
    }
    record = {
        "native": native,
        "job_identity": identity,
        "policy": policy,
        "module_sha256": hashlib.sha256(source_bytes).hexdigest(),
    }
    _publish(
        anchor,
        (
            json.dumps(record, sort_keys=True, ensure_ascii=False, default=str) + "\n"
        ).encode(),
        0o400,
    )
    _publish(module, source_bytes, 0o400)
    result = {}
    for provider, binary in native.items():
        conf = {**policy, "provider": provider, "binary": binary}
        script = (
            "#!/usr/bin/python3 -B\nimport runpy\n"
            f"runpy.run_path({str(module)!r})['provider_exec']({conf!r})\n"
        )
        dest = folder / provider
        _publish(dest, script.encode(), 0o500)
        result[provider + "_bin"] = str(dest)
    entry = folder / "workbench-entry.py"
    script = (
        "import runpy,sys\n"
        + f"sys.path.insert(0,{job['workbench_src']!r})\n"
        + f"runpy.run_path({str(module)!r})['install_codex_policy']({policy['protected']!r},{policy['forbidden']!r})\n"
        + "runpy.run_module('multi_agent',run_name='__main__',alter_sys=True)\n"
    )
    _publish(entry, script.encode(), 0o400)
    result["isolated_workbench_entry"] = str(entry)
    return result


def quoted(path):
    return json.dumps(os.fspath(path), ensure_ascii=False)


def claude_seatbelt(cwd, binary, protected_paths, forbidden=()):
    # The native process retains its subscription transport. Only Claude's
    # working-directory-confined file tools can run: no shell/network tool.
    # Deny home file reads except this exact invocation's materialized cwd and
    # native binary/login dependencies. Native restricted mode also applies to
    # those dependencies, which sit outside the model's cwd.
    home = Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    allowed = [
        f"(subpath {quoted(cwd)})",
        f"(literal {quoted(binary)})",
        f"(literal {quoted(home / '.claude.json')})",
        f"(literal {quoted(home / '.claude/.credentials.json')})",
        f"(subpath {quoted(home / 'Library/Keychains')})",
    ]
    rules = [
        "(version 1)",
        "(allow default)",
        f"(deny file-write* (require-all (subpath {quoted(home)}) (require-not (subpath {quoted(cwd)}))))",
        "(deny file-read-data (require-all (subpath "
        + quoted(home)
        + ") "
        + " ".join(f"(require-not {a})" for a in allowed)
        + "))",
    ]
    for item in protected_paths:
        path = cwd / item
        rules.append(f"(deny file-write* (subpath {quoted(path)}))")
        for parent in path.parents:
            if parent == cwd:
                break
            rules.append(f"(deny file-write-unlink (literal {quoted(parent)}))")
    rules.append(f"(deny file-read-data (subpath {quoted(cwd / '.git')}))")
    rules.extend(
        f"(deny file-read-data file-map-executable (subpath {quoted(p)}))"
        for p in forbidden
    )
    return "\n".join(rules)


def provider_exec(config):
    provider = config["provider"]
    binary = config["binary"]
    args = sys.argv[1:]
    if provider == "codex":
        # Product named profiles apply to actual model tools (and command/exec).
        # A second macOS seatbelt would prevent the native child sandbox.
        os.execv(binary, [binary, *args])
    if "-p" not in args and "--print" not in args:
        # Workbench local version/auth-status probes have no model source tools.
        if args not in (
            ["--version"],
            ["auth", "status", "--json"],
            ["auth", "status"],
        ):
            raise SystemExit("unsupported Claude non-session command")
        os.execv(binary, [binary, *args])
    cwd = Path.cwd().resolve()
    state = Path(config["state"])
    if cwd == state or not cwd.is_relative_to(state):
        raise SystemExit(
            "Claude model cwd is outside the arm's materialized workspaces"
        )
    if not (
        (cwd / ".git").is_file()
        or (cwd / "review-input.json").is_file()
        or (cwd / "planning-input.json").is_file()
        or cwd.name.startswith("multi-agent-")
    ):
        raise SystemExit("Claude model cwd is not an individual workbench workspace")
    if "--tools" not in args or "--permission-prompts" not in args:
        raise SystemExit(
            "Claude model invocation lacks pinned tool and permission settings"
        )
    names = args[args.index("--tools") + 1].split(",")
    if names not in (
        ["Read", "Grep", "Glob"],
        ["Read", "Grep", "Glob", "Edit", "Write"],
    ):
        raise SystemExit("invalid Claude tool set")
    if (
        "--safe-mode" not in args
        or "--no-session-persistence" not in args
        or args[args.index("--permission-prompts") + 1] != "none"
    ):
        raise SystemExit(
            "Claude customization, session or permissions are not isolated"
        )
    # Parse option positions, never treat user prompt text as another flag.
    expected_values = {
        "-p",
        "--print",
        "--model",
        "--effort",
        "--output-format",
        "--tools",
        "--permission-prompts",
        "--permission-mode",
        "--json-schema",
    }
    expected_flags = {
        "--verbose",
        "--safe-mode",
        "--no-session-persistence",
        "--restricted",
        "--strict-mcp-config",
    }
    i = 0
    while i < len(args):
        key = args[i]
        if key in expected_values and i + 1 < len(args):
            i += 2
        elif key in expected_flags:
            i += 1
        else:
            raise SystemExit(f"unsupported Claude CLI option: {key}")
    for flag in ("--restricted", "--strict-mcp-config"):
        if flag not in args:
            args.append(flag)
    os.environ["ENABLE_TOOL_SEARCH"] = "false"
    policy = claude_seatbelt(cwd, binary, config["protected"], config["forbidden"])
    os.execv("/usr/bin/sandbox-exec", ["sandbox-exec", "-p", policy, binary, *args])


def install_codex_policy(paths, forbidden):
    """Add the known public immutable paths before production builds/audits S's named profile."""
    from multi_agent.adapters import codex_isolation

    original = codex_isolation.policy_config

    def build(cwd, *, workspace=None, reviewer_tests=False):
        config = original(cwd, workspace=workspace, reviewer_tests=reviewer_tests)
        if workspace is not None:
            files = config["permissions"][config["default_permissions"]]["filesystem"]
            for name in paths:
                path = str(cwd / name)
                if name != ".git":
                    files[path] = "read"
        apply_denials(config)
        return config

    def apply_denials(config):
        files = config["permissions"][config["default_permissions"]]["filesystem"]
        for path in forbidden:
            files[path] = "deny"

    codex_isolation.policy_config = build
    from multi_agent.adapters import test_isolation

    original_test = test_isolation.test_policy_config

    def test_config(checkout, scratch, policy):
        config = original_test(checkout, scratch, policy)
        apply_denials(config)
        return config

    test_isolation.test_policy_config = test_config
