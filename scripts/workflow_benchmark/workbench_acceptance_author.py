"""Select cases from the original public contract in one bounded, read-only author turn."""

import ast
import asyncio
import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path, PurePosixPath

from cohort import git, save
from workbench import FLAGSHIP, WorkbenchInfrastructureError
from workbench_behavior import file_hash
from workbench_probe_author import export_source, freeze_public_runtime

from multi_agent.core.public_selection import (
    ARGUMENT_PROJECTIONS,
    EXCEPTION_PROJECTIONS,
    MAX_OBSERVATIONS,
    OBSERVATION_BUDGET,
    PROJECTION_REJECTION,
    PUBLIC_PROJECTIONS,
    SCHEMA,
    STR,
    FixtureSelectionRejected,
    arr,
    obj,
    validate,
)

FIXTURE_SHAPE = (
    "Use imports, plain functions and fresh literal input data at module scope. Define helper classes inside the "
    "zero-argument fixture action that uses them. A stateful callback can also use a local list and a nested "
    "function in that action. "
)

OBSERVATION_SOURCE = (
    "Set each observation's file relative to the candidate repository root. The source/ directory "
    "in the author workspace is the checkout: a file you inspect as source/pkg/module.py is declared "
    "as pkg/module.py. Verify the file and exact function exist there. "
)

PROMPT = (
    "Read planning-input.json and the public candidate under source/. Select a compact set of "
    "executable examples for the observable promises in the frozen criteria that lack evidence. "
    "Use the original problem, cards and public materials as the oracle. Inspect public contracts, "
    "existing examples and supported contexts without deriving expected values from the candidate's output. "
    "Choose a normal entry point, meaningful variations, boundaries and controls supported by the contract. "
    "Check whether examples actually establish the promised scope, including distinct public paths that "
    "a single happy example would miss. One exercise can support multiple assertions or contract parts. "
    + FIXTURE_SHAPE
    + OBSERVATION_SOURCE
    + "Put runtime setup inside these actions and drive the real candidate. Use real public APIs "
    "and temporary inputs where needed. Do not return verdicts, read source text at runtime, replace the "
    "behavior under test, or inspect or alter the measurement mechanism. Put nonliteral setup such as "
    "runtime type construction inside fixture actions. Dynamic exec/compile is outside the fixture contract. "
    "Use an unchanged public test instead when it already supplies such a fixture. The host measures real Python "
    "public calls from the candidate; your fixture cannot report its own answers. Prefer existing relevant public tests. For a repository pytest node, use select='pytest', file=the original public test file, function=its node name after ::, action=an empty string, path=[], expected_json=the JSON string \"passed\". These run under the host on the independently frozen original test. For a generated observation provide "
    "a unique id, fixture action name, candidate relative .py file, exact function qualname, projection "
    "path (list of 'item:key', 'index:integer' or 'attr:public_attribute', empty for the return itself; optionally start with 'arg:parameter' to observe its before/after values). "
    "A path may project the same observed value with 'view:len' (length), 'view:text' (str), 'view:type' (qualified type name), or 'view:callable' (qualified callable name when available). "
    "Use select='outcome' for a documented exception or a successful return; expected_json is {'raises':'ExceptionClass'} or {'returns':value} encoded as JSON. "
    + EXCEPTION_PROJECTIONS
    + ARGUMENT_PROJECTIONS
    + PUBLIC_PROJECTIONS
    + OBSERVATION_BUDGET
    + "Otherwise use select='first', "
    "'last' or 'all', and expected_json containing a JSON value fixed by the public contract. "
    "Choose a return visible at the public boundary (a resolved value, constructed object or emitted event); "
    "a helper merely being called does not establish end-user behavior. Cite exact passages of each unchanged criterion in parts[].part; map those behavioral obligations to the "
    "observations that exercise them. Include coverage rows using criterion key, extent='complete' only if "
    "the examples cover every promised behavior and the cited passages cover every word of the criterion, "
    "including its input signature, setup and import conditions. A whole original sentence can cite several "
    "observations that together exercise it. Use 'partial' for the parts established so far. Leave uncertain "
    "parts unmapped. Do not invent requirements. An empty set of observations is valid if no reliable "
    "public observation can be selected. Keep the fixture small, deterministic, offline, and independent "
    "of private tests, previous reviews and any other implementation."
)


def observer_launcher(sealed, runner):
    return (
        "import hashlib,sys\nfrom pathlib import Path\n"
        + "frozen="
        + repr(sealed)
        + "\nfor path, sha in frozen.items():\n"
        + "    if hashlib.sha256(Path(path).read_bytes()).hexdigest()!=sha: raise ValueError('frozen public input changed')\n"
        + "sys.path.insert(0,"
        + repr(str(runner.parent))
        + ")\nfrom acceptance_observer import main\nraise SystemExit(main())\n"
    )


