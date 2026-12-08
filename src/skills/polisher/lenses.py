"""Scout lens definitions, AST-enriched prompt builders, and `agy` `run_workflow` script generator."""

from __future__ import annotations

import ast
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from skills.polisher.models import SCOUT_OUTPUT_SCHEMA, FileInspection

LENS_SPECS: dict[str, tuple[str, str]] = {
    "inline-structure": (
        "Single-use file-local helpers & over-abstraction",
        (
            "Focus ONLY on file-local structural simplifications:\n"
            "1. Helpers closed within this 1 file that are called only ONCE (especially `main()` helper functions "
            "that split sequential logic without reuse) -> inline them cleanly into their sole caller and remove the helper.\n"
            "   IMPORTANT: Never delete `def _helper(...)` without ALSO replacing its call site in the SAME candidate! "
            "To inline a helper into `main()`, `original_code` must span from `def _helper(...)` through the call site "
            "in `main()` (keeping any unrelated functions between them verbatim in `replacement_code`).\n"
            "2. Thin passthrough wrapper functions or dead unreferenced local helpers (`auto_inline_safe=YES`).\n"
            "3. If a helper has `[LOCKED]` status (imported by `tests/` or external modules) and inlining/removing it "
            'would still dramatically clean up the file, you MAY propose it ONLY with `"risk": "moderate"` so it is '
            "escalated to the upper agent rather than auto-applied."
        ),
    ),
    "idiom-equiv": (
        "Strictly identical-output idiomatic expressions",
        (
            "Focus ONLY on expressions and loops that produce **100% IDENTICAL output, return types, and side effects** "
            "when written more cleanly:\n"
            "1. Verbose accumulator `for` loops replaceable by list/dict/set comprehensions, `any()`, `all()`, `next()`, "
            "`sum()`, `min()`, `max()`, `enumerate()`, `zip()`, `dict.setdefault()`, `pathlib`, or string methods.\n"
            "2. If stdlib modules (e.g. `collections`, `itertools`) or libraries (e.g. `torch`, `numpy`) are ALREADY "
            "imported in this file, use their idiomatic constructs where clearly cleaner and identical in behavior.\n"
            "3. Do NOT introduce new third-party imports, and NEVER replace `x if x is not None else d` with `x or d`."
        ),
    ),
    "control-flow": (
        "Control-flow flattening & duplicate branch merge",
        (
            "Focus ONLY on local control-flow clarity within individual functions:\n"
            "1. Guard clauses (`if not ...: return` / `continue`) that flatten deep nesting.\n"
            "2. Duplicate trailing or leading statements across `if` / `else` branches that can be hoisted out.\n"
            "3. Redundant boolean returns (`if cond: return True / else: return False` -> `return bool(cond)`), "
            "redundant state flags, or tautological checks already guaranteed 2 lines above."
        ),
    ),
    "micro-polish": (
        "Local readability & redundant plumbing sweep",
        (
            "Perform an independent micro-polish pass for file-local roughness:\n"
            "1. Single-use intermediate variables that obscure rather than clarify.\n"
            "2. Repeated identical sub-expressions or clunky dict/tuple unpacking.\n"
            "3. Verbose string formatting or dead local branches inside a function.\n"
            "Keep function public signatures unchanged unless marked `auto_inline_safe=YES`."
        ),
    ),
}

ALL_LENSES: tuple[str, ...] = ("inline-structure", "idiom-equiv", "control-flow", "micro-polish")
CHUNK_THRESHOLD_LINES = 360
CHUNK_TARGET_LINES = 220


@dataclass(slots=True)
class ScoutJob:
    """A single stateless read-only scout prompt unit."""

    job_id: str
    file: str
    lens: str
    model: str
    workflow_tier: str
    role: str
    window_label: str
    prompt: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _number_lines(lines: list[str], start_line: int) -> str:
    return "\n".join(f"{idx:>5} | {line}" for idx, line in enumerate(lines, start=start_line))


def _extract_import_header(source: str, max_line: int = 60) -> str:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return ""
    src_lines = source.splitlines()
    import_lines: list[str] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)) and stmt.lineno <= max_line:
            end_ln = stmt.end_lineno or stmt.lineno
            import_lines.extend(src_lines[stmt.lineno - 1 : end_ln])
    return "\n".join(import_lines)


