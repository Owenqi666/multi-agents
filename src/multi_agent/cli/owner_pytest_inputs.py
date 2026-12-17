"""Recognize narrow, reproducible roles from the pinned pytest modules."""

from __future__ import annotations

import ast
import hashlib
import sys
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from multi_agent.core.workspaces import WorkspaceFile


@dataclass(frozen=True)
class PythonInputs:
    dependencies: frozenset[str]
    implementations: frozenset[str]
    references: frozenset[str]
    called: frozenset[str]
    fixed: frozenset[tuple[str, str]] = frozenset()
    automatic: frozenset[tuple[str, str]] = frozenset()

    def with_fixtures(self, configs: PythonInputs) -> PythonInputs:
        # A standalone literal assertion need not name an autouse fixture.
        return replace(
            self,
            automatic=frozenset(
                (path, name)
                for path, name in configs.automatic
                if path in self.implementations
                and (
                    {"test", "tests"} & set(Path(path).parts)
                    or Path(path).stem in {"oracle", "expected", "reference"}
                )
            ),
        )

    def shared_files(self) -> set[str]:
        return {path for path, _ in self.automatic}

    def input_identity(self, file: str, data: bytes, oid: str) -> str:
        """Keep reference bytes distinct from a directly exercised return value."""
        active = {name for path, name in self.automatic if path == file}
        if not active or "*" in active:
            return oid
        measured = {name for path, name in self.fixed if path == file} - active
        return self.return_identity(data, oid, measured, active)

    @staticmethod
    def return_identity(
        data: bytes,
        oid: str,
        measured: set[str],
        active: set[str],
        *,
        independent: bool = False,
    ) -> str:
        try:
            tree = ast.parse(data.decode("utf-8"))
        except (SyntaxError, ValueError, RecursionError):
            return oid
        # A second use in the module can supply a fixture too. In that
        # case, and for more complex implementations, retain the full input.
        measured = measured.difference(
            n.id for n in ast.walk(tree) if isinstance(n, ast.Name)
        )
        lines = data.splitlines(keepends=True)
        changed = False
        for func in tree.body:
            if (
                not isinstance(func, ast.FunctionDef)
                or func.name not in measured
                or (func.decorator_list and f"{func.name}.cache_clear" not in active)
                or len(func.body) != 1 + (ast.get_docstring(func) is not None)
                or not isinstance(func.body[-1], ast.Return)
            ):
                continue
            value = func.body[-1].value
            if value and value.lineno == value.end_lineno and value.end_col_offset:
                i = value.lineno - 1
                lines[i] = (
                    lines[i][: value.col_offset]
                    + b"\x00"
                    + lines[i][value.end_col_offset :]
                )
                changed = True
        # Only the independent call check rules out introspection and setup.
        # Without defaults or annotations, moving an ordinary function does
        # not change what the other functions bind. Keep stored keys ordered.
        if independent and changed:
            functions = [n for n in tree.body if isinstance(n, ast.FunctionDef)]
            if len(functions) == len(tree.body) and all(
                not f.args.defaults
                and not f.args.kwonlyargs
                and not any(
                    a.annotation for a in ast.walk(f.args) if isinstance(a, ast.arg)
                )
                for f in functions
            ):
                lines = sorted(
                    b"".join(lines[f.lineno - 1 : f.end_lineno]) for f in functions
                )
        # This key is only for role comparison. Never execute rewritten source.
        return (
            "inputs:" + hashlib.sha256(b"".join(lines)).hexdigest() if changed else oid
        )


