# Framework & Library False-Positive Reference

Static dead-code tools flag code that has no direct static call site. In
libraries, CLI tools, and ML/web frameworks, check these patterns before marking
a candidate as safe to delete.

---

## Python

Common legitimate non-static entrypoints:
- **Public API exports**: symbols listed in `__all__`, re-exported in `__init__.py`, or referenced in `README` / `docs/`.
- **Packaging entrypoints**: `[project.scripts]`, `[project.entry-points.*]` in `pyproject.toml`.
- **Web / CLI frameworks**:
  - FastAPI / Starlette: `@app.get`, `@router.post`, `Depends(...)`, lifespan handlers, Pydantic `@field_validator` / `@model_validator` / `model_config`.
  - Typer / Click: `@app.command()`, `@click.option`, callback functions.
- **TUI frameworks (Textual)**:
  - `compose`, `on_mount`, `on_unmount`, `on_*` message handlers, `action_*` keybinding actions, `watch_*` reactive watchers, `BINDINGS`, `DEFAULT_CSS`.
- **ML frameworks (PyTorch / Transformers / JAX)**:
  - `nn.Module.forward`, custom `autograd.Function.forward`/`backward`, `AutoModel` / registry decorators, dynamic `importlib.import_module` / `__getattr__` lazy imports, serialization hooks (`from_pretrained`, `to_dict`).
- **Testing**: `conftest.py` fixtures, `pytest_*` hooks.

### Silencing confirmed false positives (Python)
- **Vulture**: create a small `vulture_whitelist.py` (or pass `--ignore-names "on_*,action_*,watch_*"` / `--ignore-decorators "@app.*,@router.*,@field_validator"`).
- **Deptry**: configure `[tool.deptry.per_rule_ignores]` in `pyproject.toml` (e.g., runtime-only packages like `uvicorn` or plugin packages).
- **Ruff (`ERA001`)**: prose comments that resemble code syntax are common false positives—never delete explanatory comments.

---

## JavaScript / TypeScript

Common legitimate non-static entrypoints:
- **Package boundaries**: `package.json` fields (`main`, `module`, `types`, `bin`, `exports`).
- **Framework conventions**: Next.js / Nuxt / SvelteKit / Remix file-based routes (`page.tsx`, `route.ts`, `layout.tsx`, `middleware.ts`), Vite plugins, Storybook stories.
- **Dynamic imports**: `import(\`./plugins/${name}\`)`, string-keyed registries, web workers, SSR/CSR split bundles.

### Silencing confirmed false positives (JS / TS)
- **Knip**: add explicit `entry`, `ignore`, or `ignoreDependencies` in `knip.json` / `knip.ts` rather than deleting framework entrypoints.

---

## Rust

Common legitimate non-static entrypoints:
- **Library public surface**: items reachable from `lib.rs` (note: `unreachable_pub` flags `pub` items inside private modules that external callers cannot reach—often safe to downgrade to `pub(crate)` or remove).
- **FFI & Python bindings**: `#[no_mangle]`, `extern "C"`, PyO3 (`#[pyfunction]`, `#[pymethods]`, `#[pyclass]`), `#[wasm_bindgen]`.
- **Feature-gated code**: items only used under `#[cfg(feature = "...")]`, `#[cfg(target_os = "...")]`, or workspace sibling crates. Check `--all-features` before deleting!
- **Proc-macros & Serde**: `#[serde(default = "fn_name")]`, `#[serde(deserialize_with = "...")]`, derive macro helpers.

### Silencing confirmed false positives (Rust)
- **cargo-machete**: add `[package.metadata.cargo-machete] ignored = ["crate_name"]` in `Cargo.toml` for build/proc-macro/runtime-linked crates.
- **Feature-gated dead code**: verify with `cargo check --all-features` before treating a warning as dead.
