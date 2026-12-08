"""Per-hunk atomic applier with verification gate and automatic rollback on failure."""

from __future__ import annotations

import ast
import difflib
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path
from typing import Any

from skills.polisher.models import AppliedRecord, TriagedItem


def detect_default_verify_commands(root: Path, modified_rel_file: str) -> list[list[str]]:
    """Auto-detect fast, non-mutating verification commands (`ruff`, `ty`, matching `pytest`) for `root`."""
    root = root.resolve()
    cmds: list[list[str]] = []

    has_uv = shutil.which("uv") is not None and (root / "pyproject.toml").is_file()
    venv_bin = root / ".venv" / "bin"

    def _tool_prefix(binary: str) -> list[str] | None:
        if (venv_bin / binary).is_file():
            return [str(venv_bin / binary)]
        if has_uv:
            return ["uv", "run", binary]
        found = shutil.which(binary)
        return [found] if found else None

    pyproject_data: dict[str, Any] = {}
    pyproject_path = root / "pyproject.toml"
    if pyproject_path.is_file():
        try:
            pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            pyproject_data = {}

    raw_tool = pyproject_data.get("tool")
    tool_cfg: dict[str, Any] = raw_tool if isinstance(raw_tool, dict) else {}

    # 1. Ruff lint on the touched file
    ruff_cmd = _tool_prefix("ruff")
    if ruff_cmd is not None and ("ruff" in tool_cfg or (root / "ruff.toml").is_file() or shutil.which("ruff")):
        cmds.append([*ruff_cmd, "check", modified_rel_file])

    # 2. Type checker (`ty` if configured in pyproject.toml)
    if "ty" in tool_cfg:
        ty_cmd = _tool_prefix("ty")
        if ty_cmd is not None:
            cmds.append([*ty_cmd, "check", modified_rel_file])

    # 3. Targeted pytest file(s) matching `test_<stem>.py` if present
    stem = Path(modified_rel_file).stem
    tests_dir = root / "tests"
    if stem != "__init__" and tests_dir.is_dir():
        matching_tests = sorted(
            p.relative_to(root).as_posix() for p in tests_dir.rglob(f"test_{stem}*.py") if p.is_file()
        )
        if matching_tests:
            pytest_cmd = _tool_prefix("pytest")
            if pytest_cmd is not None:
                cmds.append([*pytest_cmd, "-q", *matching_tests[:4]])

    return cmds


