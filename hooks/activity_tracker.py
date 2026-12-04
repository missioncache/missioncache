#!/usr/bin/env python3
"""
UserPromptSubmit hook - Records heartbeats for time tracking.

Runs silently on every prompt, recording activity for the current task.
Skips slash commands, shell commands, and empty prompts.

Heartbeat writes go through a bounded subprocess so prompt submission is
never blocked by SQLite lock contention on the MissionCache task database.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

# Plugin-bundled missioncache-db, made importable from the subprocess via PYTHONPATH
# so marketplace installs work without requiring a system `pip install`.
_BUNDLED_MISSIONCACHE_DB = Path(__file__).resolve().parent.parent / "missioncache-db"

SKIP_PATTERNS = [
    re.compile(r"^/\w+"),        # Slash commands
    re.compile(r"^!\w+"),        # Shell commands
    re.compile(r"^exit$", re.I),
    re.compile(r"^clear$", re.I),
    re.compile(r"^help$", re.I),
    re.compile(r"^y(es)?$", re.I),
    re.compile(r"^n(o)?$", re.I),
    re.compile(r"^\s*$"),        # Empty prompts
]


# UserPromptSubmit sources for turns nobody typed (Claude Code 2.1.334). A
# deny-list, so a source added later still records rather than going silent.
_MACHINE_SOURCES = {"system", "loop_wakeup", "schedule_wakeup", "poll_event"}


def should_skip(prompt: str) -> bool:
    trimmed = prompt.strip()
    return any(p.search(trimmed) for p in SKIP_PATTERNS)


def main():
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        return

    # Skip in subagent context
    if data.get("agent_id"):
        return

    # A turn nobody typed (peer message, task notice, loop or schedule
    # wakeup) is not work on the project. Payloads may omit the field while
    # it rolls out, and an absent field keeps the old behaviour.
    if data.get("source") in _MACHINE_SOURCES:
        return

    raw_prompt = data.get("prompt", "")
    if isinstance(raw_prompt, list):
        raw_prompt = " ".join(
            b.get("text", "") for b in raw_prompt if isinstance(b, dict) and b.get("type") == "text"
        )
    prompt = raw_prompt if isinstance(raw_prompt, str) else ""
    if should_skip(prompt):
        return

    cwd = data.get("cwd", "") or os.getcwd()
    session_id = data.get("session_id", "")

    env = {**os.environ, "CLAUDE_SESSION_ID": session_id}
    if _BUNDLED_MISSIONCACHE_DB.is_dir():
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{_BUNDLED_MISSIONCACHE_DB}{os.pathsep}{existing}" if existing else str(_BUNDLED_MISSIONCACHE_DB)
        )

    try:
        subprocess.run(
            [sys.executable, "-m", "missioncache_db", "heartbeat-auto"],
            cwd=cwd,
            timeout=2,
            capture_output=True,
            env=env,
        )
    except (subprocess.TimeoutExpired, OSError):
        pass


if __name__ == "__main__":
    main()
