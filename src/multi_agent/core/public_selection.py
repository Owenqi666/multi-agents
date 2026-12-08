"""The public behavior selection contract shared by stage and whole-task owners."""

import ast
import json
import re
from pathlib import PurePosixPath
from typing import Any, Never


def obj(**properties: Any) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def arr(items: Any) -> dict[str, Any]:
    return {"type": "array", "items": items}


MAX_OBSERVATIONS = 80
OBSERVATION_BUDGET = (
    f"Return at most {MAX_OBSERVATIONS} observations in total. Count the final list before submitting. "
    "Reuse one observation ID across obligations that check the same behavior. "
    "Prefer one original public test for cases it already exercises. Keep distinct targets and controls "
    "and leave unmeasured obligations unmapped. "
)
STR = {"type": "string"}
SCHEMA = obj(
    python=STR,
    observations=arr(
        obj(
            id=STR,
            action=STR,
            file=STR,
            function=STR,
            path=arr(STR),
            select=STR,
            expected_json=STR,
        )
    ),
    coverage=arr(
        obj(criterion=STR, extent=STR, parts=arr(obj(part=STR, observations=arr(STR))))
    ),
)

EXCEPTION_PROJECTIONS = (
    "With select='outcome', path=['exc:message'] compares str(exception) using "
    "{'raises':'ExceptionClass','message':'...'}. To compare a public attribute instead, "
    "use e.g. path=['exc:attr:message'] with {'raises':'ExceptionClass','attribute':value}. "
    "Both projections observe {'returns':true} when the call returns. "
)

ARGUMENT_PROJECTIONS = (
    "For an argument's final state use path=['post_arg:parameter', ...]. "
    "On normal return this observes the projected value; with select='outcome' expect "
    "{'returns':value} on return or {'raises':'ExceptionClass','after':value} on error. "
    "Select the public operation whose contract promises the final state, so its own cleanup has run. "
    "Use 'arg:parameter' for a successful state transition only; it yields {'before':value,'after':value}. "
)

PUBLIC_PROJECTIONS = (
    "Use only public identifier names in attr: and exc:attr: segments. "
    "To check state after a rejected operation, exercise the public API and observe a "
    "public property or a subsequent query on the affected object. Project its result "
    "to a JSON value on both success and failure. For an object-or-None lookup, "
    "an attribute fails on None and the whole object may not serialize. Use view:type "
    "for a type or absence check (None yields builtins.NoneType); retain a value check "
    "when the contract requires more than type. "
)

PROJECTION_REJECTION = "invalid candidate observation site: projection"


class FixtureSelectionRejected(ValueError):
    """A completed public selection was rejected by the host validator."""


def _short_name(name: str) -> str:
    return repr(name[:48] + ("…" if len(name) > 48 else ""))


def _reject_fixture_statement(node: ast.stmt, bound: set[str]) -> Never:
    if isinstance(node, ast.Assign):
        hint = "Module assignments must define fresh input data. Use one new simple name and literal data, or perform ordinary runtime setup inside a zero-argument fixture action."
        if len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
            reason = "the assignment target must be a single simple name"
        elif node.targets[0].id in bound:
            reason = f"target {_short_name(node.targets[0].id)} is already bound"
        elif node.targets[0].id.startswith("__"):
            reason = f"target {_short_name(node.targets[0].id)} begins with '__'"
        elif isinstance(node.value, ast.Call):
            fn = node.value.func
            label = (
                _short_name(fn.id)
                if isinstance(fn, ast.Name)
                else _short_name(fn.attr)
                if isinstance(fn, ast.Attribute)
                else type(fn).__name__
            )
            reason = f"initializer Call to {label} with these arguments is outside the admitted static-data forms"
        else:
            reason = f"the right-hand {type(node.value).__name__} is not admitted static input data"
    else:
        reason = (
            f"class {_short_name(node.name)} is unsupported at module scope"
            if isinstance(node, ast.ClassDef)
            else "this statement is unsupported at module scope"
        )
        hint = "Use module-level imports, plain function definitions or fresh input data. You can define local classes or perform ordinary setup inside a zero-argument fixture action."
    raise FixtureSelectionRejected(
        f"fixture line {node.lineno} ({type(node).__name__}): {reason}. {hint}"
    )


