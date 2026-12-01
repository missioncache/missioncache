#!/usr/bin/env python3
"""
UserPromptSubmit hook - name the Claude Code session after its MissionCache project.

Claude Code's cross-session `SendMessage` addresses a peer by its session title,
so the title is the address. Left to Claude Code, the title is derived from the
session's first prompt, which means a session working on `billing-migration`
can be called anything at all. Nothing can then reliably message the session that
owns a given project.

This hook sets the title from the project the session is explicitly bound to, so
`missioncache_db.live_sessions_for_project` can hand a caller a name that
`SendMessage` will actually resolve.

Three behaviours worth knowing:

1. It reads the binding from `project_state`, the same store the live-session
   lookup reads, so "titled", "addressable" and "notified" describe one set of
   sessions. The `projects/<sid>.json` pointer is the wrong source here - it is
   also written from cwd auto-resolution at SessionStart, so merely opening a
   project's repo would claim the project's title.
2. It re-emits only when the computed address changes: on a rebind, on a new
   collision, or when a stale suffix can drop back to the plain name after a
   peer dies. In the steady state it stays silent, which is what lets a manual
   `/rename` survive day to day (see `resolve_title` for the accepted narrow
   clobber case).
3. It runs on every prompt, including slash commands. It deliberately does NOT
   copy the `SKIP_PATTERNS` guard from the other two UserPromptSubmit hooks -
   that guard keeps `activity_tracker`'s heartbeat time honest, and copying it
   here would delay every retitle to the first non-slash prompt.
"""

import json
import re
import sys
from pathlib import Path

# Bundled missioncache-db path for marketplace installs (no system pip install).
# Path segment tracks the in-repo package dir.
_BUNDLED_MISSIONCACHE_DB = Path(__file__).resolve().parent.parent / "missioncache-db"
if _BUNDLED_MISSIONCACHE_DB.is_dir() and str(_BUNDLED_MISSIONCACHE_DB) not in sys.path:
    sys.path.insert(0, str(_BUNDLED_MISSIONCACHE_DB))


# `/missioncache:load <name>`, `/missioncache:new <name>`, `/missioncache:fork
# <parent> <child>` and `/missioncache:rename <new-name>` name the project the
# session is about to be bound to in the prompt. The binding they create is
# written while the command runs, after this hook has already fired, and Claude
# Code honours `sessionTitle` only from SessionStart and UserPromptSubmit, so
# without reading the argument the title would only follow on the next prompt.
# The whole argument has to be the name (new and fork may add `--jira <key>`):
# new is often given a description, and its first word is not the project.
_BINDING_COMMAND_RE = re.compile(r"^/missioncache:(load|new)\s+(\S+)(?:\s+--jira\s+\S+)?$")
_FORK_COMMAND_RE = re.compile(r"^/missioncache:fork\s+(\S+)\s+(\S+)(?:\s+--jira\s+\S+)?$")
_RENAME_COMMAND_RE = re.compile(r"^/missioncache:rename\s+(\S+)$")

# The lead commands have the same timing problem: `lead set` / `lead stop` run
# after this hook, so the role change would only show on the next prompt.
_LEAD_COMMAND_RE = re.compile(r"^/missioncache:(lead|unlead)$")


def lead_from_prompt(prompt: str) -> bool | None:
    """True for ``/missioncache:lead`` in ``prompt``, False for ``/missioncache:unlead``, else None.

    Taken on trust: if the command then fails to record the role, the next
    prompt reads the database again and gives the title back.
    """
    match = _LEAD_COMMAND_RE.match(prompt.strip())
    return None if match is None else match.group(1) == "lead"


def project_from_prompt(prompt: str, session_id: str | None = None) -> str | None:
    """Project a load, new, fork or rename command in ``prompt`` is about to
    bind, or None.

    Only an exact name counts. A load needs the project to be active. A new, a
    fork's child and a rename's new name need the name to be free, since an
    existing one makes the command stop. A fork also needs its parent to exist,
    and a rename needs ``session_id`` to be bound already, because the command
    renames the bound project and stops when there is none. Anything else (a
    picker, a fuzzy name, a description) falls back to titling from the
    binding on the next prompt.
    """
    prompt = prompt.strip()
    from missioncache_db import (  # type: ignore[import-not-found]
        MISSIONCACHE_ROOT,
        bound_project_for_session,
        validate_task_name,
    )

    def valid(name: str) -> bool:
        try:
            validate_task_name(name)
        except ValueError:
            return False
        return True

    def exists(name: str, where: tuple[str, ...] = ("active", "completed")) -> bool:
        return any((MISSIONCACHE_ROOT / w / name).is_dir() for w in where)

    if match := _BINDING_COMMAND_RE.match(prompt):
        command, name = match.groups()
        if not valid(name):
            return None
        if command == "load":
            return name if exists(name, ("active",)) else None
        return None if exists(name) else name
    if match := _FORK_COMMAND_RE.match(prompt):
        parent, child = match.groups()
        if valid(parent) and valid(child) and exists(parent) and not exists(child):
            return child
        return None
    if match := _RENAME_COMMAND_RE.match(prompt):
        name = match.group(1)
        if not (session_id and valid(name)) or exists(name):
            return None
        return name if bound_project_for_session(session_id) else None
    return None


