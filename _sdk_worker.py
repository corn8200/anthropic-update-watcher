"""One-shot Opus SDK worker. Reads a JSON job from a file path (argv[1]) or
stdin, runs ONE query, prints the assistant's text on stdout, exits.

Used by evaluator.py and implementer.py to fan out parallel SDK calls into
isolated Python subprocesses. The Claude Code CLI does not handle multiple
concurrent control channels in a single Python process reliably (large stdin
payloads collide and one of the bun runtimes crashes with "Stream closed").
Process-per-agent isolation is the workaround.

Large prompts MUST be passed via file path — piping >~256KB through stdin
crashes the bun runtime before the SDK can hand it off.

Job schema (file or stdin):
{
  "prompt": "...",
  "system": "...",          // optional
  "thinking": "HEAVY|STANDARD|LIGHT|ADAPTIVE|OFF",
  "max_turns": 3,
  "use_hooks": false,
  "cwd": "/path/or/null"
}

Output: the assistant's final text (or last result message), no JSON wrapper.
Exit code 0 on success, 2 on hourly-quota-exhausted (SDKQuotaExceeded),
1 on any other error. All errors written to stderr.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

for _k in (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_CONSOLE_KEY",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION_ID",
):
    os.environ.pop(_k, None)

HOME = Path.home()
AGENT_CORE = HOME / "Projects" / "agent-core"
sys.path.insert(0, str(AGENT_CORE))


async def main() -> int:
    if len(sys.argv) >= 2:
        job_path = Path(sys.argv[1])
        try:
            raw = job_path.read_text()
        except OSError as e:
            print(f"_sdk_worker: cannot read job file {job_path}: {e}", file=sys.stderr)
            return 1
    else:
        raw = sys.stdin.read()

    try:
        job = json.loads(raw)
    except json.JSONDecodeError as e:
        print(f"_sdk_worker: bad job json: {e}", file=sys.stderr)
        return 1

    try:
        from core.mac_sdk import query, ClaudeAgentOptions
        from core.thinking import HEAVY, STANDARD, LIGHT, ADAPTIVE, OFF
    except Exception as e:
        print(f"_sdk_worker: import failed: {e}", file=sys.stderr)
        return 1

    presets = {
        "HEAVY": HEAVY, "STANDARD": STANDARD, "LIGHT": LIGHT,
        "ADAPTIVE": ADAPTIVE, "OFF": OFF,
    }
    thinking = presets.get(job.get("thinking", "HEAVY"), HEAVY)

    def _stderr_cb(line: str) -> None:
        try:
            sys.stderr.write(f"[cli] {line}\n")
            sys.stderr.flush()
        except Exception:
            pass

    empty_mcp = str(Path(__file__).resolve().parent / "mcp-empty.json")

    import shutil as _shutil
    _cli = os.environ.get("CLAUDE_CLI_PATH") or _shutil.which("claude") or "/opt/homebrew/bin/claude"
    opts_kwargs: dict = {
        "model": "sonnet",
        "cli_path": _cli,
        "permission_mode": "bypassPermissions",
        "max_turns": int(job.get("max_turns", 5)),
        "thinking": thinking,
        "effort": "max",
        "stderr": _stderr_cb,
        "mcp_servers": empty_mcp,
    }
    if job.get("disable_tools"):
        opts_kwargs["disallowed_tools"] = [
            "Bash", "Read", "Edit", "Write", "Glob", "Grep",
            "WebSearch", "WebFetch", "Task", "TodoWrite",
        ]
    if job.get("system"):
        opts_kwargs["system_prompt"] = job["system"]
    if job.get("cwd"):
        opts_kwargs["cwd"] = job["cwd"]
    if job.get("use_hooks"):
        try:
            from core.hooks import AGENT_HOOKS
            opts_kwargs["hooks"] = AGENT_HOOKS
        except Exception as e:
            print(f"_sdk_worker: hooks import failed: {e}", file=sys.stderr)

    # Resolve SDKQuotaExceeded ahead of the generic handler so we can exit 2
    # (sentinel for parent: defer-not-fail). Imported here, not at top, so an
    # import-time crash in mac_sdk above is still reported as rc=1 (real error).
    try:
        from core.mac_sdk import SDKQuotaExceeded
    except Exception:
        SDKQuotaExceeded = ()  # type: ignore[assignment]

    transcript = ""
    try:
        async for msg in query(
            prompt=job["prompt"],
            options=ClaudeAgentOptions(**opts_kwargs),
        ):
            if hasattr(msg, "content"):
                for block in msg.content:
                    if hasattr(block, "text"):
                        transcript += block.text
            if hasattr(msg, "result") and msg.result:
                transcript = msg.result
    except SDKQuotaExceeded as e:
        print(f"[QUOTA] SDKQuotaExceeded: {e}", file=sys.stderr)
        return 2
    except Exception as e:
        import traceback
        print(f"_sdk_worker: SDK error: {type(e).__name__}: {e}", file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        cause = e.__cause__ or e.__context__
        while cause is not None:
            print(f"_sdk_worker: caused by: {type(cause).__name__}: {cause}", file=sys.stderr)
            cause = cause.__cause__ or cause.__context__
        return 1

    sys.stdout.write(transcript)
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
