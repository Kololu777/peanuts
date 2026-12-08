"""Deterministic Python AST & repository-wide reference inspector (stdlib only)."""

from __future__ import annotations

import ast
import os
import tomllib
from pathlib import Path
from typing import Any

from skills.polisher.models import AstHint, FileInspection, SymbolFact

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".ty_cache",
        ".tox",
        ".nox",
        "build",
        "dist",
        "site",
        ".peanuts",
        ".eggs",
    }
)


def _is_test_path(rel_posix: str) -> bool:
    parts = rel_posix.split("/")
    filename = parts[-1]
    return (
        "tests" in parts
        or "test" in parts[:-1]
        or filename.startswith("test_")
        or filename.endswith("_test.py")
        or filename == "conftest.py"
    )


def _module_candidates(rel_posix: str) -> set[str]:
    """Return dotted module names by which `rel_posix` might be imported."""
    no_ext = rel_posix[:-3] if rel_posix.endswith(".py") else rel_posix
    parts = [p for p in no_ext.split("/") if p]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        return set()
    candidates = {".".join(parts)}
    if parts[0] == "src" and len(parts) > 1:
        candidates.add(".".join(parts[1:]))
    return candidates


def _resolve_relative_module(importer_rel: str, level: int, module: str | None) -> str | None:
    """Resolve a relative `from ..mod import x` against `importer_rel`."""
    no_ext = importer_rel[:-3] if importer_rel.endswith(".py") else importer_rel
    parts = [p for p in no_ext.split("/") if p]
    # Directory package parts of the importer
    pkg_parts = parts[:-1]
    up = max(0, level - 1)
    if up > len(pkg_parts):
        return None
    base = pkg_parts[: len(pkg_parts) - up]
    if module:
        base.extend(p for p in module.split(".") if p)
    if not base:
        return None
    if base[0] == "src" and len(base) > 1:
        return ".".join(base[1:])
    return ".".join(base)


def _iter_repo_py_files(root: Path) -> list[tuple[str, Path]]:
    found: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info"))
        base = Path(dirpath)
        for fname in sorted(filenames):
            if not fname.endswith(".py"):
                continue
            full = base / fname
            try:
                rel = full.relative_to(root).as_posix()
            except ValueError:
                continue
            found.append((rel, full))
    return found


def _collect_script_entrypoints(root: Path) -> set[tuple[str, str]]:
    """Return `(module_name, symbol_name)` pairs declared in `pyproject.toml` scripts/entry-points."""
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return set()
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return set()

    project = data.get("project")
    if not isinstance(project, dict):
        return set()

    entries: set[tuple[str, str]] = set()
    tables: list[dict[str, Any]] = []
    for key in ("scripts", "gui-scripts"):
        sub = project.get(key)
        if isinstance(sub, dict):
            tables.append(sub)
    ep_groups = project.get("entry-points")
    if isinstance(ep_groups, dict):
        for grp in ep_groups.values():
            if isinstance(grp, dict):
                tables.append(grp)

    for tbl in tables:
        for spec in tbl.values():
            if not isinstance(spec, str) or ":" not in spec:
                continue
            mod_part, sym_part = spec.split(":", 1)
            root_sym = sym_part.strip().split(".", 1)[0]
            if mod_part.strip() and root_sym:
                entries.add((mod_part.strip(), root_sym))
    return entries