def _check_fixture_references(statement: ast.stmt) -> None:
    forbidden = {
        "eval",
        "exec",
        "compile",
        "__import__",
        "settrace",
        "setprofile",
        "setattr",
        "patch",
        "mock",
        "CodeType",
        "FunctionType",
        "__code__",
    }
    references = (
        n for n in ast.walk(statement) if isinstance(n, (ast.Name, ast.Attribute))
    )
    for node in sorted(references, key=lambda n: (n.lineno, n.col_offset)):
        name = node.attr if isinstance(node, ast.Attribute) else node.id
        if name in forbidden:
            raise FixtureSelectionRejected(
                f"fixture line {node.lineno} ({type(node).__name__} in top-level {type(statement).__name__}): "
                f"fixture may not replace or manufacture candidate observations using {_short_name(name)}. "
                "Call the unmodified public API and let the host observe its output."
            )


def check_fixture_definitions(tree: ast.Module) -> None:
    """Allow inert data and local encoders to initialize before tracing public calls."""
    names: set[str] = set()
    factories: set[str] = set()
    encoders: dict[str, set[str]] = {}
    codec_functions = {
        "zlib": {"compress"},
        "gzip": {"compress"},
        "bz2": {"compress"},
        "base64": {"b64encode", "b64decode"},
        "json": {"dumps", "loads"},
    }
    scalar_methods = {"encode", "decode", "join", "strip", "lstrip", "rstrip"}

    def data_expr(expr: ast.AST | None, available: set[str]) -> bool:
        if isinstance(expr, ast.Name):
            return expr.id in available
        if isinstance(expr, ast.Call):
            fn = expr.func
            if isinstance(fn, ast.Name):
                allowed = fn.id in factories
            elif isinstance(fn, ast.Attribute):
                allowed = isinstance(fn.value, ast.Name) and fn.attr in encoders.get(
                    fn.value.id, ()
                )
                allowed = (
                    allowed
                    or fn.attr in scalar_methods
                    and data_expr(fn.value, available)
                )
            else:
                return False
            return (
                allowed
                and all(data_expr(v, available) for v in expr.args)
                and all(
                    kw.arg is not None and data_expr(kw.value, available)
                    for kw in expr.keywords
                )
            )
        if not isinstance(
            expr,
            (
                ast.Constant,
                ast.List,
                ast.Tuple,
                ast.Set,
                ast.Dict,
                ast.BinOp,
                ast.UnaryOp,
            ),
        ):
            return False
        return all(
            data_expr(child, available)
            for child in ast.iter_child_nodes(expr)
            if isinstance(child, ast.expr)
        )

    def data_factory(fn: ast.FunctionDef) -> bool:
        if fn.decorator_list or fn.args.vararg or fn.args.kwarg:
            return False
        available = names | {
            a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)
        }
        for stmt in fn.body[:-1]:
            if not (
                isinstance(stmt, ast.Assign)
                and len(stmt.targets) == 1
                and isinstance(stmt.targets[0], ast.Name)
                and data_expr(stmt.value, available)
            ):
                return False
            available.add(stmt.targets[0].id)
        end = fn.body[-1]
        return isinstance(end, ast.Return) and data_expr(end.value, available)

    bound = set()
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                name = alias.asname or alias.name.split(".")[0]
                bound.add(name)
                factories.discard(name)
                names.discard(name)
                encoders.pop(name, None)
                if isinstance(node, ast.Import) and alias.name in codec_functions:
                    encoders[name] = codec_functions[alias.name]
        elif isinstance(node, ast.FunctionDef):
            bound.add(node.name)
            factories.discard(node.name)
            names.discard(node.name)
            encoders.pop(node.name, None)
            if data_factory(node):
                factories.add(node.name)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id not in bound
            and not node.targets[0].id.startswith("__")
            and data_expr(node.value, names)
        ):
            names.add(node.targets[0].id)
            bound.add(node.targets[0].id)
        else:
            _reject_fixture_statement(node, bound)
        _check_fixture_references(node)


