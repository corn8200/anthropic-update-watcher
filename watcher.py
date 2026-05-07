"""Agent Toolchain Update Watcher — daily orchestrator.

Fetches Anthropic/Claude/Codex releases, classifies via Opus, auto-implements bug fixes
and enhancements, and notifies John of new features. Never processes the same
release twice.
"""
from __future__ import annotations

import warnings
warnings.filterwarnings('ignore', category=DeprecationWarning, message=r'.*claude-(?:opus|sonnet)-4-20250514')

import argparse
import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HOME = Path.home()
STATE_FILE = HOME / ".claude" / "anthropic_update_state.json"
PERF_FILE = HOME / ".claude" / "projects" / "-Users-johncornelius" / "memory" / "agent_performance.json"
BACKLOG_FILE = HOME / ".claude" / "anthropic_watcher_backlog.json"

MAX_UPDATES_PER_RUN = 10  # 10 x 4 SDK calls/release = 40, keeps us under core.mac_sdk 50/hr ceiling
AUTO_IMPLEMENT = False
# Minimum headroom required before attempting an item. One item = 4 SDK calls
# (3 swarm agents + 1 synthesis) but those fan out IN PARALLEL, and other Mac
# LaunchAgents (handler-agent, watch-commander, herald) share the same
# /tmp/mac-sdk-calls.json budget. Bumped from 4 → 6 (#793, 2026-04-27) so a
# concurrent agent burning 1-2 calls between pre-check and fan-out can't push
# us over the cap mid-item. Item-level quota safety is the SDKQuotaExceeded
# subprocess-propagation path (worker rc=2); this just reduces noise.
QUOTA_HEADROOM_MIN = 6

AGENT_CORE = HOME / "Projects" / "agent-core"
if str(AGENT_CORE) not in sys.path:
    sys.path.insert(0, str(AGENT_CORE))

from core.vault import hydrate_env, get_secret  # noqa: E402
hydrate_env()

# Import quota primitives so we can pre-check headroom without a dummy SDK call
from core.mac_sdk import SDKQuotaExceeded, HOURLY_CAP, CALL_LOG, HOURLY_WINDOW  # noqa: E402

import sources
import evaluator
import notifier
import model_bump


def _hourly_calls_remaining() -> int:
    """Return remaining SDK call budget for the current hour window."""
    try:
        raw = CALL_LOG.read_text()
        entries = json.loads(raw)
        if not isinstance(entries, list):
            return HOURLY_CAP
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return HOURLY_CAP

    now = datetime.now(timezone.utc).timestamp()
    window_count = 0
    for e in entries:
        try:
            ts = datetime.fromisoformat(e["ts"]).timestamp()
            if now - ts < HOURLY_WINDOW:
                window_count += 1
        except (KeyError, TypeError, ValueError):
            pass
    return max(0, HOURLY_CAP - window_count)


def load_secrets() -> dict[str, str]:
    """Return secrets dict from vault. Preserves legacy interface used in main_async."""
    return {
        "ANTHROPIC_CONSOLE_KEY": get_secret("ANTHROPIC_CONSOLE_KEY") or "",
        "ANTHROPIC_API_KEY": "",
    }


def load_state() -> dict[str, Any]:
    if not STATE_FILE.exists():
        return {"last_check": None, "processed": {}}
    try:
        return json.loads(STATE_FILE.read_text())
    except json.JSONDecodeError:
        return {"last_check": None, "processed": {}}


def save_state(state: dict[str, Any]):
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2))


def append_backlog(entries: list[dict[str, Any]]):
    if not entries:
        return
    existing: list[dict[str, Any]] = []
    if BACKLOG_FILE.exists():
        try:
            existing = json.loads(BACKLOG_FILE.read_text())
            if not isinstance(existing, list):
                existing = []
        except json.JSONDecodeError:
            existing = []
    existing.extend(entries)
    BACKLOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    BACKLOG_FILE.write_text(json.dumps(existing, indent=2))


def append_perf(entry: dict[str, Any]):
    if not PERF_FILE.exists():
        return
    try:
        text = PERF_FILE.read_text().rstrip()
        if text.endswith("]"):
            inner = text[:-1].rstrip()
            if inner.endswith(","):
                new = f"{inner}\n  {json.dumps(entry)}\n]"
            elif inner.endswith("["):
                new = f"{inner}\n  {json.dumps(entry)}\n]"
            else:
                new = f"{inner},\n  {json.dumps(entry)}\n]"
            PERF_FILE.write_text(new)
        else:
            PERF_FILE.write_text(text + "\n" + json.dumps(entry) + "\n")
    except Exception as e:
        print(f"[perf] failed: {e}", file=sys.stderr)


