"""Parallel Opus swarm: Analyst + Scanner + Guide Writer -> Synthesis.

Each release is evaluated by three specialist Opus agents running concurrently
via asyncio.gather, then a fourth Opus synthesis pass merges their findings.
All calls go through claude-agent-sdk (Max subscription) with HEAVY thinking
and effort=max, matching agent-core patterns.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
if str(AGENT_CORE) not in sys.path:
    sys.path.insert(0, str(AGENT_CORE))

CONTEXT_FILES = [
    AGENT_CORE / "core" / "tools.py",
    AGENT_CORE / "core" / "agents.py",
    AGENT_CORE / "core" / "hooks.py",
    AGENT_CORE / "pyproject.toml",
    HOME / ".claude" / "projects" / "-Users-johncornelius" / "memory" / "MEMORY.md",
]


def _read_truncated(path: Path, max_chars: int = 6000) -> str:
    try:
        text = path.read_text()
    except (OSError, UnicodeDecodeError):
        return f"[unreadable: {path}]"
    if len(text) > max_chars:
        return text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars]"
    return text


def build_codebase_context() -> str:
    parts = []
    for p in CONTEXT_FILES:
        if p.exists():
            parts.append(f"=== {p} ===\n{_read_truncated(p)}")
        else:
            parts.append(f"=== {p} ===\n[missing]")

    home_ops = AGENT_CORE / "home_ops"
    if home_ops.exists():
        listing = []
        for entry in sorted(home_ops.rglob("*.py"))[:40]:
            rel = entry.relative_to(home_ops)
            listing.append(f"  home_ops/{rel}")
        parts.append("=== home_ops/ (python files) ===\n" + "\n".join(listing))

    return "\n\n".join(parts)


ANALYST_SYSTEM = """You are the Release Analyst in a 3-agent swarm evaluating an Anthropic, Claude, or OpenAI release.

Your job: read the release notes and classify EVERY meaningful change into exactly one bucket:
- bug_fix: something was broken and is now fixed
- enhancement: existing API/behavior improved (perf, ergonomics, deprecation)
- new_feature: brand-new capability that did not exist before

For each change extract: a short title, a clear description, any API/signature diffs
(old -> new), any new or deprecated symbols, any version-pinning requirements.

Output STRICT JSON only, no prose:
{
  "summary": "one-line release description",
  "changes": [
    {
      "type": "bug_fix|enhancement|new_feature",
      "title": "short title",
      "description": "what the change is",
      "api_diff": "old -> new, or empty string",
      "symbols": ["new.or.changed.symbol", ...]
    }
  ]
}
"""

SCANNER_SYSTEM = """You are the Codebase Scanner in a 3-agent swarm.
Your job: identify affected files for each change in the release.
Return STRICT JSON only. No prose.
"""

GUIDE_SYSTEM = """You are the Usage Guide Writer in a 3-agent swarm evaluating an Anthropic, Claude, or OpenAI release.

Your job: for every NEW FEATURE in the release, write a concrete, copy-pasteable
"how John can use this" section. When the feature affects Claude/Anthropic
agent work, match his agent-core patterns exactly:
- claude_agent_sdk query() as async generator
- ClaudeAgentOptions with hooks=AGENT_HOOKS, effort="max", thinking=HEAVY/STANDARD/LIGHT
- permission_mode="bypassPermissions" for automated agents
- send_message() from core.message_bus for outbound, send_imessage_reliable for text
- model="opus" everywhere

When the feature affects OpenAI APIs or SDKs, describe the OpenAI-specific
model/API/SDK behavior accurately and do not force Claude SDK patterns onto it.

If the release has no new_features, return an empty list.

Output STRICT JSON only, no prose:
{
  "guides": [
    {
      "feature_title": "short name",
      "what_it_is": "1-2 sentence plain description",
      "usage_guide": "multi-paragraph prose + a fenced python code block showing real agent-core-style usage",
      "relevant_to": ["agent-core", "home-ops", "handler", "swarm", ...]
    }
  ]
}
"""

SYNTHESIS_SYSTEM = """You are the Synthesis agent. You merge three parallel findings
(Release Analyst, Codebase Scanner, Usage Guide Writer) into a single structured plan
for John's anthropic-update-watcher.

