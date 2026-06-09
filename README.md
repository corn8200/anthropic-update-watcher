# anthropic-update-watcher

Multi-agent Claude swarm that classifies each day's AI-platform releases against your codebase and emails a digest of what actually matters.

## What it does

Once a day (typically via LaunchAgent / cron) the watcher:

1. **Polls release sources** — `anthropic-sdk-python`, `claude-code`, the Anthropic docs changelog, the OpenAI Python and Node SDKs, the OpenAI changelog, and Anthropic/OpenAI news (Google News RSS). Output: a list of new releases since the last successful run, with body text and metadata.
2. **Runs a parallel agent swarm** per release — three Claude personas (Analyst, Scanner, Guide) running concurrently in isolated subprocesses, plus a synthesis pass. Each persona reads the release body + a context bundle pulled from your codebase and emits a structured judgement.
3. **Classifies each change** into one of three buckets — `applies` (your code uses this), `new capability` (does not apply yet but matters), `incremental` (noise / minor / unrelated).
4. **Renders a Personal River-styled HTML email digest** + iMessage summary line and sends both. Plain-text fallback ships alongside as multipart/alternative.

## Why this exists (the portfolio angle)

The interesting parts of this repo are the multi-agent SDK orchestration patterns, not the news-fetching:

- **Subprocess-per-agent isolation** — `_sdk_worker.py` runs each Claude Agent SDK call in a fresh Python subprocess. Reason: large concatenated prompts can blow up the bun-backed SDK runtime; subprocess isolation makes each agent's failure contained and lets us propagate `SDKQuotaExceeded` cleanly across the boundary instead of crashing the parent.
- **Hourly-quota propagation** — Anthropic's SDK enforces an hourly call cap. `MAX_UPDATES_PER_RUN` and the worker stack are sized so a 10-update run stays under that ceiling, and the quota-exceeded exception propagates from subprocess to parent so the watcher can stash the rest in `~/.claude/anthropic_watcher_backlog.json` and resume on the next tick instead of losing data.
- **Gateway-size-aware HTML email capping** — the renderer enforces a target byte budget on the rendered HTML so the digest doesn't hit upstream gateway limits (Mailhub, Resend, iCloud SMTP all have hard caps).
- **Pre-commit raw-call scanner** (lives in the source tree but excluded from this public release) — enforces that all Anthropic SDK calls go through the project's wrapper module, so quota propagation, logging, and retries are guaranteed.

## Status

> This repo is **personal infrastructure shared as a worked example.** It is wired to a private peer dependency (`agent-core`, which provides `core.vault` for 1Password-backed secret hydration and `core.mac_sdk` for hourly-quota enforcement). It will not run out of the box without those helpers — but the architecture is the part worth reading.

If you want to adapt this to your own setup:

- Replace `from core.vault import hydrate_env, get_secret` (in `watcher.py`) with your own secret loader.
- Replace `from core.mac_sdk import SDKQuotaExceeded, HOURLY_CAP, CALL_LOG, HOURLY_WINDOW` with your own quota enforcement.
- Provide a `render_email.py` next to `watcher.py` that exports the `build_html` function with the same shape the notifier expects.

## Architecture

```
sources.py   ── fetch + dedupe release feeds (RSS, GitHub Releases, changelog scrapes)
   │
   ▼
evaluator.py ── run 3 personas × subprocess per release (Analyst | Scanner | Guide) + synthesis
   │            (each persona is a Claude Agent SDK call; CONTEXT_FILES pulls your code as ctx)
   ▼
notifier.py  ── iMessage + email dispatchers (HTML + plain-text fallback)
   │
   └─► render_email.py (your own — Personal River HTML in this implementation)
```

## Sources monitored

| Source | URL | Mode |
| --- | --- | --- |
| `anthropic-sdk-python` releases | github.com/anthropics/anthropic-sdk-python | GitHub Releases API |
| `claude-code` releases | github.com/anthropics/claude-code | GitHub Releases API |
| Anthropic docs changelog | docs.anthropic.com/.../changelog | scrape |
| `openai-python` releases | github.com/openai/openai-python | GitHub Releases API |
| `openai-node` releases | github.com/openai/openai-node | GitHub Releases API |
| OpenAI changelog | platform.openai.com/docs/changelog | scrape |
| Anthropic news | Google News RSS | RSS |
| OpenAI news | Google News RSS | RSS |

## Requirements

- Python 3.11+
- An Anthropic key with at least the SDK's hourly call cap headroom for `4 × MAX_UPDATES_PER_RUN` calls
- A peer module providing `core.vault` and `core.mac_sdk` (see [Status](#status))
- A peer `render_email.py` next to `watcher.py`
- Optional: `op` CLI + a 1Password service-account token if you want to hydrate the Claude OAuth token from a vault

## Configuration

| Env var | Default | Purpose |
| --- | --- | --- |
| `WATCHER_IMESSAGE_BUDDY` | (empty) | Email/handle to send iMessage summary to |
| `WATCHER_EMAIL_TO` | (empty) | Email recipient for HTML digest |
| `WATCHER_SEND_EMAIL_SCRIPT` | (empty) | Path to your `send-email.py` helper |
| `WATCHER_OP_TOKEN_FILE` | (empty) | Path to a 1Password service-account token file |
| `ANTHROPIC_WATCHER_CLAUDE_TOKEN_REF` | (empty) | `op://vault/item/field` reference for the Claude OAuth token |
| `ANTHROPIC_WATCHER_OP_TOKEN_FILE` | `~/.config/op-service-account-token` | OP service account token path |
| `ANTHROPIC_WATCHER_OP_RUNNER` | `~/.config/op-service-account-run.sh` | OP runner wrapper |

## Run

```bash
pip install -r requirements.txt
bash run.sh
```

## License

MIT. See [LICENSE](LICENSE).