def _automatic_names(
    trees: Mapping[str, ast.Module],
    *,
    include_modules: bool = False,
) -> dict[tuple[str, str], set[str]]:
    """Resolve fixture parameters across conftests, Python names within a file."""
    local: dict[tuple[str, str], list[ast.stmt]] = defaultdict(list)
    fixtures: dict[str, list[tuple[str, ast.stmt]]] = defaultdict(list)
    pending: list[tuple[str, ast.stmt]] = []
    for file, tree in trees.items():
        if Path(file).name != "conftest.py":
            if include_modules:
                # The selected test can also name an explicit fixture by parameter.
                pending.extend((file, node) for node in tree.body)
            continue
        for node in tree.body:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in ast.walk(node):
                    if isinstance(target, ast.Name) and isinstance(
                        target.ctx, ast.Store
                    ):
                        local[file, target.id].append(node)
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            local[file, node.name].append(node)
            name = node.name
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call):
                    continue
                for option in decorator.keywords:
                    value = option.value
                    literal = value.value if isinstance(value, ast.Constant) else True
                    if option.arg == "autouse" and literal:
                        pending.append((file, node))
                    if option.arg == "name" and isinstance(literal, str):
                        name = literal
            fixtures[name].append((file, node))

    seen: set[ast.stmt] = set()
    used: dict[tuple[str, str], set[str]] = defaultdict(set)
    while pending:
        file, node = pending.pop()
        if node in seen:
            continue
        seen.add(node)
        # A standalone cache reset consumes no value from the measured function.
        nodes = list(ast.walk(node))
        resets = {
            n.value.func
            for n in nodes
            if isinstance(n, ast.Expr)
            and isinstance(n.value, ast.Call)
            and isinstance(n.value.func, ast.Attribute)
            and n.value.func.attr == "cache_clear"
            and not n.value.args
            and not n.value.keywords
        }
        members = {n.value: n for n in nodes if isinstance(n, ast.Attribute)}
        for ref in nodes:
            if isinstance(ref, ast.arg):
                pending.extend(fixtures.get(ref.arg, ()))
                used[file, ref.arg].add("*")
            if isinstance(ref, ast.Name) and isinstance(ref.ctx, ast.Load):
                pending.extend((file, item) for item in local.get((file, ref.id), ()))
                member = members.get(ref)
                if include_modules and member:
                    # A dotted import binds just its first component in Python.
                    base = ref.id
                    while member:
                        used[file, base].add(member.attr)
                        base += "." + member.attr
                        member = members.get(member)
                    continue
                if member and (member.attr != "cache_clear" or member in resets):
                    used[file, ref.id].add(member.attr)
                else:
                    used[file, ref.id].add("*")
    return used


def changed_definitions(left: bytes, right: bytes) -> set[str] | None:
    """Include local dependencies of a changed export on either side of a control."""
    dependents: dict[str, set[str]] = defaultdict(set)

    def definitions(data: bytes) -> tuple[dict[str, list[str]], list[str]]:
        result: dict[str, list[str]] = defaultdict(list)
        order = []
        for node in ast.parse(data).body:
            body = ast.dump(node)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                bound = {node.name}
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                bound = {
                    n.id
                    for n in ast.walk(node)
                    if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
                }
            elif isinstance(node, (ast.ImportFrom, ast.Import)):
                bound = {
                    alias.asname or alias.name.split(".")[0] for alias in node.names
                }
            else:
                bound = set()
            # Unknown statements can modify more than one binding. Compare
            # them in execution order instead of guessing which exports change.
            if not bound or "*" in bound:
                order.append(body)
                continue
            order.extend(sorted(bound))
            for name in bound:
                result[name].append(body)
            for ref in ast.walk(node):
                if isinstance(ref, ast.Name) and isinstance(ref.ctx, ast.Load):
                    dependents[ref.id].update(bound)
        return result, order

    try:
        (old, before), (new, after) = definitions(left), definitions(right)
    except (SyntaxError, ValueError, RecursionError):
        return None
    # Moving a read past an assignment changes its value even when the
    # definitions of each individual name are byte-for-byte identical.
    added_or_removed = old.keys() ^ new.keys()
    if [k for k in before if k not in added_or_removed] != [
        k for k in after if k not in added_or_removed
    ]:
        return None
    changed = {k for k in old.keys() | new.keys() if old.get(k) != new.get(k)}
    pending = list(changed)
    while pending:
        for name in dependents[pending.pop()] - changed:
            changed.add(name)
            pending.append(name)
    return changed


