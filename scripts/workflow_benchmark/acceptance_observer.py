"""Run fixture actions while the host measures predeclared returns from exact candidate sources."""

import json
import sys
from pathlib import Path


class _ProjectionAttributeError(AttributeError):
    """The observer could not read a declared attribute at this step."""


def _projection_reason(error):
    if isinstance(error, _ProjectionAttributeError):
        return str(error)
    return type(error).__name__


def project(value, path):
    for token in path:
        operation, key = token.split(":", 1)
        if operation == "view":
            if key == "len":
                value = len(value)
            elif key == "text":
                value = str(value)
            elif key == "type":
                value = type(value).__module__ + "." + type(value).__qualname__
            elif key == "callable" and callable(value):
                value = value.__module__ + "." + value.__qualname__
            else:
                raise ValueError("unsupported view of the observed value")
        elif operation == "index":
            value = value[int(key)]
        elif operation == "item":
            value = value[int(key) if isinstance(value, (tuple, list)) else key]
        elif operation == "attr" and key.isidentifier() and not key.startswith("_"):
            try:
                value = getattr(value, key)
            except AttributeError as exc:
                receiver = "None" if value is None else type(value).__name__
                raise _ProjectionAttributeError(
                    f"AttributeError at {token} (receiver: {receiver})"
                ) from exc
        else:
            raise ValueError("unsupported observation path")
    # Freeze what was returned before later fixture calls can mutate it.
    return json.loads(json.dumps(value, allow_nan=False))