# Frozen observer used by the previous release. Its completed receipts are replay-only.
LEGACY_OBSERVER_SHA256 = (
    "242e7c9835cdd49019e4d07c073ccbf8f2f857b42ee852f5da706c7150d6db2d"
)
RETIRED_OBSERVERS = {
    LEGACY_OBSERVER_SHA256,
    "49a6878a95195003fa4f4218b98b5094951ca9fbf53087626b70abb72281540e",
    "7961662187a4fd8825bf1012d7253719eaa72a553d15d0f5e0c6a07081353043",
    "68a572a5e8c00a9725d1c595ff5a053a13bc80b89bbcc0bfb4c554b3a4a10434",
    "4efa9d543ed6839928ee17076ff969d238d0b33e3583fb93d29e36eb0df8a031",
    "0d99264d6f225edef6362eaf22dcf4b39c0f7e93ba244082c22cf8ae5cbd4b21",
    "e2ca3817a354a2200ea2497637e7e337508d8f869607d571198b6f40ba2511d0",
    "5cf023d01b458b24f233f601b5462d1d810977f4a6aa176e2f5e999af74dbe76",
}


def _raise_selection_rejection(error):
    if error and error.get("raw_type") == "project.validation":
        raise FixtureSelectionRejected(" ".join(error["detail"].split())[:512])


def _tree_files(repo, ref, paths):
    entries = git(repo, "--literal-pathspecs", "ls-tree", "-z", ref, "--", *paths)
    result = {}
    for entry in entries.split(b"\0"):
        if entry:
            header, path = entry.split(b"\t", 1)
            mode, _, blob = header.split()
            result[path.decode(errors="surrogateescape")] = (
                blob if mode in {b"100644", b"100755"} else None
            )
    return result


def _unchanged_public_files(repo, baseline, candidate, paths):
    base = _tree_files(repo, baseline, paths)
    current = _tree_files(repo, candidate, paths)
    return {p for p in paths if base.get(p) and base[p] == current.get(p)}


def _candidate_source_paths(repo, candidate, rows):
    """Resolve the author checkout prefix only when the frozen Git tree disambiguates it."""
    aliases = {
        r["file"]: r["file"].removeprefix("source/")
        for r in rows
        if r["file"].startswith("source/")
    }
    if not aliases:
        return rows
    for path in aliases:
        if (
            not path.isprintable()
            or str(PurePosixPath(path)) != path
            or {
                ".git",
                ".multi-agent",
                "..",
            }.intersection(PurePosixPath(path).parts)
        ):
            raise FixtureSelectionRejected(
                f"Invalid public candidate file {path!r}. Use a repository-relative public file."
            )
    files = _tree_files(repo, candidate, sorted(aliases.keys() | set(aliases.values())))
    resolved = []
    for row in rows:
        path = row["file"]
        if path in aliases and path not in files and files.get(aliases[path]):
            row = {**row, "file": aliases[path]}
        elif path in aliases and not files.get(path):
            raise FixtureSelectionRejected(
                f"Observation {row['id']!r}: {path!r} does not identify a regular file in the candidate. "
                "Check the actual repository-relative path under the source/ checkout before registering."
            )
        resolved.append(row)
    return resolved


def _unique_rows(rows, key):
    """A repeated label cannot identify a single declaration or association."""
    by_label = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(label := row.get(key), str):
            by_label[label] = None if label in by_label else row
    return [row for row in by_label.values() if row is not None]


def _referenced_public_tests(bench, candidate, catalog):
    """Offer an exact pytest declaration only for literal, unchanged public test files."""
    references = {}
    for criterion in catalog:
        for name in re.findall(
            r"(?<![\w./-])([\w.-]+(?:/[\w.-]+)*\.py)(?![\w/-])", criterion["text"]
        ):
            path = PurePosixPath(name)
            if (path.match("test_*.py") or path.match("*_test.py")) and not {
                ".git",
                ".multi-agent",
                "..",
            }.intersection(path.parts):
                references.setdefault(name, set()).add(criterion["key"])
    if not references:
        return []
    confirmed = _unchanged_public_files(
        bench.repo, bench.job["baseline"], candidate, sorted(references)
    )
    return [
        {
            "referenced_by": sorted(references[name]),
            "file": name,
            "function": "",
            "select": "pytest",
            "path": [],
            "action": "",
            "expected_json": '"passed"',
        }
        for name in sorted(confirmed)
    ]