class _RepoReferenceIndex:
    """Repository-wide static import/attribute/getattr reference table."""

    def __init__(self) -> None:
        # (module_candidate, symbol_name) -> set of referencing repo-relative file paths
        self.direct_refs: dict[tuple[str, str], set[str]] = {}
        # module_candidate -> set of files doing `from mod import *`
        self.star_imports: dict[str, set[str]] = {}
        # symbol_name -> set of files referencing via `getattr(..., "symbol_name")`
        self.dynamic_getattr_refs: dict[str, set[str]] = {}

    def record_direct(self, mod: str, sym: str, ref_file: str) -> None:
        self.direct_refs.setdefault((mod, sym), set()).add(ref_file)

    def index_file(self, rel_posix: str, source: str) -> None:
        try:
            tree = ast.parse(source, filename=rel_posix)
        except SyntaxError:
            return

        # Map local module alias -> set of target module names
        module_aliases: dict[str, set[str]] = {}

        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    bound = alias.asname or alias.name.split(".", 1)[0]
                    target_mod = alias.name if alias.asname else alias.name.split(".", 1)[0]
                    module_aliases.setdefault(bound, set()).add(target_mod)
                    if not alias.asname and "." in alias.name:
                        module_aliases.setdefault(alias.name, set()).add(alias.name)
            elif isinstance(node, ast.ImportFrom):
                resolved_mods: set[str] = set()
                if node.level > 0:
                    rel_mod = _resolve_relative_module(rel_posix, node.level, node.module)
                    if rel_mod:
                        resolved_mods.add(rel_mod)
                        resolved_mods.add(f"src.{rel_mod}")
                elif node.module:
                    resolved_mods.add(node.module)
                    if node.module.startswith("src."):
                        resolved_mods.add(node.module[4:])

                for alias in node.names:
                    if alias.name == "*":
                        for m in resolved_mods:
                            self.star_imports.setdefault(m, set()).add(rel_posix)
                        continue
                    for m in resolved_mods:
                        self.record_direct(m, alias.name, rel_posix)
                        # Could also be `from pkg import submod` where `submod` is used as `submod.sym`
                        sub_mod = f"{m}.{alias.name}"
                        bound = alias.asname or alias.name
                        module_aliases.setdefault(bound, set()).add(sub_mod)

        # Second pass: attribute lookups (`mod_alias.sym` or `pkg.sub.sym`) & `getattr(..., "sym")`
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                chain = _dotted_chain(node.value)
                if chain and chain in module_aliases:
                    for target_mod in module_aliases[chain]:
                        self.record_direct(target_mod, node.attr, rel_posix)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "getattr"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                self.dynamic_getattr_refs.setdefault(node.args[1].value, set()).add(rel_posix)


def _dotted_chain(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _extract_dunder_all(tree: ast.Module) -> set[str]:
    exported: set[str] = set()
    for stmt in tree.body:
        targets: list[ast.expr] = []
        value: ast.expr | None = None
        if isinstance(stmt, ast.Assign):
            targets = stmt.targets
            value = stmt.value
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
            targets = [stmt.target]
            value = stmt.value
        if value is None:
            continue
        if any(isinstance(t, ast.Name) and t.id == "__all__" for t in targets) and isinstance(
            value, (ast.List, ast.Tuple, ast.Set)
        ):
            for elt in value.elts:
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                    exported.add(elt.value)
    return exported


def _has_main_construct(tree: ast.Module) -> bool:
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name == "main":
            return True
        if isinstance(stmt, ast.If):
            test = stmt.test
            if (
                isinstance(test, ast.Compare)
                and len(test.ops) == 1
                and isinstance(test.ops[0], ast.Eq)
                and isinstance(test.left, ast.Name)
                and test.left.id == "__name__"
                and len(test.comparators) == 1
                and isinstance(test.comparators[0], ast.Constant)
                and test.comparators[0].value == "__main__"
            ):
                return True
    return False


def _decorator_label(dec: ast.expr) -> str:
    target = dec.func if isinstance(dec, ast.Call) else dec
    chain = _dotted_chain(target)
    return chain or ast.unparse(target)


def _compute_branch_and_nesting(node: ast.AST) -> tuple[int, int]:
    branch_nodes = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.Try,
        ast.TryStar,
        ast.Match,
        ast.IfExp,
        ast.comprehension,
    )
    nesting_blocks = (
        ast.If,
        ast.For,
        ast.AsyncFor,
        ast.While,
        ast.Try,
        ast.TryStar,
        ast.With,
        ast.AsyncWith,
        ast.Match,
    )

    branches = 0
    max_depth = 0

    def _walk(cur: ast.AST, depth: int) -> None:
        nonlocal branches, max_depth
        if isinstance(cur, branch_nodes):
            branches += 1
        elif isinstance(cur, ast.BoolOp):
            branches += max(1, len(cur.values) - 1)
        next_depth = depth + (1 if isinstance(cur, nesting_blocks) else 0)
        if next_depth > max_depth:
            max_depth = next_depth
        for child in ast.iter_child_nodes(cur):
            if child is not node and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                # Don't merge nested helper depth into outer nesting count
                continue
            _walk(child, next_depth)

    _walk(node, 0)
    return branches, max_depth


