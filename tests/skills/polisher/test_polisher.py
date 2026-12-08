"""Unit and integration tests for `skills.polisher` (`plsh` / `peanuts-skill-polish`)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from skills.polisher.applier import apply_triaged_plan
from skills.polisher.ast_inspector import inspect_targets
from skills.polisher.cli import main
from skills.polisher.lenses import ScoutJob, build_scout_jobs
from skills.polisher.models import ScoutCandidate
from skills.polisher.scout_runner import parse_raw_scout_runs, run_parallel_scouts
from skills.polisher.triage import triage_candidates


def _make_sample_repo(tmp_path: Path) -> Path:
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "0.1.0"\n\n[project.scripts]\ndemo-cli = "demo.app:main"\n',
        encoding="utf-8",
    )
    pkg = tmp_path / "src" / "demo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")

    (pkg / "app.py").write_text(
        """\
from __future__ import annotations


def _format_title(raw: str) -> str:
    return raw.strip().upper()


def _tested_helper(x: int) -> int:
    if x > 0:
        return True
    else:
        return False


def _registered_hook() -> str:
    return "ok"


HOOKS = {"default": _registered_hook}


def collect_positives(values: list[int], fallback: int | None = None) -> list[int]:
    out = []
    for v in values:
        if v > 0:
            out.append(v)
    limit = fallback if fallback is not None else 0
    return out if len(out) >= limit else []


def main() -> int:
    banner = _format_title("  sakuramoti  ")
    items = collect_positives([1, -2, 3])
    print(banner, items, _tested_helper(1))
    return 0
""",
        encoding="utf-8",
    )

    (pkg / "lib_math.py").write_text(
        """\
from __future__ import annotations


def public_api_score(xs: list[int]) -> int:
    total = 0
    for x in xs:
        total += x
    return total
""",
        encoding="utf-8",
    )

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_app.py").write_text(
        """\
from demo.app import _tested_helper, collect_positives


def test_helpers() -> None:
    assert _tested_helper(3) is True
    assert collect_positives([1, -1, 2], fallback=0) == [1, 2]