def same_python_code(left: bytes, right: bytes, measured: set[str]) -> bool:
    """Check a control for implementation drift, without persisting AST dumps."""
    if left == right:
        return True

    def program(data: bytes) -> str:
        tree = ast.parse(data)
        # For a direct measurement only, the function names are explicit.
        # Other, independent fixture bodies may legitimately change. Keep
        # module state, signatures, decorators and all local dependencies.
        functions = [node for node in tree.body if isinstance(node, ast.FunctionDef)]
        if measured and measured <= {fn.name for fn in functions}:
            used = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            used.update(
                node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            )
            for fn in functions:
                if not fn.decorator_list and fn.name not in used | measured:
                    fn.body = []
        return ast.dump(tree)

    try:
        return program(left) == program(right)
    except (SyntaxError, ValueError, RecursionError):
        return False


def _plain(fn: ast.FunctionDef) -> bool:
    return not (
        fn.decorator_list
        or fn.returns
        or fn.type_params
        or any(isinstance(n, ast.arg) for n in ast.walk(fn.args))
    )


def _static_reference(data: bytes) -> tuple[str, int] | None:
    """Only an isolated, zero-argument function returning a fixed integer."""
    try:
        match ast.parse(data).body:
            case [ast.FunctionDef(body=[ast.Return(value=value)]) as fn] if _plain(fn):
                match value:
                    case ast.Constant(n) if type(n) is int:
                        return fn.name, n
                    case ast.BinOp(
                        ast.Constant(a), ast.Add() | ast.Sub() as op, ast.Constant(b)
                    ) if type(a) is int and type(b) is int:
                        return fn.name, a + b if isinstance(op, ast.Add) else a - b
    except (SyntaxError, ValueError, RecursionError):
        pass
    return None


def _fixed_data_assertion(
    test: ast.Module,
    selected: str,
    source: tuple[str, str],
    reference: tuple[str, str],
    equivalent: bool,
) -> bool:
    """Only direct imports, plain tests and one comparison with the subject."""
    subject, key = source
    module, function = reference
    if len({function, key, "pytest"}) != 3:
        return False
    allowed = {(1, module, function), (0, subject, key)}
    selected_body = []
    for node in test.body:
        match node:
            case ast.Import(names=[ast.alias(name="pytest", asname=None)]):
                continue
            case ast.ImportFrom(names=[alias]) if node.module and not alias.asname:
                binding = node.level, node.module, alias.name
                if binding not in allowed:
                    return False
                allowed.remove(binding)
            case ast.FunctionDef(name=name) if (
                name.startswith("test") and name not in (key, function) and _plain(node)
            ):
                if name == selected:
                    selected_body.extend(node.body)
            case _:
                return False
    match selected_body:
        case [ast.Assert(test=ast.Compare() as expr, msg=None)] if not allowed:
            measured = False
            for item in (expr.left, *expr.comparators):
                match item:
                    case ast.Name(id=n) if n == key:
                        measured = True
                    case ast.Call(func=ast.Name(id=n), args=[], keywords=[]) if (
                        equivalent and n == function
                    ):
                        continue
                    case _ if not _literal(item):
                        return False
            return measured
    return False


def _literal_subject(
    test: ast.Module, files: tuple[WorkspaceFile, ...], selected: str
) -> tuple[str, str] | None:
    """Reject executable project code, including indirectly loaded plugins."""
    names = {
        n.module
        for n in test.body
        if isinstance(n, ast.ImportFrom) and not n.level and n.module
    }
    subject = None
    for item in files:
        if item.path == selected or not item.path.endswith(".py"):
            continue
        if item.mode == "120000":
            return None
        p = Path(item.path)
        name = p.parent.name if p.name == "__init__.py" else p.stem
        match ast.parse(item.content).body:
            case [] if name not in names:
                continue
            case [ast.Assign(targets=[ast.Name(id=key)], value=ast.Constant())]:
                if name in names:
                    if subject is not None or "/" in item.path:
                        return None
                    subject = name, key
            case _:
                return None
    return subject


