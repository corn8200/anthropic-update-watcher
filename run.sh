#!/bin/bash
set -e
cd ~/Projects/anthropic-update-watcher

OP_READ_TIMEOUT_SECONDS=${ANTHROPIC_WATCHER_OP_READ_TIMEOUT_SECONDS:-20}

# Pure-bash watchdog. Replaces the prior gtimeout/timeout external binary
# because Homebrew gtimeout becomes TCC-responsible for any AppleEvents or
# protected-folder (incl. Keychain) access its children make, and that grant
# invalidates every coreutils brew upgrade (recurring permission prompt).
# Bash itself (/bin/bash, Apple-signed) is TCC-stable. Captures child
# stdout+stderr and returns child's exit code (124 on deadline).
run_with_timeout() {
    local seconds="$1"
    shift
    local out rc=0 pid deadline
    out=$(mktemp /tmp/anthropic-watcher-rwt.XXXXXX)
    ( "$@" ) >"$out" 2>&1 &
    pid=$!
    deadline=$((SECONDS + seconds))
    while kill -0 "$pid" 2>/dev/null; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            kill -TERM "$pid" 2>/dev/null || true
            sleep 1
            kill -KILL "$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
            cat "$out"
            rm -f "$out"
            return 124
        fi
        sleep 1
    done
    wait "$pid"
    rc=$?
    cat "$out"
    rm -f "$out"
    return $rc
}

# Hydrate CLAUDE_CODE_OAUTH_TOKEN from the active-account per-host oat01 cache.
# LaunchAgent bash doesn't source ~/.zshenv, so the canonical shell-init that
# exports this doesn't fire automatically. Source it explicitly so `claude -p`
# (spawned by the SDK CLI worker downstream) can authenticate.
#
# Must run BEFORE routines-guard.sh and watcher.py so both share the right token.
# 2026-04-23: added after #272 effect-layer investigation showed 9 AM fires were
# hitting 401/Not logged in because the legacy secrets.env token was stale
# (per-host oat01 migration landed 2026-04-21 but this runner never updated).
hydrate_claude_oauth_token() {
    local op_token_file op_ref op_runner token
    op_token_file=${ANTHROPIC_WATCHER_OP_TOKEN_FILE:-$HOME/.config/op-service-account-token}
    op_ref=${ANTHROPIC_WATCHER_CLAUDE_TOKEN_REF:-op://Overseer/claude_code_oauth_token/password}
    op_runner=${ANTHROPIC_WATCHER_OP_RUNNER:-$HOME/.config/op-service-account-run.sh}
    if [[ -x "$op_runner" && -r "$op_token_file" ]]; then
        token=$(OP_SERVICE_ACCOUNT_TOKEN_FILE="$op_token_file" run_with_timeout "$OP_READ_TIMEOUT_SECONDS" "$op_runner" read "$op_ref" 2>/dev/null || true)
        if [[ -n "$token" ]]; then
            export CLAUDE_CODE_OAUTH_TOKEN="$token"
            return 0
        fi
    fi
    if [[ -r "$HOME/.config/claude-oat01-shell-init.sh" ]]; then
        # shellcheck disable=SC1091
        source "$HOME/.config/claude-oat01-shell-init.sh" 2>/dev/null || true
    fi
}

hydrate_claude_oauth_token

# routines-guard.sh decoupled 2026-05-12 per SWEEP-36 — now runs as
# its own LaunchAgent com.john.routines-guard at 07:30 daily. This
# watcher fires at 09:00 and only does the watcher work.
exec .venv/bin/python watcher.py "$@" 2>&1