def resolve_title(
    session_id: str, prompt_project: str | None = None, prompt_lead: bool | None = None
) -> tuple[str, str] | None:
    """``(title, project_name)`` to apply to ``session_id``, or None for nothing.

    The title is recomputed every prompt and emitted only when it DIFFERS from
    what this hook last applied. That one comparison carries three behaviours:

    * Steady state: same project, same peers -> the computed title equals the
      recorded one -> silent. A manual ``/rename`` therefore survives, because
      nothing is re-asserted while the environment is unchanged.
    * Rebind: ``/missioncache:load other-project`` changes the computation ->
      re-title, in the same prompt when ``prompt_project`` names it.
    * Keep the number: a session holding ``<project>-2`` keeps it while no
      other live session holds it, even after the plain name frees, so its
      address stays the same across a resume. It moves only on a collision.
    * Resume: SessionStart marks the record ``reapply``, because Claude Code
      shows a resumed session under another name while the record still reads
      as applied. The first prompt after the resume sends the title again.

    The narrow cost: a manual ``/rename`` is re-overwritten when the peer set
    changes (a collision appears or a suffix frees up), not only on rebind.
    That trade was accepted because an unaddressable session fails every notify,
    while a clobbered rename costs one repeated ``/rename``.
    """
    from missioncache_db import (  # type: ignore[import-not-found]
        LEAD_SESSION_TITLE,
        bound_project_for_session,
        choose_session_title,
        lead_session_id,
        read_session_title,
    )

    # The lead session (/missioncache:lead) outranks any project binding: its
    # fixed title is the address every working session sends change notices
    # to, so it must never be replaced by a project name. The recorded
    # "project" is the title itself, which keeps the steady-state comparison
    # below meaningful for the lead too.
    applied = read_session_title(session_id) or {}
    is_lead = lead_session_id() == session_id if prompt_lead is None else prompt_lead
    if is_lead:
        if applied.get("title") == LEAD_SESSION_TITLE and not applied.get("reapply"):
            return None
        return LEAD_SESSION_TITLE, LEAD_SESSION_TITLE

    project_name = prompt_project or bound_project_for_session(session_id)

    # Demotion. `missioncache-lead` is a reserved address, not a name this
    # session gets to keep: every working session sends its change notices
    # there, and `attach_lead_session` hands out the bare constant. A session
    # that still displays it after `lead stop` or after another session took
    # the role would keep receiving those notices while the real lead, whose
    # emitted title now collides, is renamed by the harness and cannot be
    # reached at all. So the title has to be surrendered here. An unbound
    # former lead has no project name to fall back on, hence the session-id
    # form: unique, obviously not a project, and never the reserved constant.
    if applied.get("title") == LEAD_SESSION_TITLE:
        released = project_name or f"session-{session_id[:6]}"
        return (
            choose_session_title(project_name, session_id) if project_name else released,
            project_name or released,
        )

    if not project_name:
        return None

    same_project = applied.get("projectName") == project_name
    computed = choose_session_title(
        project_name, session_id, applied.get("title") if same_project else None
    )
    if same_project and applied.get("title") == computed and not applied.get("reapply"):
        return None

    return computed, project_name


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except (json.JSONDecodeError, EOFError):
        return
    if not isinstance(data, dict):
        # Valid JSON that is not an object (`[]`, `"x"`, `null`). Without this
        # the `.get` below raises AttributeError straight across the hook
        # boundary this file promises never to cross.
        return

    # Skip in subagent context - a subagent is not a session anyone addresses,
    # and it would otherwise rename the parent it runs under.
    if data.get("agent_id"):
        return

    session_id = data.get("session_id", "")
    if not session_id or not isinstance(session_id, str):
        return

    _apply_title(data, session_id)
    # Every prompt marks the session as seen in the resume lists. Here, after
    # the title is written, because the row is named after it, and because
    # UserPromptSubmit hooks run in parallel so no other hook sees the title.
    try:
        from missioncache_db import resume_sessions  # type: ignore[import-not-found]

        resume_sessions.hook_record(session_id, data.get("cwd"), data.get("transcript_path"))
    except Exception:
        pass


def _apply_title(data: dict, session_id: str) -> None:
    try:
        from missioncache_db import write_session_title  # type: ignore[import-not-found]

        prompt = data.get("prompt", "")
        if isinstance(prompt, list):
            prompt = " ".join(
                b.get("text", "") for b in prompt if isinstance(b, dict) and b.get("type") == "text"
            )
        if not isinstance(prompt, str):
            prompt = ""

        resolved = resolve_title(
            session_id, project_from_prompt(prompt, session_id), lead_from_prompt(prompt)
        )
        if resolved is None:
            return
        title, project_name = resolved

        write_session_title(session_id, title, project_name)
        # Record before emitting: a title we announced but did not record would
        # be re-picked next prompt, and a second live session would meanwhile
        # see the name as free and collide with it.
        print(
            json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "UserPromptSubmit",
                        "sessionTitle": title,
                    }
                }
            )
        )
    except Exception:
        # Never raise across the hook boundary. A session that keeps its
        # first-prompt title is only unaddressable by name; the caller falls
        # back to asking the user which session to message.
        pass


if __name__ == "__main__":
    main()
