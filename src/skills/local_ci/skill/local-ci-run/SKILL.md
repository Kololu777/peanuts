---
name: local-ci-run
description: >-
  Run CI jobs locally or on a self-hosted runner inside hardened sandboxes (Docker with
  dropped capabilities & read-only root, or isolated VM/SSH runners such as Lima/GCP)
  using `peanuts-skill-local-ci`, with optional GitHub Commit Status reporting.
  Use when running CI before pushing, reproducing a failing CI job locally, or setting up
  self-hosted CI wired to `peanuts-bot-github-pr`.
---

# Local / Self-Hosted CI Runner Skill (`local-ci-run`)

Run repository CI jobs safely in isolated **Docker** or **VM** sandboxes before pushing,
reproduce CI failures cleanly without polluting the host, or wire `peanuts-bot-github-pr`
into a hardened self-hosted CI pipeline.

## Security Rules (Always Respect)

1. **Isolated backends only**: only `backend = "docker"` (default) and `backend = "vm"` are
   permitted (`act` and `host` backends are prohibited by design).
2. **Never pass host secrets into CI containers**: host tokens (`GH_TOKEN`, `GITHUB_TOKEN`,
   `GITHUB_WEBHOOK_SECRET`, `BUILDKITE_API_TOKEN`, cloud credentials, SSH sockets) stay
   strictly on the trusted host.
3. **Outside-repo config & independent PR verification**: when running with
   `--from-github-event` (or when using `[vm]`, `pass_env`, `run_as_non_root = false`, or custom
   `log_dir`, or when testing an untrusted PR checkout), store the CI TOML **outside** `--repo-root`
   (e.g. `~/.config/peanuts/local-ci.toml`) and keep `[security]` allowlists + `ignore_forks = true`
   enabled. The runner verifies PR metadata via `gh api` before fetching any git commit and refuses
   privileged settings inside in-repo `.peanuts-ci.toml`.

## Workflow

### 1. Initialize or Validate Configuration

```bash
peanuts-skill-local-ci init --allowed-user <github-login>
peanuts-skill-local-ci validate
peanuts-skill-local-ci list
```

### 2. Preview Hardened Commands (`--dry-run`)

```bash
peanuts-skill-local-ci run --dry-run
```

### 3. Run Local CI (Committed Snapshot vs. Uncommitted Local Edits)

```bash
# Run against clean git snapshot of HEAD (strips .git/ and untracked .env files)
peanuts-skill-local-ci run

# Run against uncommitted local edits (manual local runs only; rejects escaping symlinks)
peanuts-skill-local-ci run --from-working-tree

# Run a single job (with or without its dependencies)
peanuts-skill-local-ci run --job test
peanuts-skill-local-ci run --job lint --no-deps
```

### 4. Report Results Back to GitHub PR Checks (Optional)

```bash
# Uses snapshot checkout so the reported Commit Status SHA always matches the tested commit
peanuts-skill-local-ci run --report-github --repo owner/repo --sha "$(git rev-parse HEAD)"
```

### 5. Wire Self-Hosted CI with `peanuts-bot-github-pr`

```bash
peanuts-skill-local-ci guide --repo owner/repo --allowed-user <github-login>
```
