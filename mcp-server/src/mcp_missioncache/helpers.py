"""Shared helper functions used across tool modules."""

import logging
import os
import re
import sqlite3
import threading
import urllib.request
from pathlib import Path

import missioncache_db  # type: ignore[import-not-found]
from missioncache_db import resume_sessions

from . import project_files
from .config import settings
from .db import Task, get_db
from .errors import ValidationError
from .models import TaskDetail, TaskProgress, TaskSummary

logger = logging.getLogger(__name__)


# Session-id charset for binding. Matches active_task._SESSION_ID_RE so any
# session_id accepted there is also bindable here. Bounded length (128) is
# conservative; Claude Code UUIDs are 36 chars, other tools may use slightly
# longer ids. Defends downstream filename interpolation in the per-session
# pointer write against path traversal.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")

# Shared tail for the session_id Field descriptions across the binding
# tools. The tool schema is paid on every session, so the auto-resolve
# clause lives here once instead of being restated ~100 tokens at a time in
# each tool. Compose it after a one-line, tool-specific lead sentence.
SESSION_ID_RESOLVE_HINT = (
    "Auto-resolved from CLAUDE_CODE_SESSION_ID on Claude Code 2.1.154+; "
    "pass explicitly for older or non-Claude clients."
)


def _resolve_session_id(session_id: str | None) -> str | None:
    """Resolve the effective Claude session id for a binding tool.

    Precedence: a non-empty explicit ``session_id`` wins. An empty string
    or ``None`` is treated as "no id provided" and falls back to
    ``CLAUDE_CODE_SESSION_ID``, which Claude Code 2.1.154+ injects into
    every stdio MCP subprocess's environment. (Empty and absent are
    deliberately equivalent here: a caller that fumbles client-side
    resolution and passes "" still binds to the right session instead of
    failing.) The env value is stripped, so a stray trailing newline or
    whitespace-only value normalizes to ``None`` rather than leaking into a
    filename or DB row. The env var is per subprocess and a stdio server is 1:1 with
    the Claude Code session that spawned it, so the fallback always names
    the calling session - safe even for concurrent sessions (each has its
    own subprocess + env).

    Returns ``None`` when neither is available: pre-2.1.154 Claude Code, or
    a non-Claude client (Codex/OpenCode) that doesn't set the var. Callers
    treat ``None`` exactly as a missing session id (skip binding, or raise),
    so behavior for those clients is unchanged. The returned value is NOT
    validated here - downstream ``_bind_session_to_project`` /
    ``active_task.write_pointer`` enforce the session-id charset before it
    reaches a filename or DB row.
    """
    if session_id:
        return session_id
    return (os.environ.get("CLAUDE_CODE_SESSION_ID") or "").strip() or None


def _bind_answer(session_id: str | None, session_bound: bool) -> dict:
    """What a bind tool tells the client about the session it bound.

    ``bound_session_id`` names the session, because a caller may bind one
    that is not its own. ``session_title`` is the title that session should
    carry now, left out when it already carries it. The MissionCache mod
    renames its own session with it when the turn ends, then reports back
    through ``report_session_status``. Without the mod nothing reads these,
    and the session_title hook applies the same title on the next prompt.
    Best-effort: a title is a convenience, never a reason to fail a bind.
    """
    answer: dict = {"session_bound": session_bound}
    if not (session_bound and session_id):
        return answer
    answer["bound_session_id"] = session_id
    try:
        resolved = missioncache_db.resolve_session_title(session_id)
    except Exception:
        logger.debug("session title lookup failed", exc_info=True)
        return answer
    if resolved:
        answer["session_title"] = resolved[0]
    return answer


def _record_applied_title(session_id: str, title: str) -> bool:
    """Record that ``session_id`` now carries ``title``, so peers look it up
    under the name Claude Code shows. Only the title the session should carry
    is recorded: one that is stale by now, or made up, changes nothing, and
    the session_title hook settles it on the next prompt."""
    try:
        resolved = missioncache_db.resolve_session_title(session_id)
        if resolved and resolved[0] == title:
            missioncache_db.write_session_title(session_id, resolved[0], resolved[1])
            return True
    except Exception:
        logger.debug("recording the applied title failed", exc_info=True)
    return False


