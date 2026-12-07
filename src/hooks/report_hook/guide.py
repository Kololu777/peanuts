"""Portable, version-pinned (`uvx`) Markdown setup guide generator for agy, Claude Code, and Codex CLI."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hooks.report_hook.config import ReportHookConfig, contract_home_path, dump_config_toml
from hooks.report_hook.providers import ALL_PROVIDERS, ProviderName

ScopeKind = Literal["global", "project"]

DEFAULT_REPO_URL = "https://github.com/Kololu777/peanuts"
DEFAULT_ENTRY_SCRIPT = "peanuts-tool-report-hook"
_SAFE_SHELL_REL_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@:+-]+$")


@dataclass(frozen=True)
class RepoPinInfo:
    """Detected git repository URL and commit hash for `uvx` pinning."""

    repo_url: str
    ref: str
    is_dirty: bool


def _normalize_repo_url(raw_url: str) -> str:
    url = raw_url.strip()
    if not url:
        return DEFAULT_REPO_URL
    # Convert SSH URL like git@github.com:org/repo.git -> https://github.com/org/repo
    ssh_match = re.match(r"^git@([^:]+):(.+?)(?:\.git)?$", url)
    if ssh_match:
        return f"https://{ssh_match.group(1)}/{ssh_match.group(2)}"
    if url.endswith(".git"):
        url = url[:-4]
    return url


def _run_git_text(args: list[str], cwd: Path) -> str | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def detect_repo_pin() -> RepoPinInfo:
    """Detect the current git repository URL, HEAD commit SHA, and dirty status."""
    repo_dir = Path(__file__).resolve().parents[3]
    raw_url = _run_git_text(["remote", "get-url", "origin"], repo_dir)
    repo_url = _normalize_repo_url(raw_url) if raw_url else DEFAULT_REPO_URL
    head_sha = _run_git_text(["rev-parse", "HEAD"], repo_dir) or "main"
    status = _run_git_text(["status", "--porcelain"], repo_dir)
    is_dirty = bool(status)
    return RepoPinInfo(repo_url=repo_url, ref=head_sha, is_dirty=is_dirty)


def build_uvx_runner_command(*, repo_url: str | None = None, ref: str | None = None) -> str:
    """Build a version-pinned `uvx --from git+<url>@<ref> peanuts-tool-report-hook` command."""
    detected = detect_repo_pin()
    resolved_url = _normalize_repo_url(repo_url) if (repo_url and repo_url.strip()) else detected.repo_url
    resolved_ref = ref.strip() if (ref and ref.strip()) else detected.ref
    spec = f"git+{resolved_url}@{resolved_ref}"
    quoted_spec = spec if _SAFE_REF_RE.match(spec) else shlex.quote(spec)
    return f"uvx --from {quoted_spec} {DEFAULT_ENTRY_SCRIPT}"


def resolve_default_runner_command(*, repo_url: str | None = None, ref: str | None = None) -> str:
    """Return the default portable version-pinned `uvx` runner command."""
    return build_uvx_runner_command(repo_url=repo_url, ref=ref)


def format_portable_shell_path(path: Path) -> str:
    """Format a config path for POSIX shells using `$HOME/...` when under the home directory."""
    resolved = path.expanduser().resolve()
    home = Path.home().resolve()
    try:
        rel = resolved.relative_to(home).as_posix()
    except ValueError:
        return shlex.quote(str(resolved))
    if rel == ".":
        return '"$HOME"'
    if _SAFE_SHELL_REL_RE.match(rel):
        return f"$HOME/{rel}"
    escaped = rel.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"$HOME/{escaped}"'


def build_hook_command(
    base_command: str,
    *,
    config_path: Path,
    provider: ProviderName,
    subcommand: Literal["run", "session-start"] = "run",
) -> str:
    """Build the exact portable shell command string to place inside each CLI's hook config."""
    shell_cfg = format_portable_shell_path(config_path)
    return f"{base_command} {subcommand} -c {shell_cfg} --provider {provider}"


def _provider_config_path(provider: ProviderName, scope: ScopeKind) -> str:
    if provider == "agy":
        return "~/.gemini/config/hooks.json" if scope == "global" else ".agents/hooks.json"
    if provider == "claude":
        return "~/.claude/settings.json" if scope == "global" else ".claude/settings.json"
    return "~/.codex/hooks.json" if scope == "global" else ".codex/hooks.json"


