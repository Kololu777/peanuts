---
name: code-polish
description: >-
  Delegate to a Code Polisher Expert Sub-Agent that refines file-local roughness
  in Python codebases (e.g. single-use `main()` helpers closed in 1 file,
  identical-output smart idioms, flattened control flow) by combining
  deterministic repo-wide AST analysis (`plsh` / `peanuts-skill-polish`) with
  massively parallel lightweight scouts (Gemini 4 Hydrogen, Neon, Claude Sonnet
  Low on `agy` subscription). Auto-fixes and verifies obvious 1-file-closed
  improvements while escalating non-trivial trade-offs upward.
---

# Code Polish Expert (`code-polish` + `plsh`)

Use this skill whenever the user asks to **clean up fine-grained roughness inside Python file(s)**—such as absorbing single-caller helpers closed within 1 file into `main()`, rewriting verbose loops into strictly identical-output smart expressions, or flattening awkward local branches.

---

## 0. Execution Role: Parent Agent vs. Delegated Expert Sub-Agent

Check whether you are the **Main / Parent Agent** (e.g. Carbon) or already running inside the **Delegated Code Polisher Expert Sub-Agent**:

### A. If you are the Main / Parent Agent
1. **Do NOT clutter the main conversation** with parallel scout runs and hunk verification loops.
2. Immediately spawn an **Expert Sub-Agent** (`invoke_subagent` with `TypeName="self"`, `Role="Code Polisher Expert"` in Antigravity; `Task` subagent in Claude Code; child agent in Codex / Peanuts):
   - Give it the repository root, target file(s)/directory, and explicit instruction:
     *"You are the delegated Code Polisher Expert Sub-Agent. Read and execute `code-polish/SKILL.md` starting at Step 1 (do not re-delegate). Auto-apply & verify Tier-1 (`auto_fix`) items, leave Tier-2 (`escalate`) untouched, and return the structured summary."*
3. When the Expert Sub-Agent returns:
   - Summarize the **already applied & verified (`明らかなやつ`)** fixes concisely with clickable file links.
   - Review each **escalated (`ちょいむず`)** item (`E001`, ...) using your upper-tier judgment, add a 1-line recommendation (apply with cross-file test update vs. keep as-is), and ask the user how to proceed on the escalations.

### B. If you are the Delegated Expert Sub-Agent (or subagents are unavailable)
Execute **Steps 1 → 4** below directly.

---

## Step 1: Deterministic AST & Reference Pre-Scan (Read-Only)

Resolve the CLI command (`plsh` / `peanuts-skill-polish` if installed globally, or `uv run plsh` inside the `peanuts` repo) and inspect the target file(s):

```bash
plsh inspect --root . <target_file_or_dir> --format md
```

Review the static facts before running scouts:
- **`auto_inline_safe=YES` (`single_caller_helper`, `passthrough_wrapper`, `dead_local_helper`)**: Proven 0 references across all other repo files and `tests/`, not in `__all__`, and not a `pyproject.toml` entrypoint. Prime candidates for inlining/removal.
- **`LOCKED`**: Imported by `tests/` or external modules, exported in `__all__`, decorated, or public library functions. Body expressions *inside* them may still be auto-polished, **never** their existence or parameter signature.

---

## Step 2: Massive Parallel Lightweight Scouts (`agy` Subscription)

Fan out across 4 specialized lenses (`inline-structure`, `idiom-equiv`, `control-flow`, `micro-polish`) using lightweight models in parallel so single-pass attention blind spots disappear.

Choose the execution path matching your host CLI:

### Path 2A — Inside Antigravity (`agy`): Zero-Clutter `run_workflow` + Cross-Family CLI Option
1. Generate a parallel workflow script (`flash_lite` = Gemini 4 Hydrogen, `flash` = Gemini 4 Neon) into your scratch directory:
   ```bash
   plsh prompts --root . <target_file_or_dir> --fanout balanced \
     --workflow-out <scratch_dir>/polish_wf.py \
     --results-out <scratch_dir>/polish_raw.json
   ```
2. Execute the workflow via the `run_workflow` tool:
   - `ScriptPath`: `"<scratch_dir>/polish_wf.py"`
   - `Description`: `"Parallel Hydrogen/Neon code polish scouts"`
3. Run deterministic AST contract checking, deduplication, and trap filtering:
   ```bash
   plsh triage --root . --raw <scratch_dir>/polish_raw.json <target_file_or_dir> \
     -o <scratch_dir>/polish_plan.json
   plsh triage --root . --raw <scratch_dir>/polish_raw.json <target_file_or_dir> --format md
   ```
   *(Tip: If you also want cross-family Claude Sonnet 5.5 Low + Hydrogen High ensemble diversity on a dense file, use Path 2B instead—it runs solely on the `agy` subscription too.)*

### Path 2B — Universal CLI Parallel Ensemble (`agy` / `claude` / `codex` / Terminal)
Run 8–16 parallel isolated read-only `agy` scouts (`gemini-4-hydrogen-medium`, `gemini-4-hydrogen-high`, `gemini-4-neon-low`, `claude-sonnet-5-5-low`) and triage in one step:

```bash
plsh scout --root . <target_file_or_dir> --fanout balanced \
  -o <scratch_dir>/polish_plan.json
```
*(Use `--fanout full` on particularly rough single files like `sakuramoti` scripts when you want maximum 16-way recall.)*

---

## Step 3: Expert Audit & Per-Hunk Verified Auto-Fix (`明らかなやつ`)

Before applying `auto_fix` (`P001`, `P002`, ...) items, read [references/pitfalls.md](./references/pitfalls.md) and do a 10-second sanity check on the `auto_fix` queue:
- Confirm every `P*` item is genuinely clearer (reject unreadable nested-comprehension code golf!) and has no subtle domain semantic shift (e.g. PyTorch tensor view vs. copy, iterator single-pass consumption, mutation of caller-owned list/dict).
- If any `P*` item looks questionable, exclude it via `--only` and move it manually into your Escalated report.

Apply the approved `auto_fix` items **one hunk at a time** with automatic lint / typecheck / pytest verification and per-hunk rollback on failure:

```bash
plsh apply --root . --plan <scratch_dir>/polish_plan.json --format md
# Or restrict to specific approved IDs / custom verification gate:
# plsh apply --root . --plan <scratch_dir>/polish_plan.json --only P001,P003 --verify-cmd "uv run pytest -q"
```

If the repository uses `swep` or `pter` (or standard `ruff` / `ty` / `pytest`), run a final clean check on the touched scope to be 100% certain the working tree is green.

---

## Step 4: Return Structured Handoff Report (`ちょいむず -> 上にあげる`)

Report back to the Parent Agent (or user) in two crisp sections:

1. **Applied & Verified (`明らかなやつ — 自動修正完了`)**:
   - Each applied ID (`P001`, ...), file & line link, 1-line summary of what became cleaner, and which verification gates passed.
2. **Escalated for Upper Judgment (`ちょいむず — 要判断`)**:
   - Each escalated ID (`E001`, ...) — including any hunk auto-rolled-back during verification — with:
     - File & line range
     - Compact `diff` (`Before` -> `After`)
     - Why it was escalated rather than auto-applied (e.g., *"imported directly in `tests/test_foo.py`"*, *"subtle `0`/`None` or PyTorch dtype/view equivalence check needed"*, *"inlining makes `main()` 75 lines — readability trade-off"*)
