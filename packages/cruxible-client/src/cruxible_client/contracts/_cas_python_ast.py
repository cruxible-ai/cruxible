"""Shared conservative static AST dependency validator for single-file CAS Python reducers.

Used by both the client SDK (``cruxible_client.authoring.pipeline_staging``) and
the daemon (``cruxible_core.providers.cas_code``) so both sides enforce the exact
same static rules with zero execution, zero imports, and identical wheel repair
guidance.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

CAS_PYTHON_MAX_BYTES = 1024 * 1024  # 1 MiB
CAS_WHEEL_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB

#: Stdlib modules capable of dynamic module loading, native FFI loading, or
#: runtime code execution that bypass static single-file dependency validation.
DYNAMIC_LOADING_ROOT_MODULES: frozenset[str] = frozenset(
    {
        "_frozen_importlib",
        "_frozen_importlib_external",
        "_imp",
        "builtins",
        "code",
        "codeop",
        "ctypes",
        "imp",
        "importlib",
        "modulefinder",
        "pkgutil",
        "pydoc",
        "runpy",
        "zipimport",
    }
)

#: Allowed root modules for single-file CAS Python runtime imports.
ALLOWED_CAS_PYTHON_ROOT_MODULES: frozenset[str] = frozenset(
    (
        set(sys.stdlib_module_names)
        | {"__future__", "cruxible_provider_runtime", "typing_extensions"}
    )
    - set(DYNAMIC_LOADING_ROOT_MODULES)
)

_TYPING_GUARD_MODULES: frozenset[str] = frozenset({"typing", "typing_extensions"})

_FORBIDDEN_RUNTIME_NAMES: frozenset[str] = frozenset(
    {
        "__builtins__",
        "__import__",
        "__loader__",
        "__spec__",
        "compile",
        "eval",
        "exec",
    }
)

_FORBIDDEN_RUNTIME_ATTRS: frozenset[str] = frozenset(
    {
        "__builtins__",
        "__import__",
        "__loader__",
        "__subclasses__",
        "exec_module",
        "find_spec",
        "import_module",
        "load_module",
        "resolve_name",
        "run_module",
        "run_path",
        "spec_from_file_location",
        "spec_from_loader",
    }
)

_FORBIDDEN_DYNAMIC_STRINGS: frozenset[str] = _FORBIDDEN_RUNTIME_NAMES | _FORBIDDEN_RUNTIME_ATTRS

CasPythonIssueKind = Literal[
    "relative_import",
    "non_stdlib_import",
    "dynamic_loading",
]


@dataclass(frozen=True)
class CasPythonDependencyIssue:
    """One conservative static dependency violation found in a single-file reducer."""

    kind: CasPythonIssueKind
    lineno: int
    symbol: str
    detail: str


@dataclass(frozen=True)
class CasPythonAstCheckResult:
    """Deterministic AST dependency check output shared by client and daemon."""

    relative_imports: tuple[CasPythonDependencyIssue, ...] = ()
    non_stdlib_imports: tuple[CasPythonDependencyIssue, ...] = ()
    dynamic_loading: tuple[CasPythonDependencyIssue, ...] = ()

    @property
    def ok(self) -> bool:
        return not (self.relative_imports or self.non_stdlib_imports or self.dynamic_loading)


def _target_names(node: ast.AST) -> set[str]:
    """Collect bare identifier names bound or deleted by an assignment/target AST node."""

    names: set[str] = set()
    if isinstance(node, ast.Name):
        names.add(node.id)
    elif isinstance(node, (ast.Tuple, ast.List)):
        for elt in node.elts:
            names.update(_target_names(elt))
    elif isinstance(node, ast.Starred):
        names.update(_target_names(node.value))
    elif isinstance(node, ast.MatchAs):
        if node.name:
            names.add(node.name)
        if node.pattern is not None:
            names.update(_target_names(node.pattern))
    elif isinstance(node, ast.MatchStar):
        if node.name:
            names.add(node.name)
    elif isinstance(node, ast.MatchSequence):
        for pat in node.patterns:
            names.update(_target_names(pat))
    elif isinstance(node, ast.MatchMapping):
        for pat in node.patterns:
            names.update(_target_names(pat))
        if node.rest:
            names.add(node.rest)
    elif isinstance(node, ast.MatchClass):
        for pat in node.patterns:
            names.update(_target_names(pat))
        for pat in node.kwd_patterns:
            names.update(_target_names(pat))
    elif isinstance(node, ast.MatchOr):
        for pat in node.patterns:
            names.update(_target_names(pat))
    return names


def _collect_local_bound_names(nodes: Iterable[ast.AST]) -> set[str]:
    """Return every identifier assigned/bound within a function scope (non-nested)."""

    bound: set[str] = set()
    stack = list(nodes)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(cur.name)
            continue
        if isinstance(cur, ast.Lambda):
            continue
        if isinstance(cur, ast.Import):
            for alias in cur.names:
                bound.add(alias.asname or alias.name.split(".", 1)[0])
            continue
        if isinstance(cur, ast.ImportFrom):
            for alias in cur.names:
                if alias.name != "*":
                    bound.add(alias.asname or alias.name)
            continue
        if isinstance(cur, ast.Assign):
            for target in cur.targets:
                bound.update(_target_names(target))
        elif isinstance(cur, (ast.AnnAssign, ast.AugAssign)):
            bound.update(_target_names(cur.target))
        elif isinstance(cur, ast.Delete):
            for target in cur.targets:
                bound.update(_target_names(target))
        elif isinstance(cur, (ast.For, ast.AsyncFor)):
            bound.update(_target_names(cur.target))
        elif isinstance(cur, (ast.With, ast.AsyncWith)):
            for item in cur.items:
                if item.optional_vars is not None:
                    bound.update(_target_names(item.optional_vars))
        elif isinstance(cur, ast.ExceptHandler):
            if cur.name:
                bound.add(cur.name)
        elif isinstance(cur, ast.NamedExpr):
            bound.update(_target_names(cur.target))
        elif isinstance(cur, ast.match_case):
            bound.update(_target_names(cur.pattern))
        stack.extend(ast.iter_child_nodes(cur))
    return bound


def _arg_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in args.posonlyargs}
    names.update(a.arg for a in args.args)
    names.update(a.arg for a in args.kwonlyargs)
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _is_verified_type_checking_guard(
    test: ast.expr,
    type_checking_names: frozenset[str] | set[str],
    typing_modules: frozenset[str] | set[str],
) -> bool:
    """True ONLY when ``test`` resolves directly to ``typing.TYPE_CHECKING`` or
    ``typing_extensions.TYPE_CHECKING`` in the current lexical scope."""

    if isinstance(test, ast.Name) and test.id in type_checking_names:
        return True
    if (
        isinstance(test, ast.Attribute)
        and test.attr == "TYPE_CHECKING"
        and isinstance(test.value, ast.Name)
        and test.value.id in typing_modules
    ):
        return True
    return False


def _mutated_attr_root(target: ast.AST) -> str | None:
    if (
        isinstance(target, ast.Attribute)
        and target.attr == "TYPE_CHECKING"
        and isinstance(target.value, ast.Name)
    ):
        return target.value.id
    return None


def inspect_cas_python_dependencies(tree: ast.Module) -> CasPythonAstCheckResult:
    """Inspect a parsed single-file reducer AST for disallowed imports & dynamic loading.

    Rules (conservative, static-only, zero execution):
    1. Only blocks guarded by a verified ``typing.TYPE_CHECKING`` or
       ``typing_extensions.TYPE_CHECKING`` binding (including aliases, and
       invalidated on any reassignment/shadowing) may contain non-stdlib or
       relative imports.
    2. Runtime imports must be absolute and rooted in
       :data:`ALLOWED_CAS_PYTHON_ROOT_MODULES`.
    3. Dynamic module loading / runtime execution escapes (``__import__``,
       ``importlib``, ``runpy``, ``zipimport``, ``pkgutil``, ``builtins``,
       ``ctypes``, ``exec``, ``eval``, ``compile``, ``getattr``/subscript probes
       for forbidden loader symbols, etc.) are refused everywhere outside
       verified ``if TYPE_CHECKING:`` blocks.
    """

    relative: list[CasPythonDependencyIssue] = []
    non_stdlib: list[CasPythonDependencyIssue] = []
    dynamic: list[CasPythonDependencyIssue] = []

    # Pre-scan module-level and `global`-declared mutations so a late rebinding
    # (e.g., `TYPE_CHECKING = True` or `t.TYPE_CHECKING = True` appearing after an
    # earlier `def` containing `if TYPE_CHECKING:`) invalidates the guard everywhere.
    poisoned_tc_names: set[str] = set()
    poisoned_t_mods: set[str] = set()
    global_tc_setattr_poisoned = False

    def _walk_module_named_exprs(node: ast.AST) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            return
        if isinstance(node, ast.NamedExpr):
            names = _target_names(node.target)
            poisoned_tc_names.update(names)
            poisoned_t_mods.update(names)
        for child in ast.iter_child_nodes(node):
            _walk_module_named_exprs(child)

    def _scan_module_mutations(stmts: Iterable[ast.stmt], *, in_nested_scope: bool) -> None:
        nonlocal global_tc_setattr_poisoned
        for node in stmts:
            for sub in ast.walk(node):
                if isinstance(sub, ast.Global):
                    poisoned_tc_names.update(sub.names)
                    poisoned_t_mods.update(sub.names)
                elif isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name):
                    if sub.func.id == "setattr":
                        if len(sub.args) >= 1 and isinstance(sub.args[0], ast.Name):
                            poisoned_t_mods.add(sub.args[0].id)
                        if (
                            len(sub.args) >= 2
                            and isinstance(sub.args[1], ast.Constant)
                            and sub.args[1].value == "TYPE_CHECKING"
                        ):
                            global_tc_setattr_poisoned = True
                elif isinstance(sub, (ast.Assign, ast.AugAssign, ast.AnnAssign, ast.Delete)):
                    targets = (
                        sub.targets if isinstance(sub, (ast.Assign, ast.Delete)) else (sub.target,)
                    )
                    for tgt in targets:
                        attr_root = _mutated_attr_root(tgt)
                        if attr_root is not None:
                            poisoned_t_mods.add(attr_root)
            if in_nested_scope:
                continue
            _walk_module_named_exprs(node)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    poisoned_tc_names.add(bound)
                    if alias.name not in _TYPING_GUARD_MODULES:
                        poisoned_t_mods.add(bound)
            elif isinstance(node, ast.ImportFrom):
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    bound = alias.asname or alias.name
                    poisoned_t_mods.add(bound)
                    if not (
                        node.level == 0
                        and node.module in _TYPING_GUARD_MODULES
                        and alias.name == "TYPE_CHECKING"
                    ):
                        poisoned_tc_names.add(bound)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                poisoned_tc_names.add(node.name)
                poisoned_t_mods.add(node.name)
                _scan_module_mutations(node.body, in_nested_scope=True)
            elif isinstance(node, ast.Assign):
                for tgt in node.targets:
                    names = _target_names(tgt)
                    poisoned_tc_names.update(names)
                    poisoned_t_mods.update(names)
            elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
                names = _target_names(node.target)
                poisoned_tc_names.update(names)
                poisoned_t_mods.update(names)
            elif isinstance(node, ast.Delete):
                for tgt in node.targets:
                    names = _target_names(tgt)
                    poisoned_tc_names.update(names)
                    poisoned_t_mods.update(names)
            elif isinstance(node, (ast.For, ast.AsyncFor)):
                names = _target_names(node.target)
                poisoned_tc_names.update(names)
                poisoned_t_mods.update(names)
                _scan_module_mutations(node.body, in_nested_scope=False)
                _scan_module_mutations(node.orelse, in_nested_scope=False)
            elif isinstance(node, (ast.If, ast.While)):
                _scan_module_mutations(node.body, in_nested_scope=False)
                _scan_module_mutations(node.orelse, in_nested_scope=False)
            elif isinstance(node, (ast.With, ast.AsyncWith)):
                for item in node.items:
                    if item.optional_vars is not None:
                        names = _target_names(item.optional_vars)
                        poisoned_tc_names.update(names)
                        poisoned_t_mods.update(names)
                _scan_module_mutations(node.body, in_nested_scope=False)
            elif isinstance(node, (ast.Try, ast.TryStar)):
                _scan_module_mutations(node.body, in_nested_scope=False)
                for handler in node.handlers:
                    if handler.name:
                        poisoned_tc_names.add(handler.name)
                        poisoned_t_mods.add(handler.name)
                    _scan_module_mutations(handler.body, in_nested_scope=False)
                _scan_module_mutations(node.orelse, in_nested_scope=False)
                _scan_module_mutations(node.finalbody, in_nested_scope=False)
            elif isinstance(node, ast.Match):
                for case in node.cases:
                    names = _target_names(case.pattern)
                    poisoned_tc_names.update(names)
                    poisoned_t_mods.update(names)
                    _scan_module_mutations(case.body, in_nested_scope=False)

    _scan_module_mutations(tree.body, in_nested_scope=False)

    def _invalidate(
        names: Iterable[str],
        tc_names: set[str],
        t_mods: set[str],
    ) -> None:
        for name in names:
            tc_names.discard(name)
            t_mods.discard(name)

    def _check_expr(
        node: ast.AST,
        *,
        in_type_checking: bool,
        tc_names: set[str],
        t_mods: set[str],
    ) -> None:
        if in_type_checking:
            return
        if isinstance(node, ast.NamedExpr):
            _check_expr(node.value, in_type_checking=False, tc_names=tc_names, t_mods=t_mods)
            _invalidate(_target_names(node.target), tc_names, t_mods)
            return
        if isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Load) and node.id in _FORBIDDEN_RUNTIME_NAMES:
                dynamic.append(
                    CasPythonDependencyIssue(
                        kind="dynamic_loading",
                        lineno=getattr(node, "lineno", 1),
                        symbol=node.id,
                        detail=f"forbidden runtime builtin/symbol {node.id!r}",
                    )
                )
            return
        # Class patterns perform attribute reads too. Their keyword names
        # are strings, so iter_child_nodes alone cannot see those lookups.
        if isinstance(node, (ast.Attribute, ast.MatchClass)):
            attrs = (node.attr,) if isinstance(node, ast.Attribute) else node.kwd_attrs
            for attr in attrs:
                if attr in _FORBIDDEN_RUNTIME_ATTRS:
                    dynamic.append(
                        CasPythonDependencyIssue(
                            kind="dynamic_loading",
                            lineno=getattr(node, "lineno", 1),
                            symbol=attr,
                            detail=f"forbidden dynamic-loading attribute '.{attr}'",
                        )
                    )
        if isinstance(node, (ast.Subscript, ast.MatchMapping)):
            keys = (node.slice,) if isinstance(node, ast.Subscript) else node.keys
            for key in keys:
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(key.value, str)
                    and key.value in _FORBIDDEN_DYNAMIC_STRINGS
                ):
                    dynamic.append(
                        CasPythonDependencyIssue(
                            kind="dynamic_loading",
                            lineno=getattr(node, "lineno", 1),
                            symbol=key.value,
                            detail=f"forbidden dynamic lookup [{key.value!r}]",
                        )
                    )
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in ("getattr", "setattr"):
                if len(node.args) >= 1 and isinstance(node.args[0], ast.Name):
                    if node.args[0].id in t_mods and node.func.id == "setattr":
                        t_mods.discard(node.args[0].id)
                if len(node.args) >= 2:
                    arg = node.args[1]
                    if (
                        isinstance(arg, ast.Constant)
                        and isinstance(arg.value, str)
                        and arg.value in _FORBIDDEN_DYNAMIC_STRINGS
                    ):
                        dynamic.append(
                            CasPythonDependencyIssue(
                                kind="dynamic_loading",
                                lineno=getattr(node, "lineno", 1),
                                symbol=f"{node.func.id}(..., {arg.value!r})",
                                detail=f"forbidden dynamic attribute access {arg.value!r}",
                            )
                        )
                    if (
                        node.func.id == "setattr"
                        and isinstance(arg, ast.Constant)
                        and arg.value == "TYPE_CHECKING"
                    ):
                        t_mods.clear()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Lambda):
                child_tc = set(tc_names) - _arg_names(child.args)
                child_tm = set(t_mods) - _arg_names(child.args)
                _check_expr(
                    child.body,
                    in_type_checking=False,
                    tc_names=child_tc,
                    t_mods=child_tm,
                )
            else:
                _check_expr(child, in_type_checking=False, tc_names=tc_names, t_mods=t_mods)

    def _visit_stmts(
        stmts: Iterable[ast.stmt],
        *,
        in_type_checking: bool,
        tc_names: set[str],
        t_mods: set[str],
    ) -> None:
        for stmt in stmts:
            _visit_stmt(
                stmt,
                in_type_checking=in_type_checking,
                tc_names=tc_names,
                t_mods=t_mods,
            )

    def _visit_stmt(
        stmt: ast.stmt,
        *,
        in_type_checking: bool,
        tc_names: set[str],
        t_mods: set[str],
    ) -> None:
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                _invalidate((bound,), tc_names, t_mods)
                if not in_type_checking:
                    root = alias.name.split(".", 1)[0]
                    if root in DYNAMIC_LOADING_ROOT_MODULES:
                        dynamic.append(
                            CasPythonDependencyIssue(
                                kind="dynamic_loading",
                                lineno=stmt.lineno,
                                symbol=alias.name,
                                detail=f"dynamic-loading module {alias.name!r}",
                            )
                        )
                    elif root not in ALLOWED_CAS_PYTHON_ROOT_MODULES:
                        non_stdlib.append(
                            CasPythonDependencyIssue(
                                kind="non_stdlib_import",
                                lineno=stmt.lineno,
                                symbol=alias.name,
                                detail=f"non-stdlib module {alias.name!r}",
                            )
                        )
                    elif alias.name in _TYPING_GUARD_MODULES:
                        if not global_tc_setattr_poisoned and bound not in poisoned_t_mods:
                            t_mods.add(bound)
            return

        if isinstance(stmt, ast.ImportFrom):
            for alias in stmt.names:
                if alias.name != "*":
                    _invalidate((alias.asname or alias.name,), tc_names, t_mods)
            if not in_type_checking:
                if stmt.level > 0:
                    mod = ("." * stmt.level) + (stmt.module or "")
                    relative.append(
                        CasPythonDependencyIssue(
                            kind="relative_import",
                            lineno=stmt.lineno,
                            symbol=mod,
                            detail=f"relative import {mod!r}",
                        )
                    )
                    return
                if stmt.module:
                    root = stmt.module.split(".", 1)[0]
                    if root in DYNAMIC_LOADING_ROOT_MODULES:
                        dynamic.append(
                            CasPythonDependencyIssue(
                                kind="dynamic_loading",
                                lineno=stmt.lineno,
                                symbol=stmt.module,
                                detail=f"dynamic-loading module {stmt.module!r}",
                            )
                        )
                        return
                    if root not in ALLOWED_CAS_PYTHON_ROOT_MODULES:
                        non_stdlib.append(
                            CasPythonDependencyIssue(
                                kind="non_stdlib_import",
                                lineno=stmt.lineno,
                                symbol=stmt.module,
                                detail=f"non-stdlib module {stmt.module!r}",
                            )
                        )
                        return
                    if stmt.module in _TYPING_GUARD_MODULES:
                        for alias in stmt.names:
                            if alias.name == "TYPE_CHECKING":
                                bound_tc = alias.asname or "TYPE_CHECKING"
                                if bound_tc not in poisoned_tc_names:
                                    tc_names.add(bound_tc)
            return

        if isinstance(stmt, ast.If):
            _check_expr(
                stmt.test,
                in_type_checking=in_type_checking,
                tc_names=tc_names,
                t_mods=t_mods,
            )
            guard = not in_type_checking and _is_verified_type_checking_guard(
                stmt.test, tc_names, t_mods
            )
            if guard:
                _visit_stmts(
                    stmt.body,
                    in_type_checking=True,
                    tc_names=set(tc_names),
                    t_mods=set(t_mods),
                )
                _visit_stmts(
                    stmt.orelse,
                    in_type_checking=False,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
                return
            body_tc, body_tm = set(tc_names), set(t_mods)
            else_tc, else_tm = set(tc_names), set(t_mods)
            _visit_stmts(
                stmt.body,
                in_type_checking=in_type_checking,
                tc_names=body_tc,
                t_mods=body_tm,
            )
            _visit_stmts(
                stmt.orelse,
                in_type_checking=in_type_checking,
                tc_names=else_tc,
                t_mods=else_tm,
            )
            # Only bindings guaranteed in BOTH branches survive; any invalidation
            # in EITHER branch invalidates the outer scope.
            tc_names.intersection_update(body_tc & else_tc)
            t_mods.intersection_update(body_tm & else_tm)
            return

        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in stmt.decorator_list:
                _check_expr(
                    dec, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
            for type_param in getattr(stmt, "type_params", ()):
                _check_expr(
                    type_param,
                    in_type_checking=in_type_checking,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
            for arg in (
                *stmt.args.posonlyargs,
                *stmt.args.args,
                *stmt.args.kwonlyargs,
            ):
                if arg.annotation is not None:
                    _check_expr(
                        arg.annotation,
                        in_type_checking=in_type_checking,
                        tc_names=tc_names,
                        t_mods=t_mods,
                    )
            if stmt.args.vararg is not None and stmt.args.vararg.annotation is not None:
                _check_expr(
                    stmt.args.vararg.annotation,
                    in_type_checking=in_type_checking,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
            if stmt.args.kwarg is not None and stmt.args.kwarg.annotation is not None:
                _check_expr(
                    stmt.args.kwarg.annotation,
                    in_type_checking=in_type_checking,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
            if stmt.returns is not None:
                _check_expr(
                    stmt.returns,
                    in_type_checking=in_type_checking,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
            for default in (*stmt.args.defaults, *stmt.args.kw_defaults):
                if default is not None:
                    _check_expr(
                        default,
                        in_type_checking=in_type_checking,
                        tc_names=tc_names,
                        t_mods=t_mods,
                    )
            _invalidate((stmt.name,), tc_names, t_mods)
            local_bound = _arg_names(stmt.args) | _collect_local_bound_names(stmt.body)
            child_tc = set(tc_names) - local_bound
            child_tm = set(t_mods) - local_bound
            _visit_stmts(
                stmt.body,
                in_type_checking=in_type_checking,
                tc_names=child_tc,
                t_mods=child_tm,
            )
            return

        if isinstance(stmt, ast.ClassDef):
            for dec in stmt.decorator_list:
                _check_expr(
                    dec, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
            for type_param in getattr(stmt, "type_params", ()):
                _check_expr(
                    type_param,
                    in_type_checking=in_type_checking,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
            for base in stmt.bases:
                _check_expr(
                    base, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
            for kw in stmt.keywords:
                _check_expr(
                    kw.value, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
            _invalidate((stmt.name,), tc_names, t_mods)
            child_tc, child_tm = set(tc_names), set(t_mods)
            _visit_stmts(
                stmt.body,
                in_type_checking=in_type_checking,
                tc_names=child_tc,
                t_mods=child_tm,
            )
            return

        if isinstance(stmt, ast.Assign):
            _check_expr(
                stmt.value, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            for target in stmt.targets:
                _check_expr(
                    target, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
                _invalidate(_target_names(target), tc_names, t_mods)
                attr_root = _mutated_attr_root(target)
                if attr_root is not None:
                    t_mods.discard(attr_root)
            return

        if isinstance(stmt, ast.AnnAssign):
            _check_expr(
                stmt.annotation,
                in_type_checking=in_type_checking,
                tc_names=tc_names,
                t_mods=t_mods,
            )
            if stmt.value is not None:
                _check_expr(
                    stmt.value, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
            _check_expr(
                stmt.target, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            _invalidate(_target_names(stmt.target), tc_names, t_mods)
            attr_root = _mutated_attr_root(stmt.target)
            if attr_root is not None:
                t_mods.discard(attr_root)
            return

        if isinstance(stmt, ast.AugAssign):
            _check_expr(
                stmt.value, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            _check_expr(
                stmt.target, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            _invalidate(_target_names(stmt.target), tc_names, t_mods)
            attr_root = _mutated_attr_root(stmt.target)
            if attr_root is not None:
                t_mods.discard(attr_root)
            return

        if isinstance(stmt, ast.Delete):
            for target in stmt.targets:
                _check_expr(
                    target, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
                )
                _invalidate(_target_names(target), tc_names, t_mods)
                attr_root = _mutated_attr_root(target)
                if attr_root is not None:
                    t_mods.discard(attr_root)
            return

        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            _check_expr(
                stmt.iter, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            _check_expr(
                stmt.target, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            _invalidate(_target_names(stmt.target), tc_names, t_mods)
            loop_rebound = _collect_local_bound_names(stmt.body)
            body_tc = set(tc_names) - loop_rebound
            body_tm = set(t_mods) - loop_rebound
            _visit_stmts(
                stmt.body, in_type_checking=in_type_checking, tc_names=body_tc, t_mods=body_tm
            )
            else_tc, else_tm = set(tc_names), set(t_mods)
            _visit_stmts(
                stmt.orelse, in_type_checking=in_type_checking, tc_names=else_tc, t_mods=else_tm
            )
            tc_names.intersection_update(body_tc & else_tc)
            t_mods.intersection_update(body_tm & else_tm)
            return

        if isinstance(stmt, ast.While):
            loop_rebound = _collect_local_bound_names(stmt.body)
            _check_expr(
                stmt.test, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            body_tc = set(tc_names) - loop_rebound
            body_tm = set(t_mods) - loop_rebound
            _visit_stmts(
                stmt.body, in_type_checking=in_type_checking, tc_names=body_tc, t_mods=body_tm
            )
            else_tc, else_tm = set(tc_names), set(t_mods)
            _visit_stmts(
                stmt.orelse, in_type_checking=in_type_checking, tc_names=else_tc, t_mods=else_tm
            )
            tc_names.intersection_update(body_tc & else_tc)
            t_mods.intersection_update(body_tm & else_tm)
            return

        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                _check_expr(
                    item.context_expr,
                    in_type_checking=in_type_checking,
                    tc_names=tc_names,
                    t_mods=t_mods,
                )
                if item.optional_vars is not None:
                    _check_expr(
                        item.optional_vars,
                        in_type_checking=in_type_checking,
                        tc_names=tc_names,
                        t_mods=t_mods,
                    )
                    _invalidate(_target_names(item.optional_vars), tc_names, t_mods)
            _visit_stmts(
                stmt.body, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            return

        if isinstance(stmt, (ast.Try, ast.TryStar)):
            body_tc, body_tm = set(tc_names), set(t_mods)
            _visit_stmts(
                stmt.body, in_type_checking=in_type_checking, tc_names=body_tc, t_mods=body_tm
            )
            surviving_tc = set(body_tc)
            surviving_tm = set(body_tm)
            for handler in stmt.handlers:
                if handler.type is not None:
                    _check_expr(
                        handler.type,
                        in_type_checking=in_type_checking,
                        tc_names=tc_names,
                        t_mods=t_mods,
                    )
                h_tc, h_tm = set(tc_names), set(t_mods)
                if handler.name:
                    _invalidate((handler.name,), h_tc, h_tm)
                _visit_stmts(
                    handler.body, in_type_checking=in_type_checking, tc_names=h_tc, t_mods=h_tm
                )
                surviving_tc.intersection_update(h_tc)
                surviving_tm.intersection_update(h_tm)
            if stmt.orelse:
                else_tc, else_tm = set(body_tc), set(body_tm)
                _visit_stmts(
                    stmt.orelse, in_type_checking=in_type_checking, tc_names=else_tc, t_mods=else_tm
                )
                surviving_tc.intersection_update(else_tc)
                surviving_tm.intersection_update(else_tm)
            tc_names.intersection_update(surviving_tc)
            t_mods.intersection_update(surviving_tm)
            _visit_stmts(
                stmt.finalbody,
                in_type_checking=in_type_checking,
                tc_names=tc_names,
                t_mods=t_mods,
            )
            return

        if isinstance(stmt, ast.Match):
            _check_expr(
                stmt.subject, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods
            )
            surviving_tc = set(tc_names)
            surviving_tm = set(t_mods)
            for case in stmt.cases:
                c_tc, c_tm = set(tc_names), set(t_mods)
                _check_expr(
                    case.pattern,
                    in_type_checking=in_type_checking,
                    tc_names=c_tc,
                    t_mods=c_tm,
                )
                _invalidate(_target_names(case.pattern), c_tc, c_tm)
                if case.guard is not None:
                    _check_expr(
                        case.guard,
                        in_type_checking=in_type_checking,
                        tc_names=c_tc,
                        t_mods=c_tm,
                    )
                _visit_stmts(
                    case.body, in_type_checking=in_type_checking, tc_names=c_tc, t_mods=c_tm
                )
                surviving_tc.intersection_update(c_tc)
                surviving_tm.intersection_update(c_tm)
            tc_names.intersection_update(surviving_tc)
            t_mods.intersection_update(surviving_tm)
            return

        # All other statements (Return, Expr, Raise, Assert, Pass, Break, Continue, Global, ...)
        for child in ast.iter_child_nodes(stmt):
            _check_expr(child, in_type_checking=in_type_checking, tc_names=tc_names, t_mods=t_mods)

    _visit_stmts(tree.body, in_type_checking=False, tc_names=set(), t_mods=set())
    return CasPythonAstCheckResult(
        relative_imports=tuple(relative),
        non_stdlib_imports=tuple(non_stdlib),
        dynamic_loading=tuple(dynamic),
    )


@dataclass(frozen=True)
class CasPythonTopLevelFunction:
    """Static AST facts for one top-level function binding in a CAS Python module."""

    name: str
    is_async: bool
    has_derive_decorator: bool
    contains_direct_yield: bool


def is_derive_decorator(dec: ast.expr) -> bool:
    """True when decorator expression resolves to ``@derive`` (including chained calls)."""

    if isinstance(dec, ast.Call):
        return is_derive_decorator(dec.func)
    if isinstance(dec, ast.Name):
        return dec.id == "derive"
    if isinstance(dec, ast.Attribute):
        return dec.attr == "derive"
    return False


def contains_direct_yield(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """True when ``fn`` directly yields (including enclosing-scope headers of nested defs)."""

    stack: list[ast.AST] = list(fn.body)
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef)):
            # Nested def headers (decorators, defaults, annotations) evaluate in the enclosing
            # scope, so a yield there makes ``fn`` a generator; the nested body does not.
            stack.extend(current.decorator_list)
            stack.append(current.args)
            if current.returns is not None:
                stack.append(current.returns)
            continue
        if isinstance(current, ast.ClassDef):
            stack.extend(current.decorator_list)
            stack.extend(current.bases)
            stack.extend(current.keywords)
            continue
        if isinstance(current, ast.Lambda):
            stack.append(current.args)
            continue
        if isinstance(current, (ast.Yield, ast.YieldFrom)):
            return True
        stack.extend(ast.iter_child_nodes(current))
    return False


def inspect_cas_python_top_level_functions(
    tree: ast.Module,
) -> dict[str, CasPythonTopLevelFunction]:
    """Resolve top-level sync/async function bindings using Python last-definition-wins rules."""

    top_nodes: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_nodes[stmt.name] = stmt
    return {
        name: CasPythonTopLevelFunction(
            name=name,
            is_async=isinstance(node, ast.AsyncFunctionDef),
            has_derive_decorator=any(is_derive_decorator(dec) for dec in node.decorator_list),
            contains_direct_yield=contains_direct_yield(node),
        )
        for name, node in top_nodes.items()
    }


def wheel_staging_repair_hint() -> str:
    """Canonical wheel-staging repair instruction shared across client and daemon."""

    return (
        "Inline pure-Python stdlib helpers into this single file, guard type-only imports under "
        "'if TYPE_CHECKING:' (imported from typing or typing_extensions), remove dynamic loading "
        "or runtime eval/exec, or package the reducer into a '.whl' and pass "
        "code=Path('...whl')."
    )


__all__ = [
    "ALLOWED_CAS_PYTHON_ROOT_MODULES",
    "CAS_PYTHON_MAX_BYTES",
    "CAS_WHEEL_MAX_BYTES",
    "DYNAMIC_LOADING_ROOT_MODULES",
    "CasPythonAstCheckResult",
    "CasPythonDependencyIssue",
    "CasPythonIssueKind",
    "CasPythonTopLevelFunction",
    "contains_direct_yield",
    "inspect_cas_python_dependencies",
    "inspect_cas_python_top_level_functions",
    "is_derive_decorator",
    "wheel_staging_repair_hint",
]
