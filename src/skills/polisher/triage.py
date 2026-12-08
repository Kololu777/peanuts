"""Deterministic deduplication, AST contract checking, and `auto_fix` vs `escalate` triage."""

from __future__ import annotations

import ast
import builtins
import difflib
import sys
from pathlib import Path
from typing import Any

from skills.polisher.models import CategoryKind, FileInspection, ScoutCandidate, SymbolFact, TriagedItem

BUILTIN_NAMES: frozenset[str] = frozenset(dir(builtins))
MAX_AUTO_CHANGED_LINES = 40


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _locate_snippet(
    source: str,
    original_code: str,
    hinted_start: int,
) -> tuple[int, int, str, int, int] | None:
    """Find `original_code` in `source`, returning `(start_line, end_line, exact_slice, char_start, char_end)`."""
    norm_src = _normalize_newlines(source)
    norm_orig = _normalize_newlines(original_code)

    candidates_to_try = [norm_orig]
    stripped_nl = norm_orig.strip("\n")
    if stripped_nl and stripped_nl != norm_orig:
        candidates_to_try.append(stripped_nl)

    for needle in candidates_to_try:
        if not needle:
            continue
        matches: list[tuple[int, int, int]] = []
        pos = 0
        while True:
            idx = norm_src.find(needle, pos)
            if idx == -1:
                break
            start_ln = norm_src.count("\n", 0, idx) + 1
            matches.append((abs(start_ln - hinted_start), idx, start_ln))
            pos = idx + 1
        if not matches:
            continue
        matches.sort(key=lambda item: item[0])
        # Ambiguous duplicate match far from hinted_start -> unsafe
        if len(matches) > 1 and matches[0][0] == matches[1][0]:
            return None
        if len(matches) > 1 and matches[0][0] > 10:
            return None
        _, char_start, start_ln = matches[0]
        char_end = char_start + len(needle)
        end_ln = start_ln + needle.count("\n")
        return start_ln, end_ln, norm_src[char_start:char_end], char_start, char_end

    return None


def _apply_slice_replacement(source: str, char_start: int, char_end: int, replacement_code: str) -> str:
    norm_src = _normalize_newlines(source)
    norm_rep = _normalize_newlines(replacement_code)
    matched = norm_src[char_start:char_end]
    # Preserve trailing newline consistency with the matched slice
    if matched.endswith("\n") and norm_rep and not norm_rep.endswith("\n"):
        norm_rep += "\n"
    elif not matched.endswith("\n") and norm_rep.endswith("\n"):
        norm_rep = norm_rep[:-1]
    return norm_src[:char_start] + norm_rep + norm_src[char_end:]


def _changed_line_count(old_snippet: str, new_snippet: str) -> int:
    old_lines = _normalize_newlines(old_snippet).strip("\n").splitlines()
    new_lines = _normalize_newlines(new_snippet).strip("\n").splitlines()
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines)
    changed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            changed += max(i2 - i1, j2 - j1)
    return changed