def _collect_loaded_names(node: ast.AST) -> list[str]:
    names: list[str] = []
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
            names.append(sub.id)
    return names


def _detect_function_hints(
    fn: ast.FunctionDef | ast.AsyncFunctionDef,
    fact: SymbolFact,
) -> list[AstHint]:
    hints: list[AstHint] = []
    start = fact.start_line
    end = fact.end_line

    if fact.auto_inline_safe and fact.intra_file_ref_count == 1 and len(fact.intra_file_callers) == 1:
        caller = fact.intra_file_callers[0]
        hints.append(
            AstHint(
                kind="single_caller_helper",
                line=start,
                end_line=end,
                symbol=fact.name,
                detail=(
                    f"`{fact.name}` ({fact.line_count}行) はファイル外・tests参照0件で `{caller}` から1回のみ呼ばれています"
                    "（インライン化または責務統合の候補）。"
                ),
            )
        )
    elif (
        fact.lock_reason is None
        and fact.intra_file_ref_count == 0
        and not fact.external_ref_files
        and not fact.test_ref_files
    ):
        hints.append(
            AstHint(
                kind="dead_local_helper",
                line=start,
                end_line=end,
                symbol=fact.name,
                detail=f"`{fact.name}` はファイル内外から一度も参照されていません。",
            )
        )

    # Strip leading docstring when inspecting body patterns
    body = list(fn.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        body = body[1:]

    # Passthrough wrapper: 1-statement body `return other(...)`
    if len(body) == 1 and isinstance(body[0], ast.Return) and isinstance(body[0].value, ast.Call):
        hints.append(
            AstHint(
                kind="passthrough_wrapper",
                line=start,
                end_line=end,
                symbol=fact.name,
                detail=f"`{fact.name}` は単一の関数呼び出しをそのまま返す薄いラッパーです。",
            )
        )

    if fact.max_nesting >= 4:
        hints.append(
            AstHint(
                kind="deep_nesting",
                line=start,
                end_line=end,
                symbol=fact.name,
                detail=f"`{fact.name}` の制御ネストが深くなっています (depth={fact.max_nesting})。早期 return / continue で平坦化候補。",
            )
        )

    # Scan statement sequences inside the function for micro-roughness patterns
    for parent in ast.walk(fn):
        for attr in ("body", "orelse", "finalbody"):
            stmts = getattr(parent, attr, None)
            if not isinstance(stmts, list):
                continue
            _scan_stmt_sequence(stmts, fact.name, hints)

    return hints


def _scan_stmt_sequence(stmts: list[ast.stmt], symbol_name: str, hints: list[AstHint]) -> None:
    for idx, stmt in enumerate(stmts):
        # 1. Redundant bool return: `if cond: return True` + `else: return False` (or next stmt `return False`)
        if isinstance(stmt, ast.If) and len(stmt.body) == 1 and isinstance(stmt.body[0], ast.Return):
            ret_val = stmt.body[0].value
            if isinstance(ret_val, ast.Constant) and isinstance(ret_val.value, bool):
                other_ret: ast.expr | None = None
                end_ln = stmt.end_lineno or stmt.lineno
                if len(stmt.orelse) == 1 and isinstance(stmt.orelse[0], ast.Return):
                    other_ret = stmt.orelse[0].value
                elif not stmt.orelse and idx + 1 < len(stmts):
                    next_ret = stmts[idx + 1]
                    if isinstance(next_ret, ast.Return):
                        other_ret = next_ret.value
                        end_ln = next_ret.end_lineno or next_ret.lineno
                if (
                    isinstance(other_ret, ast.Constant)
                    and isinstance(other_ret.value, bool)
                    and other_ret.value != ret_val.value
                ):
                    hints.append(
                        AstHint(
                            kind="redundant_bool_return",
                            line=stmt.lineno,
                            end_line=end_ln,
                            symbol=symbol_name,
                            detail="`if ...: return True / return False` は `return bool(...)` 等へ簡約可能です。",
                        )
                    )

        # 2. Duplicate branch tail: `if ...: ...; X` and `else: ...; X`
        if isinstance(stmt, ast.If) and stmt.body and stmt.orelse and not isinstance(stmt.orelse[0], ast.If):
            if ast.dump(stmt.body[-1]) == ast.dump(stmt.orelse[-1]):
                hints.append(
                    AstHint(
                        kind="duplicate_branch_tail",
                        line=stmt.lineno,
                        end_line=stmt.end_lineno or stmt.lineno,
                        symbol=symbol_name,
                        detail="`if` / `else` 両分岐の末尾に同一文が重複しています（分岐外への括り出し候補）。",
                    )
                )

        # 3. Manual accumulator loop: `acc = []` or `{}` or `False` immediately followed by `for ...:`
        if idx + 1 < len(stmts):
            loop_stmt = stmts[idx + 1]
            if isinstance(loop_stmt, ast.For):
                init_name = _simple_collection_or_flag_init(stmt)
                if init_name is not None and _loop_populates_target(loop_stmt, init_name):
                    hints.append(
                        AstHint(
                            kind="manual_accumulator",
                            line=stmt.lineno,
                            end_line=loop_stmt.end_lineno or loop_stmt.lineno,
                            symbol=symbol_name,
                            detail=(
                                f"`{init_name}` の初期化＋`for` ループ蓄積パターンです"
                                "（内包表記・`any`/`all`/`next`・`collections` 等での簡潔化候補）。"
                            ),
                        )
                    )


def _simple_collection_or_flag_init(stmt: ast.stmt) -> str | None:
    target: ast.expr | None = None
    val: ast.expr | None = None
    if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
        target = stmt.targets[0]
        val = stmt.value
    elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None:
        target = stmt.target
        val = stmt.value
    if not isinstance(target, ast.Name) or val is None:
        return None
    if isinstance(val, (ast.List, ast.Set)) and not val.elts:
        return target.id
    if isinstance(val, ast.Dict) and not val.keys:
        return target.id
    if isinstance(val, ast.Constant) and isinstance(val.value, bool):
        return target.id
    if (
        isinstance(val, ast.Call)
        and isinstance(val.func, ast.Name)
        and val.func.id in {"list", "dict", "set"}
        and not val.args
        and not val.keywords
    ):
        return target.id
    return None


def _loop_populates_target(loop_stmt: ast.For, target_name: str) -> bool:
    if loop_stmt.orelse or len(loop_stmt.body) > 4:
        return False
    for sub in ast.walk(loop_stmt):
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and isinstance(sub.func.value, ast.Name)
            and sub.func.value.id == target_name
            and sub.func.attr in {"append", "add", "extend"}
        ):
            return True
        if (
            isinstance(sub, ast.Assign)
            and len(sub.targets) == 1
            and (
                (isinstance(sub.targets[0], ast.Name) and sub.targets[0].id == target_name)
                or (
                    isinstance(sub.targets[0], ast.Subscript)
                    and isinstance(sub.targets[0].value, ast.Name)
                    and sub.targets[0].value.id == target_name
                )
            )
        ):
            return True
    return False