def _partial_coverage(coverage, catalog, names):
    criteria = {r["key"]: r["text"] for r in catalog}
    mappings = []
    for row in _unique_rows(coverage, "criterion"):
        key = row["criterion"]
        if (
            key not in criteria
            or set(row) != {"criterion", "parts", "extent"}
            or row["extent"] not in ("complete", "partial")
            or not isinstance(row["parts"], list)
        ):
            continue
        parts = []
        for part in _unique_rows(row["parts"], "part"):
            quote, refs = part["part"], part.get("observations")
            if (
                set(part) == {"part", "observations"}
                and quote.strip()
                and quote in criteria[key]
                and isinstance(refs, list)
                and all(isinstance(n, str) for n in refs)
                and len(set(refs)) == len(refs)
            ):
                kept = [n for n in refs if n in names]
                if kept:
                    parts.append({"part": quote, "observations": kept})
        if parts:
            mappings.append({"criterion": key, "extent": "partial", "parts": parts})
    return mappings


def _public_subset(value, catalog, bench, candidate):
    """Recover independent public nodes only. A rejected fixture contributes no code or coverage."""
    observations = value["observations"]
    # Only inspect an over-budget draft up to two batches. Examine the whole list
    # for duplicate IDs; no prefix can silently become an executable selection.
    if not isinstance(observations, list) or len(observations) > 2 * MAX_OBSERVATIONS:
        return None
    nodes = []
    for row in _unique_rows(observations, "id"):
        if row.get("select") != "pytest":
            continue
        try:
            validate({"python": "", "observations": [row], "coverage": []})
        except (ValueError, TypeError, KeyError):
            continue
        path = PurePosixPath(row["file"])
        if (
            str(path) == row["file"]
            and row["file"].isprintable()
            and "::" not in row["file"]
            and not {".git", ".multi-agent"}.intersection(path.parts)
        ):
            nodes.append(row)
    if not nodes or len(nodes) > MAX_OBSERVATIONS:
        return None
    paths = sorted({r["file"] for r in nodes})
    public = _unchanged_public_files(
        bench.repo, bench.job["baseline"], candidate, paths
    )
    sites = Counter((r["file"], r["function"]) for r in nodes)
    nodes = [
        r for r in nodes if r["file"] in public and sites[r["file"], r["function"]] == 1
    ]
    if not nodes:
        return None
    names = {r["id"] for r in nodes}
    coverage = value["coverage"]
    return {
        "python": "",
        "observations": nodes,
        "coverage": _partial_coverage(coverage, catalog, names)
        if isinstance(coverage, list)
        else [],
    }


class SelectionProviderFailure(WorkbenchInfrastructureError):
    def __init__(
        self, category, receipt, detail="public acceptance selection unavailable"
    ):
        super().__init__(f"{detail} ({category}); see {receipt}")
        self.provider_category = category


def _confirmed_unbilled_auth_failure(record):
    """Only a stopped native authentication error with a complete, zero usage receipt."""
    error = record.get("error") or {}
    runtime = record.get("runtime") or {}
    if (
        error.get("failure_category") != "auth_expired"
        or error.get("raw_type") != "result"
        or runtime.get("exit_code") != 1
        or not all(
            runtime.get(k) is True
            for k in ("processes_stopped", "outputs_complete", "resources_released")
        )
    ):
        return False
    usage = runtime.get("usage") or []
    if len(usage) != 1 or usage[0].get("raw_type") != "result":
        return False
    counts = usage[0].get("counts") or {}
    required = {
        "input_tokens",
        "output_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
    }
    return required <= counts.keys() and all(
        type(v) in (int, float) and v == 0 for v in counts.values()
    )


