# Agent Toolchain Update Watcher

Daily automation that watches Anthropic/Claude/Codex releases, classifies them against John's codebase, auto-implements bug fixes + enhancements via Claude Agent SDK, and notifies on new features.

Built 2026-04-14. Repaired/extended 2026-05-07. Runs 9:00 AM daily via `com.john.anthropic-update-watcher` LaunchAgent.

## Sources
- `anthropics/anthropic-sdk-python` — GitHub releases API
- `anthropics/claude-code` — GitHub releases API
- `openai/codex` — GitHub releases API
- `https://docs.anthropic.com/en/release-notes/overview` — scraped changelog

## State
`~/.claude/anthropic_update_state.json` — tracks processed release IDs per source. Never re-processes.

## Layout
```
watcher.py       orchestrator (reads state, fans out to sources, evaluator, implementer, notifier)
sources.py       fetchers for Anthropic/Claude/Codex sources
evaluator.py     Opus classifier: bug_fix / enhancement / new_feature
implementer.py   SDK agent that creates branch + applies changes + commits
notifier.py      iMessage via send_imessage_reliable + email via sentry-mailqueue
run.sh           LaunchAgent entry point, sources secrets.env
```

## Flags
- `--dry-run` — fetch + classify, no notifications, no git, no implementation

## Dependencies
- agent-core (imported from `~/Projects/agent-core`)
- claude-agent-sdk (via agent-core venv pattern)
- requests, beautifulsoup4, anthropic

## Rules
- Opus everywhere, `effort="max"`, `thinking=HEAVY` for classification, `STANDARD` for implementation
- No `max_budget_usd` — user preference (Max plan, Mac Mini)
- Always `hooks=AGENT_HOOKS`
- iMessage sends via `send_imessage_reliable` from agent-core, never bare osascript
- Email via `ssh vps` + sentry-mailqueue, never Gmail drafts