def pytest_measure(
    rows, source, clear_project_wide_pytest_addopts=False, *, owner_options=None
):
    import hashlib

    try:
        import pytest
    except ImportError:
        return [
            {
                "name": r["id"],
                "kind": "unverified",
                "reason": "public pytest runtime unavailable",
            }
            for r in rows
        ]
    checks = []
    ids = {}
    for r in rows:
        node = r["file"] + ("::" + r["function"] if r["function"] else "")
        path = source / r["file"]
        if (
            path.resolve() != path
            or not path.is_file()
            or hashlib.sha256(path.read_bytes()).hexdigest() != r["public_test_sha256"]
        ):
            checks.append(
                {
                    "name": r["id"],
                    "kind": "unverified",
                    "reason": "original public test absent or changed",
                }
            )
        else:
            ids.setdefault(node, []).append(r)
    if not ids:
        return checks
    phases = {}
    details = {}
    files = {node for node in ids if "::" not in node}
    collected = {node: [] for node in ids}
    deselected = {node: [] for node in ids}
    collection_errors = []
    parameters = {}
    assertions = {}

    def selected_scopes(nodeid):
        file, _, name = nodeid.partition("::")
        return (
            node for node in (file, file + "::" + name.partition("[")[0]) if node in ids
        )

    class Record:
        def pytest_configure(self, config):
            if clear_project_wide_pytest_addopts:
                # The registered serial runner already provides this scheduling guarantee.
                config.addinivalue_line("markers", "thread_unsafe: run single-threaded")

        def pytest_collection_finish(self, session):
            for item in session.items:
                if owner_options is not None and hasattr(item, "callspec"):
                    values = item.callspec.params
                    if all(
                        type(v) in (str, bool, int, float, type(None))
                        for v in values.values()
                    ):
                        try:
                            encoded = json.dumps(values, allow_nan=False)
                            if len(encoded) <= 1024:
                                parameters[item.nodeid] = json.loads(encoded)
                        except ValueError:
                            pass
                for node in selected_scopes(item.nodeid):
                    collected[node].append(item.nodeid)

        def pytest_deselected(self, items):
            for item in items:
                for node in selected_scopes(item.nodeid):
                    deselected[node].append(item.nodeid)

        def pytest_collectreport(self, report):
            if report.failed and len(collection_errors) < 3:
                error = getattr(report.longrepr, "reprcrash", report.longrepr)
                collection_errors.append(str(error)[-2000:])

        def pytest_internalerror(self, excrepr, excinfo):
            if len(collection_errors) < 3:
                collection_errors.append(excinfo.exconly()[-2000:])

        def pytest_assertion_pass(self, item, lineno, orig, expl):
            if owner_options is None:
                return
            # Attribute assertions only to the parametrized test body itself. A
            # helper assertion can have the same line number in a different file.
            from _pytest.assertion import rewrite

            dispatch = getattr(
                getattr(rewrite, "_call_assertion_pass", None), "__code__", None
            )
            frame = sys._getframe(1)
            while frame and frame.f_code is not dispatch:
                frame = frame.f_back
            caller = frame.f_back if frame else None
            if not caller or caller.f_code is not getattr(
                getattr(item, "obj", None), "__code__", None
            ):
                return
            seen = assertions.setdefault(item.nodeid, [])
            if len(seen) < 8 and len(orig) <= 300:
                seen.append({"line": lineno, "assertion": orig, "observed": expl[:300]})

        def pytest_runtest_makereport(self, item, call):
            if owner_options is None or call.when != "call" or not call.excinfo:
                return
            failure = call.excinfo
            if failure.errisinstance(AssertionError):
                last = failure.traceback[-1]
                if last.frame.raw.f_code is getattr(
                    getattr(item, "obj", None), "__code__", None
                ):
                    assertions.setdefault(item.nodeid, []).append(
                        {
                            "line": last.lineno + 1,
                            "failed": True,
                            "observed": failure.exconly()[:300],
                        }
                    )

        def pytest_runtest_logreport(self, report):
            if owner_options is not None and (report.failed or report.skipped):
                detail = getattr(report.longrepr, "reprcrash", report.longrepr)
                details.setdefault(report.nodeid, {})[report.when] = str(detail)[-1500:]
            for node in selected_scopes(report.nodeid):
                phases.setdefault(node, {}).setdefault(report.nodeid, {})[
                    report.when
                ] = (
                    "unverified"
                    if getattr(report, "wasxfail", None)
                    else report.outcome
                )

    import contextlib
    from tempfile import TemporaryFile

    # The selected test suite can print arbitrary amounts. Retain just a bounded diagnostic.
    with (
        TemporaryFile(mode="w+") as diag,
        contextlib.redirect_stdout(diag),
        contextlib.redirect_stderr(diag),
    ):
        options = ["--rootdir=.", "--confcutdir=.", "-q", "-p", "no:cacheprovider"]
        if clear_project_wide_pytest_addopts:
            options += ["-o", "addopts="]
        if owner_options is not None:
            options.extend(owner_options)
            options += ["-o", "enable_assertion_pass_hook=true"]
        targets = [
            node
            for node in ids
            if node in files or node.partition("::")[0] not in files
        ]
        status = int(pytest.main([*options, "--", *targets], plugins=[Record()]))
        diag.seek(0)
        diagnostic = diag.read(2000)
    if status in (2, 3, 4, 5) and len(ids) > 1:
        # An uncollectable selector can abort its siblings before they run. Retry
        # only untouched nodes individually; never repeat an already executed test.
        for node in list(ids):
            if node not in phases:
                checks.extend(
                    pytest_measure(
                        ids.pop(node),
                        source,
                        clear_project_wide_pytest_addopts,
                        owner_options=owner_options,
                    )
                )
    for node, items in ids.items():
        seen = list(phases.get(node, {}).values())
        outcomes = [
            p.get("call")
            for p in seen
            if p.get("setup") == p.get("teardown") == "passed"
        ]
        whole_file = node in files
        full_run = (
            len(collected[node]) == len(seen)
            and set(collected[node]) == phases.get(node, {}).keys()
            and not deselected[node]
            and not (whole_file and collection_errors)
        )
        actual = (
            "failed"
            if "failed" in outcomes
            else "passed"
            if status in (0, 1)
            and seen
            and full_run
            and len(outcomes) == len(seen)
            and all(v == "passed" for v in outcomes)
            else None
        )
        for r in items:
            evidence = {
                "public_test": node,
                "file_sha256": r["public_test_sha256"],
                "phase_results": seen[:12],
                "pytest_exit": status,
            }
            if whole_file:
                evidence.update(
                    scope="file",
                    collected=collected[node],
                    phase_results=[
                        {"nodeid": case, **p}
                        for case, p in phases.get(node, {}).items()
                    ],
                    deselected=bool(deselected[node]),
                    collection_errors=collection_errors,
                )
            if owner_options is not None:
                evidence.update(
                    collected=collected[node],
                    deselected_nodes=deselected[node],
                    phase_results=[
                        {
                            "nodeid": case,
                            **outcome,
                            **(
                                {"inputs": parameters[case]}
                                if case in parameters
                                else {}
                            ),
                            **(
                                {"assertions": assertions[case]}
                                if case in assertions
                                else {}
                            ),
                            **({"detail": details[case]} if case in details else {}),
                        }
                        for case, outcome in phases.get(node, {}).items()
                    ],
                    collection_errors=collection_errors,
                )
            if actual is None:
                checks.append(
                    {
                        "name": r["id"],
                        "kind": "unverified",
                        "reason": "public node did not complete",
                        "observation": evidence,
                        "diagnostic": diagnostic,
                    }
                )
            else:
                checks.append(
                    {
                        "name": r["id"],
                        "kind": "behavior",
                        "expected": "passed",
                        "actual": actual,
                        "passed": actual == "passed",
                        "observation": evidence,
                    }
                )
    return checks