def _check_projection(name: str, path: list[str], selection: str) -> None:
    def public_attribute(key: str) -> bool:
        return key.isidentifier() and not key.startswith("_")

    for position, token in enumerate(path):
        if isinstance(token, str):
            operation, separator, key = token.partition(":")
            if separator and (
                operation == "item"
                or (operation == "attr" and public_attribute(key))
                or (
                    operation in {"arg", "post_arg"}
                    and position == 0
                    and key.isidentifier()
                )
                or (operation == "index" and re.fullmatch(r"-?\d+", key))
                or (operation == "view" and key in {"len", "text", "type", "callable"})
                or (
                    operation == "exc"
                    and len(path) == 1
                    and selection == "outcome"
                    and (
                        key == "message"
                        or (
                            key.startswith("attr:")
                            and public_attribute(key.removeprefix("attr:"))
                        )
                    )
                )
            ):
                continue
        label = _short_name(token) if isinstance(token, str) else type(token).__name__
        raise FixtureSelectionRejected(
            f"{PROJECTION_REJECTION} {label} at path[{position}] of {_short_name(name)}. "
            + PUBLIC_PROJECTIONS.rstrip()
        )


def _fixture_functions(code: str) -> set[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError as error:
        raise FixtureSelectionRejected(
            f"fixture line {error.lineno or 1} (SyntaxError): invalid Python syntax. "
            "Provide valid Python with a plain fixture action definition."
        ) from None
    check_fixture_definitions(tree)
    return {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}


def validate(design: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(design, dict) or set(design) != set(SCHEMA["properties"]):
        raise ValueError("invalid acceptance selection")
    observations = design["observations"]
    if not isinstance(observations, list):
        raise ValueError("invalid acceptance observation list")  # noqa: TRY004 - the native selection validator expects ValueError.
    limit_error = (
        f"Received {len(observations)} observations. The maximum is {MAX_OBSERVATIONS}."
        if len(observations) > MAX_OBSERVATIONS
        else None
    )
    code = design["python"]
    if (
        not isinstance(code, str)
        or len(code.encode()) > 24000
        or len(json.dumps(design).encode()) > 90000
    ):
        raise ValueError(
            "acceptance selection exceeds its bound"
            + (f". {limit_error}" if limit_error else "")
        )
    try:
        functions = _fixture_functions(code)
    except FixtureSelectionRejected as exc:
        if limit_error:
            raise FixtureSelectionRejected(f"{limit_error} {exc}") from None
        raise
    if limit_error:
        raise FixtureSelectionRejected(limit_error)
    ids = set()
    for r in observations:
        if set(r) != set(SCHEMA["properties"]["observations"]["items"]["properties"]):
            raise ValueError("invalid observation declaration")
        name = r["id"]
        src = PurePosixPath(r["file"])
        pytest_node = r["select"] == "pytest"
        if pytest_node and (
            (
                r["function"] != ""
                and not re.fullmatch(
                    r"[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)?",
                    r["function"],
                )
            )
            or str(src) != r["file"]
            or not r["file"].isprintable()
            or "::" in r["file"]
            or bool({".git", ".multi-agent"}.intersection(src.parts))
            or json.loads(r["expected_json"]) != "passed"
            or r["path"]
            or r["action"] != ""
        ):
            raise ValueError("invalid public test node")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[-\w.:]{1,96}", name)
            or name in ids
            or (not pytest_node and r["action"] not in functions)
            or src.is_absolute()
            or ".." in src.parts
            or src.suffix != ".py"
            or (not pytest_node and not re.fullmatch(r"[\w.]+", r["function"]))
            or r["select"] not in {"first", "last", "all", "outcome", "pytest"}
            or not isinstance(r["path"], list)
            or len(r["path"]) > 12
        ):
            raise ValueError("invalid candidate observation site")
        _check_projection(name, r["path"], r["select"])
        expected = json.loads(r["expected_json"])
        json.dumps(expected, allow_nan=False)
        ids.add(name)
    if not isinstance(design["coverage"], list):
        raise ValueError("invalid criterion mapping")  # noqa: TRY004 - preserve the frozen validation contract.
    return design