def _signature_fingerprint(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[Any, ...]:
    args = fn.args
    return (
        type(fn).__name__,
        tuple(a.arg for a in args.posonlyargs),
        tuple(a.arg for a in args.args),
        args.vararg.arg if args.vararg else None,
        tuple(a.arg for a in args.kwonlyargs),
        args.kwarg.arg if args.kwarg else None,
        len(args.defaults),
        tuple(d is not None for d in args.kw_defaults),
    )


def _top_level_contracts(tree: ast.Module) -> dict[str, tuple[Any, ...]]:
    contracts: dict[str, tuple[Any, ...]] = {}
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            contracts[stmt.name] = _signature_fingerprint(stmt)
        elif isinstance(stmt, ast.ClassDef):
            methods: dict[str, tuple[Any, ...]] = {}
            for cstmt in stmt.body:
                if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not cstmt.name.startswith("_") or cstmt.name == "__init__":
                        methods[cstmt.name] = _signature_fingerprint(cstmt)
            contracts[stmt.name] = ("ClassDef", tuple(sorted(methods.items())))
    return contracts


def _all_known_identifiers(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                    *([node.args.vararg] if node.args.vararg else []),
                    *([node.args.kwarg] if node.args.kwarg else []),
                ):
                    names.add(arg.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                names.add((alias.asname or alias.name).split(".", 1)[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
    return names


def _bound_identifiers(tree: ast.AST) -> set[str]:
    bound: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            bound.add(node.id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            bound.add(node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for arg in (
                    *node.args.posonlyargs,
                    *node.args.args,
                    *node.args.kwonlyargs,
                    *([node.args.vararg] if node.args.vararg else []),
                    *([node.args.kwarg] if node.args.kwarg else []),
                ):
                    bound.add(arg.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound.add((alias.asname or alias.name).split(".", 1)[0])
        elif isinstance(node, ast.ExceptHandler) and node.name:
            bound.add(node.name)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)) and node.name:
            bound.add(node.name)
    return bound


def _imported_top_packages(tree: ast.AST) -> set[str]:
    pkgs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                pkgs.add(alias.name.split(".", 1)[0])
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            pkgs.add(node.module.split(".", 1)[0])
    return pkgs


def _count_ast_features(snippet: str) -> dict[str, int] | None:
    import textwrap

    dedented = textwrap.dedent(snippet)
    try:
        tree = ast.parse(dedented)
    except SyntaxError:
        return None
    counts = {"none_cmp": 0, "or_op": 0, "try": 0, "raise": 0, "await": 0, "yield": 0}
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare):
            has_is = any(isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops)
            has_none = (isinstance(node.left, ast.Constant) and node.left.value is None) or any(
                isinstance(c, ast.Constant) and c.value is None for c in node.comparators
            )
            if has_is and has_none:
                counts["none_cmp"] += 1
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            counts["or_op"] += 1
        elif isinstance(node, (ast.Try, ast.TryStar)):
            counts["try"] += 1
        elif isinstance(node, ast.Raise):
            counts["raise"] += 1
        elif isinstance(node, ast.Await):
            counts["await"] += 1
        elif isinstance(node, (ast.Yield, ast.YieldFrom)):
            counts["yield"] += 1
    return counts


def _detect_equivalence_traps(
    old_snippet: str,
    new_snippet: str,
    old_tree: ast.Module,
    new_tree: ast.Module,
) -> list[str]:
    traps: list[str] = []

    # 1. New third-party package imports not present in original file
    added_pkgs = _imported_top_packages(new_tree) - _imported_top_packages(old_tree)
    non_stdlib = sorted(p for p in added_pkgs if p not in sys.stdlib_module_names)
    if non_stdlib:
        traps.append(f"ファイル外の非標準ライブラリ import が追加されています: {', '.join(non_stdlib)}")

    # 2. Snippet-level semantic traps
    old_feat = _count_ast_features(old_snippet)
    new_feat = _count_ast_features(new_snippet)
    if old_feat is not None and new_feat is not None:
        if old_feat["none_cmp"] > new_feat["none_cmp"] and new_feat["or_op"] > old_feat["or_op"]:
            traps.append(
                "`is None` / `is not None` 判定が `or` (truthy 判定) に置換されており、"
                "`0` / `''` / `[]` / `False` で出力が変わる可能性があります"
            )
        if old_feat["try"] != new_feat["try"] or old_feat["raise"] != new_feat["raise"]:
            traps.append("例外処理 (`try` / `except` / `raise`) の数が変化しています")
        if old_feat["await"] != new_feat["await"] or old_feat["yield"] != new_feat["yield"]:
            traps.append("非同期 (`await`) またはジェネレータ (`yield`) の構造が変化しています")

    return traps


def _touched_symbols(inspection: FileInspection, start_line: int, end_line: int) -> list[SymbolFact]:
    touched: list[SymbolFact] = []
    for sym in inspection.symbols:
        if sym.start_line <= end_line and sym.end_line >= start_line:
            touched.append(sym)
    return touched


def _line_iou(a_start: int, a_end: int, b_start: int, b_end: int) -> float:
    inter_start = max(a_start, b_start)
    inter_end = min(a_end, b_end)
    if inter_end < inter_start:
        return 0.0
    inter = inter_end - inter_start + 1
    union = (a_end - a_start + 1) + (b_end - b_start + 1) - inter
    return inter / max(1, union)


class _EvaluatedCandidate:
    def __init__(
        self,
        *,
        candidate: ScoutCandidate,
        exact_start: int,
        exact_end: int,
        matched_code: str,
        new_ast_dump: str,
        changed_lines: int,
        locked_violations: list[str],
        traps: list[str],
        touched_names: list[str],
    ) -> None:
        self.candidate = candidate
        self.exact_start = exact_start
        self.exact_end = exact_end
        self.matched_code = matched_code
        self.new_ast_dump = new_ast_dump
        self.changed_lines = changed_lines
        self.locked_violations = locked_violations
        self.traps = traps
        self.touched_names = touched_names


def triage_candidates(
    root: Path,
    inspections: list[FileInspection],
    raw_candidates: list[ScoutCandidate],
) -> list[TriagedItem]:
    """Validate, deduplicate, and classify raw scout proposals into `auto_fix` vs `escalate`."""
    root = root.resolve()
    insp_by_file: dict[str, FileInspection] = {i.path: i for i in inspections}
    source_cache: dict[str, tuple[str, ast.Module]] = {}

    for rel_path in insp_by_file:
        full = root / rel_path
        if not full.is_file():
            continue
        try:
            src = _normalize_newlines(full.read_text(encoding="utf-8"))
            tree = ast.parse(src, filename=rel_path)
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        source_cache[rel_path] = (src, tree)

    valid_evals: list[_EvaluatedCandidate] = []

    for cand in raw_candidates:
        rel = cand.file.replace("\\", "/").lstrip("./")
        if rel not in source_cache or rel not in insp_by_file:
            # Try matching by basename if single target file
            matches = [k for k in source_cache if k.endswith(f"/{rel}") or k == rel]
            if len(matches) != 1:
                continue
            rel = matches[0]
            cand.file = rel

        source, old_tree = source_cache[rel]
        located = _locate_snippet(source, cand.original_code, cand.start_line)
        if located is None:
            continue
        exact_start, exact_end, matched_slice, char_start, char_end = located

        new_source = _apply_slice_replacement(source, char_start, char_end, cand.replacement_code)
        if new_source == source:
            continue

        try:
            new_tree = ast.parse(new_source, filename=rel)
        except SyntaxError:
            continue

        # formatting-only / identical AST check? Wait: some smart idioms intentionally change AST!
        # Only skip if normalized whitespace-stripped code is identical.
        if matched_slice.strip() == _normalize_newlines(cand.replacement_code).strip():
            continue

        # Check unbound identifiers introduced without import OR deleted symbols still referenced in file
        old_known = _all_known_identifiers(old_tree)
        old_bound = _bound_identifiers(old_tree)
        new_bound = _bound_identifiers(new_tree)
        removed_bound = old_bound - new_bound
        dangling_or_unbound = False
        for node in ast.walk(new_tree):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                ident = node.id
                if ident in removed_bound and ident not in BUILTIN_NAMES:
                    dangling_or_unbound = True
                    break
                if ident not in old_known and ident not in new_bound and ident not in BUILTIN_NAMES:
                    dangling_or_unbound = True
                    break
        if dangling_or_unbound:
            continue

        insp = insp_by_file[rel]
        old_contracts = _top_level_contracts(old_tree)
        new_contracts = _top_level_contracts(new_tree)

        locked_violations: list[str] = []
        for sym in insp.symbols:
            if sym.lock_reason is None:
                continue
            old_fp = old_contracts.get(sym.name)
            new_fp = new_contracts.get(sym.name)
            if old_fp is not None and new_fp != old_fp:
                action = "削除" if new_fp is None else "シグネチャ変更"
                locked_violations.append(f"`{sym.name}` ({sym.lock_reason}) の{action}")

        traps = _detect_equivalence_traps(matched_slice, cand.replacement_code, old_tree, new_tree)
        changed = _changed_line_count(matched_slice, cand.replacement_code)
        touched = [s.name for s in _touched_symbols(insp, exact_start, exact_end)]

        cand.start_line = exact_start
        cand.end_line = exact_end
        cand.original_code = matched_slice

        valid_evals.append(
            _EvaluatedCandidate(
                candidate=cand,
                exact_start=exact_start,
                exact_end=exact_end,
                matched_code=matched_slice,
                new_ast_dump=ast.dump(new_tree),
                changed_lines=changed,
                locked_violations=locked_violations,
                traps=traps,
                touched_names=touched,
            )
        )

    # Cluster overlapping proposals on the same file representing the same spot
    clusters: list[list[_EvaluatedCandidate]] = []
    for ev in valid_evals:
        placed = False
        for cluster in clusters:
            rep = cluster[0]
            if rep.candidate.file != ev.candidate.file:
                continue
            identical_ast = rep.new_ast_dump == ev.new_ast_dump
            iou = _line_iou(rep.exact_start, rep.exact_end, ev.exact_start, ev.exact_end)
            same_rep = (
                _normalize_newlines(rep.candidate.replacement_code).strip()
                == _normalize_newlines(ev.candidate.replacement_code).strip()
                and iou > 0.2
            )
            high_overlap = iou >= 0.70 or (iou >= 0.55 and rep.candidate.category == ev.candidate.category)
            if identical_ast or same_rep or high_overlap:
                cluster.append(ev)
                placed = True
                break
        if not placed:
            clusters.append([ev])

    preliminary: list[tuple[int, TriagedItem]] = []
    for cluster in clusters:
        # Sort members inside cluster: prefer zero lock violations, zero traps, obvious risk, fewer changed lines
        cluster.sort(
            key=lambda e: (
                len(e.locked_violations),
                len(e.traps),
                0 if e.candidate.risk == "obvious" else 1,
                e.changed_lines,
            )
        )
        best = cluster[0]
        found_by_set: list[str] = []
        distinct_scouts: set[str] = set()
        obvious_votes = 0
        for member in cluster:
            tag = ":".join(p for p in (member.candidate.model, member.candidate.lens) if p) or (
                member.candidate.scout_id or "scout"
            )
            if tag not in found_by_set:
                found_by_set.append(tag)
            scout_key = member.candidate.scout_id or tag
            distinct_scouts.add(scout_key)
            if member.candidate.risk == "obvious":
                obvious_votes += 1

        consensus = max(1, len(distinct_scouts))
        majority_obvious = obvious_votes * 2 >= len(cluster)

        decision = "auto_fix"
        reasons: list[str] = []

        if best.locked_violations:
            decision = "escalate"
            reasons.append("ロック対象シンボル変更: " + "; ".join(best.locked_violations))
        if best.traps:
            decision = "escalate"
            reasons.append("等価性要注意パターン: " + "; ".join(best.traps))
        if best.changed_lines > MAX_AUTO_CHANGED_LINES:
            decision = "escalate"
            reasons.append(f"変更行数が大きい ({best.changed_lines}行 > {MAX_AUTO_CHANGED_LINES}行)")
        if not majority_obvious and decision == "auto_fix":
            decision = "escalate"
            reasons.append("Scout が `moderate` (設計・エッジケース判断あり) と判定")

        if decision == "auto_fix":
            reason_str = f"1ファイル完結・外部/tests契約不変・等価トラップなし (changed={best.changed_lines}行, consensus={consensus})"
        else:
            reason_str = " / ".join(reasons)

        cat: CategoryKind = best.candidate.category
        preliminary.append(
            (
                best.changed_lines,
                TriagedItem(
                    item_id="",
                    decision="auto_fix" if decision == "auto_fix" else "escalate",
                    decision_reason=reason_str,
                    file=best.candidate.file,
                    start_line=best.exact_start,
                    end_line=best.exact_end,
                    category=cat,
                    title=best.candidate.title,
                    original_code=best.matched_code,
                    replacement_code=_normalize_newlines(best.candidate.replacement_code),
                    equivalence_note=best.candidate.equivalence_note,
                    consensus_count=consensus,
                    found_by=found_by_set,
                    trap_warnings=list(best.traps),
                    touched_symbols=list(best.touched_names),
                ),
            )
        )

    # Resolve line-range overlaps among `auto_fix` items (greedy by higher consensus, then fewer changed lines)
    auto_candidates = [pair for pair in preliminary if pair[1].decision == "auto_fix"]
    escalated_items = [pair[1] for pair in preliminary if pair[1].decision == "escalate"]

    auto_candidates.sort(key=lambda pair: (-pair[1].consensus_count, pair[0], pair[1].file, pair[1].start_line))
    accepted_auto: list[TriagedItem] = []

    for _, item in auto_candidates:
        conflict_with: TriagedItem | None = None
        for chosen in accepted_auto:
            if chosen.file == item.file and chosen.start_line <= item.end_line and chosen.end_line >= item.start_line:
                conflict_with = chosen
                break
        if conflict_with is None:
            accepted_auto.append(item)
        else:
            item.decision = "escalate"
            item.decision_reason = (
                f"同一箇所の別候補 (`L{conflict_with.start_line}-L{conflict_with.end_line}`: {conflict_with.title}) "
                "を優先適用したため上位確認用に保留"
            )
            escalated_items.append(item)

    accepted_auto.sort(key=lambda x: (x.file, x.start_line))
    escalated_items.sort(key=lambda x: (-x.consensus_count, x.file, x.start_line))

    final_items: list[TriagedItem] = []
    for idx, item in enumerate(accepted_auto, start=1):
        item.item_id = f"P{idx:03d}"
        final_items.append(item)
    for idx, item in enumerate(escalated_items, start=1):
        item.item_id = f"E{idx:03d}"
        final_items.append(item)

    return final_items


def render_plan_markdown(items: list[TriagedItem]) -> str:
    """Render a concise Markdown triage report separating `auto_fix` (`P*`) and `escalate` (`E*`)."""
    auto_items = [i for i in items if i.decision == "auto_fix"]
    esc_items = [i for i in items if i.decision == "escalate"]

    lines: list[str] = [
        "# Polisher Triage Plan",
        "",
        f"- **Auto-Fix (`明らかなやつ`)**: {len(auto_items)} 件",
        f"- **Escalate (`ちょいむず -> 上位へ`)**: {len(esc_items)} 件",
        "",
    ]

    if auto_items:
        lines.append("## 1. Auto-Fix Queue (`明らかなやつ`)")
        lines.append("")
        for item in auto_items:
            lines.append(
                f"### `{item.item_id}` [{item.category}] `{item.file}` L{item.start_line}-L{item.end_line}: {item.title}"
            )
            lines.append(f"- **判定根拠**: {item.decision_reason}")
            if item.equivalence_note:
                lines.append(f"- **出力等価性**: {item.equivalence_note}")
            lines.append(f"- **発見 Scout**: `{', '.join(item.found_by)}`")
            lines.append("")

    if esc_items:
        lines.append("## 2. Escalated to Upper Agent / Human (`ちょいむず`)")
        lines.append("")
        for item in esc_items:
            lines.append(
                f"### `{item.item_id}` [{item.category}] `{item.file}` L{item.start_line}-L{item.end_line}: {item.title}"
            )
            lines.append(f"- **エスカレーション理由**: {item.decision_reason}")
            if item.equivalence_note:
                lines.append(f"- **提案メモ**: {item.equivalence_note}")
            lines.append(f"- **発見 Scout**: `{', '.join(item.found_by)}`")
            lines.append("")
            lines.append("```diff")
            for dl in difflib.unified_diff(
                item.original_code.splitlines(),
                item.replacement_code.splitlines(),
                fromfile=f"a/{item.file}",
                tofile=f"b/{item.file}",
                lineterm="",
            ):
                lines.append(dl)
            lines.append("```")
            lines.append("")

    return "\n".join(lines) + "\n"
