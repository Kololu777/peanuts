# Code Polish Pitfalls & Equivalence Traps

Lightweight scout models occasionally suggest "shorter" code that subtly alters runtime behavior or hurts readability. Check every `auto_fix` (`P*`) candidate against these domain traps before or during Step 3.

---

## 1. Python Core Equivalence Traps

1. **`None` check vs. Truthiness (`or`)**:
   - **TRAP**: `val if val is not None else default` → `val or default`
   - **Why it breaks**: When `val` is `0`, `0.0`, `""`, `[]`, `{}`, or `False`, `val or default` returns `default` instead of `val`! (`plsh triage` auto-detects and escalates most of these, but always double-check.)
2. **Single-pass Iterators / Generators**:
   - **TRAP**: Replacing `items = [f(x) for x in src]` with a generator `(f(x) for x in src)` when `items` is iterated **twice**, indexed (`items[0]`), checked for `len(items)` / truthiness `if items:`, or returned to external callers expecting a `list`.
3. **Early Short-Circuit vs. Eager Side Effects**:
   - **TRAP**: Converting a `for` loop that calls a side-effecting function on *every* element (while tracking a boolean flag `ok = True`) into `all(run_step(x) for x in steps)`!
   - **Why it breaks**: `all()` / `any()` **short-circuits** on the first `False` / `True` and skips running the remaining `run_step(x)` side effects! Only convert to `any()` / `all()` when the original loop had `break` / early `return`, OR when the predicate is pure (zero side effects).
4. **Mutating Input Arguments vs. Creating a New Object**:
   - **TRAP**: Replacing `out.extend(...)` / `dict.update(...)` on a caller-passed container with `out = [...]` (rebinding local variable instead of mutating caller's container!).
5. **Exception Order & Type**:
   - **TRAP**: Replacing `if key in d: return d[key]` + custom `ValueError` with `d.get(key)` or letting `KeyError` escape instead of `ValueError`.

---

## 2. PyTorch / NumPy / ML Repo Traps (`sakuramoti` etc.)

1. **View vs. Copy & In-Place Ops**:
   - `x = x + 1` allocates a new tensor; `x += 1` mutates in-place (can break autograd graph or corrupt aliased views!). Never swap out-of-place and in-place tensor operations automatically.
2. **Device / `dtype` / `requires_grad` Preservation**:
   - `torch.zeros_like(x)` preserves `dtype`, `device`, and layout; `torch.zeros(x.shape)` defaults to CPU `float32`! Never simplify `*_like` or explicit `device=x.device, dtype=x.dtype` away.
3. **0-dim Scalar Tensor vs. Python `float`/`int` (`.item()`)**:
   - Calling `.item()` triggers a GPU→CPU synchronization stall! Conversely, omitting `.item()` when serializing to JSON or logging Python floats breaks `json.dumps`. Keep `.item()` boundaries identical.
4. **Boolean Tensor Truthiness**:
   - `if tensor:` raises `RuntimeError` for multi-element tensors; `torch.where` vs Python `if` is not interchangeable.

---

## 3. When NOT to Inline a 1-Caller Helper

Even when `plsh inspect` marks a helper `auto_inline_safe=YES` (0 external refs, 0 `tests/` refs, 1 caller):
- **GOOD to inline (`auto_fix`)**:
  - A 3–15 line helper called once from `main()` that exists only because someone split sequential setup/formatting steps, forcing readers to jump up and down the file.
  - A passthrough wrapper `def _run(a, b): return _do_run(a, b)` that adds zero abstraction value.
- **ESCALATE instead (`ちょいむず`)**:
  - Inlining a 35-line complex helper into an already 80-line `main()` where the helper's name documents a distinct algorithmic phase (e.g. `_solve_assignment_dp`) or isolates local variable scope / early `return`s that would become messy nested `if/else` blocks inside `main()`.
