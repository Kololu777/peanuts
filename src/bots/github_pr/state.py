"""Persistent PR & CI check status tracker (distinguishes success / failure / pending / not_run; stdlib only)."""

from __future__ import annotations

import fnmatch
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from bots.github_pr.events import PullRequestEvent

CheckState = Literal["not_run", "pending", "success", "failure"]
OverallStatus = Literal["passing", "failing", "pending", "not_run"]

_MAX_UNREFERENCED_COMMITS = 500


def classify_check_state(raw_status: str | None, conclusion: str | None) -> CheckState:
    """Classify raw GitHub check/status fields into `not_run` | `pending` | `success` | `failure`."""
    if conclusion:
        c = conclusion.strip().lower()
        if c in ("success", "neutral", "skipped"):
            return "success"
        return "failure"

    if raw_status:
        s = raw_status.strip().lower()
        if s in ("queued", "in_progress", "pending", "waiting", "requested"):
            return "pending"
        if s == "completed":
            return "failure"

    return "not_run"


@dataclass(frozen=True)
class CheckEntry:
    """Current status of a single named CI check on a PR's `head_sha`."""

    name: str
    required: bool
    state: CheckState
    raw_status: str | None = None
    conclusion: str | None = None
    details_url: str | None = None
    description: str | None = None
    updated_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "required": self.required,
            "state": self.state,
            "raw_status": self.raw_status,
            "conclusion": self.conclusion,
            "details_url": self.details_url,
            "description": self.description,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class PRCheckSummary:
    """Aggregated CI status view for one Pull Request at its current `head_sha`."""

    repository: str
    pr_number: int
    pr_title: str
    pr_url: str
    pr_state: str
    pr_draft: bool | None
    pr_merged: bool | None
    pr_is_fork: bool | None
    pr_author: str
    base_branch: str
    head_branch: str
    head_sha: str
    updated_at: str
    overall_status: OverallStatus
    checks: tuple[CheckEntry, ...]

    @property
    def succeeded_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "success")

    @property
    def failed_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "failure")

    @property
    def pending_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "pending")

    @property
    def not_run_checks(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.checks if c.state == "not_run")

    def to_dict(self) -> dict[str, object]:
        return {
            "repository": self.repository,
            "pr_number": self.pr_number,
            "pr_title": self.pr_title,
            "pr_url": self.pr_url,
            "pr_state": self.pr_state,
            "pr_draft": self.pr_draft,
            "pr_merged": self.pr_merged,
            "pr_is_fork": self.pr_is_fork,
            "pr_author": self.pr_author,
            "base_branch": self.base_branch,
            "head_branch": self.head_branch,
            "head_sha": self.head_sha,
            "updated_at": self.updated_at,
            "overall_status": self.overall_status,
            "counts": {
                "success": len(self.succeeded_checks),
                "failure": len(self.failed_checks),
                "pending": len(self.pending_checks),
                "not_run": len(self.not_run_checks),
            },
            "succeeded_checks": list(self.succeeded_checks),
            "failed_checks": list(self.failed_checks),
            "pending_checks": list(self.pending_checks),
            "not_run_checks": list(self.not_run_checks),
            "checks": [c.to_dict() for c in self.checks],
        }


