"""iMessage + email notification dispatchers (async-safe)."""
from __future__ import annotations

import asyncio
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
if str(AGENT_CORE) not in sys.path:
    sys.path.insert(0, str(AGENT_CORE))

IMESSAGE_BUDDY = "corn82@icloud.com"
EMAIL_TO = "corn82@icloud.com"
VPS_MAILQUEUE = "/srv/apps/sentry-mailqueue"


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


async def send_email(subject: str, body: str) -> tuple[bool, str]:
    return await asyncio.to_thread(_send_email_blocking, subject, body)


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


async def notify_new_feature(
    update: dict[str, Any], change: dict[str, Any]
) -> tuple[bool, str]:
    pkg = update["source"].split("/")[-1]
    brief = change.get("usage_for_john") or change.get("description", "")
    short = brief.split(". ")[0][:180]

    text = (
        f"[Anthropic Update] {pkg} {update['version']}\n"
        f"New: {change['title']}\n"
        f"How to use: {short}\n"
        f"Full breakdown emailed to {EMAIL_TO}"
    )
    im_ok, im_msg = await send_imessage(text)

    subject = f"Anthropic Update: {pkg} {update['version']} — New Features"
    body = f"""New feature in {update['source']} {update['version']}
{update['url']}

== {change['title']} ==

What it is:
{change.get('description', '')}

How you can use it in agent-core / your stack:
{change.get('usage_for_john', '')}

Which of your existing tools could benefit:
{chr(10).join('- ' + f for f in (change.get('files') or []))}

Upgrade / config steps:
{change.get('instructions', '(none specified)')}

--
Release notes:
{update['body'][:3000]}
"""
    em_ok, em_msg = await send_email(subject, body)
    return (im_ok and em_ok, f"imessage={im_msg}; email={em_msg}")
