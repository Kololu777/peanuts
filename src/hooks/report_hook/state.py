"""Local state storage for armed printer tests, receipts, cooldowns, and decision logs."""

from __future__ import annotations

import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

ArmedProvider = Literal["any", "agy", "claude", "codex"]

ARMED_FILENAME = "test-armed.json"
RECEIPT_FILENAME = "test-receipt.json"
COOLDOWNS_FILENAME = "cooldowns.json"
FIRED_TURNS_FILENAME = "fired-turns.json"
GIT_BASELINES_FILENAME = "git-baselines.json"
DECISIONS_FILENAME = "decisions.jsonl"


@dataclass(frozen=True)
class ArmedTest:
    """One-shot printer test armed by `test-arm` or `test-live`."""

    test_id: str
    provider: ArmedProvider
    armed_at: str
    expires_at: str

    def is_expired(self, *, now: datetime | None = None) -> bool:
        ref = now.astimezone(UTC) if now is not None else datetime.now(UTC)
        try:
            exp = datetime.fromisoformat(self.expires_at.replace("Z", "+00:00"))
        except ValueError:
            return True
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=UTC)
        return ref > exp

    def matches_provider(self, provider: str) -> bool:
        return self.provider == "any" or self.provider == provider


@dataclass(frozen=True)
class TestReceipt:
    """Receipt written when an armed printer test is actually invoked by a CLI."""

    test_id: str
    provider: str
    fired_at: str
    decision: str
    cwd: str
    conversation_id: str


def _atomic_write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + f".{secrets.token_hex(4)}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(path)


