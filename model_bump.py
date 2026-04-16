"""Auto-bump Claude model aliases when Anthropic releases a new version.

Checks the Anthropic models page daily, extracts the latest Opus ID,
compares against managed.py, and if changed:
  1. Updates managed.py (agent-core) + VPS app files
  2. Commits agent-core
  3. Restarts affected VPS services
  4. Sends iMessage notification

Called from watcher.py main_async() before release processing.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from typing import Optional

import requests

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
MANAGED_PY = AGENT_CORE / "core" / "managed.py"

MODELS_URL = "https://docs.anthropic.com/en/docs/about-claude/models"
TIMEOUT = 20
USER_AGENT = "anthropic-update-watcher/1.0"

# VPS files that hardcode the Opus model ID (not managed.py aliases)
VPS_FILES = [
    "/srv/apps/mailtriage/mailtriage/config.py",
    "/srv/apps/friday-email-v2/orchestrate.py",
    "/srv/apps/groundtruth-intel/app.py",
]
VPS_SERVICES = ["mailtriage", "friday-email-v2"]


def _fetch_latest_opus() -> Optional[str]:
    """Scrape models page and return the latest claude-opus-4-N model ID."""
    try:
        r = requests.get(MODELS_URL, headers={"User-Agent": USER_AGENT}, timeout=TIMEOUT)
        r.raise_for_status()
    except Exception as e:
        print(f"[model_bump] fetch failed: {e}")
        return None

    # Match claude-opus-4-N where N is 1-3 digits (version number, not a date like 20250514)
    hits = re.findall(r"claude-opus-4-(\d{1,3})\b", r.text)
    if not hits:
        print("[model_bump] no claude-opus-4-N found on models page")
        return None
    latest_n = max(int(n) for n in hits)
    return f"claude-opus-4-{latest_n}"


def _current_opus_in_managed() -> Optional[str]:
    """Extract current opus alias value from managed.py."""
    try:
        text = MANAGED_PY.read_text()
    except OSError:
        return None
    m = re.search(r'"opus":\s*"(claude-opus-4-\d+)"', text)
    return m.group(1) if m else None


def _update_managed_py(old: str, new: str) -> bool:
    try:
        text = MANAGED_PY.read_text()
        updated = text.replace(f'"opus": "{old}"', f'"opus": "{new}"')
        if updated == text:
            print(f"[model_bump] managed.py replace had no effect (old={old})")
            return False
        MANAGED_PY.write_text(updated)
        return True
    except OSError as e:
        print(f"[model_bump] managed.py write failed: {e}")
        return False


def _git_commit(old: str, new: str) -> bool:
    msg = f"chore: bump opus alias {old} → {new}"
    try:
        subprocess.run(
            ["git", "add", "core/managed.py"],
            cwd=str(AGENT_CORE), check=True, capture_output=True
        )
        subprocess.run(
            ["git", "commit", "-m", msg],
            cwd=str(AGENT_CORE), check=True, capture_output=True
        )
        return True
    except subprocess.CalledProcessError as e:
        print(f"[model_bump] git commit failed: {e.stderr.decode()[:200]}")
        return False


def _update_vps(old: str, new: str) -> bool:
    files_arg = " ".join(VPS_FILES)
    services_arg = " ".join(VPS_SERVICES)
    script = (
        f"sed -i 's/{old}/{new}/g' {files_arg} 2>/dev/null; "
        f"systemctl restart {services_arg} 2>/dev/null; "
        f"echo done"
    )
    try:
        result = subprocess.run(
            ["ssh", "-o", "ConnectTimeout=10", "-o", "BatchMode=yes", "vps", script],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            print(f"[model_bump] VPS update failed: {result.stderr[:200]}")
            return False
        return True
    except Exception as e:
        print(f"[model_bump] VPS SSH failed: {e}")
        return False


async def _notify(old: str, new: str, vps_ok: bool):
    try:
        if str(AGENT_CORE) not in sys.path:
            sys.path.insert(0, str(AGENT_CORE))
        from core.tools import send_imessage_reliable
        vps_note = "" if vps_ok else " (VPS update FAILED — check manually)"
        msg = f"[Anthropic] Auto-bumped Opus: {old} → {new}. agent-core committed.{vps_note}"
        await send_imessage_reliable("corn82@icloud.com", msg)
    except Exception as e:
        print(f"[model_bump] notify failed: {e}")


async def check_and_bump(dry_run: bool = False) -> dict:
    """Main entry point. Returns dict with keys: checked, bumped, old, new, error."""
    latest = _fetch_latest_opus()
    if not latest:
        return {"checked": True, "bumped": False, "error": "could not fetch latest model"}

    current = _current_opus_in_managed()
    if not current:
        return {"checked": True, "bumped": False, "error": "could not read managed.py"}

    print(f"[model_bump] current={current} latest={latest}")

    if current == latest:
        return {"checked": True, "bumped": False, "old": current, "new": latest}

    print(f"[model_bump] BUMP NEEDED: {current} → {latest}")

    if dry_run:
        print(f"[model_bump] DRY RUN — skipping writes")
        return {"checked": True, "bumped": False, "dry_run": True, "old": current, "new": latest}

    # Update managed.py
    if not _update_managed_py(current, latest):
        return {"checked": True, "bumped": False, "error": "managed.py update failed"}

    # Commit agent-core
    committed = _git_commit(current, latest)

    # Update VPS
    vps_ok = _update_vps(current, latest)

    # Notify
    await _notify(current, latest, vps_ok)

    print(f"[model_bump] done: committed={committed} vps_ok={vps_ok}")
    return {
        "checked": True,
        "bumped": True,
        "old": current,
        "new": latest,
        "committed": committed,
        "vps_ok": vps_ok,
    }