async def process_update(
    source_key: str,
    update: dict[str, Any],
    api_key: str,
    dry_run: bool,
) -> dict[str, Any]:
    print(f"\n[{source_key}] evaluating {update['id']} — {update['title'][:80]}")
    print(f"  -> launching 3-agent parallel swarm (Analyst + Scanner + Guide) + Synthesis")
    try:
        plan = await evaluator.classify_async(update)
    except SDKQuotaExceeded:
        # Re-raise so the caller can defer (not fail) this item
        raise
    except Exception as e:
        print(f"  classify failed: {e}")
        return {"ok": False, "error": str(e), "changes": 0}

    changes = plan.get("changes", [])
    print(f"  -> {plan.get('summary', '(no summary)')}")
    print(
        f"  -> bug_fixes={len(plan.get('bug_fixes', []))} "
        f"enhancements={len(plan.get('enhancements', []))} "
        f"new_features={len(plan.get('new_features', []))} "
        f"total_changes={len(changes)}"
    )

    applied = 0
    notified = 0

    for ch in changes:
        print(f"     [{ch.get('type', '')}] {ch.get('title', '')}")

    code_changes = [c for c in changes if c.get("type") in ("bug_fix", "enhancement")]
    feature_changes = [c for c in changes if c.get("type") == "new_feature"]

    if code_changes:
        if AUTO_IMPLEMENT:
            from implementer import generate_prd_and_swarm
            try:
                print(f"  -> PRD + ralph swarm for {len(code_changes)} code change(s)")
                swarm_result = await generate_prd_and_swarm(update, plan, dry_run=dry_run)
                print(f"       swarm result: ok={swarm_result.get('ok')} "
                      f"prd={swarm_result.get('prd_path', '(n/a)')} "
                      f"rc={swarm_result.get('ralph_returncode', 'n/a')}")
                if swarm_result.get("ok") and not dry_run and code_changes:
                    applied = len(code_changes)
            except Exception as e:
                print(f"       prd+swarm failed: {e}")
        else:
            print(f"  -> {len(code_changes)} code change(s) detected — auto-implement disabled, logged to backlog")
            backlog_entries = []
            detected_at = datetime.now().isoformat(timespec="seconds")
            for ch in code_changes:
                print(f"       - [{ch.get('type', '?')}] {ch.get('title', '')}")
                backlog_entries.append({
                    "detected_at": detected_at,
                    "source": source_key,
                    "release_id": update["id"],
                    "release_title": update.get("title", ""),
                    "release_url": update.get("url", ""),
                    "release_version": update.get("version", ""),
                    "type": ch.get("type", ""),
                    "title": ch.get("title", ""),
                    "description": ch.get("description", ""),
                    "files": ch.get("files", []),
                    "instructions": ch.get("instructions", ""),
                    "status": "pending",
                })
            if not dry_run:
                append_backlog(backlog_entries)

    return {
        "ok": True,
        "summary": plan.get("summary", ""),
        "changes": len(changes),
        "applied": applied,
        "notified": 0,
        "plan": plan,
        "has_features": bool(feature_changes),
    }