def _run_verification_gates(
    root: Path,
    rel_file: str,
    explicit_verify_cmds: list[str] | None,
    timeout_seconds: float,
) -> tuple[bool, str]:
    commands: list[list[str]]
    if explicit_verify_cmds:
        commands = [shlex.split(cmd) for cmd in explicit_verify_cmds if cmd.strip()]
    else:
        commands = detect_default_verify_commands(root, rel_file)

    for argv in commands:
        if not argv:
            continue
        try:
            proc = subprocess.run(
                argv,
                cwd=root,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except FileNotFoundError:
            # Optional auto-detected tool not installed in this venv -> skip cleanly unless explicitly requested
            if explicit_verify_cmds:
                return False, f"verification binary not found: {argv[0]}"
            continue
        except subprocess.TimeoutExpired:
            return False, f"verification timed out ({timeout_seconds}s): {' '.join(argv)}"

        if proc.returncode != 0:
            combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            excerpt = "\n".join(combined.splitlines()[-10:])
            return False, f"`{' '.join(argv)}` exited {proc.returncode}: {excerpt}"

    return True, "verified"


def _apply_single_hunk_to_text(source: str, item: TriagedItem) -> str | None:
    norm_src = source.replace("\r\n", "\n").replace("\r", "\n")
    needle = item.original_code.replace("\r\n", "\n").replace("\r", "\n")
    replacement = item.replacement_code.replace("\r\n", "\n").replace("\r", "\n")

    if not needle:
        return None

    # Find occurrences and anchor closest to item.start_line
    matches: list[tuple[int, int]] = []
    pos = 0
    while True:
        idx = norm_src.find(needle, pos)
        if idx == -1:
            break
        ln = norm_src.count("\n", 0, idx) + 1
        matches.append((abs(ln - item.start_line), idx))
        pos = idx + 1

    if not matches:
        return None
    matches.sort(key=lambda pair: pair[0])
    if len(matches) > 1 and matches[0][0] == matches[1][0]:
        return None

    _, char_start = matches[0]
    char_end = char_start + len(needle)

    if needle.endswith("\n") and replacement and not replacement.endswith("\n"):
        replacement += "\n"
    elif not needle.endswith("\n") and replacement.endswith("\n"):
        replacement = replacement[:-1]

    return norm_src[:char_start] + replacement + norm_src[char_end:]


def apply_triaged_plan(
    root: Path,
    items: list[TriagedItem],
    *,
    only_ids: set[str] | None = None,
    verify_cmds: list[str] | None = None,
    dry_run: bool = False,
    verify_timeout: float = 90.0,
) -> tuple[list[AppliedRecord], list[TriagedItem]]:
    """Apply `auto_fix` items bottom-to-top per file, rolling back any hunk that fails AST or verification gates.

    Returns `(records, updated_escalations)` where any rolled-back hunk is appended to `updated_escalations`.
    """
    root = root.resolve()
    records: list[AppliedRecord] = []
    escalated: list[TriagedItem] = [
        i for i in items if i.decision == "escalate" and (not only_ids or i.item_id not in only_ids)
    ]

    candidates = [
        i
        for i in items
        if (only_ids is not None and i.item_id in only_ids) or (only_ids is None and i.decision == "auto_fix")
    ]

    by_file: dict[str, list[TriagedItem]] = {}
    for item in candidates:
        by_file.setdefault(item.file, []).append(item)

    for rel_file, file_items in sorted(by_file.items()):
        # Descending start_line so earlier edits in the loop never shift line offsets above them
        file_items.sort(key=lambda x: x.start_line, reverse=True)
        full_path = root / rel_file
        if not full_path.is_file():
            for item in file_items:
                records.append(
                    AppliedRecord(
                        item_id=item.item_id,
                        file=rel_file,
                        status="skipped_conflict",
                        title=item.title,
                        detail="target file not found",
                    )
                )
            continue

        current_text = full_path.read_text(encoding="utf-8")

        for item in file_items:
            updated_text = _apply_single_hunk_to_text(current_text, item)
            if updated_text is None:
                records.append(
                    AppliedRecord(
                        item_id=item.item_id,
                        file=rel_file,
                        status="skipped_conflict",
                        title=item.title,
                        detail="target snippet no longer matched uniquely on disk",
                    )
                )
                continue

            try:
                ast.parse(updated_text, filename=rel_file)
            except SyntaxError as exc:
                records.append(
                    AppliedRecord(
                        item_id=item.item_id,
                        file=rel_file,
                        status="rolled_back",
                        title=item.title,
                        detail=f"SyntaxError after apply: {exc}",
                    )
                )
                continue

            if dry_run:
                records.append(
                    AppliedRecord(
                        item_id=item.item_id,
                        file=rel_file,
                        status="dry_run",
                        title=item.title,
                        detail="AST parse OK (dry-run, disk untouched)",
                    )
                )
                continue

            # Write atomically, run verification gate, rollback immediately on failure
            full_path.write_text(updated_text, encoding="utf-8")
            ok, msg = _run_verification_gates(root, rel_file, verify_cmds, verify_timeout)
            if ok:
                current_text = updated_text
                records.append(
                    AppliedRecord(
                        item_id=item.item_id,
                        file=rel_file,
                        status="applied",
                        title=item.title,
                        detail=msg,
                    )
                )
            else:
                full_path.write_text(current_text, encoding="utf-8")
                records.append(
                    AppliedRecord(
                        item_id=item.item_id,
                        file=rel_file,
                        status="rolled_back",
                        title=item.title,
                        detail=msg,
                    )
                )
                rolled_copy = TriagedItem(
                    item_id=item.item_id,
                    decision="escalate",
                    decision_reason=f"自動修正後の検証ゲート失敗により自動ロールバック: {msg}",
                    file=item.file,
                    start_line=item.start_line,
                    end_line=item.end_line,
                    category=item.category,
                    title=item.title,
                    original_code=item.original_code,
                    replacement_code=item.replacement_code,
                    equivalence_note=item.equivalence_note,
                    consensus_count=item.consensus_count,
                    found_by=list(item.found_by),
                    trap_warnings=list(item.trap_warnings),
                    touched_symbols=list(item.touched_symbols),
                )
                escalated.append(rolled_copy)

    records.sort(key=lambda r: r.item_id)
    return records, escalated


def render_execution_report_markdown(records: list[AppliedRecord], escalations: list[TriagedItem]) -> str:
    """Render the final handoff summary for the parent agent (e.g., Carbon) or human."""
    applied = [r for r in records if r.status == "applied"]
    rolled = [r for r in records if r.status == "rolled_back"]
    dry = [r for r in records if r.status == "dry_run"]
    skipped = [r for r in records if r.status == "skipped_conflict"]

    lines: list[str] = [
        "# Code Polisher Execution Summary",
        "",
        f"- **自動修正・検証済み (`applied`)**: {len(applied)} 件",
        f"- **検証失敗により自動ロールバック (`rolled_back`)**: {len(rolled)} 件",
        f"- **上位エージェント判断へエスカレーション (`escalated`)**: {len(escalations)} 件",
    ]
    if dry:
        lines.append(f"- **Dry-Run 確認のみ**: {len(dry)} 件")
    if skipped:
        lines.append(f"- **競合スキップ**: {len(skipped)} 件")
    lines.append("")

    if applied or dry:
        lines.append("## 1. 自動修正完了 (`明らかなやつ`)")
        lines.append("")
        for rec in applied + dry:
            lines.append(f"- **`{rec.item_id}`** (`{rec.file}`): {rec.title} — *{rec.status}* ({rec.detail})")
        lines.append("")

    if escalations:
        lines.append("## 2. 上位へエスカレーション (`ちょいむず` — 要判断)")
        lines.append("")
        for item in escalations:
            lines.append(
                f"### `{item.item_id}` [{item.category}] `{item.file}` L{item.start_line}-L{item.end_line}: {item.title}"
            )
            lines.append(f"- **理由**: {item.decision_reason}")
            if item.equivalence_note:
                lines.append(f"- **等価性・意図メモ**: {item.equivalence_note}")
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