def _bind_session_to_project(
    session_id: str | None, project_name: str, task_id: int | None = None
) -> bool:
    """Bind a Claude Code session to a project so the statusline picks it up.

    Writes the ``project_state`` row in ``~/.claude/hooks-state.db`` (source
    of truth the statusline reads) and the per-session
    ``~/.claude/hooks/state/projects/<sid>.json`` pointer (read by
    ``find_task_for_cwd``) atomically with task creation. This eliminates
    the "Claude skipped the binding step" failure mode where the slash
    command's client-side bash binding gets bypassed silently.

    This is the EXPLICIT binding path, reached only via user-initiated MCP
    tools (create_missioncache_files / get_task / create_task). The SessionStart
    hook no longer auto-binds: it used to inherit "whatever project last ran
    in this cwd", which silently mis-attributed heartbeats/time to a repo-mate
    task, so that path was removed. A session is now bound only here (explicit)
    or by sitting under ``~/.missioncache/active/<task>/``.

    Direct SQL only - the dashboard may not be running, and degrading
    silently to HTTP would re-introduce the failure mode this binding is
    designed to eliminate. Failures log a stderr breadcrumb but do not
    raise; the binding is best-effort, task creation is the load-bearing
    operation.

    Returns ``True`` on success, ``False`` on validation or IO failure.
    """
    if not session_id or not project_name:
        return False
    if not _SESSION_ID_RE.fullmatch(session_id):
        logger.warning("Skipping session binding: invalid session_id shape")
        return False

    # Resolve missioncache_db symbols via attribute access (not module-level
    # `from missioncache_db import X`) so test fixtures that monkeypatch
    # ``missioncache_db.HOOKS_STATE_DB_PATH`` to a tmp path are honored.
    db_path = missioncache_db.HOOKS_STATE_DB_PATH
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path))
        try:
            missioncache_db.init_hooks_state_db_schema(conn)
            conn.execute(
                "INSERT INTO project_state (session_id, project_name, updated_at) "
                "VALUES (?, ?, datetime('now', 'localtime')) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "project_name = excluded.project_name, "
                "updated_at = datetime('now', 'localtime')",
                (session_id, project_name),
            )
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as e:
        logger.warning(
            f"Failed to bind session to project={project_name!r}: {e}"
        )
        return False

    try:
        # write_session_binding owns the pointer path/format; task_id gives
        # find_task_for_cwd a durable identity immune to name reuse.
        missioncache_db.write_session_binding(
            session_id, project_name, task_id=task_id
        )
    except OSError as e:
        # DB row already written - the per-session pointer is a secondary
        # concern (used by find_task_for_cwd, not by the statusline). Log
        # but report partial success since the statusline binding landed.
        logger.warning(f"Failed to write per-session pointer: {e}")
        return False
    return True


def _get_bound_project(session_id: str | None) -> str | None:
    """The project this session is bound to (its ``project_state`` row), or None.

    Read-side mirror of ``_bind_session_to_project``. Best-effort: a missing
    DB, missing row, or invalid session id all read as "not bound" - callers
    use this to gate optional behavior, never as a hard dependency.
    """
    if not session_id or not _SESSION_ID_RE.fullmatch(session_id):
        return None
    db_path = missioncache_db.HOOKS_STATE_DB_PATH
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT project_name FROM project_state WHERE session_id = ?",
                (session_id,),
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    return row[0] if row and row[0] else None


def live_peer_sessions_for_project(project_name: str) -> list[dict]:
    """Other live Claude Code sessions bound to ``project_name``.

    The response-side half of the cross-session notification contract: every
    MCP tool that rewrites a project's files under a live session returns this
    as ``live_sessions`` so Claude can tell those sessions what changed. It
    lives here because the writers span three modules (tools_docs, tools_pm,
    tools_tasks) - the notification is acted on by Claude reading the tool
    response, which is why the dashboard REST and CLI writers deliberately do
    NOT get it: they have no Claude on the response side.

    Identity comes from ``CLAUDE_CODE_SESSION_ID`` in this MCP subprocess's own
    environment. Do not derive it from the process tree: one ``claude`` process
    hosts many sessions at once, so pid to session is one-to-many and cannot
    identify the caller. The env var is imperfect (a resume can leave the
    subprocess carrying an id the conversation is not using), but a wrong
    exclusion merely costs one spurious ask-the-user, never a wrong write.

    Returns an empty list when the caller's session id cannot be resolved:
    without it the caller cannot be excluded from its own results, and since
    ListAgents never lists the calling session, its row would always fail to
    match and send the caller into the ask-the-user fallback for no reason.

    ``title`` is the name Claude Code shows for the session now, when its
    record says: a resumed or renamed session does not answer to the title
    MissionCache gave it. A process that runs another session now is left out.

    Best-effort throughout: a failure here must not turn a successful write
    into a failed tool call.
    """
    try:
        session_id = _resolve_session_id(None)
        if not session_id or not project_name:
            return []
        peers = []
        for peer in missioncache_db.live_sessions_for_project(
            project_name, exclude_session_id=session_id
        ):
            if resume_sessions.gave_way(peer["session_id"]):
                continue
            shown = resume_sessions.shown_name(peer["session_id"])
            peers.append({**peer, "title": shown[0]} if shown else peer)
        return peers
    except Exception:
        logger.exception("Error resolving live peer sessions")
        return []