Rules:
- Preserve every change from the Analyst.
- For each bug_fix/enhancement, attach the Scanner's affected_files and suggested_change.
- For each new_feature, attach the Guide Writer's usage_guide and relevant_to list.
- Also produce a flat "changes" list (keeps backward-compat with the notifier) where
  each item has type/title/description/files/instructions/usage_for_john.
- Deduplicate anything that overlaps.
- If a bucket is empty, emit an empty list (never omit the key).

Output STRICT JSON only, no prose:
{
  "package": "claude-code|anthropic-sdk-python|openai-python|openai-node|docs",
  "version": "x.y.z",
  "summary": "one-line description",
  "bug_fixes": [
    {"description": "...", "affected_files": ["..."], "suggested_change": "..."}
  ],
  "enhancements": [
    {"description": "...", "affected_files": ["..."], "suggested_change": "..."}
  ],
  "new_features": [
    {"name": "...", "description": "...", "usage_guide": "...", "relevant_to": ["..."]}
  ],
  "changes": [
    {
      "type": "bug_fix|enhancement|new_feature",
      "title": "...",
      "description": "...",
      "files": ["/abs/path.py"],
      "instructions": "minimal-diff instruction",
      "usage_for_john": "only for new_feature, else empty"
    }
  ]
}
"""


_THIS_DIR = Path(__file__).resolve().parent
_WORKER_SCRIPT = _THIS_DIR / "_sdk_worker.py"
_venv_python = _THIS_DIR / ".venv" / "bin" / "python"
_WORKER_PYTHON = _venv_python if _venv_python.exists() else Path(sys.executable)


async def _run_opus(prompt: str, system: str) -> str:
    """Run one Opus SDK query in an isolated Python subprocess.

    Why a subprocess: the Claude Code CLI cannot service multiple concurrent
    control channels from the same Python process when stdin payloads are
    nontrivial (large prompts cause one of the bun runtimes to crash with
    "Stream closed"). Process-per-agent fully isolates the SDK state so the
    3 swarm calls genuinely run in parallel.
    """
    job = {
        "prompt": prompt,
        "system": system,
        "thinking": "HEAVY",
        "max_turns": 5,
        "use_hooks": False,
        "disable_tools": True,
    }
    fd, job_path = tempfile.mkstemp(prefix="sdk-job-", suffix=".json", dir="/tmp")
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
        if proc.returncode == 2:
            # Worker hit the 50/hr SDK ceiling. Propagate as SDKQuotaExceeded
            # so watcher.main_async defers (does NOT mark item processed).
            from core.mac_sdk import SDKQuotaExceeded
            raise SDKQuotaExceeded(
                (err.decode(errors="replace")[-400:] or "hourly cap reached").strip()
            )
        if proc.returncode != 0:
            debug_dir = Path("/tmp/anthropic-update-watcher-debug")
            debug_dir.mkdir(exist_ok=True)
            ts = int(time.time() * 1000)
            log_path = debug_dir / f"stderr-{ts}-{os.getpid()}.log"
            log_path.write_bytes(err or b"")
            raise RuntimeError(
                f"sdk worker failed (rc={proc.returncode}); stderr at {log_path}"
            )
        return out.decode()
    finally:
        try:
            os.unlink(job_path)
        except OSError:
            pass


def _extract_json(text: str) -> dict[str, Any]:
    if not text:
        return {}
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {"_raw": text[:500]}
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as e:
        return {"_error": f"json decode: {e}", "_raw": text[:500]}


def _format_release(update: dict[str, Any]) -> str:
    return f"""## Release
Source: {update['source']}
Version: {update['version']}
Title: {update['title']}
URL: {update['url']}

