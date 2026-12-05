---
name: dead-code-sweep
description: >-
  Use this skill to investigate, triage, and safely remove dead code across
  Python, JavaScript/TypeScript, and Rust repositories—especially libraries,
  CLI tools, and ML/web frameworks. Follows a pstack-style workflow:
  Collect (deterministic static tools via peanuts-tool-dead-code) ->
  Agent Triage (read-only) -> Human Approval -> Execute & Verify.
---

# Dead Code Sweep (Collect -> Triage -> Execute)

Follow **subtract before you add**: remove confirmed dead code, test-only zombies,
and stale compatibility shims before layering new features or refactors on top.

Never delete code during collection or triage. Always present evidence first and
wait for human approval unless the user explicitly instructed autonomous deletion.

---

## Step 1: Collect (Deterministic, Read-Only)

Run `peanuts-tool-dead-code` from the repository root (if running inside the
`peanuts` repo without global install, prefix with `uv run`). When refactoring
or adding a feature to a specific module, pass `--scope` to focus only on the
area you are about to touch.

```bash
peanuts-tool-dead-code --root . --format json
# Scoped to a target module:
peanuts-tool-dead-code --root . --scope src/target_pkg --format json
```

Useful flags:
- `--lang python,js,rust`: override auto-detection (`pyproject.toml` / `package.json` / `Cargo.toml`).
- `--format markdown`: produce a human-readable table directly.
- `--fast`: skip two-pass test-only differential scans on large repos.
- `--min-confidence 80`: raise Vulture's confidence threshold if noisy.

Check the `detectors` array in the output:
- If a key detector (`vulture`, `deptry`, `knip`, `cargo-machete`) is `missing`,
  report it to the user with its install hint, and proceed with the remaining
  detectors.

---

## Step 2: Agent Triage (Read-Only)

Inspect the candidate findings in context—do **not** trust static detectors
blindly, especially in frameworks and libraries. Read
[false_positives.md](./references/false_positives.md) before classifying candidates.

For each candidate (or logical group of candidates), verify:
1. **Public API boundary**: Is it exported via `__all__`, `index.ts`, `package.json#exports`,
   `lib.rs`, `[project.scripts]`, or documented in `README` / `docs/`?
2. **Dynamic & framework dispatch**: Is it invoked via decorators, registries,
   `getattr` / `importlib`, FastAPI routes, Textual `on_*`/`action_*`/`watch_*`,
   PyTorch `forward`, `#[pyfunction]`, proc-macros, or `#[cfg(feature = ...)]`?
3. **Test-only zombies (`kind: test_only`)**: Referenced only in `tests/` and
   NOT part of the public API? These are prime deletion candidates (delete both
   the implementation and its obsolete unit tests).
4. **Recent WIP**: Check `last_touched_days`. Files touched in the last few days
   may be active work-in-progress—never classify as auto-safe without asking.
5. **Deprecations & version guards**: Check `requires-python` / MSRV / release
   version to see whether the compatibility branch is actually past its cutoff.

Classify every item into exactly one bucket and present a compact report using
the collector IDs (`F001`, `F002`, ...):

- **A. Safe to delete**: Internal-only, zero dynamic/public references, clear
  test-only zombies, obvious unused imports/dependencies/commented-out blocks.
- **B. Needs design decision**: Potential public API, extension hook, recent WIP,
  or deprecation/version shim whose removal affects compatibility.
- **C. False positive (whitelist/ignore candidate)**: Legitimately used via
  framework conventions or dynamic dispatch; suggest the exact ignore/whitelist
  entry to silence future noise.

Each row must include a **1-line evidence note** (why it is safe, ambiguous, or
a false positive). Then **stop and ask the user** which IDs to execute (e.g.,
"A は全削除、B は F004 だけ残す、C は ignore 追記で進めてよいですか？").

---

## Step 3: Execute & Verify (Approved Items Only)

After the user approves specific IDs:

1. **Remove approved Category A/B items cleanly**:
   - Delete the symbol/file/dependency AND its orphaned mocks, fixtures,
     test-only unit tests, and stale doc/config references.
   - **Never** silence warnings by adding `# noqa`, `# type: ignore`,
     `// eslint-disable`, `@ts-ignore`, or `#[allow(dead_code)]`.
2. **Update ignore/whitelist configs for approved Category C items** (see
   [false_positives.md](./references/false_positives.md)).
3. **Run language verification gates** before finishing:
   - **Python**: `ruff check`, type checker (`ty check` / `mypy` / `pyright`), `pytest`
   - **JS / TS**: `tsc --noEmit`, `knip`, project test suite
   - **Rust**: `cargo clippy --all-targets`, `cargo test`
4. **Re-run `peanuts-tool-dead-code`** on the same `--scope` to confirm the
   targeted findings are gone and no new orphaned helpers were left behind.
