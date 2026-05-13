"""PRD generation + ralph swarm launcher for AI platform releases.

New flow (2026-04-14):
  1. generate_prd_and_swarm() — Opus writes a PRD from the evaluator output,
     then hands it to ~/bin/ralph for implement/test/commit.

Legacy helpers (implement_change, implement_changes_batch, _run_sdk_agent) are
kept below as internal helpers but are no longer called by watcher.py.
"""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
if str(AGENT_CORE) not in sys.path:
    sys.path.insert(0, str(AGENT_CORE))

PRD_DIR = Path("/tmp/anthropic-updates")
RALPH_BIN = HOME / "bin" / "ralph"

_THIS_DIR = Path(__file__).resolve().parent
_WORKER_SCRIPT = _THIS_DIR / "_sdk_worker.py"
_venv_python = _THIS_DIR / ".venv" / "bin" / "python"
_WORKER_PYTHON = _venv_python if _venv_python.exists() else Path(sys.executable)


def _git(*args: str, cwd: Path) -> tuple[int, str]:
    p = subprocess.run(
        ["git", *args], cwd=str(cwd), capture_output=True, text=True
    )
    return p.returncode, (p.stdout + p.stderr).strip()


def _repo_root_for(files: list[str]) -> Path | None:
    for f in files:
        path = Path(f)
        if not path.exists():
            continue
        cur = path if path.is_dir() else path.parent
        while cur != cur.parent:
            if (cur / ".git").exists():
                return cur
            cur = cur.parent
    return None


# ---------------------------------------------------------------------------
# PRD generation via Opus
# ---------------------------------------------------------------------------

_PRD_SYSTEM = """You are a technical product manager writing a PRD for Ralph, an
autonomous Claude Code agent that decomposes PRDs into tasks and implements them
one at a time, verifying each with shell-command tests.

Hard rules:
- Every requirement MUST include an `Acceptance test:` line — a shell command
  that exits 0 when the requirement is satisfied. Ralph cannot self-grade; it
  runs the command. Use grep, test, python -c, ruff, pytest, etc.
- Be specific. Exact file paths, exact symbol names, exact version pins.
- Minimal diff. Instruct Ralph NOT to refactor, rename, or gold-plate.
- Match agent-core style: no unnecessary comments, no new abstractions, no
  backwards-compat shims for cases that can't happen.
- No LLM self-grading anywhere in verification criteria.
- Keep the PRD tight — this goes directly to an autonomous agent, not a human.
Output raw markdown only. No code fences around the whole document. No preamble.
"""


def _build_codebase_context() -> str:
    try:
        import evaluator  # local module
        return evaluator.build_codebase_context()[:30000]
    except Exception as e:
        return f"[codebase context unavailable: {e}]"


def _prd_prompt(update: dict[str, Any], evaluation: dict[str, Any]) -> str:
    package = evaluation.get("package") or update["source"].split("/")[-1]
    version = evaluation.get("version") or update.get("version", "")
    eval_slice = {
        "summary": evaluation.get("summary", ""),
        "bug_fixes": evaluation.get("bug_fixes", []),
        "enhancements": evaluation.get("enhancements", []),
    }
    return f"""You are writing a PRD for an autonomous implementation agent (ralph).

Source: {update.get('source', 'unknown')} {package} {version} release
Release URL: {update.get('url', '')}
Release title: {update.get('title', '')}

Changes to implement (from the evaluator swarm):
```json
{json.dumps(eval_slice, indent=2)}
```

Codebase context (agent-core — this is the repo ralph will edit):
```
{_build_codebase_context()}
```

Write a PRD with:
1. One-line summary at the top.
2. A `## Success Criteria` section — shell-testable commands only, NO LLM
   self-grading.
3. For each bug_fix / enhancement: a `### R<N>: <title>` block with
   - the exact file(s) to change (absolute paths under ~/Projects/agent-core)
   - what to change (1-3 sentences)
   - why it matters
   - an `Acceptance test:` shell command
4. A `## Test Steps` section: ordered shell commands the agent should run at
   the end (pytest, import smoke, etc).
5. A `## Out of Scope` section listing what NOT to touch.

Keep it tight. Target length: 60-150 lines. This goes directly to ralph.
"""