async def main_async(dry_run: bool):
    env = load_secrets()
    for _k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_CONSOLE_KEY"):
        os.environ.pop(_k, None)
    api_key = ""

    state = load_state()
    processed = state.setdefault("processed", {})

    print(f"== agent-toolchain-update-watcher {datetime.now().isoformat(timespec='seconds')} "
          f"{'(DRY RUN)' if dry_run else ''} ==")

    print("\nChecking model aliases...")
    bump_result = await model_bump.check_and_bump(dry_run=dry_run)
    if bump_result.get("bumped"):
        print(f"  -> bumped opus {bump_result['old']} → {bump_result['new']}")
    elif bump_result.get("error"):
        print(f"  -> model bump check failed: {bump_result['error']}")
    else:
        print(f"  -> opus up to date ({bump_result.get('new', '?')})")

    print("\nFetching sources...")
    all_releases = sources.fetch_all()
    for src, rels in all_releases.items():
        print(f"  {src}: {len(rels)} releases")

    if not state.get("processed"):
        print("\nFirst run detected — seeding state with current releases, no processing.")
        for src, rels in all_releases.items():
            processed[src] = [r["id"] for r in rels]
        state["last_check"] = datetime.now().isoformat()
        if not dry_run:
            save_state(state)
        print(f"Seeded {sum(len(v) for v in processed.values())} release IDs.")
        return

    new_updates: list[tuple[str, dict]] = []
    for src, rels in all_releases.items():
        seen = set(processed.get(src, []))
        for r in rels:
            if r["id"] not in seen:
                new_updates.append((src, r))

    print(f"\nNew updates to process: {len(new_updates)}")

    if len(new_updates) > MAX_UPDATES_PER_RUN:
        print(f"⚠ Capping from {len(new_updates)} to {MAX_UPDATES_PER_RUN} "
              f"(runaway guard). Remainder processes on next run.")
        new_updates = new_updates[:MAX_UPDATES_PER_RUN]

    if not new_updates:
        state["last_check"] = datetime.now().isoformat()
        if not dry_run:
            save_state(state)
        return

    total_applied = 0
    digest_items: list[dict[str, Any]] = []
    deferred = 0

    for src, upd in new_updates:
        # Quota pre-check: bail out early if we don't have headroom for one item.
        # Remaining items stay unprocessed and will be picked up next run.
        remaining = _hourly_calls_remaining()
        if remaining < QUOTA_HEADROOM_MIN:
            print(f"  [quota] {remaining} calls remain this hour (need {QUOTA_HEADROOM_MIN}) "
                  f"— deferring {src} {upd['id']} and remainder to next run")
            deferred += len(new_updates) - new_updates.index((src, upd))
            break

        try:
            result = await process_update(src, upd, api_key, dry_run)
            if result.get("ok"):
                # Mark processed only after confirmed success
                if not dry_run:
                    processed.setdefault(src, []).append(upd["id"])
                    save_state(state)
                total_applied += result.get("applied", 0)
                plan = result.get("plan") or {}
                total_changes = len(plan.get("changes", []))
                if total_changes > 0:
                    digest_items.append({"update": upd, "plan": plan})
                if not dry_run:
                    append_perf({
                        "date": datetime.now().strftime("%Y-%m-%d"),
                        "agent": "anthropic-update-watcher",
                        "task": f"processed {src} {upd['id']}",
                        "result": "pass",
                        "notes": f"auto-applied {result.get('applied', 0)}, changes {total_changes}",
                    })
            elif not dry_run:
                # Real (non-quota) failure — mark processed to prevent infinite retry
                processed.setdefault(src, []).append(upd["id"])
                save_state(state)
                append_perf({
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "agent": "anthropic-update-watcher",
                    "task": f"processed {src} {upd['id']}",
                    "result": "fail",
                    "notes": f"classify/notify failed: {result.get('error', 'unknown')}",
                })
        except SDKQuotaExceeded as e:
            # Quota hit mid-item — do NOT mark processed; defer this and remainder
            remaining_items = new_updates[new_updates.index((src, upd)):]
            deferred = len(remaining_items)
            print(f"  [quota] SDKQuotaExceeded — deferring {src} {upd['id']} "
                  f"and {deferred - 1} more to next run ({e})")
            break
        except Exception as e:
            print(f"  ERROR processing {src} {upd['id']}: {e}")
            # Mark processed to avoid retrying persistent errors indefinitely
            if not dry_run:
                processed.setdefault(src, []).append(upd["id"])
                save_state(state)
                append_perf({
                    "date": datetime.now().strftime("%Y-%m-%d"),
                    "agent": "anthropic-update-watcher",
                    "task": f"processed {src} {upd['id']}",
                    "result": "fail",
                    "notes": f"unhandled exception: {e}",
                })

    digest_status = "skipped (dry-run)"
    if digest_items and not dry_run:
        try:
            ok, msg = await notifier.notify_digest(digest_items)
            digest_status = f"ok={ok} {msg}"
        except Exception as e:
            digest_status = f"FAILED: {e}"
    elif not digest_items:
        digest_status = "no notable changes"

    state["last_check"] = datetime.now().isoformat()
    if not dry_run:
        save_state(state)

    deferred_note = f" deferred={deferred}" if deferred else ""
    print(f"\nDone. applied={total_applied} digest_releases={len(digest_items)} "
          f"digest={digest_status}{deferred_note}")


def show_backlog():
    if not BACKLOG_FILE.exists():
        print("Backlog empty.")
        return
    try:
        items = json.loads(BACKLOG_FILE.read_text())
    except json.JSONDecodeError:
        print(f"Backlog file corrupt: {BACKLOG_FILE}")
        return
    pending = [i for i in items if i.get("status") == "pending"]
    if not pending:
        print(f"Backlog empty. ({len(items)} total, all resolved)")
        return
    print(f"== anthropic-update-watcher backlog ({len(pending)} pending) ==\n")
    for i, item in enumerate(pending, 1):
        print(f"[{i}] {item.get('detected_at', '?')}  [{item.get('type', '?')}]")
        print(f"    {item.get('release_version', '')} — {item.get('title', '(no title)')}")
        desc = item.get("description", "").strip().replace("\n", " ")
        if desc:
            print(f"    {desc[:200]}")
        if item.get("files"):
            print(f"    files: {', '.join(item['files'][:5])}")
        if item.get("release_url"):
            print(f"    {item['release_url']}")
        print()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="fetch + classify only, no side effects")
    ap.add_argument("--backlog", action="store_true", help="show pending bug_fix/enhancement backlog and exit")
    args = ap.parse_args()
    if args.backlog:
        show_backlog()
        return
    asyncio.run(main_async(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