def _select_once(
    bench,
    root,
    iid,
    inputs,
    prompt,
    schema,
    parse_output,
    role,
    *,
    repair=False,
):
    from multi_agent.adapters.project_planner import _run_project_turn
    from multi_agent.core.planning import PlanningRequest
    from multi_agent.core.task_execution import task_execution_hash

    candidate = inputs["candidate"]
    ctx = root / "context"
    frozen_input = ctx / "planning-input.json"
    result = root / "selection.json"
    receipt = root / "author.json"
    attempt = root / ("repair-attempt.json" if repair else "attempt.json")
    retry = root / "auth-retry.json"
    if (frozen_input.exists() or result.exists()) and json.loads(
        frozen_input.read_bytes()
    ) != inputs:
        raise SelectionProviderFailure(
            "input_changed", receipt, "frozen selection inputs changed"
        )
    if result.exists():
        if receipt.exists() and json.loads(receipt.read_bytes())[
            "public_input_sha256"
        ] != file_hash(frozen_input):
            raise SelectionProviderFailure(
                "input_changed", receipt, "frozen selection inputs changed"
            )
        return parse_output(json.loads(result.read_bytes()))
    if attempt.exists() and not receipt.is_file():
        raise SelectionProviderFailure(
            "unconfirmed",
            receipt,
            "previous selection has no completed output; author was already requested",
        )

    def remaining():
        try:
            return bench.remaining()
        except ValueError as exc:
            raise SelectionProviderFailure("timeout", attempt, str(exc)) from exc

    # The two native transports, if needed, share one frozen selector and one budget.
    def request_hash(text):
        return task_execution_hash(
            [iid, inputs, FLAGSHIP, bench.job["codex_bin"], text, schema, role]
        )

    request = request_hash(prompt)
    if attempt.exists():
        state = json.loads(attempt.read_bytes())
        record = json.loads(receipt.read_bytes())
        if record["candidate"] != candidate or record[
            "public_input_sha256"
        ] != file_hash(frozen_input):
            raise SelectionProviderFailure(
                "input_changed", receipt, "frozen selection inputs changed"
            )
        if state.get("request_sha256", request) != request:
            # Read a terminal host rejection under its original prompt, keeping every
            # other request field fixed. This branch cannot start a new transport.
            if (
                record.get("prompt")
                and request_hash(record["prompt"]) == state["request_sha256"]
            ):
                _raise_selection_rejection(record["error"])
            raise SelectionProviderFailure(
                "input_changed", receipt, "frozen selection request changed"
            )
        design = None
    else:
        available = remaining()
        state = {
            "candidate": candidate,
            "integration_id": iid,
            "phase": "authoring",
            "request_sha256": request,
            "selector_deadline_epoch": time.time()
            + (available if repair else available / 2),
        }
        try:
            attempt.touch(mode=0o600, exist_ok=False)
        except FileExistsError as exc:
            raise SelectionProviderFailure(
                "unconfirmed", receipt, "author was already requested"
            ) from exc
        save(attempt, state)
        ctx.mkdir(mode=0o700, exist_ok=True)
        if not (ctx / "source").exists():
            export_source(bench.repo, candidate, ctx / "source", public_only=True)
        if not frozen_input.exists():
            save(frozen_input, inputs)
        record = None

    def turn(transport_attempt):
        seconds = state["selector_deadline_epoch"] - time.time()
        if seconds <= 0:
            raise SelectionProviderFailure(
                "timeout", attempt, "original selection budget expired"
            )
        design, error, runtime = asyncio.run(
            _run_project_turn(
                PlanningRequest(*FLAGSHIP),
                executable=bench.job["codex_bin"],
                timeout=min(remaining(), seconds),
                grace=2,
                cwd=ctx,
                log_dir=root / "logs",
                prompt=prompt,
                output_schema=schema,
                parse_output=parse_output,
                role=role,
            )
        )
        record = {
            "transport_attempt": transport_attempt,
            "role": FLAGSHIP,
            "prompt": prompt,
            "runtime": runtime,
            "error": error,
            "candidate": candidate,
            "public_input_sha256": file_hash(frozen_input),
        }
        save(receipt, record)
        if error is None and design is not None:
            save(result, design)
        return design, record

    if record is None:
        design, record = turn(1)
    if retry.exists() and record.get("transport_attempt", 1) == 1:
        raise SelectionProviderFailure(
            "unconfirmed",
            retry,
            "authentication recovery already claimed without a completed output",
        )
    if (
        not repair
        and state.get("request_sha256") == request
        and record.get("transport_attempt", 1) == 1
        and _confirmed_unbilled_auth_failure(record)
    ):
        try:
            retry.touch(mode=0o600, exist_ok=False)
        except FileExistsError as exc:
            raise SelectionProviderFailure(
                "unconfirmed", retry, "authentication recovery already claimed"
            ) from exc
        save(
            retry,
            {
                "request_sha256": request,
                "selector_deadline_epoch": state["selector_deadline_epoch"],
                "original_author": record,
            },
        )
        design, record = turn(2)
    if design is None or record["error"]:
        error = record["error"] or {}
        _raise_selection_rejection(error)
        raise SelectionProviderFailure(
            error.get("failure_category") or error.get("raw_type") or "unconfirmed",
            receipt,
        )
    return design