""",
        encoding="utf-8",
    )
    return tmp_path


def test_ast_inspector_detects_file_closed_helpers_and_test_locks(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    inspections = inspect_targets(repo, ["src/demo/app.py", "src/demo/lib_math.py"])
    by_path = {i.path: i for i in inspections}

    app_info = by_path["src/demo/app.py"]
    assert app_info.has_main is True
    syms = {s.name: s for s in app_info.symbols}

    # 1. `_format_title` is called once from `main` and unreferenced outside -> auto_inline_safe!
    assert syms["_format_title"].auto_inline_safe is True
    assert syms["_format_title"].intra_file_callers == ["main"]
    assert syms["_format_title"].lock_reason is None

    # 2. `_tested_helper` is imported in `tests/test_app.py` -> LOCKED!
    assert syms["_tested_helper"].auto_inline_safe is False
    assert syms["_tested_helper"].test_ref_files == ["tests/test_app.py"]
    assert syms["_tested_helper"].lock_reason is not None

    # 3. `_registered_hook` is referenced in module-level `HOOKS` dict -> not auto_inline_safe!
    assert "<module>" in syms["_registered_hook"].intra_file_callers
    assert syms["_registered_hook"].auto_inline_safe is False

    # 4. `main` is a pyproject.toml script entrypoint -> LOCKED!
    assert syms["main"].is_entrypoint is True
    assert syms["main"].lock_reason is not None

    # 5. `public_api_score` in library module without `main` -> signature/existence LOCKED!
    lib_info = by_path["src/demo/lib_math.py"]
    assert lib_info.has_main is False
    lib_syms = {s.name: s for s in lib_info.symbols}
    assert lib_syms["public_api_score"].lock_reason is not None

    hint_kinds = {h.kind for h in app_info.hints}
    assert "single_caller_helper" in hint_kinds
    assert "redundant_bool_return" in hint_kinds
    assert "manual_accumulator" in hint_kinds


def test_triage_separates_auto_fix_consensus_traps_and_locks(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    inspections = inspect_targets(repo, ["src/demo/app.py", "src/demo/lib_math.py"])

    raw_candidates = [
        # (A) Two distinct scouts find the exact same valid list-comprehension polish inside `collect_positives`
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=21,
            end_line=25,
            category="idiom_simplify",
            title="Use list comprehension in collect_positives",
            original_code="    out = []\n    for v in values:\n        if v > 0:\n            out.append(v)",
            replacement_code="    out = [v for v in values if v > 0]",
            equivalence_note="Identical list of positive integers in order.",
            risk="obvious",
            scout_id="S001",
            model="gemini-4-hydrogen-medium",
            lens="idiom-equiv",
        ),
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=21,
            end_line=25,
            category="idiom_simplify",
            title="Comprehension for positive filtering",
            original_code="    out = []\n    for v in values:\n        if v > 0:\n            out.append(v)",
            replacement_code="    out = [v for v in values if v > 0]",
            equivalence_note="Exact equivalence.",
            risk="obvious",
            scout_id="S002",
            model="claude-sonnet-5-5-low",
            lens="micro-polish",
        ),
        # (B) Body polish inside locked public library function (`public_api_score` signature preserved!) -> auto_fix
        ScoutCandidate(
            file="src/demo/lib_math.py",
            start_line=4,
            end_line=8,
            category="idiom_simplify",
            title="Replace manual sum loop with builtin sum()",
            original_code="    total = 0\n    for x in xs:\n        total += x\n    return total",
            replacement_code="    return sum(xs)",
            equivalence_note="Builtin sum(xs) starts at 0 and returns int.",
            risk="obvious",
            scout_id="S003",
            model="gemini-4-hydrogen-high",
            lens="idiom-equiv",
        ),
        # (C) Equivalence TRAP: replacing `is not None` with `or` (`fallback=0` would still be 0 here, or if default=10 breaks!)
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=26,
            end_line=26,
            category="idiom_simplify",
            title="Shorten fallback check",
            original_code="    limit = fallback if fallback is not None else 0",
            replacement_code="    limit = fallback or 0",
            equivalence_note="Shorter fallback.",
            risk="obvious",
            scout_id="S004",
            model="gemini-4-hydrogen-low",
            lens="idiom-equiv",
        ),
        # (D) LOCKED symbol signature change on `_tested_helper` (which `tests/test_app.py` imports) -> must escalate!
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=8,
            end_line=12,
            category="control_flow",
            title="Change _tested_helper signature while simplifying",
            original_code="def _tested_helper(x: int) -> int:\n    if x > 0:\n        return True\n    else:\n        return False",
            replacement_code="def _tested_helper(val: int) -> bool:\n    return val > 0",
            equivalence_note="Renamed positional/keyword parameter x -> val on test-imported helper.",
            risk="obvious",
            scout_id="S005",
            model="gemini-4-hydrogen-medium",
            lens="inline-structure",
        ),
        # (E) Invalid patch introducing unimported symbol `defaultdict` -> dropped completely!
        ScoutCandidate(
            file="src/demo/lib_math.py",
            start_line=4,
            end_line=8,
            category="idiom_simplify",
            title="Broken unimported identifier",
            original_code="    total = 0\n    for x in xs:\n        total += x\n    return total",
            replacement_code="    _ = defaultdict(int)\n    return sum(xs)",
            equivalence_note="Broken.",
            risk="obvious",
            scout_id="S006",
            model="gemini-4-hydrogen-low",
            lens="idiom-equiv",
        ),
        # (F) Half-inlined helper deletion: deletes `_format_title` without updating `main()` call site -> dropped!
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=4,
            end_line=5,
            category="inline_helper",
            title="Half-deleted helper leaving NameError in main",
            original_code="def _format_title(raw: str) -> str:\n    return raw.strip().upper()",
            replacement_code="",
            equivalence_note="Broken half-inline.",
            risk="obvious",
            scout_id="S007",
            model="gemini-4-hydrogen-low",
            lens="inline-structure",
        ),
        # (G) Identical full-file AST to (B) even with extra `def` header line & different category -> merges into (B)!
        ScoutCandidate(
            file="src/demo/lib_math.py",
            start_line=4,
            end_line=8,
            category="local_cleanup",
            title="Whole-function sum() rewrite",
            original_code="def public_api_score(xs: list[int]) -> int:\n    total = 0\n    for x in xs:\n        total += x\n    return total",
            replacement_code="def public_api_score(xs: list[int]) -> int:\n    return sum(xs)",
            equivalence_note="Same AST.",
            risk="obvious",
            scout_id="S008",
            model="claude-sonnet-5-5-low",
            lens="micro-polish",
        ),
    ]

    triaged = triage_candidates(repo, inspections, raw_candidates)
    auto_items = [i for i in triaged if i.decision == "auto_fix"]
    esc_items = [i for i in triaged if i.decision == "escalate"]

    # (A) and (B+G) should be auto_fix; (A) has consensus 2, (B+G) has consensus 2; (E) and (F) dropped!
    assert len(auto_items) == 2
    comp_item = next(i for i in auto_items if i.file == "src/demo/app.py")
    assert comp_item.consensus_count == 2
    assert len(comp_item.found_by) == 2

    sum_item = next(i for i in auto_items if i.file == "src/demo/lib_math.py")
    assert "return sum(xs)" in sum_item.replacement_code
    assert sum_item.consensus_count == 2

    # (C) truthiness trap and (D) locked test symbol must both be escalated (and (E) dropped!)
    assert len(esc_items) == 2
    esc_reasons = " | ".join(i.decision_reason for i in esc_items)
    assert "truthy" in esc_reasons
    assert "tests/test_app.py" in esc_reasons


def test_applier_keeps_passing_hunks_and_rolls_back_failing_hunk(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    app_file = repo / "src" / "demo" / "app.py"
    inspections = inspect_targets(repo, ["src/demo/app.py"])

    # Hunk 1 (upper lines): inline `_format_title` cleanly? No, let's make Hunk 1 subtly break a runtime assertion
    # while Hunk 2 (lower lines) cleanly simplifies `collect_positives`!
    cands = [
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=8,
            end_line=12,
            category="control_flow",
            title="Buggy invert in _tested_helper body",
            original_code="    if x > 0:\n        return True\n    else:\n        return False",
            replacement_code="    return x < 0",
            equivalence_note="Intentionally wrong to test verification rollback.",
            risk="obvious",
            scout_id="S1",
            model="gemini-4-hydrogen-medium",
            lens="control-flow",
        ),
        ScoutCandidate(
            file="src/demo/app.py",
            start_line=21,
            end_line=25,
            category="idiom_simplify",
            title="Clean list comprehension in collect_positives",
            original_code="    out = []\n    for v in values:\n        if v > 0:\n            out.append(v)",
            replacement_code="    out = [v for v in values if v > 0]",
            equivalence_note="Exact list comprehension.",
            risk="obvious",
            scout_id="S2",
            model="gemini-4-hydrogen-high",
            lens="idiom-equiv",
        ),
    ]

    items = triage_candidates(repo, inspections, cands)
    assert len([i for i in items if i.decision == "auto_fix"]) == 2

    verify_py = (
        f"{sys.executable} -c "
        "\"import sys; sys.path.insert(0, 'src'); "
        "from demo.app import _tested_helper, collect_positives; "
        "assert _tested_helper(5) is True; "
        'assert collect_positives([1, -2, 4]) == [1, 4]"'
    )

    records, escalations = apply_triaged_plan(repo, items, verify_cmds=[verify_py])
    by_status = {r.status: r for r in records}

    assert "applied" in by_status
    assert "rolled_back" in by_status
    assert by_status["applied"].title == "Clean list comprehension in collect_positives"
    assert by_status["rolled_back"].title == "Buggy invert in _tested_helper body"

    # Rolled-back hunk must be promoted into escalations with failure details
    assert len(escalations) == 1
    assert escalations[0].title == "Buggy invert in _tested_helper body"
    assert "自動ロールバック" in escalations[0].decision_reason

    final_src = app_file.read_text(encoding="utf-8")
    assert "out = [v for v in values if v > 0]" in final_src
    assert "return x < 0" not in final_src


def test_cli_workflow_generation_and_parallel_runner(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    wf_out = tmp_path / "scratch" / "wf.py"
    raw_out = tmp_path / "scratch" / "raw.json"
    plan_out = tmp_path / "scratch" / "plan.json"

    rc = main(
        [
            "prompts",
            "src/demo/lib_math.py",
            "--root",
            str(repo),
            "--fanout",
            "fast",
            "--workflow-out",
            str(wf_out),
            "--results-out",
            str(raw_out),
        ]
    )
    assert rc == 0
    assert wf_out.is_file()
    # Ensure generated `run_workflow` script is syntactically valid Python
    # (top-level `await` requires PyCF_ALLOW_TOP_LEVEL_AWAIT)
    import ast

    compile(
        wf_out.read_text(encoding="utf-8"),
        str(wf_out),
        "exec",
        flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
    )

    # Run parallel scout runner with a deterministic mock executor
    inspections = inspect_targets(repo, ["src/demo/lib_math.py"])
    jobs = build_scout_jobs(
        repo,
        inspections,
        models=("gemini-4-hydrogen-medium", "claude-sonnet-5-5-low"),
        fanout="fast",
    )
    assert len(jobs) == 4

    def _mock_exec(job: ScoutJob, cwd: Path, timeout: float) -> dict[str, object]:
        assert cwd.is_dir()
        assert timeout > 0
        return {
            "job_id": job.job_id,
            "file": job.file,
            "lens": job.lens,
            "model": job.model,
            "status": "ok",
            "candidates": [
                {
                    "file": "src/demo/lib_math.py",
                    "start_line": 4,
                    "end_line": 8,
                    "category": "idiom_simplify",
                    "title": "Use builtin sum()",
                    "original_code": "    total = 0\n    for x in xs:\n        total += x\n    return total",
                    "replacement_code": "    return sum(xs)",
                    "equivalence_note": "Identical integer sum.",
                    "risk": "obvious",
                }
            ],
        }

    raw_runs = run_parallel_scouts(jobs, max_workers=4, executor_fn=_mock_exec)
    parsed = parse_raw_scout_runs(raw_runs)
    assert len(parsed) == 4
    raw_out.write_text(json.dumps(raw_runs), encoding="utf-8")

    rc_triage = main(
        [
            "triage",
            "src/demo/lib_math.py",
            "--root",
            str(repo),
            "--raw",
            str(raw_out),
            "-o",
            str(plan_out),
        ]
    )
    assert rc_triage == 0
    plan_json = json.loads(plan_out.read_text(encoding="utf-8"))
    assert plan_json["summary"]["auto_fix_count"] == 1
    assert plan_json["items"][0]["consensus_count"] == 4

    rc_apply = main(
        [
            "apply",
            "--root",
            str(repo),
            "--plan",
            str(plan_out),
            "--verify-cmd",
            f"{sys.executable} -m py_compile src/demo/lib_math.py",
        ]
    )
    assert rc_apply == 0
    assert "return sum(xs)" in (repo / "src" / "demo" / "lib_math.py").read_text(encoding="utf-8")
