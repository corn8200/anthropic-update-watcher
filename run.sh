#!/bin/bash
set -e
cd ~/Projects/anthropic-update-watcher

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
    local op_token_file op_ref op_bin token
    op_token_file=${ANTHROPIC_WATCHER_OP_TOKEN_FILE:-$HOME/.config/op-service-account-token}
    op_ref=${ANTHROPIC_WATCHER_CLAUDE_TOKEN_REF:-op://Overseer/claude_code_oauth_token/password}
    op_bin=${ANTHROPIC_WATCHER_OP_BIN:-/opt/homebrew/bin/op}
    if [[ ! -x "$op_bin" ]]; then
        op_bin=$(command -v op 2>/dev/null || true)
    fi
    if [[ -n "$op_bin" && -r "$op_token_file" ]]; then
        token=$(OP_SERVICE_ACCOUNT_TOKEN="$(<"$op_token_file")" "$op_bin" read "$op_ref" 2>/dev/null || true)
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