async def _run_prd_writer(prompt: str) -> str:
    job = {
        "prompt": prompt,
        "system": _PRD_SYSTEM,
        "thinking": "HEAVY",
        "max_turns": 3,
        "use_hooks": False,
        "disable_tools": True,
    }
    fd, job_path = tempfile.mkstemp(prefix="prd-job-", suffix=".json", dir="/tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(job, f)
        proc = await asyncio.create_subprocess_exec(
            str(_WORKER_PYTHON),
            str(_WORKER_SCRIPT),
            job_path,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, err = await proc.communicate()
    finally:
        try:
            os.unlink(job_path)
        except OSError:
            pass
    if proc.returncode == 2:
        from core.mac_sdk import SDKQuotaExceeded
        raise SDKQuotaExceeded(
            (err.decode(errors="replace")[-400:] or "hourly cap reached").strip()
        )
    if proc.returncode != 0:
        debug_dir = Path("/tmp/anthropic-update-watcher-debug")
        debug_dir.mkdir(exist_ok=True)
        ts = int(time.time() * 1000)
        log_path = debug_dir / f"prd-stderr-{ts}.log"
        log_path.write_bytes(err or b"")
        raise RuntimeError(
            f"prd writer sdk worker failed (rc={proc.returncode}); stderr at {log_path}"
        )
    text = out.decode().strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        text = "\n".join(lines)
    return text


def _write_prd(package: str, version: str, body: str) -> Path:
    PRD_DIR.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    safe_pkg = package.replace("/", "-")
    safe_ver = version.replace("/", "-").replace(" ", "-") or "unknown"
    path = PRD_DIR / f"prd-{safe_pkg}-{safe_ver}-{ts}.md"
    path.write_text(body)
    return path


# ---------------------------------------------------------------------------
# Ralph launcher
# ---------------------------------------------------------------------------

def _resolve_target_repo(evaluation: dict[str, Any]) -> Path:
    """Pick the repo ralph should work in. Default: agent-core."""
    all_files: list[str] = []
    for bucket in ("bug_fixes", "enhancements"):
        for item in evaluation.get(bucket, []) or []:
            for f in item.get("affected_files") or item.get("files") or []:
                all_files.append(f)
    repo = _repo_root_for(all_files)
    if repo and repo.exists():
        return repo
    return AGENT_CORE


def launch_ralph(prd_path: Path, target_repo: Path) -> dict[str, Any]:
    """Copy the PRD into the target repo and run ralph against it."""
    target_repo.mkdir(parents=True, exist_ok=True)
    spec_name = prd_path.name
    spec_in_repo = target_repo / spec_name
    shutil.copy2(prd_path, spec_in_repo)

    # Clear ralph's resume state so a new PRD generates a fresh plan.
    # Ralph reuses .ralph/plan.json when it exists — without this, every
    # subsequent release re-runs the previous release's tasks.
    for stale in (
        target_repo / ".ralph" / "plan.json",
        target_repo / ".task-blocked",
        target_repo / ".task-complete",
    ):
        if stale.exists():
            stale.unlink()

    try:
        result = subprocess.run(
            [str(RALPH_BIN), str(target_repo), spec_name],
            capture_output=True,
            text=True,
            timeout=3600,
        )
        return {
            "returncode": result.returncode,
            "stdout": result.stdout[-3000:],
            "stderr": result.stderr[-1000:],
            "prd_path": str(prd_path),
            "prd_in_repo": str(spec_in_repo),
            "target_repo": str(target_repo),
        }
    except subprocess.TimeoutExpired as e:
        return {
            "returncode": -1,
            "stdout": (e.stdout or b"").decode(errors="replace")[-3000:] if isinstance(e.stdout, (bytes, bytearray)) else (e.stdout or "")[-3000:],
            "stderr": f"ralph timed out after {e.timeout}s",
            "prd_path": str(prd_path),
            "prd_in_repo": str(spec_in_repo),
            "target_repo": str(target_repo),
        }


# ---------------------------------------------------------------------------
# Notification (post-ralph)
# ---------------------------------------------------------------------------

async def _notify_ralph_result(
    update: dict[str, Any],
    evaluation: dict[str, Any],
    ralph_result: dict[str, Any],
    change_count: int,
) -> None:
    try:
        from core.tools import send_imessage_reliable
    except Exception as e:
        print(f"  notify import failed: {e}")
        return

    package = evaluation.get("package") or update["source"].split("/")[-1]
    version = evaluation.get("version") or update.get("version", "")
    rc = ralph_result.get("returncode", -1)

    if rc == 0:
        text = (
            f"[AI Update] Auto-implemented: {package} {version} — "
            f"{change_count} change(s). Check ~/Projects/agent-core."
        )
    else:
        stderr_tail = (ralph_result.get("stderr") or "").strip().splitlines()[-5:]
        stdout_tail = (ralph_result.get("stdout") or "").strip().splitlines()[-5:]
        text = (
            f"[AI Update] Ralph FAILED: {package} {version} (rc={rc})\n"
            f"PRD: {ralph_result.get('prd_path', '(unknown)')}\n"
            f"Run manually: ralph {ralph_result.get('target_repo', '')} "
            f"{Path(ralph_result.get('prd_in_repo', '')).name}\n"
            f"tail: {' | '.join(stdout_tail + stderr_tail)[:400]}"
        )
    try:
        await send_imessage_reliable("corn82@icloud.com", text)
    except Exception as e:
        print(f"  imessage send failed: {e}")


# ---------------------------------------------------------------------------
# Top-level entry — called by watcher.py
# ---------------------------------------------------------------------------

async def generate_prd_and_swarm(
    update: dict[str, Any],
    evaluation: dict[str, Any],
    dry_run: bool = False,
) -> dict[str, Any]:
    """Generate a PRD from the evaluation, then hand it to ralph.

    dry_run: generate the PRD but do NOT call ralph and do NOT notify. Returns
    the PRD path + first 50 lines for inspection.
    """
    code_changes = list(evaluation.get("bug_fixes") or []) + list(
        evaluation.get("enhancements") or []
    )
    change_count = len(code_changes)
    if change_count == 0:
        return {"ok": True, "skipped": True, "reason": "no code changes"}

    package = evaluation.get("package") or update["source"].split("/")[-1]
    version = evaluation.get("version") or update.get("version", "")

    print(f"  -> writing PRD via Opus (HEAVY) for {package} {version}")
    prompt = _prd_prompt(update, evaluation)
    try:
        prd_body = await _run_prd_writer(prompt)
    except Exception as e:
        return {"ok": False, "error": f"prd generation failed: {e}"}

    if not prd_body.strip():
        return {"ok": False, "error": "prd writer returned empty body"}

    prd_path = _write_prd(package, version, prd_body)
    print(f"  -> PRD written: {prd_path} ({len(prd_body)} chars)")

    if dry_run:
        preview = "\n".join(prd_body.splitlines()[:50])
        print(f"  -> DRY RUN: skipping ralph + notifications")
        print(f"  -> PRD preview (first 50 lines):\n{'-' * 60}\n{preview}\n{'-' * 60}")
        return {
            "ok": True,
            "dry_run": True,
            "prd_path": str(prd_path),
            "change_count": change_count,
            "preview": preview,
        }

    target_repo = _resolve_target_repo(evaluation)
    print(f"  -> launching ralph against {target_repo}")
    ralph_result = launch_ralph(prd_path, target_repo)
    rc = ralph_result.get("returncode", -1)
    print(f"  -> ralph rc={rc}")

    await _notify_ralph_result(update, evaluation, ralph_result, change_count)

    return {
        "ok": rc == 0,
        "prd_path": str(prd_path),
        "change_count": change_count,
        "ralph_returncode": rc,
        "target_repo": str(target_repo),
        "stdout_tail": ralph_result.get("stdout", "")[-800:],
        "stderr_tail": ralph_result.get("stderr", "")[-400:],
    }


# ---------------------------------------------------------------------------
# Legacy helpers (no longer called by watcher — kept for manual use)
# ---------------------------------------------------------------------------

def _ensure_branch(repo: Path, branch_name: str) -> bool:
    code, _ = _git("rev-parse", "--verify", branch_name, cwd=repo)
    if code != 0:
        rc, _ = _git("checkout", "-b", branch_name, cwd=repo)
        return rc == 0
    _git("checkout", branch_name, cwd=repo)
    return True


def _change_prompt(update: dict[str, Any], change: dict[str, Any]) -> str:
    files = change.get("files") or []
    return f"""You are applying a single, targeted code change derived from an AI platform release.

Release: {update['source']} {update['version']} — {update['title']}
URL: {update['url']}

Change type: {change['type']}
Title: {change['title']}
Description: {change['description']}
Files to touch: {json.dumps(files)}
Instructions: {change.get('instructions', '')}

Rules:
- Minimal diff. Only touch the listed files unless impossible.
- Match existing code style.
- Do NOT add comments unless the WHY is non-obvious.
- Do NOT refactor unrelated code.
- If something blocks the change, explain why in one sentence and stop.
- When done, print a single-line summary of what you did.
"""


_IMPL_SEMAPHORE = asyncio.Semaphore(2)


async def _run_sdk_agent(prompt: str, cwd: Path) -> tuple[bool, str]:
    job = {
        "prompt": prompt,
        "thinking": "HEAVY",
        "max_turns": 20,
        "use_hooks": True,
        "cwd": str(cwd),
    }
    fd, job_path = tempfile.mkstemp(prefix="sdk-agent-", suffix=".json", dir="/tmp")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(job, f)
        async with _IMPL_SEMAPHORE:
            proc = await asyncio.create_subprocess_exec(
                str(_WORKER_PYTHON),
                str(_WORKER_SCRIPT),
                job_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, err = await proc.communicate()
    finally:
        try:
            os.unlink(job_path)
        except OSError:
            pass
    if proc.returncode == 2:
        # Hourly cap. Caller decides whether to defer or fail; tuple form
        # prefixed with QUOTA: so log scanners can recognize the class.
        return False, f"QUOTA: hourly cap reached: {err.decode(errors='replace')[-400:]}"
    if proc.returncode != 0:
        return False, f"sdk worker rc={proc.returncode}: {err.decode()[-400:]}"
    return True, out.decode()


def _run_tests(repo: Path) -> tuple[bool, bool | None]:
    if not (repo / "tests").exists():
        return False, None
    try:
        rc = subprocess.run(
            ["python", "-m", "pytest", "-q", "--timeout=60"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            timeout=300,
        )
        return True, rc.returncode == 0
    except Exception:
        return True, False


async def implement_change(update: dict[str, Any], change: dict[str, Any]) -> dict[str, Any]:
    files = change.get("files") or []
    repo = _repo_root_for(files)
    branch_name = ""
    branch_ready = False

    if repo:
        slug = update["source"].split("/")[-1]
        branch_name = f"anthropic-update/{date.today().isoformat()}-{slug}"
        branch_ready = _ensure_branch(repo, branch_name)

    ok, transcript = await _run_sdk_agent(
        _change_prompt(update, change), repo or HOME
    )
    if not ok:
        return {"applied": False, "error": transcript, "branch": branch_name}

    tests_ran, tests_passed = (False, None)
    if repo:
        tests_ran, tests_passed = _run_tests(repo)

    committed = False
    if repo and branch_ready:
        _git("add", "-A", cwd=repo)
        code, _ = _git("diff", "--cached", "--quiet", cwd=repo)
        if code != 0:
            msg = (
                f"anthropic-update: {change['type']} — {change['title']}\n\n"
                f"Source: {update['source']} {update['version']}\n"
                f"{change['description']}\n\n"
                f"Auto-applied by anthropic-update-watcher."
            )
            rc, _ = _git("commit", "-m", msg, cwd=repo)
            committed = rc == 0

    return {
        "applied": True,
        "branch": branch_name,
        "repo": str(repo) if repo else None,
        "committed": committed,
        "tests_ran": tests_ran,
        "tests_passed": tests_passed,
        "transcript_tail": transcript[-800:],
    }


async def implement_changes_batch(
    update: dict[str, Any],
    changes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    if not changes:
        return []
    if len(changes) == 1:
        return [await implement_change(update, changes[0])]

    all_files: list[str] = []
    for ch in changes:
        all_files.extend(ch.get("files") or [])
    repo = _repo_root_for(all_files)
    branch_name = ""
    branch_ready = False
    if repo:
        slug = update["source"].split("/")[-1]
        branch_name = f"anthropic-update/{date.today().isoformat()}-{slug}"
        branch_ready = _ensure_branch(repo, branch_name)

    cwd = repo or HOME
    agent_results = await asyncio.gather(
        *(_run_sdk_agent(_change_prompt(update, ch), cwd) for ch in changes),
        return_exceptions=True,
    )

    per_change: list[dict[str, Any]] = []
    for ch, res in zip(changes, agent_results):
        if isinstance(res, Exception):
            per_change.append({
                "applied": False,
                "error": f"{type(res).__name__}: {res}",
                "title": ch["title"],
            })
            continue
        ok, transcript = res
        per_change.append({
            "applied": ok,
            "title": ch["title"],
            "type": ch["type"],
            "branch": branch_name,
            "repo": str(repo) if repo else None,
            "transcript_tail": transcript[-500:],
            "error": None if ok else transcript,
        })

    tests_ran, tests_passed = (False, None)
    if repo:
        tests_ran, tests_passed = _run_tests(repo)

    committed = False
    if repo and branch_ready:
        _git("add", "-A", cwd=repo)
        code, _ = _git("diff", "--cached", "--quiet", cwd=repo)
        if code != 0:
            titles = "\n".join(f"- [{c['type']}] {c['title']}" for c in changes)
            msg = (
                f"anthropic-update: {update['source']} {update['version']} "
                f"({len(changes)} changes)\n\n"
                f"{titles}\n\n"
                f"Source: {update['url']}\n"
                f"Auto-applied by anthropic-update-watcher (parallel swarm)."
            )
            rc, _ = _git("commit", "-m", msg, cwd=repo)
            committed = rc == 0

    for item in per_change:
        item["committed"] = committed
        item["tests_ran"] = tests_ran
        item["tests_passed"] = tests_passed
    return per_change