def attach_lead_session(response: dict) -> dict:
    """Add ``lead_session`` to a write response when a live lead exists.

    The project-manager half of the notification contract. A session
    designated with /missioncache:start-leading wants to hear about EVERY project's
    writes, not only those of a project it is bound to, so this rides beside
    ``live_sessions`` on every mutating tool and is project-independent. The
    caller is excluded for the same reason peers are: a lead saving its own
    notes has nobody to tell. A lead bound to the written project is already
    in ``live_sessions`` and hears it there, so it is not named twice.
    Best-effort, never fails a successful write.
    """
    try:
        lead = missioncache_db.live_lead_session()
        peers = {p.get("session_id") for p in response.get("live_sessions") or []}
        if (
            lead
            and lead["session_id"] != _resolve_session_id(None)
            and lead["session_id"] not in peers
        ):
            response["lead_session"] = {"title": lead["title"], "since": lead["since"]}
    except Exception:
        logger.exception("Error resolving lead session")
    return response


def project_from_context_file(context_file: str | Path) -> str | None:
    """The project a ``<name>-context.md`` path belongs to, or None.

    The subtask layout's bare ``context.md`` carries no name; those are
    nested under a parent and are not addressed as projects.
    """
    try:
        name = Path(context_file).name
    except (TypeError, ValueError):
        return None
    if not name.endswith("-context.md"):
        return None
    return name[: -len("-context.md")] or None


def live_peer_sessions_for_context_file(context_file: str | Path) -> list[dict]:
    """``live_peer_sessions_for_project`` with the project taken from the filename.

    A write into ANOTHER project's context reports that project's sessions -
    the case the feature exists for. No project name means nobody to notify.
    """
    project = project_from_context_file(context_file)
    return live_peer_sessions_for_project(project) if project else []


def record_tool_events(
    project: str | None, items: list[tuple[str, str, str | None]]
) -> None:
    """Record a write tool's ``(kind, what, section)`` items in the event log.

    Best-effort with the same contract as ``attach_lead_session``: the write
    already succeeded, so a failure here is logged and never surfaces. No
    project (a nameless subtask file) records nothing.
    """
    if not project or not items:
        return
    try:
        from missioncache_db import events

        events.record_events(get_db(), project, items, _resolve_session_id(None))
    except Exception:
        logger.exception("Error recording events for %r", project)


def _notify_dashboard_task_created() -> None:
    """Fire-and-forget POST to the dashboard so it syncs immediately.

    The dashboard polls SQLite every 60 seconds; this shaves that lag
    off the user-visible "created a project, doesn't show up yet" case.
    Silently swallows every failure - the dashboard is optional, may
    not be running, and we never want to fail a tool call over it.
    """
    url = f"{settings.dashboard_url}/api/hooks/task-created"

    def _post() -> None:
        try:
            req = urllib.request.Request(
                url,
                data=b"{}",
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=0.5)
        except Exception:
            pass

    # A daemon thread, so the tool thread does not wait on the dashboard.
    threading.Thread(target=_post, daemon=True).start()


def _resolve_to_git_root(path: str) -> str:
    """Walk parents of ``path`` looking for ``.git``; return the git root.

    Mirrors ``git rev-parse --show-toplevel`` semantics - the first
    ancestor (closest to ``path``) that contains a ``.git`` entry
    (directory or file, the latter for submodules) is the git root.
    Falls back to the resolved input if no ancestor has ``.git``
    before the filesystem root, so non-git project locations stay
    supported.

    Used at the MCP-tool boundary (``create_missioncache_files``,
    ``set_task_repo``) to enforce git-root resolution server-side
    instead of trusting callers to do it. Slash command guidance
    can be skipped silently by the model; tool-level enforcement
    cannot. Callers that legitimately want a sub-package within a
    monorepo to be the project boundary should pass
    ``resolve_git_root=False`` to the tool rather than calling this
    helper directly.

    Symlinks are followed once via ``Path.resolve()`` before the walk
    so a symlink to a subdir of a git repo lands on the real path.
    ``OSError`` mid-walk (permission denied on ``.git`` probing) is
    treated as "no git root found" and returns the resolved input.
    """
    current = Path(path).expanduser().resolve()

    walker = current
    while walker != walker.parent:
        try:
            if (walker / ".git").exists():
                return str(walker)
        except OSError:
            return str(current)
        walker = walker.parent
    return str(current)


