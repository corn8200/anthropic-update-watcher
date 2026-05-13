"""iMessage + email notification dispatchers (async-safe)."""
from __future__ import annotations

import asyncio
import os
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
SEND_EMAIL_SCRIPT = (
    HOME / "claude-config" / "skills" / "communication" / "scripts" / "send-email.py"
)
OP_TOKEN_FILE = HOME / ".config" / "op-service-account-token"


async def send_imessage(text: str) -> tuple[bool, str]:
    from core.tools import send_imessage_reliable
    return await send_imessage_reliable(IMESSAGE_BUDDY, text)


def _send_email_blocking(subject: str, body: str) -> tuple[bool, str]:
    env = os.environ.copy()
    env["COMMS_EMAIL_DIRECT"] = "1"
    try:
        token = OP_TOKEN_FILE.read_text().strip()
    except OSError:
        token = ""
    if token:
        env["OP_SERVICE_ACCOUNT_TOKEN"] = token

    try:
        r = subprocess.run(
            [
                str(SEND_EMAIL_SCRIPT),
                "--from", "notify",
                "--to", "me",
                "--subject", subject,
                "--body", body,
            ],
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "send-email.py timeout"
    except Exception as e:
        return False, f"send-email.py error: {e}"

    stderr = r.stderr.strip()
    last_stderr = stderr.splitlines()[-1] if stderr else ""
    if r.returncode == 0:
        msg_id = _message_id_from_stdout(r.stdout)
        return True, f"send-email.py ok id={msg_id}" if msg_id else "send-email.py ok"
    return False, last_stderr or f"send-email.py failed rc={r.returncode}"


def _message_id_from_stdout(stdout: str) -> str | None:
    for line in reversed(stdout.splitlines()):
        marker = "(id="
        if marker in line:
            return line.rsplit(marker, 1)[1].rstrip(")").strip()
    return None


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
        f"[AI Update] {pkg} {update['version']}\n"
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
    header = f"[AI Updates] {n} release{'s' if n != 1 else ''}"
    im_body = "\n".join([header] + highlights[:10])
    if len(highlights) > 10:
        im_body += f"\n…+{len(highlights) - 10} more (see email)"
    im_body += f"\nDetails: {EMAIL_TO}"
    im_ok, im_msg = await send_imessage(im_body)

    subject = f"AI Updates — {n} release{'s' if n != 1 else ''} ({datetime_stamp()})"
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
        f"AI update digest — {n} release{'s' if n != 1 else ''} processed.\n\n"
        + "\n\n".join(sections)
    )
    em_ok, em_msg = await send_email(subject, body)
    return (im_ok and em_ok, f"imessage={im_msg}; email={em_msg}")


def datetime_stamp() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")
