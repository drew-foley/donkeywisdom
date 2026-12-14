#!/usr/bin/env bash
# Find, write and fact-check new stories on this machine using the local
# Claude Code login (your Claude subscription), then push them to GitHub,
# which rebuilds and redeploys the site.
set -euo pipefail
cd "$(dirname "$0")/.."
export PATH="$HOME/.local/bin:$PATH"
LOG=logs/run-$(date +%Y%m%d-%H%M).log
mkdir -p logs
{
  echo "=== $(date) ==="
  git pull -q --rebase
  DW_BACKEND=claude-code .venv/bin/python engine/run.py
  git add data/
  if ! git diff --cached --quiet; then
    git commit -q -m "New stories $(date -u +%Y-%m-%dT%H:%MZ)"
    git push -q
    echo "Pushed new stories."
  fi
} >> "$LOG" 2>&1
