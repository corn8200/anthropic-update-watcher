"""iMessage + email notification dispatchers (async-safe).

Email is Personal River branded HTML with smart applies/new/incremental triage.
Plain-text fallback ships alongside as multipart/alternative.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
if str(AGENT_CORE) not in sys.path:
    sys.path.insert(0, str(AGENT_CORE))

# Local — keep next to watcher.py
sys.path.insert(0, str(Path(__file__).parent))
import render_email  # noqa: E402

IMESSAGE_BUDDY = os.environ.get("WATCHER_IMESSAGE_BUDDY", "")
EMAIL_TO = os.environ.get("WATCHER_EMAIL_TO", "")
SEND_EMAIL_SCRIPT = Path(
    os.environ.get("WATCHER_SEND_EMAIL_SCRIPT", "")
) if os.environ.get("WATCHER_SEND_EMAIL_SCRIPT") else None
OP_TOKEN_FILE = Path(os.environ["WATCHER_OP_TOKEN_FILE"]) if os.environ.get("WATCHER_OP_TOKEN_FILE") else None


async def send_imessage(text: str) -> tuple[bool, str]:
    from core.tools import send_imessage_reliable
    return await send_imessage_reliable(IMESSAGE_BUDDY, text)


def _send_email_blocking(
    subject: str,
    body: str,
    html: str | None = None,
    *,
    force_direct_smtp: bool = False,
) -> tuple[bool, str]:
    env = os.environ.copy()
    env.setdefault("COMMS_EMAIL_SOURCE", "anthropic-update-watcher")
    env.setdefault("COMMS_EMAIL_SENDER_APP", "anthropic-update-watcher")
    env.setdefault("COMMS_EMAIL_CATEGORY", "digest")
    if force_direct_smtp:
        # send-email.py uses COMMS_EMAIL_DIRECT=1 to bypass gateway and route
        # straight to the sender account's configured transport (notify=smtp).
        env["COMMS_EMAIL_DIRECT"] = "1"
    try:
        token = OP_TOKEN_FILE.read_text().strip()
    except OSError:
        token = ""
    if token:
        env["OP_SERVICE_ACCOUNT_TOKEN"] = token

    cmd = [
        str(SEND_EMAIL_SCRIPT),
        "--from", "notify",
        "--to", "me",
        "--subject", subject,
        "--body", body,
    ]
    html_path: Path | None = None
    if html:
        # Write HTML to a temp file so we don't blow out argv length.
        fd, raw_path = tempfile.mkstemp(prefix="ai-update-digest-", suffix=".html")
        os.close(fd)
        html_path = Path(raw_path)
        html_path.write_text(html, encoding="utf-8")
        cmd.extend(["--html-file", str(html_path)])

    try:
        r = subprocess.run(
            cmd, capture_output=True, text=True, timeout=120, env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "send-email.py timeout"
    except Exception as e:
        return False, f"send-email.py error: {e}"
    finally:
        if html_path and html_path.exists():
            try:
                html_path.unlink()
            except OSError:
                pass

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


async def send_email(
    subject: str,
    body: str,
    html: str | None = None,
    *,
    force_direct_smtp: bool = False,
) -> tuple[bool, str]:
    return await asyncio.to_thread(
        _send_email_blocking, subject, body, html, force_direct_smtp=force_direct_smtp
    )


_GATEWAY_HTTP_CODE_RE = re.compile(r"gateway http (\d{3})", re.IGNORECASE)


def _gateway_http_code(err_msg: str) -> int | None:
    match = _GATEWAY_HTTP_CODE_RE.search(err_msg or "")
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:
        return None


def _should_fallback_to_smtp(err_msg: str) -> bool:
    msg = (err_msg or "").lower()
    code = _gateway_http_code(msg)
    if code is None:
        return False
    if 500 <= code <= 599:
        return True
    if 400 <= code <= 499 and (
        "string_too_long" in msg
        or "too long" in msg
        or "body exceeds" in msg
    ):
        return True
    return False


def _is_transient(err_msg: str) -> bool:
    msg = err_msg.lower()
    transient_markers = (
        "http 5",
        "timeout",
        "connection",
        "refused",
        "reset",
        "temporary",
    )
    return any(marker in msg for marker in transient_markers)


async def _send_email_with_retry(
    subject: str, body: str, html: str | None = None, attempts: int = 3
) -> tuple[bool, str]:
    last_msg = "send-email.py not attempted"
    max_attempts = max(1, attempts)
    fallback_candidate = False
    for attempt in range(1, max_attempts + 1):
        ok, msg = await send_email(subject, body, html=html, force_direct_smtp=False)
        last_msg = msg
        if ok:
            if attempt == 1:
                return True, msg
            return True, f"{msg} (attempt {attempt}/{max_attempts})"
        if _should_fallback_to_smtp(msg):
            fallback_candidate = True
        if attempt >= max_attempts or not _is_transient(msg):
            break
        await asyncio.sleep(60 * (2 ** (attempt - 1)))

    if fallback_candidate:
        smtp_ok, smtp_msg = await send_email(
            subject, body, html=html, force_direct_smtp=True
        )
        if smtp_ok:
            return True, f"{smtp_msg} (smtp fallback after gateway failure: {last_msg})"
        return False, f"{smtp_msg} (smtp fallback failed after gateway failure: {last_msg})"

    if max_attempts == 1:
        return False, last_msg
    return False, f"{last_msg} (attempt {max_attempts}/{max_attempts})"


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

    subject = render_email.subject(digest_items)
    body = render_email.render_plain(digest_items)
    html = render_email.render_html(digest_items)
    em_ok, em_msg = await _send_email_with_retry(subject, body, html=html)

    if em_ok:
        im_body += f"\nDetails: {EMAIL_TO}"
    else:
        im_body += (
            f"\n⚠ Email FAILED: {em_msg[:100]}"
            "\nRerun: ~/Projects/anthropic-update-watcher/run.sh"
        )
    im_ok, im_msg = await send_imessage(im_body)

    return (im_ok and em_ok, f"imessage={im_msg}; email={em_msg}")


def datetime_stamp() -> str:
    from datetime import datetime
    return datetime.now().strftime("%Y-%m-%d")
