"""iMessage + email notification dispatchers (async-safe)."""
from __future__ import annotations

import asyncio
import logging
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
if str(AGENT_CORE) not in sys.path:
    sys.path.insert(0, str(AGENT_CORE))

log = logging.getLogger(__name__)

IMESSAGE_BUDDY = "corn82@icloud.com"
EMAIL_TO = "corn82@icloud.com"
VPS_MAILQUEUE = "/srv/apps/sentry-mailqueue"
MAILHUB_URL = os.environ.get("MAILHUB_URL", "http://100.118.21.64:8080/cp/mail")
USE_MAILHUB = os.environ.get("USE_MAILHUB", "1") == "1"


async def send_imessage(text: str) -> tuple[bool, str]:
    from core.tools import send_imessage_reliable
    return await send_imessage_reliable(IMESSAGE_BUDDY, text)


def _send_email_blocking(subject: str, body: str) -> tuple[bool, str]:
    queue_cmd = (
        f"cd {VPS_MAILQUEUE} && .venv/bin/python queue_cli.py "
        f"--to {shlex.quote(EMAIL_TO)} "
        f"--subject {shlex.quote(subject)} "
        f"--body {shlex.quote(body)}"
    )
    send_cmd = f"cd {VPS_MAILQUEUE} && .venv/bin/python queue_cli.py --send-now"

    for cmd in (queue_cmd, send_cmd):
        try:
            r = subprocess.run(
                ["ssh", "vps", cmd], capture_output=True, text=True, timeout=120
            )
        except subprocess.TimeoutExpired:
            return False, "ssh timeout"
        except Exception as e:
            return False, f"ssh error: {e}"
        if r.returncode != 0:
            return False, f"ssh failed: {r.stderr.strip() or r.stdout.strip()}"
    return True, "email queued + sent"


async def _legacy_send_email(subject: str, body: str) -> tuple[bool, str]:
    return await asyncio.to_thread(_send_email_blocking, subject, body)


async def send_email(subject: str, body: str) -> tuple[bool, str]:
    if USE_MAILHUB:
        try:
            from core.mailhub_client import MailhubClient
            from core.vault import get_secret
            token = get_secret("MAILHUB_TOKEN_ANTHROPIC_UPDATE_WATCHER")
            client = MailhubClient(
                sender_app="anthropic-update-watcher",
                base_url=MAILHUB_URL,
                api_token=token,
            )
            result = await client.send(
                to=EMAIL_TO,
                subject=subject,
                body=body,
                from_addr="notify@jcornelius.net",
                category="digest",
            )
            send_id = result.get("send_id") or result.get("id")
            return True, f"mailhub send_id={send_id}"
        except Exception as e:
            log.error("mailhub send failed, falling back to legacy: %s", e)
            print(f"[notifier] mailhub send failed, falling back: {e}", file=sys.stderr)
    return await _legacy_send_email(subject, body)


async def notify_auto_applied(
    update: dict[str, Any], change: dict[str, Any], result: dict[str, Any]
) -> tuple[bool, str]:
    pkg = update["source"].split("/")[-1]
    status = "applied" if result.get("committed") else "attempted"
    tests = ""
    if result.get("tests_ran"):
        tests = f" tests={'pass' if result.get('tests_passed') else 'FAIL'}"
    text = (
        f"[Anthropic Update] {pkg} {update['version']}\n"
        f"Auto-{status}: {change['type']} — {change['title']}\n"
        f"Branch: {result.get('branch', '(none)')}{tests}"
    )
    return await send_imessage(text)


async def notify_digest(
    digest_items: list[dict[str, Any]],
) -> tuple[bool, str]:
    """Send ONE iMessage + ONE email summarizing all updates from this run.

    digest_items: list of {"update": {...}, "plan": {...}} — one per release that
    had any new_features OR code changes worth surfacing.
    """
    if not digest_items:
        return True, "nothing to notify"

    highlights: list[str] = []
    for item in digest_items:
        upd = item["update"]
        plan = item["plan"]
        pkg = upd["source"].split("/")[-1]
        nf = len(plan.get("new_features", []))
        bf = len(plan.get("bug_fixes", []))
        en = len(plan.get("enhancements", []))
        tag_bits = []
        if nf:
            tag_bits.append(f"{nf} new")
        if bf:
            tag_bits.append(f"{bf} fix")
        if en:
            tag_bits.append(f"{en} enh")
        tag = f" ({', '.join(tag_bits)})" if tag_bits else ""
        highlights.append(f"• {pkg} {upd.get('version', upd.get('id', ''))[:40]}{tag}")

    n = len(digest_items)
    header = f"[Agent Tool Updates] {n} release{'s' if n != 1 else ''}"
    im_body = "\n".join([header] + highlights[:10])
    if len(highlights) > 10:
        im_body += f"\n…+{len(highlights) - 10} more (see email)"
    im_body += f"\nDetails: {EMAIL_TO}"
    im_ok, im_msg = await send_imessage(im_body)

    subject = f"Agent Tool Updates — {n} release{'s' if n != 1 else ''} ({datetime_stamp()})"
    sections = []
    for item in digest_items:
        upd = item["update"]
        plan = item["plan"]
        pkg = upd["source"].split("/")[-1]
        sect = [
            f"=== {pkg} {upd.get('version', upd.get('id', ''))} ===",
            upd.get("url", ""),
            "",
            plan.get("summary", ""),
            "",
        ]
        for kind in ("new_features", "enhancements", "bug_fixes"):
            items = plan.get(kind, [])
            if not items:
                continue
            sect.append(f"-- {kind.replace('_', ' ').upper()} ({len(items)}) --")
            for ch in items:
                title = ch.get("title", "")
                desc = (ch.get("description", "") or "").strip().replace("\n", " ")
                sect.append(f"• {title}")
                if desc:
                    sect.append(f"    {desc[:240]}")
                usage = (ch.get("usage_for_john", "") or "").strip().replace("\n", " ")
                if usage and kind == "new_features":
                    sect.append(f"    How to use: {usage[:240]}")
            sect.append("")
        sections.append("\n".join(sect))

    body = (
        f"Agent tool update digest — {n} release{'s' if n != 1 else ''} processed.\n\n"
        + "\n\n".join(sections)
    )
    em_ok, em_msg = await send_email(subject, body)
    return (im_ok and em_ok, f"imessage={im_msg}; email={em_msg}")


def datetime_stamp() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")