Release notes:
{update['body'][:8000]}
"""


async def classify_async(update: dict[str, Any]) -> dict[str, Any]:
    """Parallel swarm evaluation of a release.

    3 agents run concurrently via asyncio.gather, then a synthesis pass merges
    their output. Returns a dict with bug_fixes/enhancements/new_features plus
    a flat `changes` list for notifier compatibility.
    """
    release_block = _format_release(update)
    codebase_ctx = build_codebase_context()[:40000]

    analyst_prompt = release_block + "\nClassify every meaningful change. Return JSON only."
    scanner_prompt = (
        release_block
        + "\n\n## John's codebase\n"
        + codebase_ctx
        + "\n\nIdentify affected files per change. Use absolute paths. "
        + "Files live under /Users/johncornelius/Projects/agent-core and home_ops/ "
        + "(core/tools.py, core/agents.py, core/hooks.py, core/thinking.py, "
        + "home_ops/engine.py, handler/monitor.py, swarm/engine.py, home_ops/*.py, "
        + "requirements.txt, pyproject.toml). "
        + "Return STRICT JSON with this shape and no prose:\n"
        + '{"impacts": [{"change_title": "...", "affected_files": [], '
        + '"call_sites": [], "suggested_change": "..."}], "relevant_projects": []}'
    )
    guide_prompt = (
        release_block
        + "\n\n## Agent-core patterns (reference)\n"
        + codebase_ctx[:20000]
        + "\n\nWrite usage guides for every new feature. Return JSON only."
    )

    analyst_raw = await _run_opus(analyst_prompt, ANALYST_SYSTEM)
    scanner_raw = await _run_opus(scanner_prompt, SCANNER_SYSTEM)
    guide_raw = await _run_opus(guide_prompt, GUIDE_SYSTEM)

    analyst = _extract_json(analyst_raw)
    scanner = _extract_json(scanner_raw)
    guide = _extract_json(guide_raw)

    package = update["source"].split("/")[-1]
    synthesis_prompt = f"""Merge these three parallel findings into the final structured plan.

Package: {package}
Version: {update['version']}

## Analyst output
{json.dumps(analyst, indent=2)}

## Scanner output
{json.dumps(scanner, indent=2)}

## Guide Writer output
{json.dumps(guide, indent=2)}

Return the merged JSON per the schema in your system prompt. JSON only.
"""
    synth_raw = await _run_opus(synthesis_prompt, SYNTHESIS_SYSTEM)
    merged = _extract_json(synth_raw)

    if not merged or "changes" not in merged:
        changes: list[dict[str, Any]] = []
        for c in analyst.get("changes", []) or []:
            title = c.get("title", "")
            impact = next(
                (
                    i
                    for i in (scanner.get("impacts") or [])
                    if i.get("change_title") == title
                ),
                {},
            )
            guide_entry = next(
                (
                    g
                    for g in (guide.get("guides") or [])
                    if g.get("feature_title") == title
                ),
                {},
            )
            changes.append({
                "type": c.get("type", ""),
                "title": title,
                "description": c.get("description", ""),
                "files": impact.get("affected_files", []),
                "instructions": impact.get("suggested_change", ""),
                "usage_for_john": guide_entry.get("usage_guide", ""),
            })
        merged = {
            "package": package,
            "version": update["version"],
            "summary": analyst.get("summary", "(swarm fallback)"),
            "bug_fixes": [c for c in changes if c["type"] == "bug_fix"],
            "enhancements": [c for c in changes if c["type"] == "enhancement"],
            "new_features": [c for c in changes if c["type"] == "new_feature"],
            "changes": changes,
            "_fallback": True,
        }

    merged.setdefault("package", package)
    merged.setdefault("version", update["version"])
    merged.setdefault("summary", analyst.get("summary", ""))
    merged.setdefault("changes", [])
    merged.setdefault("bug_fixes", [])
    merged.setdefault("enhancements", [])
    merged.setdefault("new_features", [])
    return merged


def classify(update: dict[str, Any], api_key: str | None = None) -> dict[str, Any]:
    """Sync wrapper for backward compat. Prefer classify_async()."""
    return asyncio.run(classify_async(update))