def resolve_target_py_files(root: Path, targets: list[str] | tuple[str, ...]) -> list[tuple[str, Path]]:
    """Expand file/directory arguments into sorted `(repo_rel_posix, abs_path)` Python files."""
    if not targets:
        return [item for item in _iter_repo_py_files(root) if not _is_test_path(item[0])]

    resolved: dict[str, Path] = {}
    for raw in targets:
        candidate = Path(raw)
        abs_target = candidate.resolve() if candidate.is_absolute() else (root / candidate).resolve()
        if abs_target.is_file() and abs_target.suffix == ".py":
            rel = abs_target.relative_to(root).as_posix()
            resolved[rel] = abs_target
        elif abs_target.is_dir():
            for _rel, full in _iter_repo_py_files(abs_target):
                repo_rel = full.relative_to(root).as_posix()
                resolved[repo_rel] = full
    return sorted(resolved.items(), key=lambda x: x[0])


def inspect_targets(root: Path, targets: list[str] | tuple[str, ...]) -> list[FileInspection]:
    """Run deterministic repository reference indexing + intra-file AST analysis on `targets`."""
    root = root.resolve()
    all_py_files = _iter_repo_py_files(root)
    entrypoints = _collect_script_entrypoints(root)

    ref_index = _RepoReferenceIndex()
    file_sources: dict[str, str] = {}
    for rel_posix, full_path in all_py_files:
        try:
            src = full_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        file_sources[rel_posix] = src
        ref_index.index_file(rel_posix, src)

    target_files = resolve_target_py_files(root, targets)
    results: list[FileInspection] = []

    for rel_posix, full_path in target_files:
        source = file_sources.get(rel_posix)
        if source is None:
            try:
                source = full_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
        try:
            tree = ast.parse(source, filename=rel_posix)
        except SyntaxError:
            continue

        total_lines = len(source.splitlines())
        is_init = rel_posix.endswith("/__init__.py") or rel_posix == "__init__.py"
        has_main = _has_main_construct(tree)
        dunder_all = _extract_dunder_all(tree)
        mod_cands = _module_candidates(rel_posix)

        top_defs: list[ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef] = [
            stmt for stmt in tree.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        ]
        top_names = {d.name for d in top_defs}

        # Count intra-file references per top-level definition and from module-level statements
        callers_by_sym: dict[str, set[str]] = {name: set() for name in top_names}
        ref_count_by_sym: dict[str, int] = {name: 0 for name in top_names}

        for stmt in tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                owner = stmt.name
                # References in decorators & default arguments count as `<module>` registration/wiring
                header_nodes: list[ast.AST] = list(stmt.decorator_list)
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    header_nodes.extend(stmt.args.defaults)
                    header_nodes.extend(d for d in stmt.args.kw_defaults if d is not None)
                elif isinstance(stmt, ast.ClassDef):
                    header_nodes.extend(stmt.bases)
                    header_nodes.extend(stmt.keywords)

                for hnode in header_nodes:
                    for loaded in _collect_loaded_names(hnode):
                        if loaded in top_names and loaded != owner:
                            callers_by_sym[loaded].add("<module>")
                            ref_count_by_sym[loaded] += 1

                for bstmt in stmt.body:
                    for loaded in _collect_loaded_names(bstmt):
                        if loaded in top_names and loaded != owner:
                            callers_by_sym[loaded].add(owner)
                            ref_count_by_sym[loaded] += 1
            else:
                for loaded in _collect_loaded_names(stmt):
                    if loaded in top_names:
                        callers_by_sym[loaded].add("<module>")
                        ref_count_by_sym[loaded] += 1

        star_importers: set[str] = set()
        for mc in mod_cands:
            star_importers.update(ref_index.star_imports.get(mc, set()) - {rel_posix})

        symbols: list[SymbolFact] = []
        hints: list[AstHint] = []

        for def_node in top_defs:
            name = def_node.name
            start_ln = def_node.decorator_list[0].lineno if def_node.decorator_list else def_node.lineno
            end_ln = def_node.end_lineno or def_node.lineno
            kind = (
                "class"
                if isinstance(def_node, ast.ClassDef)
                else "async_function"
                if isinstance(def_node, ast.AsyncFunctionDef)
                else "function"
            )
            is_priv = name.startswith("_") and not (name.startswith("__") and name.endswith("__"))
            decs = [_decorator_label(d) for d in def_node.decorator_list]
            in_all = name in dunder_all
            is_ep = any((mc, name) in entrypoints for mc in mod_cands)

            ext_refs: set[str] = set()
            for mc in mod_cands:
                ext_refs.update(ref_index.direct_refs.get((mc, name), set()) - {rel_posix})
            if not is_priv and star_importers:
                ext_refs.update(star_importers)
            ext_refs.update(ref_index.dynamic_getattr_refs.get(name, set()))

            non_test_refs = sorted(f for f in ext_refs if not _is_test_path(f) and f != rel_posix)
            test_refs = sorted(f for f in ext_refs if _is_test_path(f) and f != rel_posix)
            same_file_getattr = rel_posix in ref_index.dynamic_getattr_refs.get(name, set())

            branches, max_nest = _compute_branch_and_nesting(def_node)
            intra_callers = sorted(callers_by_sym[name])
            intra_count = ref_count_by_sym[name]

            lock_reason: str | None = None
            if is_ep:
                lock_reason = "pyproject.toml script entrypoint"
            elif in_all:
                lock_reason = "exported in __all__"
            elif non_test_refs:
                lock_reason = f"referenced by {len(non_test_refs)} external module(s): {', '.join(non_test_refs[:3])}"
            elif test_refs:
                lock_reason = f"imported/tested by {len(test_refs)} test file(s): {', '.join(test_refs[:3])}"
            elif same_file_getattr:
                lock_reason = "referenced dynamically via getattr()"
            elif is_init:
                lock_reason = "defined in package __init__.py"
            elif decs:
                lock_reason = f"decorated ({', '.join(decs)})"
            elif name == "main" and has_main:
                lock_reason = "module main() entrypoint"
            elif not is_priv and not has_main and not _is_test_path(rel_posix):
                lock_reason = "public symbol in library module (escalate if deleting or changing signature)"

            auto_inline_safe = (
                lock_reason is None
                and kind in ("function", "async_function")
                and intra_count <= 1
                and len(intra_callers) <= 1
                and "<module>" not in intra_callers
            )

            fact = SymbolFact(
                name=name,
                kind=kind,
                start_line=start_ln,
                end_line=end_ln,
                line_count=max(1, end_ln - start_ln + 1),
                is_private=is_priv,
                decorators=decs,
                intra_file_callers=intra_callers,
                intra_file_ref_count=intra_count,
                external_ref_files=non_test_refs,
                test_ref_files=test_refs,
                in_dunder_all=in_all,
                is_entrypoint=is_ep,
                branch_score=branches,
                max_nesting=max_nest,
                auto_inline_safe=auto_inline_safe,
                lock_reason=lock_reason,
            )
            symbols.append(fact)

            if isinstance(def_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                hints.extend(_detect_function_hints(def_node, fact))

        results.append(
            FileInspection(
                path=rel_posix,
                total_lines=total_lines,
                has_main=has_main,
                is_init_file=is_init,
                symbols=symbols,
                hints=hints,
            )
        )

    return results


def render_inspection_markdown(inspections: list[FileInspection]) -> str:
    """Render human-readable Markdown summary of AST facts and local roughness hints."""
    lines: list[str] = ["# Polisher AST Inspection Report", ""]
    if not inspections:
        lines.append("対象 Python ファイルが見つかりませんでした。")
        return "\n".join(lines) + "\n"

    for info in inspections:
        main_badge = "has `main`" if info.has_main else "library module"
        lines.append(f"## `{info.path}` ({info.total_lines} lines, {main_badge})")
        lines.append("")
        if info.symbols:
            lines.append("| Symbol | Lines | Callers (in-file) | External/Test Refs | Inline/Remove Safe | Note |")
            lines.append("| --- | --- | --- | --- | --- | --- |")
            for sym in info.symbols:
                callers = ", ".join(sym.intra_file_callers) if sym.intra_file_callers else "-"
                if callers != "-":
                    callers = f"{callers} ({sym.intra_file_ref_count}x)"
                ext_total = len(sym.external_ref_files) + len(sym.test_ref_files)
                ext_str = f"{ext_total} file(s)" if ext_total else "0"
                safe_str = "YES" if sym.auto_inline_safe else "LOCKED" if sym.lock_reason else "body-only"
                note = sym.lock_reason or "file-closed"
                lines.append(
                    f"| `{sym.name}` | L{sym.start_line}-L{sym.end_line} | {callers} | {ext_str} | {safe_str} | {note} |"
                )
            lines.append("")

        if info.hints:
            lines.append("### AST Attention Anchors")
            for h in info.hints:
                lines.append(f"- **[{h.kind}]** L{h.line}-L{h.end_line} (`{h.symbol}`): {h.detail}")
            lines.append("")

    return "\n".join(lines) + "\n"