def measure(
    actions,
    declarations,
    source,
    clear_project_wide_pytest_addopts=False,
    *,
    owner_options=None,
    fixture_inputs=None,
):
    import dis
    from traceback import walk_tb

    checks = (
        pytest_measure(
            [r for r in declarations if r["select"] == "pytest"],
            source,
            clear_project_wide_pytest_addopts,
            owner_options=owner_options,
        )
        if any(r["select"] == "pytest" for r in declarations)
        else []
    )
    selected = [r for r in declarations if r["select"] != "pytest"]
    for action in dict.fromkeys(r["action"] for r in selected):
        rows = [r for r in selected if r["action"] == action]
        observed = {r["id"]: [] for r in rows}
        matches_seen = dict.fromkeys(observed, 0)
        errors = {}
        pending_unwinds = {}
        candidate_calls = {}
        sites = {}
        for r in rows:
            sites.setdefault((str(source / r["file"]), r["function"]), []).append(r)

        def track(
            frame,
            event,
            value,
            *,
            sites=sites,
            matches_seen=matches_seen,
            observed=observed,
            errors=errors,
            pending_unwinds=pending_unwinds,
            candidate_calls=candidate_calls,
        ):
            matches = sites.get((frame.f_code.co_filename, frame.f_code.co_qualname))
            if event != "call" or not matches:
                return None
            raised = None
            raise_offset = None
            initial = {}
            initial_errors = {}
            # Hold the original objects even if the candidate reassigns an argument.
            call_args = dict(frame.f_locals)
            if owner_options is not None:
                # Only sample the exact site already selected by the observer.
                # Never inspect objects through repr, properties or user encoders.
                code = frame.f_code
                argument_names = code.co_varnames[
                    : code.co_argcount + code.co_kwonlyargcount
                ]
                scalar_args = {}
                for name in argument_names:
                    v = call_args[name]
                    if (
                        type(v) is str
                        and len(v) <= 512
                        or type(v) in (bool, type(None))
                        or type(v) is int
                        and v.bit_length() <= 256
                        or type(v) is float
                        and float("-inf") < v < float("inf")
                    ):
                        scalar_args[name] = v
                executed_lines = set()

            def value_of(r, returned):
                path = r["path"]
                if path and path[0].startswith("exc:"):
                    # This declaration asks only whether the call returned or raised.
                    return True
                if path and path[0].startswith("arg:"):
                    arg = frame.f_locals[path[0][4:]]
                    return project(arg, path[1:])
                if path and path[0].startswith("post_arg:"):
                    return project(
                        call_args[path[0].removeprefix("post_arg:")], path[1:]
                    )
                return project(returned, path)

            for r in matches:
                if r["path"] and r["path"][0].startswith("arg:"):
                    try:
                        initial[r["id"]] = value_of(r, None)
                    except Exception as exc:  # noqa: BLE001 - an input projection can run a public property.
                        initial_errors[r["id"]] = _projection_reason(exc)

            def capture(frame, event, value):
                nonlocal raised, raise_offset
                if (
                    event == "line"
                    and owner_options is not None
                    and len(executed_lines) <= 128
                ):
                    executed_lines.add(frame.f_lineno)
                if event == "exception":
                    raised = value[1]
                    raise_offset = frame.f_lasti
                if event != "return":
                    return capture
                opcode = dis.opname[frame.f_code.co_code[frame.f_lasti]]
                if opcode in {"YIELD_VALUE", "YIELD_FROM"}:
                    return capture
                returned = opcode in {"RETURN_VALUE", "RETURN_CONST"}
                for r in matches:
                    key = r["id"]
                    matches_seen[key] += 1
                    selection = r["select"]
                    if selection == "first" and matches_seen[key] > 1:
                        continue
                    if selection in ("last", "outcome"):
                        observed[key].clear()
                        errors.pop(key, None)
                        pending_unwinds.pop(key, None)
                    if owner_options is not None:
                        calls = candidate_calls.setdefault(key, [])
                        if selection in ("last", "outcome"):
                            calls.clear()
                        # For a longer 'all' series the finite trace is insufficient.
                        if len(calls) < 8:
                            calls.append(
                                {
                                    "arguments": scalar_args,
                                    "lines": sorted(executed_lines)
                                    if len(executed_lines) <= 128
                                    else None,
                                }
                            )
                    if not returned and frame.f_lasti != raise_offset:
                        # A finally block can catch another exception before reraising
                        # the original. The last exception event cannot identify this unwind.
                        errors[key] = (
                            "unwind",
                            "escaping candidate exception not identified",
                        )
                        if (
                            selection == "outcome"
                            and r["path"]
                            and r["path"][0].startswith("post_arg:")
                        ):
                            try:
                                pending_unwinds[key] = (frame, value_of(r, None))
                            except Exception as exc:  # noqa: BLE001 - the projection may be unavailable at unwind.
                                errors[key] = ("projection", _projection_reason(exc))
                        continue
                    if returned and key in initial_errors:
                        errors[key] = ("projection", initial_errors[key])
                        continue
                    try:
                        if returned:
                            result = value_of(r, value)
                            if r["path"] and r["path"][0].startswith("arg:"):
                                result = {"before": initial[r["id"]], "after": result}
                            if r["select"] == "outcome":
                                result = {"returns": result}
                        else:
                            result = {"raises": type(raised).__name__}
                            if r["path"] and r["path"][0].startswith("post_arg:"):
                                result["after"] = value_of(r, None)
                            elif r["path"] == ["exc:message"]:
                                result["message"] = str(raised)
                            elif r["path"] and r["path"][0].startswith("exc:attr:"):
                                result["attribute"] = project(
                                    raised, [r["path"][0].removeprefix("exc:")]
                                )
                        if selection == "all" and matches_seen[key] > 256:
                            raise ValueError("too many selected returns")
                        observed[key].append((result, None if returned else raised))
                    except Exception as exc:  # noqa: BLE001 - projection failure is distinct from an exception exiting the candidate call.
                        errors[key] = ("projection", _projection_reason(exc))
                return capture

            return capture

        failure = None
        sys.settrace(track)
        try:
            actions[action](**(fixture_inputs or {}))
        except Exception as exc:  # noqa: BLE001 - record exceptions raised by public fixture code.
            failure = exc
        finally:
            sys.settrace(None)
        # A bare re-raise after cleanup can have a different bytecode offset.
        # Match the actual escaping traceback to the same invocation and use the
        # state frozen at that frame's exit, before the fixture could change it.
        if failure is not None and pending_unwinds:
            escaping_frames = {frame for frame, _ in walk_tb(failure.__traceback__)}
            for key, (frame, after) in pending_unwinds.items():
                if frame in escaping_frames:
                    observed[key].append(
                        ({"raises": type(failure).__name__, "after": after}, failure)
                    )
                    del errors[key]
        for r in rows:
            key = r["id"]
            samples = observed[key]
            observation = {
                "action": action,
                "candidate_file": r["file"],
                "function": r["function"],
                "path": r["path"],
                "select": r["select"],
                "observations": matches_seen[key],
            }
            if owner_options is not None and not (
                r["select"] == "all" and matches_seen[key] > 8
            ):
                observation["candidate_calls"] = candidate_calls.get(key, [])
            reason = None
            if key in errors:
                observation["boundary"], reason = errors[key]
            elif failure is not None and not any(
                error is failure for _, error in samples
            ):
                observation["boundary"] = "fixture"
                reason = type(failure).__name__
            elif not samples:
                observation["boundary"] = "not_reached"
                reason = "no selected public call observed"
            if reason is not None:
                checks.append(
                    {
                        "name": key,
                        "kind": "unverified",
                        "reason": reason,
                        "observation": observation,
                    }
                )
                continue
            values = [value for value, _ in samples]
            boundaries = {
                "return" if error is None else "raise" for _, error in samples
            }
            observation["boundary"] = (
                boundaries.pop() if len(boundaries) == 1 else "mixed"
            )
            actual = (
                values
                if r["select"] == "all"
                else values[0]
                if r["select"] == "first"
                else values[-1]
            )
            expected = json.loads(r["expected_json"])
            checks.append(
                {
                    "kind": "behavior",
                    "name": r["id"],
                    "expected": expected,
                    "actual": actual,
                    "passed": (
                        r["select"] == "outcome" or observation["boundary"] == "return"
                    )
                    and json.dumps(actual, sort_keys=True)
                    == json.dumps(expected, sort_keys=True),
                    "observation": observation,
                }
            )
    return checks