def author_stage(bench, entry, integrated, catalog, *, supplement=None, tag=None):
    iid = integrated["integration_id"]
    candidate = integrated["candidate"]["commit"]
    tag = (
        tag
        or hashlib.sha256(("first-acceptance:" + iid + candidate).encode()).hexdigest()[
            :32
        ]
    )
    root = bench.data / ("behavior-author-" + tag)
    root.mkdir(mode=0o700, exist_ok=True)
    inputs = {
        "problem": bench.job["problem_statement"],
        "candidate": candidate,
        "cards": [m["task_input"]["card"] for m in integrated["members"]],
        "criteria": catalog,
    }
    workflow = entry.get("stage_workflow")
    if workflow is not None:
        if workflow["stage_id"] != entry["stage_id"]:
            raise ValueError("public workflow belongs to a different stage")
        inputs["stage_workflow"] = workflow
    if supplement is not None:
        inputs["supplement"] = supplement
    elif entry.get("selection_rejection"):
        inputs["selection_rejection"] = entry["selection_rejection"]

    frozen_input = root / "context/planning-input.json"
    frozen = json.loads(frozen_input.read_bytes()) if frozen_input.exists() else {}
    if supplement is not None and (not frozen or "uncited_passages" in frozen):
        from workbench_acceptance import uncited_passages

        gaps = []
        for criterion in supplement.get("criteria", []):
            obligations = criterion.get("obligations") or []
            if obligations:
                passages = uncited_passages(
                    criterion["text"], [o["text"] for o in obligations]
                )
                if passages:
                    gaps.append(
                        {
                            "task_run_id": criterion["task_run_id"],
                            "ordinal": criterion["ordinal"],
                            "passages": passages,
                        }
                    )
        if gaps:
            inputs["uncited_passages"] = gaps
    if not frozen or "member_deliveries" in frozen:
        deliveries = [
            {
                "card": m["task_input"]["card"]["id"],
                "changed_paths": m["delivery"]["changed_paths"],
            }
            for m in integrated["members"]
            if "changed_paths" in (m.get("delivery") or {})
        ]
        if deliveries:
            inputs["member_deliveries"] = deliveries
        elif (
            "member_deliveries" in frozen
            and (root / "selection.json").is_file()
            and (root / "author.json").is_file()
        ):
            # A completed selection may be replayed from a compact signed integration.
            # _select_once verifies the original input digest before using this metadata.
            inputs["member_deliveries"] = frozen["member_deliveries"]
    if not frozen or "referenced_public_tests" in frozen:
        options = _referenced_public_tests(bench, candidate, catalog)
        if options:
            inputs["referenced_public_tests"] = options
    if frozen_input.exists():
        # An older selection retains its original bytes even after an interrupted preparation.
        if "stage_workflow" not in frozen:
            inputs.pop("stage_workflow", None)
        if supplement is not None and "targets" not in frozen.get("supplement", {}):
            inputs["supplement"] = {
                k: v for k, v in supplement.items() if k != "targets"
            }

    prompt = PROMPT
    prompt += (
        " To test an entire original public test file, set function to an empty string. "
        "For a named node, select its plain function or Class::method; a base function runs all its parameters. "
        "When a criterion requests the whole suite, individual nodes cover only their measured scope. "
        "referenced_public_tests lists usable frozen file declarations when present. A file reference by itself proves no criterion."
    )
    if "stage_workflow" in inputs:
        prompt += (
            " Use the frozen stage_workflow for public setup and verification steps "
            "relevant to the current card's criteria."
        )
    if supplement is not None:
        prompt += (
            " This is the single supplementary selection on the same candidate. Use the previous independent"
            " judgments and measured scopes in planning-input.json. Select only new publicly executable"
            " observations addressing the listed gaps. Preserve the original full criterion and oracle;"
            " if a gap needs a later stage or cannot be observed here, leave it unmapped."
            " Use supplement.targets to match each gap's card and ordinal to its output criterion key. "
            "Keep existing signed measurements and complete the missing clauses with new scenarios. "
            "uncited_passages, when present, lists original text missing from the prior registered obligations. "
            "Use the existing obligation quotes and measured sites to see what was checked. Cite a missing "
            "passage only if an observation exercises its condition; reviewer coverage alone cannot supply it. "
            "If that condition is itself a requirement, give it a separately observable outcome. "
            "Incidental fixture setup does not establish that obligation."
        )
    design = None
    rejection = None

    def select(value):
        nonlocal design, rejection
        try:
            design = validate(value)
        except FixtureSelectionRejected as exc:
            design = _public_subset(value, catalog, bench, candidate)
            if design is None:
                raise
            rejection = str(exc)
        # Store the author's original JSON. Re-entry repeats the same host validation.
        return value

    _select_once(
        bench,
        root,
        iid,
        inputs,
        prompt,
        SCHEMA,
        select,
        "independent public acceptance test selection",
    )
    if not design["observations"]:
        return None, design
    if supplement is not None:
        # Labels belong to this new program. Preserve the author's original design on disk.
        names = {
            r["id"]: "s-" + tag[:12] + "-" + str(i)
            for i, r in enumerate(design["observations"], 1)
        }
        design = {
            **design,
            "observations": [
                {**r, "id": names[r["id"]]} for r in design["observations"]
            ],
            "coverage": [
                {
                    **r,
                    "parts": [
                        {
                            **part,
                            "observations": [
                                names[name] for name in part["observations"]
                            ],
                        }
                        for part in r["parts"]
                    ],
                }
                for r in design["coverage"]
            ],
        }
    spec = materialize_probe(bench, entry, root, design, candidate=candidate)
    if rejection:
        design = {**design, "fixture_rejection": rejection}
    return spec, design


