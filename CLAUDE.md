# CLAUDE.md — project working agreement

Claude Code Local and Claude Cloud both read this file, so every AI session
starts with the same rules. Keep it short and current.

## 1. Golden rules (never override)

1. **Never read, print, copy or commit `.env` files or any credential file**
   (`.env*` except `*.example`, `*.pem`, `*.key`, broker/Dhan API tokens,
   Telegram tokens, account exports). Use `.env.example` to document variables.
2. **Never commit or push secrets.** If a secret ever gets staged, stop and
   tell the user; removing it from history is a human decision.
3. **Work on a feature branch only** — `feature/<slug>` or `claude/<slug>`.
   Never commit directly to `main`. Never force-push (`--force`,
   `--force-with-lease`) and never rewrite shared history.
4. **Never overwrite uncommitted work.** Do not run `git checkout -- .`,
   `git reset --hard`, `git clean -fd`, `git stash drop/clear`, or switch
   branches while the working tree is dirty. Ask the user first.
5. **No production access from an AI session.** Do not `ssh`, `scp`, `rsync`,
   deploy, restart containers, run migrations, or trigger `deploy.yml` /
   `rollback.yml` unless the user explicitly asks for that exact action in the
   current conversation.
6. **Never mark a task complete if tests failed.** If a check could not be run
   (for example no Docker on the Windows PC), say so explicitly and point to
   the CI job that will run it.
7. **Preserve existing behaviour, configuration and files.** Do not delete or
   rewrite unrelated code, configs, docs or `deploy/` assets.
8. **Do not invent credentials, hosts, ports, users or API details.** Ask.
9. **Commit attribution:** end commit messages with
   `Co-Authored-By: Claude Code <noreply@anthropic.com>` and PR descriptions
   with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.

## 2. Project facts

- **Project name:** Pushkar Arbitrage Trading Suite — Delta-Neutral Funding Rate Hedger (GitHub `sameer9patel/arbitrage-trading-puskar-public`)
- **Production host / user / dir:** not assigned — no VPS deployment target configured for this repo yet (see DEPLOYMENT_RUNBOOK.md)
- **Runtime:** Python (3.12 in CI; version not pinned) · FastAPI (uvicorn, pydantic, python-dotenv, requests in `requirements.txt`) · no Node / no frontend build (`frontend/` is plain static HTML/CSS/JS served by FastAPI)
- **Databases:** none — JSON files under `data/` (`trade_ledger.json`, `daily_journal.json`, `portfolio.json`, `bot_config.json`, `bot_logs.json`, `risk_state.json`, `trading_mode_audit.json`)
- **Entry points:** `server.py` (FastAPI, serves `frontend/` at `/static`); launchers `run.bat`, `run.ps1`

## 3. Layout

- `server.py` — FastAPI entry point; `backend/` — `ledger.py`, `trading_mode.py`, `portfolio.py`, `scanner.py`, `executor.py`, `bot.py`
- `frontend/` — static UI (`index.html`, `app.js`, `style.css`), no build step
- `tests/` — pytest suite (`test_broker_balances.py`, `test_ledger.py`, `test_trading_mode.py`)
- `data/` — JSON state files (runtime data; do not delete or overwrite)
- `cloudflared/` and root-level `*.bat` / `*.ps1` / `verify_setup.py` — existing tunnel and setup helpers; leave untouched unless asked
- `deploy/scripts/akp_remote_deploy.sh` — VPS deploy helper used by `deploy.yml` / `rollback.yml` (not yet configured for this repo)
- `.github/workflows/` — `ci.yml` (tests), `docker-build.yml`, `deploy.yml`, `rollback.yml`
- `.claude/settings.json` — Claude Code deny/ask/allow rules for this repo

## 4. Commands

| Purpose | Command |
| --- | --- |
| Python tests | `python -m pytest tests -q` (same command CI runs; needs `pytest` plus `requirements.txt`) |
| Frontend install / build | none — static files served by FastAPI (no `package.json`) |
| Lint / typecheck | not configured |
| Compose validation | no compose file in this repo; CI `docker-config` skips |

CI jobs: `secret-guard` and `python-tests` (from repo root, `requirements.txt`,
`tests/`) run. `frontend-build` and `docker-config` report **skipped**;
`docker-build` skips (no Dockerfile). `.env` is ignored via `.env*` in
`.gitignore` — keep that rule. Run the same test command locally where the
toolchain exists.

## 5. Branch / PR workflow

1. `git fetch origin` and read the latest `origin/main` before branching.
2. `git switch -c feature/<short-slug> origin/main` (or `claude/<slug>`).
3. Make focused changes; run the commands above.
4. `git push -u origin <branch>` and open a PR with:
   - what changed and why,
   - exact test commands run and their outcome,
   - anything not verified (e.g. Docker build — runs in CI),
   - `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
5. Check `gh pr checks` before saying the work is done. Green CI + review by
   the user is required before merge. The AI never merges (`gh pr merge`) itself.

## 6. Definition of done

A task is complete only when: changed files are on a feature branch, the test
gates in §4 pass (locally or in CI), the PR summary lists the evidence, and
no secrets or `.env` files appear in the diff.

## 7. Ask the user before

- Installing or upgrading dependencies, or changing lockfiles broadly.
- Changing schemas, migrations, `deploy/` scripts, workflows or `.claude/settings.json`.
- Touching anything under `/etc/`, systemd units, or production data.
- Deleting files, branches, Docker volumes or database rows.
- Pushing branches, opening PRs, merging, or running any GitHub workflow.