def _as_dict(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return {str(k): v for k, v in value.items()}
    return {}


def _as_str(value: object) -> str:
    return value if isinstance(value, str) else ""


def _as_opt_str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _as_opt_bool(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


def _as_int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _compute_overall_status(checks: tuple[CheckEntry, ...]) -> OverallStatus:
    if not checks:
        return "not_run"
    if any(c.state == "failure" for c in checks):
        return "failing"
    if any(c.state == "pending" for c in checks):
        return "pending"
    if any(c.state == "not_run" for c in checks):
        return "not_run"
    return "passing"


def resolve_required_checks(
    repository: str,
    required_checks: Mapping[str, tuple[str, ...]],
) -> tuple[str, ...]:
    """Return all required check names whose repo glob pattern matches `repository`."""
    repo_lower = repository.lower()
    seen: set[str] = set()
    ordered: list[str] = []
    for pattern, names in required_checks.items():
        if fnmatch.fnmatchcase(repo_lower, pattern.lower()):
            for name in names:
                if name not in seen:
                    seen.add(name)
                    ordered.append(name)
    return tuple(ordered)


class PRStateStore:
    """Atomic JSON-backed store tracking PR `head_sha` values and per-commit check outcomes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._prs: dict[str, dict[str, object]] = {}
        self._commits: dict[str, dict[str, dict[str, object]]] = {}
        self._load()

    def _pr_key(self, repository: str, pr_number: int) -> str:
        return f"{repository.lower()}#{pr_number}"

    def _commit_key(self, repository: str, sha: str) -> str:
        return f"{repository.lower()}@{sha.lower()}"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if not isinstance(raw, dict):
            return

        raw_prs = _as_dict(raw.get("prs"))
        for key, entry in raw_prs.items():
            if isinstance(entry, dict):
                self._prs[key] = _as_dict(entry)

        raw_commits = _as_dict(raw.get("commits"))
        for ckey, checks_map in raw_commits.items():
            if isinstance(checks_map, dict):
                parsed_checks: dict[str, dict[str, object]] = {}
                for cname, cval in checks_map.items():
                    if isinstance(cval, dict):
                        parsed_checks[str(cname)] = _as_dict(cval)
                self._commits[ckey] = parsed_checks

    def _prune_commits(self) -> None:
        referenced: set[str] = set()
        for pr in self._prs.values():
            repo = _as_str(pr.get("repository"))
            sha = _as_str(pr.get("head_sha"))
            if repo and sha:
                referenced.add(self._commit_key(repo, sha))

        unreferenced = [k for k in self._commits if k not in referenced]
        overflow = len(unreferenced) - _MAX_UNREFERENCED_COMMITS
        if overflow > 0:
            for stale_key in unreferenced[:overflow]:
                self._commits.pop(stale_key, None)

    def _save(self) -> None:
        self._prune_commits()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, object] = {
            "schema_version": 1,
            "prs": self._prs,
            "commits": self._commits,
        }
        tmp_path = self.path.with_name(f".{self.path.name}.tmp.{os.getpid()}")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, self.path)

    def record_event(self, event: PullRequestEvent, *, allow_stub_pr: bool = True) -> bool:
        """Update PR metadata or commit check status from a normalized GitHub event.

        Returns True if the state file was updated.
        """
        ts = event.received_at.isoformat()

        if event.github_event == "pull_request" and event.pr_number is not None:
            key = self._pr_key(event.repository, event.pr_number)
            existing = self._prs.get(key, {})
            self._prs[key] = {
                "repository": event.repository,
                "pr_number": event.pr_number,
                "pr_title": event.pr_title or _as_str(existing.get("pr_title")),
                "pr_url": event.pr_url or _as_str(existing.get("pr_url")),
                "pr_state": event.pr_state or _as_str(existing.get("pr_state")) or "open",
                "pr_draft": event.pr_draft if event.pr_draft is not None else existing.get("pr_draft"),
                "pr_merged": event.pr_merged if event.pr_merged is not None else existing.get("pr_merged"),
                "pr_is_fork": event.pr_is_fork if event.pr_is_fork is not None else existing.get("pr_is_fork"),
                "pr_author": event.pr_author or _as_str(existing.get("pr_author")),
                "base_branch": event.base_branch or _as_str(existing.get("base_branch")),
                "head_branch": event.head_branch or _as_str(existing.get("head_branch")),
                "head_sha": event.head_sha or _as_str(existing.get("head_sha")),
                "updated_at": ts,
            }
            self._save()
            return True

        if event.github_event in ("check_run", "status") and event.check_name and event.head_sha:
            ckey = self._commit_key(event.repository, event.head_sha)
            checks_map = self._commits.setdefault(ckey, {})
            checks_map[event.check_name] = {
                "name": event.check_name,
                "source_event": event.github_event,
                "raw_status": event.check_status,
                "conclusion": event.check_conclusion,
                "details_url": event.comment_url,
                "description": event.comment_body,
                "updated_at": ts,
            }
            # If check_run references a PR we haven't seen a pull_request event for yet, optionally stub it.
            if allow_stub_pr and event.pr_number is not None:
                pkey = self._pr_key(event.repository, event.pr_number)
                if pkey not in self._prs:
                    self._prs[pkey] = {
                        "repository": event.repository,
                        "pr_number": event.pr_number,
                        "pr_title": event.pr_title,
                        "pr_url": event.pr_url,
                        "pr_state": "open",
                        "pr_draft": None,
                        "pr_merged": None,
                        "pr_is_fork": event.pr_is_fork,
                        "pr_author": event.pr_author,
                        "base_branch": event.base_branch,
                        "head_branch": event.head_branch,
                        "head_sha": event.head_sha,
                        "updated_at": ts,
                    }
            self._save()
            return True

        return False

    def list_summaries(
        self,
        *,
        required_checks: Mapping[str, tuple[str, ...]] | None = None,
        repo_filter: str | None = None,
        pr_number: int | None = None,
        include_closed: bool = False,
        only_status: OverallStatus | None = None,
    ) -> list[PRCheckSummary]:
        """Build aggregated CI status summaries for tracked PRs."""
        req_map = required_checks or {}
        summaries: list[PRCheckSummary] = []

        for raw_pr in self._prs.values():
            repo = _as_str(raw_pr.get("repository"))
            num = _as_int(raw_pr.get("pr_number"))
            pr_state = _as_str(raw_pr.get("pr_state")) or "open"

            if not include_closed and pr_state.lower() != "open":
                continue
            if repo_filter and not fnmatch.fnmatchcase(repo.lower(), repo_filter.lower()):
                continue
            if pr_number is not None and num != pr_number:
                continue

            head_sha = _as_str(raw_pr.get("head_sha"))
            observed_map = self._commits.get(self._commit_key(repo, head_sha), {}) if head_sha else {}
            expected_names = resolve_required_checks(repo, req_map)

            entries: list[CheckEntry] = []
            seen_names: set[str] = set()

            for req_name in expected_names:
                seen_names.add(req_name)
                obs = observed_map.get(req_name)
                if obs is None:
                    entries.append(CheckEntry(name=req_name, required=True, state="not_run"))
                else:
                    raw_status = _as_opt_str(obs.get("raw_status"))
                    conclusion = _as_opt_str(obs.get("conclusion"))
                    entries.append(
                        CheckEntry(
                            name=req_name,
                            required=True,
                            state=classify_check_state(raw_status, conclusion),
                            raw_status=raw_status,
                            conclusion=conclusion,
                            details_url=_as_opt_str(obs.get("details_url")),
                            description=_as_opt_str(obs.get("description")),
                            updated_at=_as_opt_str(obs.get("updated_at")),
                        )
                    )

            for obs_name in sorted(observed_map.keys()):
                if obs_name in seen_names:
                    continue
                obs = observed_map[obs_name]
                raw_status = _as_opt_str(obs.get("raw_status"))
                conclusion = _as_opt_str(obs.get("conclusion"))
                entries.append(
                    CheckEntry(
                        name=obs_name,
                        required=False,
                        state=classify_check_state(raw_status, conclusion),
                        raw_status=raw_status,
                        conclusion=conclusion,
                        details_url=_as_opt_str(obs.get("details_url")),
                        description=_as_opt_str(obs.get("description")),
                        updated_at=_as_opt_str(obs.get("updated_at")),
                    )
                )

            checks_tuple = tuple(entries)
            overall = _compute_overall_status(checks_tuple)
            if only_status is not None and overall != only_status:
                continue

            summaries.append(
                PRCheckSummary(
                    repository=repo,
                    pr_number=num,
                    pr_title=_as_str(raw_pr.get("pr_title")),
                    pr_url=_as_str(raw_pr.get("pr_url")),
                    pr_state=pr_state,
                    pr_draft=_as_opt_bool(raw_pr.get("pr_draft")),
                    pr_merged=_as_opt_bool(raw_pr.get("pr_merged")),
                    pr_is_fork=_as_opt_bool(raw_pr.get("pr_is_fork")),
                    pr_author=_as_str(raw_pr.get("pr_author")),
                    base_branch=_as_str(raw_pr.get("base_branch")),
                    head_branch=_as_str(raw_pr.get("head_branch")),
                    head_sha=head_sha,
                    updated_at=_as_str(raw_pr.get("updated_at")),
                    overall_status=overall,
                    checks=checks_tuple,
                )
            )

        summaries.sort(key=lambda s: (s.repository.lower(), s.pr_number))
        return summaries