def _frozen_probe_inputs(launcher, fixture, declarations, runtime, current_observer):
    """Read the immutable four-file registration embedded by observer_launcher."""
    invalid = "frozen public probe launcher or inputs changed"
    if (
        launcher.is_symlink()
        or not launcher.is_file()
        or launcher.stat().st_size > 65536
    ):
        raise ValueError(invalid)
    contents = launcher.read_bytes().decode()
    _, marker, tail = contents.partition("\nfrozen=")
    if not marker:
        raise ValueError(invalid)
    try:
        sealed = ast.literal_eval(tail.partition("\n")[0])
    except (SyntaxError, ValueError) as exc:
        raise ValueError(invalid) from exc
    if (
        not isinstance(sealed, dict)
        or len(sealed) != 4
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in sealed.items())
        or list(sealed)[:3] != list(map(str, (fixture, declarations, runtime)))
    ):
        raise ValueError(invalid)
    runner = Path(next(reversed(sealed)))
    # Old receipts can refer to this very module directory before the software upgrade.
    # Keep the signed observer hash; the retired implementation is never newly executed.
    checked = (fixture, declarations, runtime)
    if runner != current_observer or sealed[str(runner)] not in RETIRED_OBSERVERS:
        checked = (*checked, runner)
    if (
        not runner.is_absolute()
        or runner.name != "acceptance_observer.py"
        or sealed[str(runner)] not in {file_hash(current_observer), *RETIRED_OBSERVERS}
        or contents != observer_launcher(sealed, runner)
        or any(
            p.is_symlink() or not p.is_file() or file_hash(p) != sealed[str(p)]
            for p in checked
        )
    ):
        raise ValueError(invalid)
    return sealed


def materialize_probe(bench, entry, root, design, *, candidate=None):
    """Create a new registration or read the original launcher and inputs unchanged."""
    fixture = root / "fixture.py"
    decl = root / "declarations.json"
    launcher = root / "run.py"
    runtime = root / "runtime.json"
    runner = Path(__file__).with_name("acceptance_observer.py").resolve()
    sealed = None
    if launcher.exists() or launcher.is_symlink():
        sealed = _frozen_probe_inputs(launcher, fixture, decl, runtime, runner)
    rows = design["observations"]
    # Preserve earlier signed registrations that used the literal author path.
    if candidate and (
        sealed is None
        or [r["file"] for r in json.loads(decl.read_bytes())]
        != [r["file"] for r in rows]
    ):
        rows = _candidate_source_paths(bench.repo, candidate, rows)
    declarations = []
    for original in rows:
        r = dict(original)
        if r["select"] == "pytest":
            import subprocess

            try:
                public_bytes = git(
                    bench.repo, "show", str(bench.job["baseline"]) + ":" + r["file"]
                )
            except subprocess.CalledProcessError:
                r["public_test_sha256"] = None
            else:
                r["public_test_sha256"] = hashlib.sha256(public_bytes).hexdigest()
        declarations.append(r)
    if sealed is not None:
        if (
            fixture.read_bytes() != design["python"].encode()
            or json.loads(decl.read_bytes()) != declarations
        ):
            raise ValueError("frozen public probe differs from selection")
    else:
        if any(p.exists() or p.is_symlink() for p in (fixture, decl, runtime)):
            raise ValueError("incomplete frozen public probe, missing launcher")
        fixture.write_text(design["python"])
        save(decl, declarations)
        freeze_public_runtime(bench, root)
        if any(r["select"] == "pytest" for r in declarations):
            from arena import SELECTED_REGRESSION, SELECTED_REGRESSION_SOURCE

            if bench.job["visible_command"][1:] == ["-ISB", SELECTED_REGRESSION]:
                wrapper = git(
                    bench.repo,
                    "show",
                    bench.job["baseline"] + ":" + SELECTED_REGRESSION,
                )
                if wrapper == SELECTED_REGRESSION_SOURCE.encode():
                    save(
                        runtime,
                        {
                            **json.loads(runtime.read_bytes()),
                            "clear_project_wide_pytest_addopts": True,
                        },
                    )
        sealed = {str(p): file_hash(p) for p in (fixture, decl, runtime, runner)}
        launcher.write_text(observer_launcher(sealed, runner))
    return {
        "stage_id": entry["stage_id"],
        "argv": [
            str(bench.job["python"]),
            str(launcher),
            "--program",
            str(fixture),
            "--declarations",
            str(decl),
            "--runtime",
            str(runtime),
        ],
        "sha256": file_hash(launcher),
        "files": sealed,
        "review_program": str(fixture),
    }


