"""Tests for renderers (json / compact / md), sanitization, trust CLI, cache isolation, and CLI subcommands."""

from __future__ import annotations

import io
import json
import stat
import sys
from pathlib import Path

import pytest

from skills.sweeper.cli import main
from skills.sweeper.models import FormatError, UnifiedReport
from skills.sweeper.renderers import parse_report_json


def _write_py_tool(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_cli_trust_run_cache_format_roundtrip_and_sanitization(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    (root / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
    cache_dir = tmp_path / "cache"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("PEANUTS_SWEEPER_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("PEANUTS_SWEEPER_STATE_DIR", str(state_dir))
    monkeypatch.delenv("PEANUTS_SWEEPER_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg-config"))

    findings_payload = [
        {
            "code": "F821",
            "filename": "src/a.py",
            "location": {"row": 5, "column": 1},
            # M-3: ANSI escape, OSC title injection, bidi override, newline, HTML tag, backticks
            "message": "\x1b[31mundef\x1b[0m\n\x1b]0;pwn\x07\u202e<b>line2</b> `code`",
            "fix": None,
        },
        {
            "code": "F401",
            "filename": "src/a.py",
            "location": {"row": 1, "column": 8},
            "message": "unused | pipe",
            "fix": {"edits": []},
        },
        {
            "code": "F401",
            "filename": "src/b.py",
            "location": {"row": 2, "column": 8},
            "message": "unused b",
            "fix": None,
        },
    ]
    _write_py_tool(
        root / ".venv" / "bin" / "fake-ruff",
        f"import sys; print({json.dumps(findings_payload)!r}); sys.exit(1)",
    )
    (root / ".peanuts-sweeper.toml").write_text(
        """
[tasks.custom]
checks = ["fake-ruff"]
fail_on = "warning"

[checks.fake-ruff]
tool = "ruff"
langs = ["py"]
cmd = ["fake-ruff"]
converter = "ruff-json"
""",
        encoding="utf-8",
    )

    # H-1: Running without trust MUST fail with exit 2
    rc_untrusted = main(["run", "custom", "--root", str(root)])
    assert rc_untrusted == 2
    err_untrusted = capsys.readouterr().err
    assert "Untrusted repository config" in err_untrusted

    # H-1: `swep trust` records SHA-256 and allows subsequent runs
    rc_trust = main(["trust", "--root", str(root)])
    assert rc_trust == 0
    assert "Trusted " in capsys.readouterr().out

    # 1. Run with --max-findings 1 (JSON default) -> exit code still 1, cache still has all 3 findings!
    rc = main(["run", "custom", "--root", str(root), "--max-findings", "1"])
    assert rc == 1
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert parsed["schema_version"] == "peanuts.sweeper.v1"
    assert parsed["status"] == "failed"
    assert parsed["summary"]["findings_total"] == 3
    assert parsed["summary"]["findings_shown"] == 1
    assert parsed["summary"]["findings_truncated"] == 2
    assert len(parsed["findings"]) == 1
    assert parsed["findings"][0]["rule"] == "F821"

    # Verify full untruncated report is cached
    cached = UnifiedReport.from_dict(json.loads((cache_dir / "latest.json").read_text(encoding="utf-8")))
    assert len(cached.findings) == 3
    assert cached.summary.findings_truncated == 0

    # 2. `swep format` without '-' reads repo cache directly (NEVER blocks on stdin!)
    rc_fmt = main(["format", "--root", str(root), "--to", "compact", "--scope", "src/a.py"])
    assert rc_fmt == 0
    compact_out = capsys.readouterr().out
    assert "\x1b" not in compact_out
    assert "\u202e" not in compact_out
    assert "src/a.py:5:1: error [fake-ruff/F821] undef <b>line2</b> `code`" in compact_out
    assert "src/a.py:1:8: warning [fake-ruff/F401] unused | pipe (fixable)" in compact_out
    assert "src/b.py" not in compact_out
    assert "sweeper: status=failed" in compact_out

    # 3. M-6: Cache isolation — another repo does NOT silently inherit `latest.json` without `--latest`
    other_repo = tmp_path / "other-repo"
    other_repo.mkdir()
    rc_iso = main(["format", "--root", str(other_repo), "--to", "compact"])
    assert rc_iso == 2
    assert "No cached sweeper report found" in capsys.readouterr().err
    rc_latest = main(["format", "--root", str(other_repo), "--to", "compact", "--latest"])
    assert rc_latest == 0
    assert "sweeper: status=failed" in capsys.readouterr().out

    # 4. `swep format -` reads piped JSON from stdin -> Markdown with HTML/pipe escaping + exit-code option
    monkeypatch.setattr(sys, "stdin", io.StringIO(out))
    rc_md = main(["format", "-", "--to", "md", "--exit-code"])
    assert rc_md == 1
    md_out = capsys.readouterr().out
    assert "## Sweeper Report: `FAILED`" in md_out
    assert "`fake-ruff/F821`" in md_out
    assert "&lt;b&gt;line2&lt;/b&gt;" in md_out
    assert "\x1b" not in md_out

    # 5. `swep untrust` removes trust
    rc_untrust = main(["untrust", "--root", str(root)])
    assert rc_untrust == 0
    assert "Removed trust" in capsys.readouterr().out


def test_cli_list_and_doctor_hermetic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # L-6: Hermetic PATH so host tools never affect test determinism
    root = tmp_path / "repo"
    root.mkdir()
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.setenv("PEANUTS_SWEEPER_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("PEANUTS_SWEEPER_CONFIG", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "empty-xdg-config"))

    rc_list = main(["list", "--root", str(root), "--format", "json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert "lint" in listed["tasks"] and "dead-code" in listed["tasks"]
    assert "ruff-lint" in listed["checks"]

    # Doctor with a required missing binary -> exit 2 (using --trust-repo-config)
    (root / ".peanuts-sweeper.toml").write_text(
        '[checks.req-missing]\ntool = "nope"\nlangs = ["py"]\ncmd = ["no-such-bin-99999"]\nconverter = "ruff-json"\n',
        encoding="utf-8",
    )
    rc_doc = main(["doctor", "--root", str(root), "--trust-repo-config", "--format", "json"])
    assert rc_doc == 2
    doc_data = json.loads(capsys.readouterr().out)
    assert doc_data["summary"]["missing_required"] == 1


def test_malformed_report_json_raises_format_error_not_type_error() -> None:
    # H-4: unhashable list inside status/severity must raise FormatError, never TypeError
    bad_payload = json.dumps(
        {
            "schema_version": "peanuts.sweeper.v1",
            "status": ["unhashable"],
            "selection": {"fail_on": "warning"},
            "summary": {"by_severity": {}},
        }
    )
    with pytest.raises(FormatError, match="Invalid report status"):
        parse_report_json(bad_payload, "test")

    # H-4: overly large integer literal raises FormatError (ValueError caught)
    huge_int = '{"a": ' + ("9" * 5000) + "}"
    with pytest.raises(FormatError, match="Invalid JSON"):
        parse_report_json(huge_int, "test")
