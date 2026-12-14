#!/bin/sh
# Runs a `language: system` pre-commit hook in the project venv.
# `git commit` does not put .venv/bin on PATH, so in a worktree without an active venv the hook
# tools are missing and python3 is the system one (too old for the repo).
# Already in this repo's project venv (activated, direnv or `uv run`): run as is, skipping the uv sync.
# The project venv is the one uv uses: $UV_PROJECT_ENVIRONMENT (absolute, or relative to the repo), else .venv.
# The hydra image has the tools on PATH and no uv: run them as is.
# Otherwise `uv run` creates/syncs the project venv from uv.lock and runs the tool from it.
# --frozen: never re-lock, so a staged pyproject.toml change does not make a hook rewrite uv.lock.
venv=${UV_PROJECT_ENVIRONMENT:-.venv}
case $venv in /*) ;; *) venv=$PWD/$venv ;; esac
if [ "$VIRTUAL_ENV" = "$venv" ] || ! command -v uv >/dev/null 2>&1; then
    exec "$@"
fi
exec uv run --frozen "$@"