def _read_json_dict(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    result: dict[str, object] = {}
    for k, v in raw.items():
        if isinstance(k, str):
            result[k] = v
    return result


def arm_printer_test(
    state_dir: Path,
    *,
    provider: ArmedProvider = "any",
    ttl_seconds: float = 120.0,
    now: datetime | None = None,
) -> ArmedTest:
    """Arm a one-shot printer test that triggers on the next Stop hook call."""
    ref = now.astimezone(UTC) if now is not None else datetime.now(UTC)
    test_id = f"pt-{secrets.token_hex(4)}"
    armed = ArmedTest(
        test_id=test_id,
        provider=provider,
        armed_at=ref.isoformat(),
        expires_at=(ref + timedelta(seconds=ttl_seconds)).isoformat(),
    )
    _atomic_write_json(
        state_dir / ARMED_FILENAME,
        {
            "test_id": armed.test_id,
            "provider": armed.provider,
            "armed_at": armed.armed_at,
            "expires_at": armed.expires_at,
        },
    )
    return armed


def read_armed_test(state_dir: Path) -> ArmedTest | None:
    """Read the currently armed printer test without consuming it."""
    data = _read_json_dict(state_dir / ARMED_FILENAME)
    if data is None:
        return None
    test_id = data.get("test_id")
    raw_provider = data.get("provider")
    armed_at = data.get("armed_at")
    expires_at = data.get("expires_at")
    if not (
        isinstance(test_id, str)
        and isinstance(raw_provider, str)
        and raw_provider in ("any", "agy", "claude", "codex")
        and isinstance(armed_at, str)
        and isinstance(expires_at, str)
    ):
        return None
    provider: ArmedProvider = (
        "any"
        if raw_provider == "any"
        else ("agy" if raw_provider == "agy" else ("claude" if raw_provider == "claude" else "codex"))
    )
    return ArmedTest(test_id=test_id, provider=provider, armed_at=armed_at, expires_at=expires_at)


def clear_armed_test(state_dir: Path) -> bool:
    """Remove any pending armed printer test file."""
    path = state_dir / ARMED_FILENAME
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def consume_armed_test(
    state_dir: Path,
    *,
    provider: str,
    now: datetime | None = None,
) -> ArmedTest | None:
    """Atomically consume a matching, non-expired armed printer test if present."""
    armed = read_armed_test(state_dir)
    if armed is None:
        return None
    if armed.is_expired(now=now):
        clear_armed_test(state_dir)
        return None
    if not armed.matches_provider(provider):
        return None
    # Consume once so subsequent stops do not re-fire
    if not clear_armed_test(state_dir):
        return None
    return armed


def write_test_receipt(state_dir: Path, receipt: TestReceipt) -> Path:
    """Record a receipt proving a live CLI invoked the hook during a printer test."""
    path = state_dir / RECEIPT_FILENAME
    _atomic_write_json(
        path,
        {
            "test_id": receipt.test_id,
            "provider": receipt.provider,
            "fired_at": receipt.fired_at,
            "decision": receipt.decision,
            "cwd": receipt.cwd,
            "conversation_id": receipt.conversation_id,
        },
    )
    return path


def read_test_receipt(state_dir: Path) -> TestReceipt | None:
    """Read the latest printer-test receipt if present."""
    data = _read_json_dict(state_dir / RECEIPT_FILENAME)
    if data is None:
        return None
    test_id = data.get("test_id")
    provider = data.get("provider")
    fired_at = data.get("fired_at")
    decision = data.get("decision")
    cwd = data.get("cwd")
    conversation_id = data.get("conversation_id")
    if not (
        isinstance(test_id, str)
        and isinstance(provider, str)
        and isinstance(fired_at, str)
        and isinstance(decision, str)
        and isinstance(cwd, str)
        and isinstance(conversation_id, str)
    ):
        return None
    return TestReceipt(
        test_id=test_id,
        provider=provider,
        fired_at=fired_at,
        decision=decision,
        cwd=cwd,
        conversation_id=conversation_id,
    )


def read_git_baseline(state_dir: Path, baseline_key: str) -> dict[str, dict[str, object]] | None:
    """Load the previously saved per-file git snapshot for `baseline_key`, if any."""
    if not baseline_key:
        return None
    data = _read_json_dict(state_dir / GIT_BASELINES_FILENAME)
    if data is None:
        return None
    entry = data.get(baseline_key)
    if not isinstance(entry, dict):
        return None
    raw_files = entry.get("files")
    if not isinstance(raw_files, dict):
        return None
    out: dict[str, dict[str, object]] = {}
    for rel, stat in raw_files.items():
        if isinstance(rel, str) and isinstance(stat, dict):
            out[rel] = {str(k): v for k, v in stat.items()}
    return out


def write_git_baseline(
    state_dir: Path,
    baseline_key: str,
    snapshot: dict[str, dict[str, object]],
    *,
    now: datetime | None = None,
) -> None:
    """Persist the latest per-file git snapshot for `baseline_key` (retaining recent entries)."""
    if not baseline_key:
        return
    path = state_dir / GIT_BASELINES_FILENAME
    existing = _read_json_dict(path) or {}
    ref = (now.astimezone(UTC) if now is not None else datetime.now(UTC)).timestamp()
    cleaned: dict[str, object] = {}
    for k, v in existing.items():
        if isinstance(v, dict):
            ts = v.get("updated_at")
            if isinstance(ts, (int, float)) and (ref - float(ts)) < 86400.0 * 7:
                cleaned[k] = v
    cleaned[baseline_key] = {"updated_at": ref, "files": snapshot}
    # Cap stored baselines to 40 entries
    if len(cleaned) > 40:
        ordered = sorted(
            cleaned.items(),
            key=lambda kv: float(kv[1].get("updated_at", 0.0)) if isinstance(kv[1], dict) else 0.0,
        )
        cleaned = dict(ordered[-40:])
    _atomic_write_json(path, cleaned)


def has_fired_for_turn(state_dir: Path, turn_key: str) -> bool:
    """Return True if the hook already fired once for this exact user turn."""
    if not turn_key:
        return False
    data = _read_json_dict(state_dir / FIRED_TURNS_FILENAME)
    if data is None:
        return False
    return turn_key in data


def record_fired_turn(
    state_dir: Path,
    turn_key: str,
    *,
    now: datetime | None = None,
) -> None:
    """Record that the hook has fired once for `turn_key` so subsequent Stops in the same turn pass."""
    if not turn_key:
        return
    path = state_dir / FIRED_TURNS_FILENAME
    existing = _read_json_dict(path) or {}
    ref = (now.astimezone(UTC) if now is not None else datetime.now(UTC)).timestamp()
    cleaned: dict[str, object] = {
        k: v for k, v in existing.items() if isinstance(v, (int, float)) and (ref - float(v)) < 86400.0
    }
    cleaned[turn_key] = ref
    _atomic_write_json(path, cleaned)


def is_in_cooldown(
    state_dir: Path,
    conversation_id: str,
    cooldown_seconds: float,
    *,
    now: datetime | None = None,
) -> bool:
    """Return True if `conversation_id` fired within the last `cooldown_seconds`."""
    if cooldown_seconds <= 0 or not conversation_id:
        return False
    data = _read_json_dict(state_dir / COOLDOWNS_FILENAME)
    if data is None:
        return False
    raw_ts = data.get(conversation_id)
    if not isinstance(raw_ts, (int, float)):
        return False
    ref = (now.astimezone(UTC) if now is not None else datetime.now(UTC)).timestamp()
    return (ref - float(raw_ts)) < cooldown_seconds


def record_cooldown(
    state_dir: Path,
    conversation_id: str,
    *,
    now: datetime | None = None,
) -> None:
    """Record the last fire timestamp for `conversation_id`."""
    if not conversation_id:
        return
    path = state_dir / COOLDOWNS_FILENAME
    existing = _read_json_dict(path) or {}
    ref = (now.astimezone(UTC) if now is not None else datetime.now(UTC)).timestamp()
    # Keep at most 100 recent entries
    cleaned: dict[str, object] = {
        k: v for k, v in existing.items() if isinstance(v, (int, float)) and (ref - float(v)) < 86400.0
    }
    cleaned[conversation_id] = ref
    _atomic_write_json(path, cleaned)


def append_decision_log(
    state_dir: Path,
    entry: dict[str, object],
    *,
    max_entries: int = 200,
) -> None:
    """Append one JSONL audit record to `decisions.jsonl` and rotate if configured."""
    path = state_dir / DECISIONS_FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False)
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        return

    if max_entries > 0:
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            if len(lines) > max_entries:
                trimmed = "\n".join(lines[-max_entries:]) + "\n"
                path.write_text(trimmed, encoding="utf-8")
        except OSError:
            pass


def read_decision_log(state_dir: Path, *, limit: int = 20, fired_only: bool = False) -> list[dict[str, object]]:
    """Read recent decision audit log entries (newest last)."""
    path = state_dir / DECISIONS_FILENAME
    if not path.is_file():
        return []
    entries: list[dict[str, object]] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(parsed, dict):
                continue
            if fired_only and not parsed.get("fired"):
                continue
            entries.append(parsed)
    except OSError:
        return []
    if limit > 0:
        return entries[-limit:]
    return entries