def load_fixture(source):
    from types import ModuleType

    fixture = ModuleType("__workbench_public_fixture__")
    sys.modules[fixture.__name__] = fixture
    exec(source, vars(fixture))  # noqa: S102 - run the sealed fixture in the public sandbox.
    return vars(fixture)


def main():
    import argparse

    from cohort import save
    from direct import public_test
    from workbench_probe_author import export_source

    from multi_agent.cli.behavior_evidence import MAX_BEHAVIOR_BYTES
    from multi_agent.cli.scratch_checks import capture_scratch_runtime

    parser = argparse.ArgumentParser()
    for name in ("program", "declarations", "runtime", "repo", "output"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--candidate", required=True)
    args = parser.parse_args()
    root = args.output.resolve().parent
    tree = root / "source"
    export_source(args.repo, args.candidate, tree)
    config = json.loads(args.runtime.read_bytes())
    denied = config.pop("forbidden_runtime_paths")
    clear_addopts = config.pop("clear_project_wide_pytest_addopts", False)
    if config != capture_scratch_runtime(
        config["python"], tuple(config["runtime_read_paths"])
    ):
        raise ValueError("registered public runtime changed")
    paths = config["runtime_read_paths"][1:]
    body = Path(__file__).read_text().split("\ndef main():")[0]
    setup = args.program.read_text()
    declarations = json.loads(args.declarations.read_bytes())
    # -I excludes the author's context and the host checkout. Only the published
    # tree, frozen public dependencies and private temporary files are visible.
    code = (
        "import sys,json\nfrom pathlib import Path\nroot=Path(sys.argv[1]).resolve()\n"
        f"sys.path[:0]=[str(root),str(root/'src'),*{paths!r}]\n"
        + body
        # Only the host measurement writes the packet. Ordinary fixture output,
        # including output from its subprocesses, goes to the diagnostic log.
        + "\nimport os\nwith os.fdopen(os.dup(1),'w',encoding='ascii') as packet:\n"
        + "    os.dup2(2,1)\n    fixture=load_fixture("
        + repr(setup)
        + ")\n"
        + "    print('PUBLIC_OBSERVATIONS='+json.dumps(measure(fixture,"
        + repr(declarations)
        + f",root,{clear_addopts!r}),allow_nan=False),file=packet)\n"
    )
    command = [config["python"], "-ISB", "-c", code, str(tree)]
    run = public_test(
        {
            "visible_command": command,
            "runtime_read_paths": config["runtime_read_paths"],
            "forbidden_runtime_paths": denied,
        },
        tree,
        120,
        observation_limit=MAX_BEHAVIOR_BYTES,
    )
    save(root / "execution.json", {**run, "argv": command})
    if run["truncated"]:
        raise ValueError(
            f"public observation output was {run['output_bytes']} bytes, "
            f"exceeding the {MAX_BEHAVIOR_BYTES}-byte evidence limit"
        )
    if run["exit_code"]:
        raise ValueError(
            "public fixture execution did not produce a complete observation"
        )
    prefix = "PUBLIC_OBSERVATIONS="
    lines = run["output"].splitlines()
    if len(lines) != 1 or not lines[0].startswith(prefix) or not lines[0].isascii():
        raise ValueError("missing unique public observation output")
    checks = json.loads(lines[0][len(prefix) :])
    if not isinstance(checks, list) or sorted(c["name"] for c in checks) != sorted(
        r["id"] for r in declarations
    ):
        raise ValueError(
            "public observation output differs from the frozen declarations"
        )
    measured = [c for c in checks if c["kind"] == "behavior"]
    passed = all(c["passed"] for c in measured) if measured else None
    save(args.output, {"candidate": args.candidate, "passed": passed, "checks": checks})
    return 2 if passed is None else 0 if passed else 1
