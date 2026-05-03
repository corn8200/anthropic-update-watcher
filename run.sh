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
if [[ -r "$HOME/.config/claude-oat01-shell-init.sh" ]]; then
    # shellcheck disable=SC1091
    source "$HOME/.config/claude-oat01-shell-init.sh" 2>/dev/null || true
fi

bash /Users/johncornelius/bin/routines-guard.sh || true
exec .venv/bin/python watcher.py "$@" 2>&1