def _repair_selection(value, finding_ids):
    keys = {"python", "observations", "finding_observations", "control_observations"}
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(
            "expected a public fixture, declarations and finding/control associations"
        )
    design = validate(
        {
            "python": value["python"],
            "observations": value["observations"],
            "coverage": [],
        }
    )
    registered = {r["id"] for r in design["observations"]}
    if any(
        r["select"] == "pytest" and not r["function"] for r in design["observations"]
    ):
        raise ValueError(
            "targeted repair findings and controls require named observations"
        )
    mapping = value["finding_observations"]
    if not isinstance(mapping, dict) or set(mapping) != set(finding_ids):
        raise ValueError(
            "observation associations must identify exactly the current findings"
        )

    def registered_ids(ids):
        if not isinstance(ids, list) or not all(
            isinstance(i, str) and i in registered for i in ids
        ):
            raise ValueError(
                "finding and control observations must refer to registered observation IDs"
            )
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate observation association")
        return set(ids)

    targets = set()
    for ids in mapping.values():
        observations = registered_ids(ids)
        if not observations:
            raise ValueError(
                "each current finding needs a registered target observation"
            )
        targets.update(observations)
    controls = registered_ids(value["control_observations"])
    if targets & controls or (targets | controls) != registered:
        raise ValueError(
            "classify each observation as a finding target or a separate control"
        )
    return value


def measured_projection_feedback(probe, observed, candidate):
    """Identify reached targets whose projection alone blocked a controlled counterexample."""
    from multi_agent.cli.behavior_evidence import unverified_check
    from multi_agent.core.review_input import _measured_repair_row

    content = Path(observed["path"]).read_bytes()
    packet = json.loads(content)
    bindings = {
        "findings": probe["finding_observations"],
        "controls": probe["control_observations"],
    }
    if (
        hashlib.sha256(content).hexdigest() != observed["sha256"]
        or packet["candidate"] != candidate
        or observed["candidate"] != candidate
        or observed["probe_sha256"] != probe["sha256"]
        or packet["probe_sha256"] != probe["sha256"]
        or packet["probe_manifest_sha256"]
        != hashlib.sha256(json.dumps(probe, sort_keys=True).encode()).hexdigest()
        or packet["finding_source_sha256"] != probe["finding_source_sha256"]
        or packet["repair_obligations"] != bindings
    ):
        raise ValueError(
            "projection measurement differs from its registered candidate and finding"
        )
    rows = {r["name"]: r for r in packet["checks"]}
    controls = bindings["controls"]
    targets = {i for ids in bindings["findings"].values() for i in ids}
    if len(rows) != len(packet["checks"]) or rows.keys() != targets.union(controls):
        raise ValueError(
            "projection measurement does not account for the full registration"
        )
    measured = {i: r["passed"] for i, r in rows.items() if _measured_repair_row(r)}
    if not controls or not all(measured.get(i) is True for i in controls):
        return None

    errors = {}
    for ids in bindings["findings"].values():
        if any(measured.get(i) is False for i in ids):
            continue
        gaps = [rows[i] for i in ids if i not in measured]
        if not gaps:
            return None
        for row in gaps:
            site = row.get("observation", {})
            if (
                not unverified_check(row)
                or site.get("boundary") != "projection"
                or site.get("observations", 0) <= 0
            ):
                return None
            errors[row["name"]] = {
                "id": row["name"],
                "path": site["path"],
                "reason": row["reason"],
            }
    if errors:
        return {
            "candidate": candidate,
            "probe_sha256": probe["sha256"],
            "evidence_sha256": observed["sha256"],
            "targets": list(errors.values()),
        }
    return None


def _check_measured_revision(design, original, feedback):
    """Only the failed projections and their corresponding expectations may change."""
    allowed = {r["id"] for r in feedback["targets"]}
    prior = original["observations"]
    if {**design, "observations": prior} != original or len(
        design["observations"]
    ) != len(prior):
        raise ValueError(
            "a projection revision must retain the fixture and all target and control bindings"
        )
    for row, old in zip(design["observations"], prior, strict=True):
        expected = old
        if old["id"] in allowed:
            if row["path"] == old["path"]:
                raise ValueError("a failed projection needs a different public path")
            expected = {
                **old,
                "path": row["path"],
                "expected_json": row["expected_json"],
            }
        if row != expected:
            raise ValueError(
                "projection revision may only change a failed target's path and expected_json"
            )