def _build_windows(source: str, inspection: FileInspection, lens: str) -> list[tuple[int, int, str]]:
    """Return `(start_line, end_line, numbered_excerpt)` windows for a file and lens."""
    lines = source.splitlines()
    total = len(lines)
    if total == 0:
        return []

    # Structure lens needs whole-file visibility to connect helpers with `main()` / callers
    if total <= CHUNK_THRESHOLD_LINES or lens == "inline-structure" or not inspection.symbols:
        capped_end = min(total, 950)
        return [(1, capped_end, _number_lines(lines[:capped_end], 1))]

    windows: list[tuple[int, int, str]] = []
    cur_start: int | None = None
    cur_end = 0

    for sym in inspection.symbols:
        if cur_start is None:
            cur_start = sym.start_line
            cur_end = sym.end_line
            continue
        if sym.end_line - cur_start + 1 <= CHUNK_TARGET_LINES:
            cur_end = sym.end_line
        else:
            windows.append((cur_start, cur_end, _number_lines(lines[cur_start - 1 : cur_end], cur_start)))
            cur_start = sym.start_line
            cur_end = sym.end_line

    if cur_start is not None:
        windows.append((cur_start, cur_end, _number_lines(lines[cur_start - 1 : cur_end], cur_start)))

    return windows


def _format_ast_context(inspection: FileInspection, win_start: int, win_end: int) -> str:
    lines: list[str] = []
    lines.append(
        f"File: `{inspection.path}` (total_lines={inspection.total_lines}, "
        f"module_kind={'CLI/script (has main)' if inspection.has_main else 'library module'})"
    )
    relevant_syms = [s for s in inspection.symbols if s.start_line <= win_end and s.end_line >= win_start]
    if relevant_syms:
        lines.append("\nTop-level symbol safety table (computed via repo-wide & `tests/` AST scan):")
        for sym in relevant_syms:
            status = (
                "auto_inline_safe=YES"
                if sym.auto_inline_safe
                else f"LOCKED ({sym.lock_reason})"
                if sym.lock_reason
                else "file-local"
            )
            callers = ", ".join(sym.intra_file_callers) if sym.intra_file_callers else "none"
            lines.append(
                f"- `{sym.name}` (L{sym.start_line}-L{sym.end_line}, {sym.kind}): "
                f"in-file callers=[{callers}] ({sym.intra_file_ref_count}x) | {status}"
            )

    relevant_hints = [h for h in inspection.hints if h.line <= win_end and h.end_line >= win_start]
    if relevant_hints:
        lines.append("\nDeterministic AST attention anchors in this window:")
        for h in relevant_hints:
            lines.append(f"- [{h.kind}] L{h.line}-L{h.end_line} (`{h.symbol}`): {h.detail}")

    return "\n".join(lines)


def build_scout_prompt(
    *,
    inspection: FileInspection,
    source: str,
    lens: str,
    win_start: int,
    win_end: int,
    numbered_code: str,
) -> str:
    lens_title, lens_instructions = LENS_SPECS[lens]
    ast_ctx = _format_ast_context(inspection, win_start, win_end)
    import_hdr = _extract_import_header(source) if win_start > 1 else ""
    import_section = (
        f"\nFile top-level imports (for reference only):\n```python\n{import_hdr}\n```\n" if import_hdr else ""
    )

    return (
        f"You are a Python Code Polisher Scout running lens `{lens}` ({lens_title}).\n"
        "Your job is to spot concrete, high-value micro-simplifications inside this SINGLE Python file.\n\n"
        f"## Lens Instructions\n{lens_instructions}\n\n"
        "## Hard Constraints (CRITICAL)\n"
        '1. Output MUST conform strictly to the JSON schema (`{"candidates": [...]}`). If nothing genuinely improves '
        'clarity without changing behavior, return `{"candidates": []}`.\n'
        "2. `original_code` MUST be copied VERBATIM from the source below WITHOUT the `12345 | ` line-number prefix, "
        "preserving exact leading indentation and blank lines so an exact substring match succeeds.\n"
        "3. `replacement_code` MUST preserve the exact outer indentation of `original_code` and produce valid Python.\n"
        "4. Behavior, stdout/stderr, return values, and raised exceptions MUST remain 100% identical.\n"
        '   - Set `"risk": "obvious"` ONLY when equivalence is indisputable, closed in 1 file, and touches no `[LOCKED]` symbol signature/existence.\n'
        '   - Set `"risk": "moderate"` when there is a readability trade-off, edge-case subtlety, or `[LOCKED]` symbol impact (these will be escalated upward instead of auto-edited).\n'
        "5. Do NOT propose pure comment removals, docstring edits, or unreadable code-golf one-liners.\n"
        "6. Do NOT call any tools (`read_file`, `run_command`, search, etc.). All required source lines and repo-wide "
        "AST facts are already provided below—respond / call `finish` immediately in a single turn.\n\n"
        f"## Static AST Facts\n{ast_ctx}\n"
        f"{import_section}\n"
        f"## Source Window (`{inspection.path}` L{win_start}-L{win_end})\n"
        f"```python\n{numbered_code}\n```\n"
    )