def isolated_reference(
    path: str,
    node: str,
    modules: Mapping[str, bytes],
    retained: tuple[WorkspaceFile, ...],
    context: Mapping[str, WorkspaceFile],
    frozen: Mapping[str, WorkspaceFile],
) -> bool:
    """Prove that restoring a fixed reference leaves a literal subject intact.

    A sibling test can use a different answer. The selected comparison
    must ignore it or use an equivalent value, and both runs must pass.
    """
    file, _, case = node.partition("::")
    if (
        path not in context
        or path not in frozen
        or Path(path).parent != Path(file).parent
    ):
        return False
    before = _static_reference(frozen[path].content)
    after = _static_reference(context[path].content)
    if not before or not after or before[0] != after[0]:
        return False
    try:
        test = ast.parse(modules[file])
        subject = _literal_subject(test, retained, file)
        if not subject or not _fixed_data_assertion(
            test, case, subject, (Path(path).stem, before[0]), before == after
        ):
            return False
        # No executable setup in either context. With an equivalent answer
        # the delivery may also contain unrelated, unselected test functions.
        for scope in (context, frozen):
            for name, entry in scope.items():
                if name == path or (
                    Path(name).name == "__init__.py" and not entry.content.strip()
                ):
                    continue
                if (
                    before != after
                    or name in frozen
                    or not Path(name).match("test_*.py")
                ):
                    return False
                if not all(
                    isinstance(f, ast.FunctionDef)
                    and f.name.startswith("test")
                    and _plain(f)
                    for f in ast.parse(entry.content).body
                ):
                    return False
    except (SyntaxError, ValueError, RecursionError):
        return False
    return True


def _literal(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) or (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, (ast.USub, ast.UAdd))
        and isinstance(node.operand, ast.Constant)
        and isinstance(node.operand.value, (int, float, complex))
    )


def _fixed_calls(tree: ast.Module, references: set[str] | None = None) -> set[ast.Name]:
    """Only standalone fixed checks. An unrelated test cannot exempt a fixture."""
    calls = set()
    for func in tree.body[1 if ast.get_docstring(tree) is not None else 0 :]:
        if isinstance(func, (ast.Import, ast.ImportFrom)):
            continue
        if (
            not isinstance(func, ast.FunctionDef)
            or not func.name.startswith("test")
            or func.decorator_list
            or any(isinstance(n, ast.arg) for n in ast.walk(func.args))
            or len(func.body) != (2 if ast.get_docstring(func) is not None else 1)
            or not isinstance(func.body[-1], ast.Assert)
        ):
            return set()
        expr = func.body[-1].test
        if (
            not isinstance(expr, ast.Compare)
            or len(expr.ops) != 1
            or not isinstance(expr.ops[0], ast.Eq)
        ):
            return set()
        left, right = expr.left, expr.comparators[0]
        if references is not None:
            # The input side must be a direct, independently-bound call.
            if (
                isinstance(left, ast.Call)
                and isinstance(left.func, ast.Name)
                and left.func.id in references
            ):
                left, right = right, left
            if not (
                isinstance(right, ast.Call)
                and isinstance(right.func, ast.Name)
                and right.func.id in references
                and not right.keywords
                and all(_literal(a) for a in right.args)
                and isinstance(left, ast.Call)
                and isinstance(left.func, ast.Name)
                and left.func.id not in references
            ):
                return set()
        call, expected = (left, right) if isinstance(left, ast.Call) else (right, left)
        if (
            (references is None and not _literal(expected))
            or not isinstance(call, ast.Call)
            or not isinstance(call.func, ast.Name)
            or call.keywords
            or not all(_literal(arg) for arg in call.args)
        ):
            return set()
        calls.add(call.func)
    return calls