def _validate_path(
    path: str, field_name: str = "path", must_be_under: Path | None = None
) -> Path:
    """Validate and resolve a filesystem path.

    Checks for empty strings and null bytes, then resolves the path.
    If must_be_under is provided, verifies the resolved path is contained
    within that directory.

    Raises:
        ValidationError: If path is empty, contains null bytes, or resolves
            outside the required root directory.
    """
    if not path or not path.strip():
        raise ValidationError(f"{field_name} cannot be empty", field=field_name)
    if "\x00" in path:
        raise ValidationError(f"{field_name} contains null bytes", field=field_name)
    resolved = Path(path).resolve()
    if must_be_under is not None:
        root = must_be_under.resolve()
        # is_relative_to, not a string prefix with a hardcoded "/": the
        # separator is "\" on Windows, so the old check rejected every
        # legitimate path there (and a string prefix also treats /a/bc as
        # inside /a/b). This compares path components, so both problems go.
        if resolved != root and not resolved.is_relative_to(root):
            raise ValidationError(
                f"{field_name} must be within {root}", field=field_name
            )
    return resolved


def _task_to_summary(
    task: Task, db=None, time_seconds: int | None = None
) -> TaskSummary:
    """Convert a Task to TaskSummary with time info.

    Args:
        task: Task object to convert.
        db: Database instance (auto-resolved if None).
        time_seconds: Pre-fetched time in seconds. If None, fetches from DB.
    """
    if db is None:
        db = get_db()

    # Get time tracking info (use pre-fetched if available)
    if time_seconds is None:
        time_seconds = db.get_task_time(task.id)
    time_formatted = db.format_duration(time_seconds)

    # Get effective last updated (uses file mtime if more recent)
    effective_last = db.get_effective_last_updated(task)
    last_worked_ago = db.format_time_ago(effective_last)

    # Get repo info if available
    repo_name = None
    repo_path = None
    if task.repo_id:
        repo = db.get_repo(task.repo_id)
        if repo:
            repo_name = repo.short_name
            repo_path = repo.path

    # Check if MissionCache files exist
    has_missioncache_files = False
    if task.full_path:
        task_dir = settings.root / task.full_path
        has_missioncache_files = task_dir.exists() and any(
            (task_dir / f).exists()
            for f in [
                f"{task.name}-context.md",
                f"{task.name}-tasks.md",
                f"{task.name}-plan.md",
                "context.md",
                "tasks.md",
            ]
        )

    return TaskSummary(
        id=task.id,
        name=task.name,
        status=task.status,
        type=task.task_type,
        repo_name=repo_name,
        repo_path=repo_path,
        jira_key=task.jira_key,
        category=task.category,
        tags=task.tags,
        time_total_seconds=time_seconds,
        time_formatted=time_formatted,
        last_worked_on=effective_last,
        last_worked_ago=last_worked_ago,
        has_missioncache_files=has_missioncache_files,
    )


def _task_to_detail(
    task: Task, include_subtasks: bool = True, include_updates: bool = True
) -> TaskDetail:
    """Convert a Task to TaskDetail with full information."""
    db = get_db()

    # Get base summary fields
    summary = _task_to_summary(task, db)

    # Parse progress from MissionCache files
    progress = None
    if task.full_path:
        progress = _parse_task_progress(
            settings.root / task.full_path, task.name
        )

    # Get subtasks if this is a parent task
    subtasks = []
    if include_subtasks:
        hierarchy = db.get_active_tasks_hierarchical(task.repo_id)
        if task.id in hierarchy.get("children", {}):
            for subtask in hierarchy["children"][task.id]:
                subtasks.append(_task_to_summary(subtask, db))

    # Get recent updates for non-coding tasks
    recent_updates = []
    if include_updates and task.task_type == "non-coding":
        recent_updates = db.get_task_updates(task.id, limit=5)

    return TaskDetail(
        **summary.model_dump(by_alias=True),
        full_path=task.full_path,
        parent_id=task.parent_id,
        branch=task.branch,
        pr_url=task.pr_url,
        created_at=task.created_at,
        updated_at=task.updated_at,
        completed_at=task.completed_at,
        progress=progress,
        subtasks=subtasks,
        recent_updates=recent_updates,
    )


def _parse_task_progress(task_dir: Path, task_name: str) -> TaskProgress | None:
    """Parse progress from the tasks.md file."""
    if not task_dir.exists():
        return None

    # Try both naming conventions
    tasks_files = [
        task_dir / f"{task_name}-tasks.md",
        task_dir / "tasks.md",
    ]

    for tasks_file in tasks_files:
        if tasks_file.exists():
            try:
                content = tasks_file.read_text(encoding="utf-8")
                return project_files.parse_task_progress(content)
            except Exception as e:
                logger.warning(f"Failed to parse {tasks_file}: {e}")
                continue

    return None