def _provider_snippet(
    provider: ProviderName,
    stop_command: str,
    *,
    session_start_command: str | None = None,
) -> str:
    if provider == "agy":
        hook_body: dict[str, object] = {}
        if session_start_command:
            hook_body["SessionStart"] = [
                {
                    "type": "command",
                    "command": session_start_command,
                    "timeout": 15,
                }
            ]
        hook_body["Stop"] = [
            {
                "type": "command",
                "command": stop_command,
                "timeout": 30,
            }
        ]
        snippet: dict[str, object] = {"report-hook": hook_body}
    else:
        hooks_map: dict[str, object] = {}
        if session_start_command:
            hooks_map["SessionStart"] = [
                {
                    "hooks": [
                        {
                            "type": "command",
                            "command": session_start_command,
                            "timeout": 15,
                        }
                    ]
                }
            ]
        hooks_map["Stop"] = [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": stop_command,
                        "timeout": 30,
                    }
                ]
            }
        ]
        snippet = {"hooks": hooks_map}
    return json.dumps(snippet, ensure_ascii=False, indent=2)


def _format_threshold_table(cfg: ReportHookConfig) -> str:
    t = cfg.trigger
    rows = [
        (
            "判定モード (`trigger.mode`)",
            f"`{t.mode}`（{'いずれか1つ達成で発火 (OR)' if t.mode == 'any' else '有効項目すべて達成で発火 (AND)'}）",
        ),
        (
            "変更計測スコープ (`trigger.diff_scope`)",
            f"`{t.diff_scope}`（{'このターン中の変更のみ計測' if t.diff_scope == 'turn' else 'リポジトリ全体の未コミット差分を計測'}）",
        ),
        (
            "経過時間 (`min_duration_seconds`)",
            f"`{int(t.min_duration_seconds)}s`" if t.min_duration_seconds > 0 else "`0` (無効)",
        ),
        ("ツール実行回数 (`min_tool_calls`)", f"`{t.min_tool_calls}`" if t.min_tool_calls > 0 else "`0` (無効)"),
        (
            "アシスタント応答数 (`min_assistant_turns`)",
            f"`{t.min_assistant_turns}`" if t.min_assistant_turns > 0 else "`0` (無効)",
        ),
        (
            "Git 変更ファイル数 (`min_changed_files`)",
            f"`{t.min_changed_files}`" if t.min_changed_files > 0 else "`0` (無効)",
        ),
        ("Git 変更行数 (`min_changed_lines`)", f"`{t.min_changed_lines}`" if t.min_changed_lines > 0 else "`0` (無効)"),
        (
            "除外ルール (`respect_gitignore` + `exclude_paths`)",
            f"`.gitignore` {'有効' if t.respect_gitignore else '無効'} + {len(t.exclude_paths)} パターン",
        ),
        ("誘導先スキル (`prompt.skill_name`)", f"`{cfg.prompt.skill_name}`"),
        (
            "HTML 成果物保存先 (`artifacts.dir`)",
            (
                f"`{contract_home_path(cfg.artifacts.dir)}`（SessionStart 注入: "
                f"{'有効' if cfg.artifacts.inject_on_session_start else '無効'}）"
            )
            if cfg.artifacts.dir is not None
            else "未設定",
        ),
        ("状態・テスト出力先 (`state.state_dir`)", f"`{contract_home_path(cfg.state.state_dir)}`"),
    ]
    lines = ["| 項目 | 設定値 |", "| --- | --- |"]
    for label, value in rows:
        lines.append(f"| {label} | {value} |")
    return "\n".join(lines)