_EXPRESSION = (
    ast.Return,
    ast.Name,
    ast.Load,
    ast.Constant,
    ast.Compare,
    ast.cmpop,
    ast.IfExp,
    ast.BinOp,
    ast.operator,
    ast.UnaryOp,
    ast.unaryop,
)


def simple_calculations(source: bytes) -> bool:
    """Only return expressions in parameters and constants, without setup or calls."""
    try:
        functions = ast.parse(source).body
    except (SyntaxError, ValueError, RecursionError):
        return False
    for fn in functions:
        if (
            not isinstance(fn, ast.FunctionDef)
            or fn.decorator_list
            or fn.type_params
            or fn.returns
            or fn.args.defaults
            or fn.args.kwonlyargs
            or fn.args.vararg
            or fn.args.kwarg
            or len(fn.body) != 1
            or not isinstance(fn.body[0], ast.Return)
        ):
            return False
        args = fn.args.posonlyargs + fn.args.args
        names = {a.arg for a in args if not a.annotation}
        if len(args) != len(names):
            return False
        for node in ast.walk(fn.body[0]):
            if not isinstance(node, _EXPRESSION):
                return False
            if isinstance(node, ast.Name) and node.id not in names:
                return False
    return bool(functions)


def independent_calls(
    files: tuple[WorkspaceFile, ...],
    modules: Mapping[str, bytes],
    frozen: Mapping[str, WorkspaceFile],
) -> bool:
    """Prove an ordinary call graph, without dynamic lookup or module setup.

    The pinned assertions compare application calls with independent reference
    calls. Neither version of a reference may reach back into the application.
    """
    available = {f.path: f for f in files}
    if not modules.keys() <= available.keys():
        return False
    # Only ordinary imports can be followed below. Pytest configuration,
    # package setup and conftests can independently load arbitrary providers.
    pending = set(modules)
    for entry in (*files, *frozen.values()):
        path = Path(entry.path)
        if entry.mode == "120000" or path.name in {
            "conftest.py",
            "sitecustomize.py",
            "usercustomize.py",
            "pytest.ini",
            ".pytest.ini",
            "pytest.toml",
            ".pytest.toml",
            "setup.cfg",
            "tox.ini",
            "pyproject.toml",
        }:
            return False
        if path.name == "__init__.py" and entry.content.strip():
            return False

    seen: set[str] = set()

    def dependencies() -> Iterator[WorkspaceFile]:
        while pending:
            name = pending.pop()
            if name in seen:
                continue
            seen.add(name)
            yield available[name]
            if name in frozen and frozen[name].oid != available[name].oid:
                yield frozen[name]

    allowed = _EXPRESSION + (
        ast.FunctionDef,
        ast.arguments,
        ast.arg,
        ast.Assert,
        ast.Call,
    )
    try:
        for entry in dependencies():
            path = Path(entry.path)
            source = modules.get(entry.path, entry.content)
            if b"coding" in source or b"\r" in source:
                return False
            tree = ast.parse(source)
            imports: set[str] = set()
            references: set[str] = set()
            constants: set[str] = set()
            functions = []
            for item in tree.body:
                if isinstance(item, ast.FunctionDef):
                    functions.append(item)
                    continue
                if (
                    isinstance(item, ast.Assign)
                    and len(item.targets) == 1
                    and isinstance(item.targets[0], ast.Name)
                    and _literal(item.value)
                ):
                    constants.add(item.targets[0].id)
                    continue
                if (
                    not isinstance(item, ast.ImportFrom)
                    or not item.module
                    or item.level > 1
                ):
                    return False
                base = path.parent if item.level else Path()
                name = str(base / (item.module.replace(".", "/") + ".py"))
                if (
                    name not in available
                    or Path(name).match("test_*.py")
                    or Path(name).parts[0].removesuffix(".py")
                    in sys.stdlib_module_names
                ):
                    return False
                pending.add(name)
                bindings = {a.asname or a.name for a in item.names}
                if "*" in bindings or bindings & imports:
                    return False
                imports.update(bindings)
                if name in frozen:
                    references.update(bindings)
                elif entry.path in frozen and not path.match("test_*.py"):
                    return False
            if entry.path in modules:
                calls = _fixed_calls(tree, references)
                if not calls or not all(f.id in imports - references for f in calls):
                    return False
            local = {fn.name for fn in functions}
            if (
                local & imports
                or (local | imports) & constants
                or len(local) != len(functions)
            ):
                return False
            for fn in functions:
                if fn.decorator_list or fn.returns or fn.type_params:
                    return False
                args = {a.arg for a in ast.walk(fn.args) if isinstance(a, ast.arg)}
                for node in ast.walk(fn):
                    if not isinstance(node, allowed):
                        return False
                    if isinstance(node, ast.Call) and (
                        not isinstance(node.func, ast.Name)
                        or node.func.id not in (imports | local) - args
                    ):
                        return False
                    if (
                        isinstance(node, ast.Name)
                        and node.id not in imports | local | args | constants
                    ):
                        return False
    except (SyntaxError, ValueError, RecursionError):
        return False
    return True