def build_scout_jobs(
    root: Path,
    inspections: list[FileInspection],
    *,
    models: tuple[str, ...],
    lenses: tuple[str, ...] = ALL_LENSES,
    fanout: str = "balanced",
) -> list[ScoutJob]:
    """Create parallel `ScoutJob` items across `(file_window × lens × model)`.

    - `fanout="balanced"`: pairs each lens with 2 distinct models from `models` (8 jobs per window with 4 lenses).
    - `fanout="full"`: runs the full Cartesian product `lenses × models`.
    - `fanout="fast"`: runs 1 model per lens (round-robin across `models`, 4 jobs per window).
    """
    root = root.resolve()
    if not models:
        models = ("gemini-4-hydrogen-medium",)

    jobs: list[ScoutJob] = []
    seq = 0

    for insp in inspections:
        full_path = root / insp.path
        if not full_path.is_file():
            continue
        try:
            source = full_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        for lens_idx, lens in enumerate(lenses):
            if lens not in LENS_SPECS:
                continue
            windows = _build_windows(source, insp, lens)
            if fanout == "full":
                chosen_models = list(models)
            elif fanout == "fast":
                chosen_models = [models[lens_idx % len(models)]]
            else:
                # balanced: 2 distinct models per lens (if >=2 models available)
                first_m = models[lens_idx % len(models)]
                if len(models) >= 2:
                    second_m = models[(lens_idx + 1) % len(models)]
                    chosen_models = [first_m, second_m]
                else:
                    chosen_models = [first_m]

            for win_start, win_end, numbered in windows:
                prompt = build_scout_prompt(
                    inspection=insp,
                    source=source,
                    lens=lens,
                    win_start=win_start,
                    win_end=win_end,
                    numbered_code=numbered,
                )
                win_label = f"L{win_start}-L{win_end}"
                for model_name in chosen_models:
                    seq += 1
                    wf_tier = "flash_lite" if "hydrogen" in model_name or "lite" in model_name else "flash"
                    short_file = Path(insp.path).name
                    jobs.append(
                        ScoutJob(
                            job_id=f"S{seq:03d}",
                            file=insp.path,
                            lens=lens,
                            model=model_name,
                            workflow_tier=wf_tier,
                            role=f"Scout {short_file} [{lens}] ({wf_tier})",
                            window_label=win_label,
                            prompt=prompt,
                        )
                    )

    return jobs


def generate_agy_workflow_script(jobs: list[ScoutJob], results_out_path: Path) -> str:
    """Generate a standalone `run_workflow` Python script using `flash_lite` (Hydrogen) & `flash` (Neon) in parallel."""
    serialized_jobs = [
        {
            "job_id": j.job_id,
            "file": j.file,
            "lens": j.lens,
            "model": j.workflow_tier,
            "role": j.role,
            "prompt": j.prompt,
        }
        for j in jobs
    ]
    jobs_json = json.dumps(serialized_jobs, ensure_ascii=False, indent=2)
    schema_json = json.dumps(SCOUT_OUTPUT_SCHEMA, ensure_ascii=False)
    out_str = json.dumps(str(results_out_path.resolve()))

    return f"""# Auto-generated by `peanuts-skill-polish prompts --workflow-out`
import json
from pathlib import Path

JOBS = json.loads({json.dumps(jobs_json)})
SCHEMA = json.loads({json.dumps(schema_json)})
OUT_PATH = Path({out_str})

phase("Parallel Polish Scouts")
log(f"Launching {{len(JOBS)}} parallel lightweight scouts (Hydrogen / Neon)...")


async def _run_scout(job):
    try:
        res = await agent(
            prompt=job["prompt"],
            schema=SCHEMA,
            role=f"{{job['job_id']}} {{job['role']}}",
            type_name="research",
            model=job["model"],
        )
        cands = res.get("candidates", []) if isinstance(res, dict) else []
        return {{
            "job_id": job["job_id"],
            "file": job["file"],
            "lens": job["lens"],
            "model": job["model"],
            "status": "ok",
            "candidates": cands,
        }}
    except Exception as exc:
        return {{
            "job_id": job["job_id"],
            "file": job["file"],
            "lens": job["lens"],
            "model": job["model"],
            "status": "error",
            "error": str(exc),
            "candidates": [],
        }}


results = await parallel(JOBS, _run_scout)
OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
OUT_PATH.write_text(json.dumps({{"runs": results}}, ensure_ascii=False, indent=2) + "\\n", encoding="utf-8")

total_cands = sum(len(r.get("candidates", [])) for r in results)
ok_runs = sum(1 for r in results if r.get("status") == "ok")
log(f"Completed {{ok_runs}}/{{len(JOBS)}} scouts -> {{total_cands}} raw candidate(s) written to {{OUT_PATH}}")
print(json.dumps({{"results_path": str(OUT_PATH), "ok_runs": ok_runs, "total_runs": len(JOBS), "raw_candidates": total_cands}}))
"""