def generate_setup_guide(
    cfg: ReportHookConfig,
    *,
    config_path: Path,
    providers: tuple[ProviderName, ...] = ALL_PROVIDERS,
    scope: ScopeKind = "global",
    base_command: str | None = None,
    repo_url: str | None = None,
    ref: str | None = None,
) -> str:
    """Generate a portable, `uvx` version-pinned Markdown setup & verification guide for AI agents."""
    runner = (
        base_command.strip()
        if (base_command and base_command.strip())
        else resolve_default_runner_command(repo_url=repo_url, ref=ref)
    )
    display_cfg = contract_home_path(config_path)
    shell_cfg = format_portable_shell_path(config_path)
    toml_block = dump_config_toml(cfg).rstrip("\n")

    sections: list[str] = [
        "# Report Hook 導入手順書（AI エージェントへそのままコピペ用）",
        "",
        "以下の手順に従って、`report-hook`（大規模作業の完了時に指定スキルへ誘導する `Stop` フック）を環境に導入し、最後にプリンターテスト（発火検証）まで完了してください。",
        "",
        "> 補足: 既存の JSON 設定がある場合は上書きせず、`report-hook` の `Stop` エントリだけをマージ（重複時は更新）してください。ユーザーから dotfiles 等の個別管理方針が追記されている場合はそちらに従ってください。",
        "",
        "## 0. コマンドの事前ウォームアップ・バージョン確認（`uvx` 固定版）",
        "",
        "初回キャッシュ作成と動作確認を兼ねて次を実行してください（事前インストール不要、`uvx` がコミットハッシュ固定でキャッシュ実行します）：",
        "",
        "```bash",
        f"{runner} --version",
        "```",
        "",
        "## 1. 発火条件ファイル（TOML）の配置",
        "",
        f"次の内容を `{display_cfg}` に保存してください（既に同じ内容がある場合はそのままでOKです）：",
        "",
        "```toml",
        toml_block,
        "```",
        "",
        "### 発火条件サマリ",
        "",
        _format_threshold_table(cfg),
        "",
        "---",
        "",
        "## 2. 各 CLI へのフック登録",
        "",
    ]

    titles: dict[ProviderName, str] = {
        "agy": "Antigravity (`agy`)",
        "claude": "Claude Code (`claude`)",
        "codex": "OpenAI Codex CLI (`codex`)",
    }

    include_session_start = cfg.artifacts.dir is not None and cfg.artifacts.inject_on_session_start
    for idx, prov in enumerate(providers, start=1):
        target_path = _provider_config_path(prov, scope)
        hook_cmd = build_hook_command(runner, config_path=config_path, provider=prov, subcommand="run")
        ss_cmd = (
            build_hook_command(runner, config_path=config_path, provider=prov, subcommand="session-start")
            if include_session_start
            else None
        )
        snippet = _provider_snippet(prov, hook_cmd, session_start_command=ss_cmd)

        sections.extend(
            [
                f"### 2.{idx} {titles[prov]}",
                "",
                f"- **設定ファイル**: `{target_path}`",
                "- **マージする内容**:",
                "",
                "```json",
                snippet,
                "```",
                "",
            ]
        )
        if prov == "agy":
            sections.append(
                '> 補足: `agy` の `Stop` フックはトップレベルのフック名（`"report-hook"`）配下に配列で直接書きます（`matcher` ラッパー不要）。発火時は `{"decision": "continue", "reason": "..."}` を返します。\n'
            )
        elif prov == "claude":
            sections.append(
                '> 補足: Claude Code の `Stop` フックは `settings.json` の `hooks.Stop` 配列にマージします。発火時は `{"decision": "block", "reason": "..."}` を返します。\n'
            )
        else:
            sections.append(
                "> 補足: Codex CLI の `Stop` フックは `hooks.json` の `hooks.Stop` 配列にマージします。新しく追加・変更したフックは Codex CLI 上で `/hooks` を開いて信頼（Trust）が必要な場合があります。\n"
            )

    # Verification section (Printer Test)
    prov_csv = ",".join(providers)
    sections.extend(
        [
            "---",
            "",
            "## 3. 導入テスト（プリンターテスト：実際に発火するか検証）",
            "",
            "設定を反映したら、以下の 2 段階で**本当にフックが発火すること**を検証して結果を報告してください。",
            "",
            "### Step A: オフライン契約テスト（設定・ループ防止・3 CLI 出力形式の検証）",
            "",
            "```bash",
            f"{runner} test-fire -c {shell_cfg} --provider {prov_csv}",
            "```",
            "",
            "すべて `PASS` になることを確認してください。",
            "",
            "### Step B: 実機プリンターテスト（各 CLI が実際にフックを呼び出すか検証）",
            "",
            "ワンショットのテスト発火をセットし、実際の CLI を 1 回だけ軽く動かして「本当に CLI → Hook → レシート記録 → 応答」まで通るか確認します（実セッションの履歴は汚しません）。",
            "",
            "```bash",
        ]
    )

    for prov in providers:
        sections.append(f"{runner} test-live -c {shell_cfg} --provider {prov}")

    sections.extend(
        [
            "```",
            "",
            "もし対話中（TUI / IDE 内）のセッションで手動確認したい場合は、代わりに次の 3 ステップを使います：",
            "",
            "```bash",
            "# 1. ワンショット発火をセット（有効期限 120 秒）",
            f"{runner} test-arm -c {shell_cfg} --ttl 120",
            "# 2. 対象 CLI で「ping」など短いメッセージを 1 回送る",
            "# 3. 発火レシートを確認",
            f"{runner} test-status -c {shell_cfg}",
            "```",
            "",
            "---",
            "",
            "## 4. 発火条件のチューニング・バージョン更新（運用後）",
            "",
            f"- **閾値変更**: `{display_cfg}` を書き換えるだけで全 CLI に即反映されます（JSON 編集不要）。",
            "- **フック本体のアップデート**: 各 CLI の JSON 内の `@<commit-hash>` を新しいハッシュ／タグに差し替えるだけでバージョン更新できます。",
            "- **実測値の確認**: 実運用での所要時間・ツール回数・変更規模は次のコマンドで確認できます：",
            "",
            "```bash",
            f"{runner} history -c {shell_cfg}",
            "```",
            "",
        ]
    )

    return "\n".join(sections)