def _calls(nodes: list[ast.AST]) -> set[str]:
    """An imported data value alone does not identify a measured implementation."""
    names = set()
    for node in nodes:
        if isinstance(node, ast.Call):
            function = node.func
            while isinstance(function, ast.Attribute):
                function = function.value
            if isinstance(function, ast.Name):
                names.add(function.id)
    return names


def python_inputs(
    modules: Mapping[str, bytes],
    *,
    packages: set[str] | None = None,
    consumed_exports: frozenset[tuple[str, str]] | None = None,
    selected: tuple[str, ...] = (),
) -> PythonInputs:
    """Resolve direct repository imports without evaluating code.

    By default follow automatic fixtures only. During a control, also
    trace module uses, including names imported again by their callers.
    """
    include_modules = consumed_exports is not None
    dependencies: set[str] = set()
    called: set[str] = set()
    other_uses: set[str] = set()
    automatic: set[tuple[str, str]] = set()
    direct: set[tuple[str, str]] = set()
    trees = {}
    for file, data in modules.items():
        try:
            tree = ast.parse(data)
            targets = {
                n.partition("::")[2] for n in selected if n.partition("::")[0] == file
            }
            if targets and all(name.isidentifier() for name in targets):
                # Only skip plain sibling tests. Keep module-level work, setup,
                # decorated functions, and any sibling used as a helper.
                used = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
                for sibling in tree.body:
                    if (
                        isinstance(sibling, ast.FunctionDef)
                        and sibling.name.startswith("test")
                        and sibling.name not in targets | used
                        and _plain(sibling)
                    ):
                        sibling.body = []
            trees[file] = tree
        except (SyntaxError, ValueError, RecursionError):
            # Collection errors remain the responsibility of the test runner.
            continue
    active = (
        _automatic_names(trees, include_modules=include_modules)
        if packages is not None
        else {}
    )
    if consumed_exports is not None:
        for path, export in consumed_exports:
            name, _, member = export.partition(".")
            active.setdefault((path, name), set()).add(member or "*")
        # A fixture can call a function defined in the same conftest.
        automatic.update(
            (path, name) for path, name in active if Path(path).name == "conftest.py"
        )
    for file, tree in trees.items():
        fixed = _fixed_calls(tree) if len(modules) == 1 else set()
        nodes = list(ast.walk(tree))
        calls = _calls(nodes)
        if include_modules and any(
            isinstance(n, ast.Name)
            and n.id in {"__import__", "import_module"}
            or isinstance(n, ast.Attribute)
            and n.attr == "import_module"
            or isinstance(n, ast.ImportFrom)
            and n.module == "importlib"
            and any(a.name in {"import_module", "*"} for a in n.names)
            for n in nodes
        ):
            # A computed import can address any changed module in a control.
            automatic.add(("*", "*"))
        imports: dict[str, list[tuple[str, ...]]] = defaultdict(list)
        uses: dict[str, set[ast.Name]] = defaultdict(set)
        roots: tuple[Path, ...] = (Path(), Path("src"))
        if packages is not None:
            # Pytest prepends the directory above the contiguous package.
            # For a standalone test or conftest this is its own directory.
            for parent in Path(file).parents:
                if str(parent / "__init__.py") not in packages:
                    if parent not in roots:
                        roots = (*roots, parent)
                    break
        for node in nodes:
            if isinstance(node, ast.Name):
                uses[node.id].add(node)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported = {
                        str(root / (alias.name.replace(".", "/") + ".py"))
                        for root in roots
                    }
                    other_uses.update(imported)
                    bound = alias.asname or alias.name.split(".")[0]
                    if bound in calls:
                        called.update(imported)
                    key = alias.name if include_modules and not alias.asname else bound
                    for member in active.get((file, key), ()):
                        role = (
                            "*"
                            if not include_modules
                            and not alias.asname
                            and "." in alias.name
                            else member
                        )
                        automatic.update((path, role) for path in imported)
            if isinstance(node, ast.ImportFrom):
                parents = Path(file).parents
                if node.level > len(parents):
                    continue
                bases = (parents[node.level - 1],) if node.level else roots
                module = (node.module or "").replace(".", "/")
                paths: tuple[str, ...] = ()
                if module:
                    paths = tuple(str(base / (module + ".py")) for base in bases)
                elif packages is not None and node.level:
                    paths = tuple(str(base / "__init__.py") for base in bases)
                dependencies.update(paths)
                for alias in node.names:
                    bound = alias.asname or alias.name
                    imports[bound].append(paths)
                    if bound in calls or alias.name == "*":
                        called.update(paths)
                    if fixed:
                        direct.update((path, alias.name) for path in paths)
                    members = active.get((file, bound), set())
                    if include_modules and alias.name == "*":
                        automatic.update(
                            (path, name)
                            for path in paths
                            for source, name in active
                            if source == file
                        )
                    elif include_modules:
                        # Preserve helper.actual across "from bridge import helper".
                        for member in members:
                            role = (
                                alias.name
                                if member == "*"
                                else f"{alias.name}.{member}"
                            )
                            automatic.update((path, role) for path in paths)
                    elif members or (active and alias.name == "*"):
                        role = (
                            f"{alias.name}.cache_clear"
                            if members == {"cache_clear"}
                            else alias.name
                        )
                        automatic.update((path, role) for path in paths)
                    # "from pkg import name" can import either an attribute
                    # or a module. Keep both possibilities as input candidates.
                    if alias.name != "*":
                        nested = {
                            str(base / module / (alias.name + ".py")) for base in bases
                        }
                        other_uses.update(nested)
                        if bound in calls:
                            called.update(nested)
                        for member in members:
                            automatic.update((path, member) for path in nested)
                if node not in tree.body:
                    other_uses.update(paths)
        for name, choices in imports.items():
            if len(choices) != 1 or not uses[name] or not uses[name] <= fixed:
                for paths in choices:
                    other_uses.update(paths)
    dependencies.update(other_uses)
    if packages is not None:
        # A module may be a package. Propagate its role, including non-call
        # uses, so a reference cannot become a fixed-value implementation.
        for group in (dependencies, other_uses, called):
            group.update(
                {
                    path
                    for module in group
                    if (path := module.removesuffix(".py") + "/__init__.py") in packages
                }
            )
        for bindings in (direct, automatic):
            bindings.update(
                {
                    (str(Path(path).with_suffix("") / "__init__.py"), name)
                    for path, name in bindings
                    if str(Path(path).with_suffix("") / "__init__.py") in packages
                }
            )
    # A direct observation of a different function does not exempt a helper.
    references = {
        f for f in other_uses if Path(f).stem in {"oracle", "expected", "reference"}
    }
    return PythonInputs(
        frozenset(dependencies),
        frozenset(dependencies - other_uses),
        frozenset(references),
        frozenset(called),
        frozenset(direct),
        frozenset(automatic),
    )
