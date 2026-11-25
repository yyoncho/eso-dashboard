#!/usr/bin/env bash
# DRY-RUN variant for soak-testing a second poller without ever writing to the
# shared `data` branch. Runs the exact same fetch/compute pipeline as
# push_data.sh, but instead of committing+pushing, it logs a diff summary
# against origin/data and then hard-resets the local worktree back to
# origin/data so it never diverges and can never conflict with the real
# writer. Safe to run on a cron in parallel with the real push_data.sh on
# another host.

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
DATA_WORKTREE="$(cd "$SCRIPT_DIR/../eso-data" && pwd)"
VALIDATION_LOG="$SCRIPT_DIR/push_data_dryrun_validation.log"

# ── Always start from a clean, up-to-date copy of the shared branch ──────────
cd "$DATA_WORKTREE"
git fetch origin data >/dev/null 2>&1
git rebase --abort 2>/dev/null
git reset --hard origin/data >/dev/null 2>&1

# ── Prices: always run first, independent of ESO availability ────────────────
set +e
DATA_DIR="$DATA_WORKTREE/data" python3 "$SCRIPT_DIR/fetch.py" --prices-only || true

# ── Fetch (strict: exit if ESO is unreachable — nothing to compare) ──────────
set -euo pipefail
DATA_DIR="$DATA_WORKTREE/data" python3 "$SCRIPT_DIR/fetch.py"

# ── Secondary scripts — errors must NOT block the log ─────────────────────────
set +e
DATA_DIR="$DATA_WORKTREE/data" python3 "$SCRIPT_DIR/compute_records.py" || true
DATA_DIR="$DATA_WORKTREE/data" python3 "$SCRIPT_DIR/update_records_history_jsonl.py" || true
DATA_DIR="$DATA_WORKTREE/data" python3 "$SCRIPT_DIR/update_ember_prices.py" || true

# ── Log a diff summary instead of committing, then discard the diff ──────────
cd "$DATA_WORKTREE"
{
  echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) ==="
  git add data/ >/dev/null 2>&1
  if git diff --cached --quiet; then
    echo "no changes produced"
  else
    git diff --cached --stat
  fi
  echo
} >> "$VALIDATION_LOG"

# Discard everything — never push, never leave the worktree dirty
git reset --hard origin/data >/dev/null 2>&1
