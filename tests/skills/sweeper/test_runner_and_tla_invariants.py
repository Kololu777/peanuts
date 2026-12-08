"""Runner invariant tests mirroring spec/PeanutsSweeper.tla safety properties and audit regressions."""

from __future__ import annotations

import itertools
import json
import os
import stat
import sys
import time
from pathlib import Path

from skills.sweeper.models import (
    CheckReason,
    CheckRun,
    CheckSpec,
    CheckStatus,
    FailOn,
    Finding,
    Selection,
    Severity,
    SweeperConfig,
    TaskSpec,
    UnifiedReport,
)
from skills.sweeper.runner import (
    _iter_glob_files,
    _matches_rel_pattern,
    _tail_detail,
    build_summary,
    decide_overall_status,
    matches_scope,
    report_exit_code,
    run_doctor,
    run_single_check,
    run_sweeper,
)

_SEVERITY_LEVEL: dict[Severity, int] = {"info": 1, "warning": 2, "error": 3}


def _severity_level(severity: Severity) -> int:
    return _SEVERITY_LEVEL[severity]


def _fail_on_threshold(fail_on: FailOn) -> int:
    if fail_on == "never":
        return 99
    return _SEVERITY_LEVEL[fail_on]


def _write_py_tool(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _make_config(checks: list[CheckSpec], fail_on: FailOn = "warning") -> SweeperConfig:
    return SweeperConfig(
        tasks={"test": TaskSpec(name="test", checks=tuple(c.id for c in checks), fail_on=fail_on)},
        checks={c.id: c for c in checks},
    )


def test_exhaustive_tla_invariants_against_decide_overall_status() -> None:
    """Exhaustively mirror spec/PeanutsSweeper.tla across all 2-check configurations."""
    outcomes: list[tuple[CheckStatus, CheckReason, int]] = [
        ("skipped", "when_exists_unmatched", 0),
        ("missing", "not_installed", 0),
        ("passed", "none", 0),
        ("failed", "none", 1),  # info
        ("failed", "none", 2),  # warning
        ("failed", "none", 3),  # error
        ("error", "launch_failed", 0),
        ("error", "unexpected_exit", 0),
        ("error", "exit_mismatch", 0),
        ("error", "parse_error", 0),
        ("error", "timeout", 0),
    ]
    sev_from_int: dict[int, Severity] = {1: "info", 2: "warning", 3: "error"}
    fail_on_levels: tuple[FailOn, ...] = ("never", "info", "warning", "error")

    checked = 0
    for opt1, opt2, fail_on, fail_fast, explicit, o1, o2 in itertools.product(
        (False, True),
        (False, True),
        fail_on_levels,
        (False, True),
        (False, True),
        outcomes,
        outcomes,
    ):
        checked += 1
        r1 = CheckRun(
            id="c1",
            tool="t1",
            converter="ruff-json",
            status=o1[0],
            reason=o1[1],
            optional=opt1,
            duration_ms=1,
            cwd=".",
        )
        aborted = fail_fast and r1.is_fatal()
        if aborted:
            r2 = CheckRun(
                id="c2",
                tool="t2",
                converter="ruff-json",
                status="skipped",
                reason="fail_fast_aborted",
                optional=opt2,
                duration_ms=0,
                cwd=".",
            )
            eff_o2: tuple[CheckStatus, CheckReason, int] = ("skipped", "fail_fast_aborted", 0)
        else:
            r2 = CheckRun(
                id="c2",
                tool="t2",
                converter="ruff-json",
                status=o2[0],
                reason=o2[1],
                optional=opt2,
                duration_ms=1,
                cwd=".",
            )
            eff_o2 = o2

        runs = [r1, r2]
        findings: list[Finding] = []
        if o1[2] > 0:
            findings.append(
                Finding(check_id="c1", tool="t1", severity=sev_from_int[o1[2]], path="a.py", rule="R1", message="m1")
            )
        if eff_o2[2] > 0:
            findings.append(
                Finding(
                    check_id="c2", tool="t2", severity=sev_from_int[eff_o2[2]], path="b.py", rule="R2", message="m2"
                )
            )

        sel = Selection(
            task="t",
            fail_on=fail_on,
            langs=("py",) if explicit else (),
            requested_checks=(),
            scopes=(),
            selected_checks=("c1", "c2"),
            explicit=explicit,
        )
        status, err_msg = decide_overall_status(runs, findings, selection=sel)
        # L-6: invoke real report_exit_code() instead of re-implementing inline
        rep = UnifiedReport(
            schema_version="peanuts.sweeper.v1",
            tool_version="0.1.0",
            generated_at="2026-01-01T00:00:00Z",
            root=".",
            status=status,
            config_sources=("builtin",),
            error_message=err_msg,
            selection=sel,
            summary=build_summary(runs, findings, duration_ms=1),
            checks=tuple(runs),
            findings=tuple(findings),
        )
        exit_code = report_exit_code(rep)

        has_fatal = any(r.is_fatal() for r in runs)
        executed = [r for r in runs if r.status in ("passed", "failed")]
        max_sev = max((_severity_level(f.severity) for f in findings), default=0)

        # ExitCodeConsistentWithStatus
        assert (status in ("passed", "skipped")) == (exit_code == 0)
        assert (status == "failed") == (exit_code == 1)
        assert (status == "error") == (exit_code == 2)

        # ErrorDominatesAll
        if has_fatal:
            assert status == "error" and exit_code == 2

        # NoFalseGreenOnZeroExecuted
        if not executed:
            assert status != "passed"
            if explicit:
                assert status == "error" and exit_code == 2
            elif not has_fatal:
                assert status == "skipped" and exit_code == 0

        # FailOnNeverNeverExitsOne
        if fail_on == "never":
            assert status != "failed" and exit_code != 1

        # OptionalMissingDoesNotError
        if all(r.status != "error" and (r.status != "missing" or r.optional) for r in runs):
            assert not aborted
            if not (not executed and explicit):
                assert status != "error" and exit_code != 2

        # Threshold agreement when no fatal and >= 1 executed
        if not has_fatal and executed:
            if fail_on != "never" and max_sev >= _fail_on_threshold(fail_on):
                assert status == "failed" and exit_code == 1
            else:
                assert status == "passed" and exit_code == 0

    assert checked == 7744


def test_exit_mismatch_vs_scope_orthogonality(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").write_text("", encoding="utf-8")

    # Tool exits 1 with empty JSON [] -> MUST be error(exit_mismatch)
    empty_fail_bin = _write_py_tool(root / ".venv" / "bin" / "empty-fail", "import sys; print('[]'); sys.exit(1)")
    spec_mismatch = CheckSpec(
        id="mismatch",
        tool="ruff",
        langs=("py",),
        cmd=(empty_fail_bin.name,),
        converter="ruff-json",
        ok_exit_codes=(0, 1),
    )
    cfg1 = _make_config([spec_mismatch])
    sel1 = Selection("test", "warning", (), (), (), ("mismatch",), False)
    rep1 = run_sweeper(cfg1, root=root, selection=sel1, specs=[spec_mismatch])
    assert rep1.status == "error"
    assert report_exit_code(rep1) == 2
    assert rep1.checks[0].exit_mismatch is True
    assert rep1.checks[0].reason == "exit_mismatch"
    assert rep1.checks[0].binary_source == "check_venv"

    # Tool exits 1 with finding in a.py, scoped to b.py -> raw_findings=1, scoped=0 -> passed(0), NOT exit_mismatch!
    finding_json = json.dumps(
        [{"code": "F401", "filename": "a.py", "location": {"row": 1, "column": 1}, "message": "unused"}]
    )
    scoped_bin = _write_py_tool(
        root / ".venv" / "bin" / "scoped-tool",
        f"import sys; print({finding_json!r}); sys.exit(1)",
    )
    spec_scoped = CheckSpec(
        id="scoped",
        tool="ruff",
        langs=("py",),
        cmd=(scoped_bin.name,),
        converter="ruff-json",
        ok_exit_codes=(0, 1),
    )
    cfg2 = _make_config([spec_scoped])
    sel2 = Selection("test", "warning", (), (), ("b.py",), ("scoped",), False)
    rep2 = run_sweeper(cfg2, root=root, selection=sel2, specs=[spec_scoped])
    assert rep2.status == "passed"
    assert report_exit_code(rep2) == 0
    assert rep2.checks[0].exit_mismatch is False
    assert rep2.checks[0].raw_findings_count == 1
    assert rep2.checks[0].findings_count == 0


def test_optional_missing_vs_launch_failure_and_fail_fast(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    ok_bin = _write_py_tool(root / ".venv" / "bin" / "ok-tool", "print('[]')")
    bad_bin = _write_py_tool(
        root / ".venv" / "bin" / "bad-tool", "import sys; print('boom', file=sys.stderr); sys.exit(2)"
    )
    # M-4: Broken shebang binary exists on disk (binPresent=True), so launch failure MUST be fatal error(launch_failed)
    broken_shebang = root / ".venv" / "bin" / "broken-tool"
    broken_shebang.write_text("#!/nonexistent/interpreter-99999\nexit 0\n", encoding="utf-8")
    broken_shebang.chmod(broken_shebang.stat().st_mode | stat.S_IXUSR)

    opt_missing = CheckSpec(
        id="opt-missing",
        tool="missing",
        langs=("py",),
        cmd=("definitely-not-installed-xyz",),
        converter="ruff-json",
        optional=True,
    )
    opt_broken = CheckSpec(
        id="opt-broken",
        tool="broken",
        langs=("py",),
        cmd=(broken_shebang.name,),
        converter="ruff-json",
        optional=True,
    )
    opt_crash = CheckSpec(
        id="opt-crash",
        tool="bad",
        langs=("py",),
        cmd=(bad_bin.name,),
        converter="ruff-json",
        optional=True,
    )
    trailing_ok = CheckSpec(
        id="trailing-ok",
        tool="ok",
        langs=("py",),
        cmd=(ok_bin.name,),
        converter="ruff-json",
    )

    # Optional missing + ok -> passed(0)
    cfg = _make_config([opt_missing, trailing_ok])
    sel = Selection("test", "warning", (), (), (), ("opt-missing", "trailing-ok"), False)
    rep = run_sweeper(cfg, root=root, selection=sel, specs=[opt_missing, trailing_ok], fail_fast=True)
    assert rep.status == "passed"
    assert rep.checks[0].status == "missing" and rep.checks[0].reason == "not_installed"
    assert rep.checks[1].status == "passed"

    # M-4: Optional binary with broken shebang -> fatal error(launch_failed), NOT missing!
    cfg_broken = _make_config([opt_broken, trailing_ok])
    sel_broken = Selection("test", "warning", (), (), (), ("opt-broken", "trailing-ok"), False)
    rep_broken = run_sweeper(
        cfg_broken, root=root, selection=sel_broken, specs=[opt_broken, trailing_ok], fail_fast=True
    )
    assert rep_broken.status == "error"
    assert report_exit_code(rep_broken) == 2
    assert rep_broken.checks[0].status == "error" and rep_broken.checks[0].reason == "launch_failed"
    assert rep_broken.checks[1].status == "skipped" and rep_broken.checks[1].reason == "fail_fast_aborted"

    # Optional tool that EXISTS and crashes -> fatal error(2), and --fail-fast aborts trailing check!
    cfg2 = _make_config([opt_crash, trailing_ok])
    sel2 = Selection("test", "warning", (), (), (), ("opt-crash", "trailing-ok"), False)
    rep2 = run_sweeper(cfg2, root=root, selection=sel2, specs=[opt_crash, trailing_ok], fail_fast=True)
    assert rep2.status == "error"
    assert report_exit_code(rep2) == 2
    assert rep2.checks[0].status == "error" and rep2.checks[0].reason == "unexpected_exit"
    assert rep2.checks[1].status == "skipped" and rep2.checks[1].reason == "fail_fast_aborted"


def test_output_file_exact_token_non_utf8_and_no_input_exit(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    tool = _write_py_tool(
        root / ".venv" / "bin" / "out-tool",
        """
import json, os, pathlib, sys
assert os.environ.get("NO_COLOR") == "1"
assert "--fmt={output_file}" in sys.argv
assert "{foo}" in sys.argv
# Emit invalid UTF-8 bytes to stderr to verify H-4 errors="replace"
sys.stderr.buffer.write(b"raw-bytes-\\xff\\xfe\\n")
out_idx = sys.argv.index("--out") + 1
out_path = pathlib.Path(sys.argv[out_idx])
out_path.write_text(json.dumps([{"code": "F401", "filename": "x.py", "location": {"row": 1, "column": 1}, "message": "unused"}]))
sys.exit(1)
""",
    )
    spec = CheckSpec(
        id="out-chk",
        tool="custom",
        langs=("py",),
        cmd=(tool.name, "--fmt={output_file}", "{foo}", "--out", "{output_file}"),
        converter="ruff-json",
    )
    cfg = _make_config([spec], fail_on="never")
    sel = Selection("test", "never", (), (), (), ("out-chk",), False)
    rep = run_sweeper(cfg, root=root, selection=sel, specs=[spec])
    assert rep.status == "passed"
    assert report_exit_code(rep) == 0
    assert len(rep.findings) == 1
    assert rep.findings[0].id == "F001"

    # M-8: no_input_exit_codes (e.g. osv-scanner exit 128 with empty stdout) -> skipped cleanly
    no_input_bin = _write_py_tool(root / ".venv" / "bin" / "no-input-tool", "import sys; sys.exit(128)")
    spec_no_in = CheckSpec(
        id="no-in",
        tool="osv-scanner",
        langs=("py",),
        cmd=(no_input_bin.name,),
        converter="sarif",
        ok_exit_codes=(0, 1),
        no_input_exit_codes=(128,),
    )
    chk_run, chk_findings = run_single_check(spec_no_in, root=root, scopes=())
    assert chk_run.status == "skipped" and chk_run.reason == "when_exists_unmatched" and chk_findings == []


def test_glob_security_dot_slash_prefix_symlink_and_matching(tmp_path: Path) -> None:
    # M-11: '*' must NOT cross '/'
    assert _matches_rel_pattern(".github/workflows/ci.yml", ".github/workflows/*.yml")
    assert not _matches_rel_pattern(".github/workflows/sub/ci.yml", ".github/workflows/*.yml")
    assert _matches_rel_pattern("docker/build/Dockerfile", "**/Dockerfile")
    assert _matches_rel_pattern("Dockerfile.prod", "**/Dockerfile.*")
    assert _matches_rel_pattern("sub/app.Dockerfile", "**/*.Dockerfile")

    # M-5: matches_scope must NOT strip leading '.' from dotfiles like .github
    assert not matches_scope(".github/workflows/ci.yml", ["github"])
    assert matches_scope(".github/workflows/ci.yml", [".github"])
    assert matches_scope("./.github/workflows/ci.yml", [".github"])

    # M-1: glob expansion skips escaping symlinks, keeps nested docker/build/Dockerfile, and prefixes './'
    root = tmp_path / "repo"
    outside = tmp_path / "outside.sh"
    outside.write_text("echo secret\n", encoding="utf-8")
    (root / "docker" / "build").mkdir(parents=True)
    (root / "docker" / "build" / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    (root / "build").mkdir()
    (root / "build" / "ignored.sh").write_text("echo ignored\n", encoding="utf-8")
    (root / "-V.sh").write_text("echo dash\n", encoding="utf-8")
    (root / "escape.sh").symlink_to(outside)

    dockerfiles = _iter_glob_files(root, "**/Dockerfile", root=root)
    assert dockerfiles == ["docker/build/Dockerfile"]

    sh_files = _iter_glob_files(root, "**/*.sh", root=root)
    assert sh_files == ["-V.sh"]

    # Verify expanded command receives './-V.sh' (flag-injection safe)
    arg_checker = _write_py_tool(
        root / ".venv" / "bin" / "arg-check",
        "import sys; assert './-V.sh' in sys.argv, sys.argv; print('[]')",
    )
    spec = CheckSpec(
        id="glob-chk",
        tool="arg-check",
        langs=("py",),
        cmd=(arg_checker.name, "--", "{glob:**/*.sh}"),
        converter="ruff-json",
    )
    chk_run, _ = run_single_check(spec, root=root, scopes=())
    assert chk_run.status == "passed"


def test_missing_cwd_with_when_exists_skips_and_require_executed(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    # M-11: Missing subdir with when_exists skips cleanly instead of fatal error
    spec = CheckSpec(
        id="sub-check",
        tool="ruff",
        langs=("py",),
        cmd=("ruff",),
        converter="ruff-json",
        cwd="packages/web",
        when_exists=("package.json",),
    )
    cfg = _make_config([spec])
    sel = Selection("test", "warning", (), (), (), ("sub-check",), False)
    rep = run_sweeper(cfg, root=root, selection=sel, specs=[spec], require_executed=False)
    assert rep.status == "skipped" and rep.checks[0].reason == "when_exists_unmatched"

    # M-12: require_executed=True turns 0 executed into fatal error(2)
    rep_strict = run_sweeper(cfg, root=root, selection=sel, specs=[spec], require_executed=True)
    assert rep_strict.status == "error" and report_exit_code(rep_strict) == 2


def test_doctor_does_not_probe_inactive_checks_and_redacts_secrets(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    marker = root / "probed.txt"
    probe_spy = _write_py_tool(
        root / ".venv" / "bin" / "spy-tool",
        f"import pathlib; pathlib.Path({str(marker)!r}).write_text('ran'); print('1.0.0')",
    )
    spec = CheckSpec(
        id="inactive-chk",
        tool="spy",
        langs=("py",),
        cmd=(probe_spy.name,),
        converter="ruff-json",
        when_exists=("only-if-present.txt",),
    )
    cfg = _make_config([spec])
    entries = run_doctor(cfg, root=root)
    assert len(entries) == 1
    assert entries[0].status == "inactive"
    assert entries[0].version is None
    # M-2: inactive check's binary MUST NOT be executed by doctor!
    assert not marker.exists()

    # M-10: Secret redaction in _tail_detail
    leaked = (
        "Authorization: Bearer super_secret_token_1234567890 ghp_abcdefghijklmnopqrstuvwxyz123456 AKIAIOSFODNN7EXAMPLE"
    )
    redacted = _tail_detail(leaked, "", "failed")
    assert "super_secret_token" not in redacted
    assert "ghp_abcdefgh" not in redacted
    assert "AKIAIOSFODNN7EXAMPLE" not in redacted
    assert "[REDACTED_GH_TOKEN]" in redacted
    assert "[REDACTED_AWS_KEY]" in redacted


def test_timeout_kills_process_group_including_grandchild(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    pid_file = root / "grandchild.pid"
    # Leader spawns grandchild, writes pid_file, and traps SIGTERM to exit immediately while grandchild sleeps
    # (verifies H-5: SIGKILL still hits the process group even if leader exits on SIGTERM!)
    sleeper = _write_py_tool(
        root / ".venv" / "bin" / "hang-tool",
        f"""
import pathlib, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path({str(pid_file)!r}).write_text(str(child.pid))
time.sleep(60)
""",
    )
    spec = CheckSpec(
        id="hang",
        tool="hang",
        langs=("py",),
        cmd=(sleeper.name,),
        converter="ruff-json",
        timeout_s=1,
    )
    cfg = _make_config([spec])
    sel = Selection("test", "warning", (), (), (), ("hang",), False)
    rep = run_sweeper(cfg, root=root, selection=sel, specs=[spec])

    assert rep.status == "error"
    assert rep.checks[0].timed_out is True
    assert rep.checks[0].reason == "timeout"

    # L-6: Unconditionally assert pid_file was created and grandchild was killed
    assert pid_file.exists(), "grandchild pid file should have been created before timeout"
    gpid = int(pid_file.read_text().strip())
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(gpid, 0)
            time.sleep(0.05)
        except ProcessLookupError:
            alive = False
            break
    assert alive is False