def authored_repair_probe(bench, entry, failure, member, facts, *, measurement=None):
    """Register a single read-only selection against the current reviewed member and findings."""
    from multi_agent.core.review_input import repair_finding_hash

    finding_ids = [f["id"] for f in facts]
    if (
        not finding_ids
        or not all(isinstance(i, str) and i.strip() for i in finding_ids)
        or len(set(finding_ids)) != len(finding_ids)
    ):
        raise ValueError("repair selection needs distinct current finding IDs")
    iid = failure.integration_id
    rid = failure.review["round_id"]
    inputs = {
        "original_card": member["task_input"]["card"],
        "current_findings": facts,
        "candidate": failure.candidate,
        "stage_id": entry["stage_id"],
        "integration_id": iid,
        "round_id": rid,
    }
    workflow = entry.get("stage_workflow")
    if workflow is not None:
        if workflow["stage_id"] != entry["stage_id"]:
            raise ValueError("public workflow belongs to a different stage")
        inputs["stage_workflow"] = workflow
    tag = hashlib.sha256(("targeted-observer:" + iid + ":" + rid).encode()).hexdigest()[
        :32
    ]
    root = bench.data / ("behavior-author-" + tag)
    root.mkdir(mode=0o700, exist_ok=True)
    schema = obj(
        python=STR,
        observations=SCHEMA["properties"]["observations"],
        finding_observations=obj(**{fid: arr(STR) for fid in finding_ids}),
        control_observations=arr(STR),
    )
    prompt = (
        "Read planning-input.json and the public candidate under source/. Select a targeted public regression "
        "for each current finding within the frozen original card. Use the public contract and current "
        "stage workflow (when supplied) for setup and expected behavior. Do not implement a correction. "
        "Return zero-argument Python fixture actions that drive the real public API and declarations "
        "of candidate calls to observe. "
        + FIXTURE_SHAPE
        + OBSERVATION_SOURCE
        + "Put runtime setup inside actions. The host measures actual "
        "returns and exceptions on both candidates. Do not report results, inspect source at runtime, "
        "replace the target or intercept the observer. Use the candidate .py file, exact function "
        "qualname, action, select='first', 'last', 'all' or 'outcome', projection path "
        "(e.g. item:key, attr:name, index:0, or [] for the whole return), and expected_json fixed "
        "by the contract. For an outcome the expected JSON is {'returns':value} or {'raises':'ExceptionClass'}. "
        + EXCEPTION_PROJECTIONS
        + ARGUMENT_PROJECTIONS
        + PUBLIC_PROJECTIONS
        + OBSERVATION_BUDGET
        + "You can select an existing public pytest node using select='pytest', its original test file "
        "and node name after ::, action='', path=[] and expected_json encoding the string 'passed'. "
        "Assign a unique ID to each observation. For each current finding list only the observation IDs "
        "that would demonstrate its specific failure. Put observations of unaffected behavior in "
        "control_observations. A failing control cannot reproduce a finding. "
        "If selection_rejection is supplied, correct the unsupported projections in rejected_selection "
        "and preserve the frozen finding and its independent controls. If projection_feedback is "
        "present, only change the listed targets' paths and matching expected_json. Keep the fixture, "
        "all controls and other declarations intact. Derive the new expectation from the public contract."
    )
    rejected = root / "rejected-projections.json"

    def select(directory, frozen_inputs):
        def parse(value):
            try:
                design = _repair_selection(value, finding_ids)
                if "projection_feedback" in frozen_inputs:
                    _check_measured_revision(
                        design,
                        frozen_inputs["rejected_selection"],
                        frozen_inputs["projection_feedback"],
                    )
                return design
            except FixtureSelectionRejected as exc:
                if (
                    "selection_rejection" not in frozen_inputs
                    and str(exc).startswith(PROJECTION_REJECTION)
                    and not (directory / "selection.json").exists()
                    and not rejected.exists()
                ):
                    save(rejected, value)
                raise

        return _select_once(
            bench,
            directory,
            iid,
            frozen_inputs,
            prompt,
            schema,
            parse,
            "targeted public regression",
            repair=True,
        )

    def register(directory, design):
        return {
            **materialize_probe(
                bench, entry, directory, design, candidate=failure.candidate
            ),
            "finding_ids": finding_ids,
            "finding_source_sha256": {f["id"]: repair_finding_hash(f) for f in facts},
            "finding_observations": design["finding_observations"],
            "control_observations": design["control_observations"],
        }

    try:
        design = select(root, inputs)
    except FixtureSelectionRejected as exc:
        if not str(exc).startswith(PROJECTION_REJECTION):
            raise
        # Keep the original attempt and register any correction under its own receipt.
        original = root / "selection.json"
        draft = json.loads((original if original.exists() else rejected).read_bytes())
        revision = {
            **inputs,
            "selection_rejection": str(exc),
            "rejected_selection": draft,
        }
    else:
        probe = register(root, design)
        feedback = (
            measured_projection_feedback(probe, measurement, failure.candidate)
            if measurement is not None
            else None
        )
        if feedback is None:
            return probe
        revision = {
            **inputs,
            "selection_rejection": "Reached target observations failed during public projection.",
            "rejected_selection": design,
            "projection_feedback": feedback,
        }

    root = root / "projection-revision"
    root.mkdir(mode=0o700, exist_ok=True)
    return register(root, select(root, revision))
