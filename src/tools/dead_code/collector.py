"""Deterministic dead-code candidate collector for Python, JS/TS, and Rust (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

IGNORE_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "node_modules",
        "dist",
        "build",
        "target",
        ".next",
        ".nuxt",
        ".turbo",
        "coverage",
        ".tox",
    }
)

KIND_PRIORITY: dict[str, int] = {
    "test_only": 0,
    "unused_file": 1,
    "unused_dep": 2,
    "unused_symbol": 3,
    "commented_code": 4,
    "deprecated": 5,
    "version_guard": 6,
}

VULTURE_RE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+):\s+unused\s+(?P<kind>[a-zA-Z_ ]+?)\s+'(?P<symbol>[^']+)'\s+\((?P<conf>\d+)%\s+confidence"
)

RUST_DEAD_CODES: frozenset[str] = frozenset(
    {
        "dead_code",
        "unused_imports",
        "unused_variables",
        "unreachable_code",
        "unused_macros",
        "unused_mut",
        "unreachable_pub",
    }
)


@dataclass
class Finding:
    id: str
    language: str
    kind: str
    path: str
    line: int
    symbol: str
    message: str
    detector: str
    confidence: int | None = None
    last_touched_days: int | None = None


@dataclass
class DetectorStatus:
    language: str
    name: str
    status: str  # ok | missing | skipped | error
    findings: int = 0
    detail: str = ""


def rel_posix(path: Path | str, root: Path) -> str:
    p = Path(path)
    resolved = p.resolve() if p.is_absolute() else (root / p).resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def run_cmd(cmd: Sequence[str], cwd: Path, timeout: int = 180) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"command not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s: {' '.join(cmd)}"


def find_python_tool(tool: str, root: Path) -> list[str] | None:
    """Locate a Python CLI tool in .venv, PATH, or via uv."""
    for venv_name in (".venv", "venv"):
        candidate = root / venv_name / "bin" / tool
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return [str(candidate)]
    found = shutil.which(tool)
    if found:
        return [found]
    uv = shutil.which("uv")
    if uv and (root / "pyproject.toml").is_file():
        code, _, _ = run_cmd([uv, "run", "--no-sync", tool, "--version"], cwd=root, timeout=15)
        if code == 0:
            return [uv, "run", "--no-sync", tool]
    return None


def find_node_tool(tool: str, root: Path) -> list[str] | None:
    local_bin = root / "node_modules" / ".bin" / tool
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    found = shutil.which(tool)
    if found:
        return [found]
    return None


def detect_languages(root: Path) -> list[str]:
    langs: list[str] = []
    if any((root / m).exists() for m in ("pyproject.toml", "setup.py", "setup.cfg")):
        langs.append("python")
    if (root / "package.json").exists():
        langs.append("js")
    if (root / "Cargo.toml").exists():
        langs.append("rust")
    return langs


def iter_source_files(root: Path, extensions: tuple[str, ...], scope: str | None) -> list[Path]:
    start = (root / scope) if scope else root
    if not start.exists():
        return []
    if start.is_file():
        return [start] if start.suffix in extensions else []
    results: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(start):
        dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".git")]
        for fname in filenames:
            if fname.endswith(extensions):
                results.append(Path(dirpath) / fname)
    return results


# ---------------------------------------------------------------------------
# Python collectors
# ---------------------------------------------------------------------------


def detect_python_dirs(root: Path) -> tuple[list[str], list[str]]:
    src_dirs: list[str] = []
    test_dirs: list[str] = []
    if (root / "src").is_dir():
        src_dirs.append("src")
    else:
        for child in sorted(root.iterdir()):
            if (
                child.is_dir()
                and child.name not in IGNORE_DIRS
                and not child.name.startswith(".")
                and child.name not in ("tests", "test", "docs", "scripts", "examples")
                and (child / "__init__.py").exists()
            ):
                src_dirs.append(child.name)
    for tname in ("tests", "test"):
        if (root / tname).is_dir():
            test_dirs.append(tname)
    return src_dirs, test_dirs


def parse_vulture_output(output: str, root: Path) -> dict[tuple[str, int, str], tuple[str, int]]:
    items: dict[tuple[str, int, str], tuple[str, int]] = {}
    for line in output.splitlines():
        m = VULTURE_RE.match(line.strip())
        if not m:
            continue
        p = rel_posix(m.group("path"), root)
        lineno = int(m.group("line"))
        sym = m.group("symbol")
        kind_desc = m.group("kind").strip()
        conf = int(m.group("conf"))
        items[(p, lineno, sym)] = (f"unused {kind_desc} '{sym}'", conf)
    return items


def collect_python(
    root: Path,
    scope: str | None,
    min_confidence: int,
    fast: bool,
) -> tuple[list[Finding], list[DetectorStatus]]:
    findings: list[Finding] = []
    statuses: list[DetectorStatus] = []
    src_dirs, test_dirs = detect_python_dirs(root)

    # Always analyze full src_dirs for accurate cross-module reachability;
    # --scope filters the final reported findings.
    vulture_targets = list(src_dirs or ["."])
    for wl in ("vulture_whitelist.py", ".vulture_whitelist.py"):
        if (root / wl).is_file():
            vulture_targets.append(wl)

    # 1. Vulture (two-pass differential for test-only dead code)
    vulture_cmd = find_python_tool("vulture", root)
    if not vulture_cmd:
        statuses.append(
            DetectorStatus(
                language="python",
                name="vulture",
                status="missing",
                detail="Install via `uv tool install vulture` or `pip install vulture`",
            )
        )
    else:
        base_args = [
            "--min-confidence",
            str(min_confidence),
            "--exclude",
            ",".join(sorted(IGNORE_DIRS)),
        ]
        _, out_src, err_src = run_cmd([*vulture_cmd, *vulture_targets, *base_args], cwd=root)
        src_items = parse_vulture_output(out_src, root)

        both_items: dict[tuple[str, int, str], tuple[str, int]] | None = None
        if test_dirs and not fast:
            pass2_targets = list(dict.fromkeys([*vulture_targets, *test_dirs]))
            _, out_both, _ = run_cmd([*vulture_cmd, *pass2_targets, *base_args], cwd=root)
            both_items = parse_vulture_output(out_both, root)

        count = 0
        for key, (msg, conf) in src_items.items():
            path_s, lineno, sym = key
            if both_items is not None and key not in both_items:
                findings.append(
                    Finding(
                        id="",
                        language="python",
                        kind="test_only",
                        path=path_s,
                        line=lineno,
                        symbol=sym,
                        message=f"{msg} (referenced only in tests)",
                        detector="vulture(src-only)",
                        confidence=conf,
                    )
                )
            else:
                findings.append(
                    Finding(
                        id="",
                        language="python",
                        kind="unused_symbol",
                        path=path_s,
                        line=lineno,
                        symbol=sym,
                        message=msg,
                        detector="vulture",
                        confidence=conf,
                    )
                )
            count += 1
        statuses.append(
            DetectorStatus(
                language="python",
                name="vulture",
                status="ok",
                findings=count,
                detail=err_src.strip()[:200] if err_src.strip() else "",
            )
        )

    # 2. Ruff (unused imports/vars + ERA001 commented-out code)
    ruff_cmd = find_python_tool("ruff", root)
    if not ruff_cmd:
        statuses.append(
            DetectorStatus(
                language="python",
                name="ruff",
                status="missing",
                detail="Install via `uv tool install ruff` or `pip install ruff`",
            )
        )
    else:
        ruff_targets = [scope] if scope else (src_dirs or ["."])
        _, out_ruff, err_ruff = run_cmd(
            [
                *ruff_cmd,
                "check",
                "--select",
                "F401,F841,ERA001",
                "--output-format",
                "json",
                "--no-fix",
                *ruff_targets,
            ],
            cwd=root,
        )
        count = 0
        if out_ruff.strip().startswith("["):
            try:
                parsed: Any = json.loads(out_ruff)
                if isinstance(parsed, list):
                    for item in parsed:
                        if not isinstance(item, dict):
                            continue
                        code_id = str(item.get("code", ""))
                        fname = rel_posix(str(item.get("filename", "")), root)
                        loc = item.get("location")
                        lineno = int(loc.get("row", 1)) if isinstance(loc, dict) else 1
                        msg = str(item.get("message", ""))
                        kind = "commented_code" if code_id == "ERA001" else "unused_symbol"
                        sym_match = re.search(r"`([^`]+)`", msg)
                        sym = sym_match.group(1) if sym_match else code_id
                        findings.append(
                            Finding(
                                id="",
                                language="python",
                                kind=kind,
                                path=fname,
                                line=lineno,
                                symbol=sym,
                                message=f"[{code_id}] {msg}",
                                detector="ruff",
                                confidence=90 if code_id != "ERA001" else 70,
                            )
                        )
                        count += 1
                statuses.append(DetectorStatus(language="python", name="ruff", status="ok", findings=count))
            except json.JSONDecodeError as exc:
                statuses.append(
                    DetectorStatus(language="python", name="ruff", status="error", detail=f"JSON parse error: {exc}")
                )
        else:
            statuses.append(
                DetectorStatus(
                    language="python",
                    name="ruff",
                    status="ok" if not err_ruff.strip() else "error",
                    findings=0,
                    detail=err_ruff.strip()[:200],
                )
            )

    # 3. Deptry (unused dependencies in pyproject.toml)
    deptry_cmd = find_python_tool("deptry", root)
    if not deptry_cmd:
        statuses.append(
            DetectorStatus(
                language="python",
                name="deptry",
                status="missing",
                detail="Install via `uv tool install deptry` or `pip install deptry`",
            )
        )
    else:
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            tmp_json = Path(tf.name)
        try:
            _, _, err_dep = run_cmd([*deptry_cmd, ".", "--json-output", str(tmp_json)], cwd=root)
            count = 0
            if tmp_json.exists() and tmp_json.stat().st_size > 0:
                data: Any = json.loads(tmp_json.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    for item in data:
                        if not isinstance(item, dict):
                            continue
                        err_info = item.get("error")
                        if not isinstance(err_info, dict) or err_info.get("code") != "DEP002":
                            continue
                        module = str(item.get("module", ""))
                        loc = item.get("location")
                        raw_file = loc.get("file", "pyproject.toml") if isinstance(loc, dict) else "pyproject.toml"
                        raw_line = loc.get("line") if isinstance(loc, dict) else 1
                        fname = rel_posix(str(raw_file), root)
                        lineno = int(raw_line or 1)
                        findings.append(
                            Finding(
                                id="",
                                language="python",
                                kind="unused_dep",
                                path=fname,
                                line=lineno,
                                symbol=module,
                                message=str(err_info.get("message", f"Unused dependency '{module}'")),
                                detector="deptry",
                                confidence=85,
                            )
                        )
                        count += 1
            statuses.append(
                DetectorStatus(
                    language="python",
                    name="deptry",
                    status="ok",
                    findings=count,
                    detail=err_dep.strip()[:200] if count == 0 and err_dep.strip() else "",
                )
            )
        except Exception as exc:
            statuses.append(DetectorStatus(language="python", name="deptry", status="error", detail=str(exc)))
        finally:
            tmp_json.unlink(missing_ok=True)

    # 4. Built-in regex scan for deprecations & Python version guards
    dep_re = re.compile(r"(@deprecated\b|DeprecationWarning|PendingDeprecationWarning|TODO\(\s*remove\b)", re.I)
    ver_re = re.compile(r"\bsys\.version_info\b")
    scan_count = 0
    for fpath in iter_source_files(root, (".py",), scope):
        rel = rel_posix(fpath, root)
        try:
            lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for idx, text in enumerate(lines, start=1):
            if dep_re.search(text):
                findings.append(
                    Finding(
                        id="",
                        language="python",
                        kind="deprecated",
                        path=rel,
                        line=idx,
                        symbol="deprecation",
                        message=text.strip()[:140],
                        detector="builtin-regex",
                        confidence=60,
                    )
                )
                scan_count += 1
            elif ver_re.search(text):
                findings.append(
                    Finding(
                        id="",
                        language="python",
                        kind="version_guard",
                        path=rel,
                        line=idx,
                        symbol="sys.version_info",
                        message=text.strip()[:140],
                        detector="builtin-regex",
                        confidence=50,
                    )
                )
                scan_count += 1
    statuses.append(
        DetectorStatus(language="python", name="builtin-deprecation-scan", status="ok", findings=scan_count)
    )

    return findings, statuses


# ---------------------------------------------------------------------------
# JS / TS collectors
# ---------------------------------------------------------------------------


def parse_knip_json(raw: str, root: Path) -> dict[tuple[str, str, int, str], tuple[str, str]]:
    """Return map of (kind, path, line, symbol) -> (message, category)."""
    results: dict[tuple[str, str, int, str], tuple[str, str]] = {}
    if not raw.strip():
        return results
    data: Any = json.loads(raw)
    if not isinstance(data, dict):
        return results

    files = data.get("files")
    if isinstance(files, list):
        for f in files:
            p = rel_posix(str(f), root)
            results[("unused_file", p, 1, Path(p).name)] = ("Unused file", "files")

    issues = data.get("issues")
    if isinstance(issues, list):
        for issue in issues:
            if not isinstance(issue, dict):
                continue
            p = rel_posix(str(issue.get("file", "")), root)
            for dep_key in ("dependencies", "devDependencies", "optionalPeerDependencies"):
                dep_items = issue.get(dep_key)
                if not isinstance(dep_items, list):
                    continue
                for item in dep_items:
                    name = str(item.get("name", "")) if isinstance(item, dict) else str(item)
                    line = int(item.get("line", 1)) if isinstance(item, dict) else 1
                    results[("unused_dep", p, line, name)] = (f"Unused {dep_key[:-1]} '{name}'", dep_key)
            for sym_key in ("exports", "types", "duplicates"):
                sym_items = issue.get(sym_key)
                if not isinstance(sym_items, list):
                    continue
                for item in sym_items:
                    name = str(item.get("name", "")) if isinstance(item, dict) else str(item)
                    line = int(item.get("line", 1)) if isinstance(item, dict) else 1
                    results[("unused_symbol", p, line, name)] = (f"Unused {sym_key[:-1]} '{name}'", sym_key)
            for nested_key in ("enumMembers", "classMembers"):
                nested = issue.get(nested_key)
                if not isinstance(nested, dict):
                    continue
                for owner, members in nested.items():
                    if not isinstance(members, list):
                        continue
                    for item in members:
                        name = str(item.get("name", "")) if isinstance(item, dict) else str(item)
                        line = int(item.get("line", 1)) if isinstance(item, dict) else 1
                        full_sym = f"{owner}.{name}"
                        results[("unused_symbol", p, line, full_sym)] = (
                            f"Unused {nested_key} '{full_sym}'",
                            nested_key,
                        )
    return results


def collect_js(
    root: Path,
    scope: str | None,
    fast: bool,
) -> tuple[list[Finding], list[DetectorStatus]]:
    findings: list[Finding] = []
    statuses: list[DetectorStatus] = []

    knip_cmd = find_node_tool("knip", root)
    if not knip_cmd:
        statuses.append(
            DetectorStatus(
                language="js",
                name="knip",
                status="missing",
                detail="Install via `npm i -D knip` or `pnpm add -D knip`",
            )
        )
    else:
        try:
            _, out_prod, err_prod = run_cmd([*knip_cmd, "--production", "--reporter", "json"], cwd=root)
            prod_items = parse_knip_json(out_prod, root)

            all_items: dict[tuple[str, str, int, str], tuple[str, str]] | None = None
            if not fast:
                _, out_all, _ = run_cmd([*knip_cmd, "--reporter", "json"], cwd=root)
                all_items = parse_knip_json(out_all, root)

            count = 0
            for key, (msg, _) in prod_items.items():
                kind, p, line, sym = key
                if all_items is not None and key not in all_items:
                    findings.append(
                        Finding(
                            id="",
                            language="js",
                            kind="test_only",
                            path=p,
                            line=line,
                            symbol=sym,
                            message=f"{msg} (referenced only in dev/tests)",
                            detector="knip(prod-only)",
                            confidence=90,
                        )
                    )
                else:
                    findings.append(
                        Finding(
                            id="",
                            language="js",
                            kind=kind,
                            path=p,
                            line=line,
                            symbol=sym,
                            message=msg,
                            detector="knip",
                            confidence=90,
                        )
                    )
                count += 1
            statuses.append(
                DetectorStatus(
                    language="js",
                    name="knip",
                    status="ok",
                    findings=count,
                    detail=err_prod.strip()[:200] if count == 0 and err_prod.strip() else "",
                )
            )
        except Exception as exc:
            statuses.append(DetectorStatus(language="js", name="knip", status="error", detail=str(exc)))

    dep_re = re.compile(r"(@deprecated\b|TODO\(\s*remove\b)", re.I)
    scan_count = 0
    for fpath in iter_source_files(root, (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"), scope):
        rel = rel_posix(fpath, root)
        try:
            lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for idx, text in enumerate(lines, start=1):
            if dep_re.search(text):
                findings.append(
                    Finding(
                        id="",
                        language="js",
                        kind="deprecated",
                        path=rel,
                        line=idx,
                        symbol="deprecation",
                        message=text.strip()[:140],
                        detector="builtin-regex",
                        confidence=60,
                    )
                )
                scan_count += 1
    statuses.append(DetectorStatus(language="js", name="builtin-deprecation-scan", status="ok", findings=scan_count))

    return findings, statuses


# ---------------------------------------------------------------------------
# Rust collectors
# ---------------------------------------------------------------------------


def parse_cargo_json(output: str, root: Path) -> dict[tuple[str, int, str], tuple[str, str]]:
    items: dict[tuple[str, int, str], tuple[str, str]] = {}
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj: Any = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("reason") != "compiler-message":
            continue
        msg_obj = obj.get("message")
        if not isinstance(msg_obj, dict):
            continue
        code_obj = msg_obj.get("code")
        code = str(code_obj.get("code", "")) if isinstance(code_obj, dict) else ""
        if code not in RUST_DEAD_CODES:
            continue
        spans = msg_obj.get("spans")
        if not isinstance(spans, list) or not spans:
            continue
        dict_spans = [s for s in spans if isinstance(s, dict)]
        primary = next((s for s in dict_spans if s.get("is_primary")), dict_spans[0] if dict_spans else None)
        if not primary:
            continue
        p = rel_posix(str(primary.get("file_name", "")), root)
        lineno = int(primary.get("line_start", 1))
        text_msg = str(msg_obj.get("message", ""))
        sym_match = re.search(r"`([^`]+)`", text_msg)
        sym = sym_match.group(1) if sym_match else code
        items[(p, lineno, sym)] = (f"[{code}] {text_msg}", code)
    return items


def collect_rust(
    root: Path,
    scope: str | None,
    fast: bool,
) -> tuple[list[Finding], list[DetectorStatus]]:
    findings: list[Finding] = []
    statuses: list[DetectorStatus] = []

    cargo = shutil.which("cargo")
    if not cargo:
        statuses.append(DetectorStatus(language="rust", name="cargo", status="missing", detail="cargo not in PATH"))
    else:
        has_clippy = run_cmd([cargo, "clippy", "--version"], cwd=root, timeout=15)[0] == 0
        if has_clippy:
            # Default targets (no --all-targets) check lib + bins while excluding tests/benches/examples.
            lib_cmd = [cargo, "clippy", "--workspace", "--message-format=json", "--", "-W", "unreachable-pub"]
            all_cmd = [
                cargo,
                "clippy",
                "--workspace",
                "--all-targets",
                "--message-format=json",
                "--",
                "-W",
                "unreachable-pub",
            ]
            det_name = "cargo-clippy"
        else:
            lib_cmd = [cargo, "check", "--workspace", "--message-format=json"]
            all_cmd = [cargo, "check", "--workspace", "--all-targets", "--message-format=json"]
            det_name = "cargo-check"

        _, out_lib, err_lib = run_cmd(lib_cmd, cwd=root, timeout=300)
        lib_items = parse_cargo_json(out_lib, root)

        all_items: dict[tuple[str, int, str], tuple[str, str]] | None = None
        if not fast:
            _, out_all, _ = run_cmd(all_cmd, cwd=root, timeout=300)
            all_items = parse_cargo_json(out_all, root)

        count = 0
        for key, (msg, _) in lib_items.items():
            p, lineno, sym = key
            if all_items is not None and key not in all_items:
                findings.append(
                    Finding(
                        id="",
                        language="rust",
                        kind="test_only",
                        path=p,
                        line=lineno,
                        symbol=sym,
                        message=f"{msg} (referenced only in tests)",
                        detector=f"{det_name}(lib-only)",
                        confidence=95,
                    )
                )
            else:
                findings.append(
                    Finding(
                        id="",
                        language="rust",
                        kind="unused_symbol",
                        path=p,
                        line=lineno,
                        symbol=sym,
                        message=msg,
                        detector=det_name,
                        confidence=95,
                    )
                )
            count += 1
        statuses.append(
            DetectorStatus(
                language="rust",
                name=det_name,
                status="ok",
                findings=count,
                detail=err_lib.strip()[:200] if count == 0 and "error" in err_lib.lower() else "",
            )
        )

        # cargo-machete (unused crate dependencies)
        if shutil.which("cargo-machete") is None:
            statuses.append(
                DetectorStatus(
                    language="rust",
                    name="cargo-machete",
                    status="missing",
                    detail="Install via `cargo install cargo-machete`",
                )
            )
        else:
            _, out_mach, _ = run_cmd([cargo, "machete"], cwd=root, timeout=120)
            cur_manifest = "Cargo.toml"
            mcount = 0
            for raw_line in out_mach.splitlines():
                stripped = raw_line.strip()
                if not stripped:
                    continue
                m_hdr = re.match(r"^.+?\s+--\s+(?P<manifest>.+Cargo\.toml):$", stripped)
                if m_hdr:
                    cur_manifest = rel_posix(m_hdr.group("manifest"), root)
                    continue
                if raw_line.startswith("\t") or raw_line.startswith("    "):
                    crate = stripped.split()[0]
                    findings.append(
                        Finding(
                            id="",
                            language="rust",
                            kind="unused_dep",
                            path=cur_manifest,
                            line=1,
                            symbol=crate,
                            message=f"Unused crate dependency '{crate}'",
                            detector="cargo-machete",
                            confidence=85,
                        )
                    )
                    mcount += 1
            statuses.append(DetectorStatus(language="rust", name="cargo-machete", status="ok", findings=mcount))

    dep_re = re.compile(r"(#\[deprecated\b|TODO\(\s*remove\b)", re.I)
    scan_count = 0
    for fpath in iter_source_files(root, (".rs",), scope):
        rel = rel_posix(fpath, root)
        try:
            lines = fpath.read_text(encoding="utf-8", errors="ignore").splitlines()
        except OSError:
            continue
        for idx, text in enumerate(lines, start=1):
            if dep_re.search(text):
                findings.append(
                    Finding(
                        id="",
                        language="rust",
                        kind="deprecated",
                        path=rel,
                        line=idx,
                        symbol="deprecation",
                        message=text.strip()[:140],
                        detector="builtin-regex",
                        confidence=60,
                    )
                )
                scan_count += 1
    statuses.append(DetectorStatus(language="rust", name="builtin-deprecation-scan", status="ok", findings=scan_count))

    return findings, statuses


# ---------------------------------------------------------------------------
# Post-processing, report assembly & rendering
# ---------------------------------------------------------------------------


def enrich_git_age(findings: list[Finding], root: Path) -> None:
    if not shutil.which("git"):
        return
    now = time.time()
    cache: dict[str, int | None] = {}
    for f in findings:
        if f.path not in cache:
            code, out, _ = run_cmd(["git", "log", "-1", "--format=%ct", "--", f.path], cwd=root, timeout=10)
            if code == 0 and out.strip().isdigit():
                cache[f.path] = max(0, int((now - int(out.strip())) / 86400))
            else:
                cache[f.path] = None
        f.last_touched_days = cache[f.path]


def filter_and_sort(findings: list[Finding], scope: str | None) -> list[Finding]:
    norm_scope: str | None = None
    if scope:
        s = Path(scope).as_posix()
        while s.startswith("./"):
            s = s[2:]
        norm_scope = s.rstrip("/") or None

    seen: set[tuple[str, str, str, int, str]] = set()
    kept: list[Finding] = []
    for f in findings:
        if norm_scope and not (f.path == norm_scope or f.path.startswith(norm_scope + "/")):
            continue
        dedup_key = (f.language, f.kind, f.path, f.line, f.symbol)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)
        kept.append(f)

    kept.sort(
        key=lambda x: (
            KIND_PRIORITY.get(x.kind, 99),
            -(x.last_touched_days if x.last_touched_days is not None else -1),
            x.path,
            x.line,
        )
    )
    for idx, f in enumerate(kept, start=1):
        f.id = f"F{idx:03d}"
    return kept


def collect_report(
    root: Path,
    *,
    scope: str | None = None,
    languages: Sequence[str] | None = None,
    min_confidence: int = 60,
    fast: bool = False,
    use_git: bool = True,
) -> dict[str, Any]:
    resolved_root = root.resolve()
    langs = detect_languages(resolved_root) if languages is None else list(languages)

    all_findings: list[Finding] = []
    all_statuses: list[DetectorStatus] = []

    if "python" in langs:
        f_py, s_py = collect_python(resolved_root, scope, min_confidence, fast)
        all_findings.extend(f_py)
        all_statuses.extend(s_py)
    if "js" in langs or "ts" in langs:
        f_js, s_js = collect_js(resolved_root, scope, fast)
        all_findings.extend(f_js)
        all_statuses.extend(s_js)
    if "rust" in langs:
        f_rs, s_rs = collect_rust(resolved_root, scope, fast)
        all_findings.extend(f_rs)
        all_statuses.extend(s_rs)

    filtered = filter_and_sort(all_findings, scope)
    if use_git and filtered:
        enrich_git_age(filtered, resolved_root)
        filtered = filter_and_sort(filtered, scope)

    by_kind: dict[str, int] = {}
    by_lang: dict[str, int] = {}
    for f in filtered:
        by_kind[f.kind] = by_kind.get(f.kind, 0) + 1
        by_lang[f.language] = by_lang.get(f.language, 0) + 1

    return {
        "root": str(resolved_root),
        "scope": scope,
        "detected_languages": langs,
        "detectors": [asdict(s) for s in all_statuses],
        "summary": {
            "total": len(filtered),
            "by_kind": by_kind,
            "by_language": by_lang,
        },
        "findings": [asdict(f) for f in filtered],
    }


def render_markdown(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "# Dead Code Candidate Report",
        "",
        f"- **Root**: `{report['root']}`",
        f"- **Scope**: `{report['scope'] or '(all)'}`",
        f"- **Languages**: {', '.join(report['detected_languages']) or '(none)'}",
        f"- **Total candidates**: {report['summary']['total']}",
        "",
        "## Detectors",
        "",
        "| Language | Detector | Status | Findings | Note |",
        "| :--- | :--- | :--- | ---: | :--- |",
    ]
    for d in report["detectors"]:
        lines.append(f"| {d['language']} | `{d['name']}` | {d['status']} | {d['findings']} | {d['detail']} |")

    lines.extend(["", "## Candidates", ""])
    if not report["findings"]:
        lines.append("_No candidates found._")
    else:
        lines.extend(
            [
                "| ID | Kind | Location | Symbol | Detector | Age (d) | Message |",
                "| :--- | :--- | :--- | :--- | :--- | ---: | :--- |",
            ]
        )
        for f in report["findings"]:
            age = "-" if f["last_touched_days"] is None else str(f["last_touched_days"])
            msg = str(f["message"]).replace("|", "\\|")
            lines.append(
                f"| `{f['id']}` | `{f['kind']}` | `{f['path']}:{f['line']}` | `{f['symbol']}` | `{f['detector']}` | {age} | {msg} |"
            )
    return "\n".join(lines) + "\n"
