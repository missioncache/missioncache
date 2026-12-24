"""MissionCache file operation MCP tools - create, get, update MissionCache files."""

import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Annotated

from pydantic import Field

import missioncache_db
from missioncache_db import CATEGORIES, context_health

from . import active_task, project_files
from .app import mcp
from .config import settings
from .db import get_db
from .errors import (
    MissionCacheError,
    MissionCacheFileNotFoundError,
    TaskNotFoundError,
    ValidationError,
)
from .helpers import (
    attach_lead_session,
    SESSION_ID_RESOLVE_HINT,
    _bind_session_to_project,
    _bind_answer,
    _get_bound_project,
    _notify_dashboard_task_created,
    _resolve_session_id,
    _resolve_to_git_root,
    _validate_path,
    live_peer_sessions_for_context_file,
    live_peer_sessions_for_project,
    project_from_context_file,
    record_tool_events,
)

logger = logging.getLogger(__name__)

# A related-project name becomes a `[[wikilink]]` on a header line that the
# digest parses. Same shape as context_health._FORK_NAME_RE, which carries the
# comment calling it a load-bearing security control: no slashes, leading
# alphanumeric. Enforced here because the header region is where a planted
# `Hub:` or `**Fork of:**` line would decide which file the resume flow reads.
_RELATED_PROJECT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _validate_imported_event(imported_event: dict) -> None:
    """Reject an imported event that would forge markdown structure.

    Rejecting rather than dropping: the writer ignores a malformed event, and a
    silent drop would still be reported in ``sections_updated`` - a success
    claiming a section that was never written. Same never-silently-drop contract
    as ``waiting_on_unmatched``.

    ``heading`` is interpolated into a ``## `` line, so a newline in it forges
    additional sections; the forged one lands above the real ``## Waiting on``
    and wins ``_section_span``, hiding the project's real blockers table from the
    digest and from every later waiting-on write. ``body`` is legitimately
    free-form markdown and is normalized rather than rejected (see
    ``context_health.demote_headings``).
    """
    heading = (imported_event.get("heading") or "").strip()
    body = (imported_event.get("body") or "").strip()
    if not heading or not body:
        raise ValidationError(
            "imported_event needs a non-empty 'heading' and 'body'",
            field="imported_event",
        )
    if "\n" in heading or "\r" in heading:
        raise ValidationError(
            "imported_event 'heading' must be a single line; it becomes a "
            "'## ' heading and a newline would forge extra sections",
            field="imported_event.heading",
        )

    related = (imported_event.get("related_project") or "").strip()
    if related and not _RELATED_PROJECT_RE.fullmatch(related):
        raise ValidationError(
            "imported_event 'related_project' must be a bare project name "
            "(letters, digits, dot, underscore, hyphen; no slashes or newlines)",
            field="imported_event.related_project",
        )


@mcp.tool()
def create_missioncache_files(
    repo_path: Annotated[str, Field(description="Repository path")],
    project_name: Annotated[str, Field(description="Project name (kebab-case)")],
    description: Annotated[
        str, Field(description="Short description (max 12 words)")
    ] = "TBD",
    jira_key: Annotated[str | None, Field(description="JIRA ticket ID")] = None,
    branch: Annotated[str | None, Field(description="Git branch name")] = None,
    category: Annotated[
        str | None,
        Field(
            description="Project category, derived from the project "
            "description at creation time. One of: " + ", ".join(CATEGORIES)
            + ", or an existing custom category"
        ),
    ] = None,
    tasks: Annotated[
        list[str] | None, Field(description="List of task descriptions")
    ] = None,
    plan: Annotated[
        dict | None, Field(description="Plan content: {summary, goals, approach, etc.}")
    ] = None,
    force: Annotated[
        bool,
        Field(
            description="Overwrite existing MissionCache files. Default False raises "
            "ALREADY_EXISTS to prevent silent data loss."
        ),
    ] = False,
    resolve_git_root: Annotated[
        bool,
        Field(
            description="Walk parents of repo_path to the containing git root "
            "before registering. Default True so any cwd inside a repo lands "
            "at the same registered path. Pass False when a sub-package within "
            "a monorepo is the actual project boundary."
        ),
    ] = True,
    session_id: Annotated[
        str | None,
        Field(
            description="Claude Code session ID; binds this session to the new "
            "project so the statusline shows it. " + SESSION_ID_RESOLVE_HINT
        ),
    ] = None,
    fork_of: Annotated[
        str | None,
        Field(
            description="Parent project name to fork from. Writes a "
            "'**Fork of:**' header into the new context file; the parent's "
            "context file becomes this project's shared knowledge layer. "
            "The parent should already exist (active or completed)."
        ),
    ] = None,
) -> dict:
    """
    Create MissionCache files for a new task.

    Creates files under ~/.missioncache/active/<task-name>/.
    The repo_path is used to register the repository in the DB. By default,
    repo_path is resolved to its containing git root before registration so
    /missioncache:new captures the same path regardless of which subdirectory the
    user invoked it from. Pass resolve_git_root=False to opt out (e.g., when
    each sub-package in a monorepo is its own MissionCache project).

    When ``session_id`` is provided, also writes the project_state row +
    per-session pointer that the statusline reads, atomically with task
    creation. Eliminates the prior failure mode where a separate
    client-side bash binding step could be silently skipped, leaving the
    statusline blank until /missioncache:load was re-run.

    Returns ALREADY_EXISTS error if any of plan/context/tasks already exist
    for this name. Pass force=True to overwrite (destructive - the caller is
    expected to have confirmed with the user).

    Returns paths to all created files plus a ``session_bound`` flag
    indicating whether the statusline binding was written.
    """
    db = get_db()

    try:
        if (
            category is not None
            and category not in CATEGORIES
            and category not in db.custom_category_names()
        ):
            return {
                "error": True,
                "code": "VALIDATION_ERROR",
                "message": f"category must be one of: {', '.join(CATEGORIES)}, "
                "or an existing custom category",
            }

        # Validate the raw input first; otherwise an empty string passed
        # with resolve_git_root=True would silently resolve to the MCP
        # server's cwd via Path("").resolve() and bypass the empty-string
        # / null-byte guards in _validate_path.
        _validate_path(repo_path, "repo_path")
        registered_repo_path = (
            _resolve_to_git_root(repo_path) if resolve_git_root else repo_path
        )

        # Ensure repo is registered
        repo = db.get_repo_by_path(registered_repo_path)
        if not repo:
            repo_id = db.add_repo(registered_repo_path)
        else:
            repo_id = repo.id

        # force=True can rewrite a project that already exists, and a new one
        # can take the name of a completed one, so new means a new id.
        with db.connection() as conn:
            known = {r[0] for r in conn.execute("SELECT id FROM tasks WHERE name = ?", (project_name,))}

        # Create the files under MISSIONCACHE_ROOT
        files = project_files.create_missioncache_files(
            task_name=project_name,
            description=description,
            jira_key=jira_key,
            branch=branch,
            tasks=tasks,
            plan_content=plan,
            force=force,
            fork_of=fork_of,
        )

        # Scan to register task in database. For forks, the scan's reconcile
        # pass also resolves the freshly written "**Fork of:**" header into
        # tasks.parent_id - no separate linking step needed.
        db.scan_all_repos()

        # Find the created task by its known full_path (avoids name-only ambiguity)
        task = db.find_task_by_full_path(f"active/{project_name}")
        if not task:
            task = db.get_task_by_name(project_name)
        if task and task.repo_id != repo_id:
            db.update_task_repo(task.id, repo_id)

        # This creation path registers the task via scan_all_repos (not
        # create_task), so the category is set on the scanned row after
        # the fact. By this point files and the DB row already exist, so a
        # failure here must NOT fail the whole call - the client would retry
        # into ALREADY_EXISTS. Degrade to uncategorized (recoverable via
        # set-category) and log.
        if task and category is not None:
            try:
                task = db.set_task_category(task.id, category)
            except Exception:
                logger.warning(
                    "Project %s created but category %r could not be set; "
                    "it is uncategorized until set via set-category",
                    project_name,
                    category,
                    exc_info=True,
                )

        _notify_dashboard_task_created()
        # The description and first tasks, because the lead session judges from
        # this row what the other projects already know about the new one.
        if task and task.id not in known:
            titles = [str(t.get("title") or "") if isinstance(t, dict) else str(t) for t in tasks or []]
            titles = [t for t in titles if t][:5]
            first = f". First tasks: {'; '.join(titles)}" if titles else ""
            record_tool_events(project_name, [("created", f"Project created: {description}{first}", None)])

        # Bind the current session to the new project so the statusline
        # picks it up immediately, atomically with task creation. None or
        # an invalid session_id silently no-ops; the user can recover by
        # running /missioncache:load. Falls back to the CLAUDE_CODE_SESSION_ID env
        # var so the binding works without the caller resolving the id.
        session_id = _resolve_session_id(session_id)
        session_bound = _bind_session_to_project(
            session_id, project_name, task_id=task.id if task else None
        )

        result = {
            "success": True,
            "task_id": task.id if task else None,
            "task_name": project_name,
            # Echo what was actually STORED: None when the scan found no row
            # (nothing was persisted) or when the category set degraded.
            "category": task.category if task else None,
            "files": files.model_dump(),
            "repo_path": registered_repo_path,
            **_bind_answer(session_id, session_bound),
        }
        if fork_of is not None:
            # Linked means linked to the REQUESTED parent - a non-null
            # parent_id alone could be a stale link preserved by the scan
            # reconcile (e.g. force re-create pointing at an unresolvable
            # new parent while the old link survives).
            linked = False
            if task and task.parent_id is not None:
                try:
                    parent_task = db.get_task(task.parent_id)
                    linked = bool(parent_task and parent_task.name == fork_of)
                except Exception:
                    # A db error here means we can't verify the link, NOT that
                    # it is unlinked - log so a real db problem isn't hidden
                    # behind the benign-sounding "self-heals on next scan".
                    logger.warning(
                        "Fork link verification for %r -> %r failed; reporting "
                        "unlinked, but parent_id may be set",
                        project_name,
                        fork_of,
                        exc_info=True,
                    )
                    linked = False
            result["fork_of"] = fork_of
            result["fork_linked"] = linked
            if not linked:
                result["fork_warning"] = (
                    f"'**Fork of:** {fork_of}' was written to the context header, "
                    "but the database link does not (yet) point at that parent. "
                    "The link self-heals on the next scan once the parent "
                    "resolves unambiguously."
                )
        return attach_lead_session(result)

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error creating MissionCache files")
        return {"error": True, "message": str(e)}


@mcp.tool()
def get_missioncache_files(
    task_id: Annotated[int | None, Field(description="Task ID")] = None,
    project_name: Annotated[str | None, Field(description="Project name")] = None,
) -> dict:
    """
    Get paths to MissionCache files for a task.

    Returns existing file paths (plan.md, context.md, tasks.md, prompts/).
    Files are resolved under ~/.missioncache/.
    """
    db = get_db()

    try:
        task = None

        if task_id:
            task = db.get_task(task_id)
            if not task:
                raise TaskNotFoundError(task_id)
        elif project_name:
            task = db.get_task_by_name(project_name)

        if not task and not project_name:
            return {
                "error": True,
                "code": "VALIDATION_ERROR",
                "message": "Provide task_id or project_name",
            }

        name = task.name if task else project_name
        # Pass full_path only for subtasks (nested under parent directories).
        # For top-level tasks, full_path can be stale because complete_task
        # moves the directory to completed/<name> without updating the column.
        # Letting get_missioncache_files do its standard active+completed search
        # avoids returning null files for archived projects.
        full_path = (
            task.full_path if (task and task.parent_id is not None) else None
        )
        files = project_files.get_missioncache_files(name, full_path=full_path)

        return {
            "task_id": task.id if task else None,
            "task_name": name,
            "files": files.model_dump(),
        }

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error getting MissionCache files")
        return {"error": True, "message": str(e)}


@mcp.tool()
def update_context_file(
    context_file: Annotated[str, Field(description="Path to context.md file")],
    next_steps: Annotated[
        list[str] | None,
        Field(
            description=(
                "The WHOLE new Next Steps list. Replaces the section. If it "
                "leaves out a step that exists today, the call is refused "
                "and writes nothing, unless drop_ok is true. To add steps, "
                "use next_steps_add."
            )
        ),
    ] = None,
    next_steps_add: Annotated[
        list[str] | None,
        Field(
            description=(
                "Steps to append to the existing Next Steps, keeping every "
                "step already there."
            )
        ),
    ] = None,
    drop_ok: Annotated[
        bool,
        Field(
            description=(
                "Set true when next_steps deliberately leaves out existing "
                "steps (done or no longer wanted). The response lists them "
                "in next_steps_dropped."
            )
        ),
    ] = False,
    recent_changes: Annotated[
        list[str] | None, Field(description="Recent changes to add")
    ] = None,
    key_decisions: Annotated[
        list[str] | None, Field(description="Key decisions to add")
    ] = None,
    gotchas: Annotated[list[str] | None, Field(description="Gotchas to add")] = None,
    key_files: Annotated[
        dict[str, str] | None,
        Field(description="Key files to add: {path: description}"),
    ] = None,
    waiting_on_add: Annotated[
        list[dict[str, str]] | None,
        Field(
            description=(
                "Waiting-on rows to append, each "
                '{"what": ..., "who": ..., "since": "YYYY-MM-DD", "gates": ...}. '
                "'since' defaults to today. Creates the '## Waiting on' "
                "section before Next Steps if the file does not have one yet."
            )
        ),
    ] = None,
    waiting_on_resolve: Annotated[
        list[dict[str, str]] | None,
        Field(
            description=(
                'Waiting-on rows to resolve, each {"match": <substring of the '
                'What cell>, "outcome": <what happened>, "kind": <how it '
                'ended>}. The first matching row is removed and the outcome '
                "is recorded in today's Recent Changes subsection. 'kind' is "
                "'resolved' (default, the reply came), 'moved' (it belongs to "
                "another project now) or 'dropped' (nobody is chasing it any "
                "more) - pick the true one, since 'resolved' on a row that "
                "moved records an answer that never arrived. Entries matching "
                "no row are returned in 'waiting_on_unmatched' - check it, "
                "never assume a resolve landed."
            )
        ),
    ] = None,
    sections_remove: Annotated[
        list[str] | None,
        Field(
            description=(
                "Whole '## ' sections to delete, by their EXACT heading text "
                "as get_context_digest's section_index reports it (including "
                "any date suffix). Use when a section's subject moved to "
                "another project or is dead. The core sections (Description, "
                "Gotchas, Waiting on, Next Steps, Recent Changes) and the "
                "database-rendered ones (Action Items, Stakeholders, Tickets) "
                "are refused. Names matching nothing come back in "
                "'sections_unmatched'."
            )
        ),
    ] = None,
    bullets_remove: Annotated[
        list[dict[str, str | bool]] | None,
        Field(
            description=(
                'Single items to delete, each {"section": <section name>, '
                '"match": <substring of the item>}. Removes the first list '
                "item or table row in that section containing 'match', with "
                "its continuation lines - use it to drop one Gotcha, one Key "
                "Architectural Decision or one Key Files row. Table header "
                "rows are never matched. Recent Changes (prepend-only "
                "history), Waiting on (use waiting_on_resolve) and the "
                "database-rendered sections are refused. Add "
                '"archive": true to move the item to <name>-archive.md next '
                "to the context file instead of dropping it - for old "
                "Gotchas that may still be worth grepping. Entries matching "
                "nothing come back in 'bullets_unmatched'."
            )
        ),
    ] = None,
    imported_event: Annotated[
        dict[str, str] | None,
        Field(
            description=(
                "A cross-project event that changes THIS project's reality, as "
                '{"heading": ..., "body": ..., "related_project": ..., '
                '"related_note": ...}. Writes a self-contained "## <heading>" '
                "section above Waiting on and records the link on the "
                "'**Related projects:**' header line. The heading gets today's "
                "date appended when it does not already carry one. Use this "
                "instead of editing another project's context file by hand - "
                "only this path takes the file lock."
            )
        ),
    ] = None,
    hub: Annotated[
        str | None,
        Field(
            description=(
                "Vault hub note name (bare, e.g. 'api-release-check'). "
                "Writes or replaces the 'Hub: [[name]]' header line that "
                "/missioncache:load follows to the Obsidian hub, in the "
                "canonical header position (after Fork of / Due / Last "
                "Updated). One hub per project: a different name replaces "
                "the line. Rejected when it carries slashes or brackets."
            )
        ),
    ] = None,
) -> dict:
    """
    Update a context.md file atomically.

    Updates timestamp and specified sections. Much faster than multiple
    Read/Edit calls. Maintains the '## Waiting on' table via waiting_on_add /
    waiting_on_resolve, removes stale content via sections_remove /
    bullets_remove, writes cross-project events via imported_event, and
    enforces the Recent Changes cap (overflow rolls into the per-project
    journal file automatically).

    Removals run before additions, so one call can replace a section.
    Every free-form string you pass is sanitized first: a pasted block
    carrying its own '## ' headings cannot end a section early.

    When other live Claude Code sessions are bound to the project that owns
    this file, they are returned in 'live_sessions' - tell them what changed
    with SendMessage, per the cross-session notifications rule.
    """
    try:
        _validate_path(context_file, "context_file", must_be_under=settings.root)
        # A call carrying no change would still report success and stamp
        # Last Updated, which reads as a write that never happened.
        changes = {
            "next_steps": next_steps, "next_steps_add": next_steps_add,
            "recent_changes": recent_changes,
            "key_decisions": key_decisions, "gotchas": gotchas,
            "key_files": key_files, "waiting_on_add": waiting_on_add,
            "waiting_on_resolve": waiting_on_resolve,
            "sections_remove": sections_remove, "bullets_remove": bullets_remove,
            "imported_event": imported_event, "hub": hub,
        }
        if all(v is None for v in changes.values()):
            raise ValidationError(
                "nothing to update: pass at least one of " + ", ".join(changes),
                field="context_file",
            )
        if imported_event:
            _validate_imported_event(imported_event)
        if hub is not None and not _RELATED_PROJECT_RE.fullmatch(hub.strip()):
            raise ValidationError(
                "hub must be a bare note name (letters, digits, dot, underscore, "
                "hyphen; no slashes, brackets or newlines)",
                field="hub",
            )
        result = project_files.update_context_file(
            context_file=context_file,
            next_steps=next_steps,
            next_steps_add=next_steps_add,
            drop_ok=drop_ok,
            recent_changes=recent_changes,
            key_decisions=key_decisions,
            gotchas=gotchas,
            key_files=key_files,
            waiting_on_add=waiting_on_add,
            waiting_on_resolve=waiting_on_resolve,
            imported_event=imported_event,
            sections_remove=sections_remove,
            bullets_remove=bullets_remove,
            hub=hub,
        )

        response = {
            "success": True,
            "file": context_file,
            "timestamp": project_files.get_timestamp(),
            "sections_updated": [
                s
                for s, v in [
                    ("next_steps", next_steps or next_steps_add),
                    ("recent_changes", recent_changes),
                    ("key_decisions", key_decisions),
                    ("gotchas", gotchas),
                    ("key_files", key_files),
                    ("hub", hub),
                    ("waiting_on", waiting_on_add or waiting_on_resolve),
                    # Only when it actually landed - a repeated event is a
                    # no-op, and claiming it here would report a section this
                    # call did not write.
                    (
                        "imported_event",
                        imported_event and result["imported_event_applied"],
                    ),
                    # Only when something actually left the file - naming a
                    # section that matched nothing is not a section written.
                    ("sections_remove", result["sections_removed"]),
                    ("bullets_remove", result["bullets_removed"]),
                ]
                if v
            ],
            "waiting_on_unmatched": result["waiting_on_unmatched"],
            "journal_rolled_over": result["journal_rolled_over"],
            "sections_removed": result["sections_removed"],
            "sections_unmatched": result["sections_unmatched"],
            "bullets_removed": result["bullets_removed"],
            "bullets_unmatched": result["bullets_unmatched"],
            "next_steps_dropped": result["next_steps_dropped"],
            "archived": result["archived"],
            "archive_file": result["archive_file"],
        }
        if imported_event and not result["imported_event_applied"]:
            response["imported_event_duplicate"] = True

        record_tool_events(
            project_from_context_file(context_file),
            _context_write_events(
                recent_changes, waiting_on_add, result["waiting_on_resolved"],
                imported_event if result["imported_event_applied"] else None,
            ),
        )
        peers = live_peer_sessions_for_context_file(context_file)
        if peers:
            response["live_sessions"] = peers
        return attach_lead_session(response)

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error updating context file")
        return {"error": True, "message": str(e)}


def _context_write_events(
    recent_changes: list[str] | None,
    waiting_on_add: list[dict] | None,
    waiting_on_resolved: list[str],
    imported_event: dict | None,
) -> list[tuple[str, str, str | None]]:
    """One event per item an ``update_context_file`` call changed.

    Resolutions come from the notes the write produced for the rows it
    actually removed, never from the caller's match strings: a match that hit
    nothing, or a second match for a row already gone, changed nothing."""
    items: list[tuple[str, str, str | None]] = [
        ("recent_change", line, "Recent Changes") for line in recent_changes or []
    ]
    for row in waiting_on_add or []:
        who = (row.get("who") or "").strip()
        what = (row.get("what") or "").strip()
        items.append(("waiting_added", f"{what} ({who})" if who else what, "Waiting on"))
    items.extend(("waiting_resolved", note, "Waiting on") for note in waiting_on_resolved)
    if imported_event:
        heading = (imported_event.get("heading") or "").strip()
        items.append(("recent_change", heading, heading or None))
    return items


def _stamp_shared_seen_for_fork_reader(
    parent_name: str,
    parent_ctx_path: str,
    parent_mtime: float,
    session_id: str | None = None,
) -> bool:
    """Restamp the calling session's shared-seen marker when it is a fork of
    ``parent_name`` - reading the parent's digest IS consuming the shared
    layer, so the statusline's "parent updated" indicator clears immediately
    instead of waiting for the next /missioncache:load. When this stamp fires,
    the digest response carries ``shared_seen_stamped: true``. This is the
    only stamp: /missioncache:load and /missioncache:save rely on it rather
    than writing the marker themselves. Best-effort on every branch: no session id, no binding,
    non-fork caller, or an IO failure all mean "no stamp", never an error."""
    session_id = _resolve_session_id(session_id)
    if not session_id:
        return False
    bound = _get_bound_project(session_id)
    if not bound or bound == parent_name:
        return False
    try:
        bfiles = project_files.get_missioncache_files(bound)
        if not bfiles.context_file:
            return False
        # 8KB head read: the "**Fork of:**" header lives in the header region
        # (before the first "##") by the context-file convention, and the
        # statusline reads the same 8KB head (statusline.get_project_info) -
        # this size IS the de-facto contract for fork-header placement.
        with open(bfiles.context_file, "r", encoding="utf-8", errors="strict") as fh:
            head = fh.read(8192)
    except (OSError, MissionCacheError, ValueError):
        # UnicodeDecodeError is a ValueError subclass - covered.
        return False
    if context_health.parse_fork_parent(head) != parent_name:
        return False
    marker_dir = Path.home() / ".claude" / "hooks" / "state" / "shared-seen"
    try:
        marker_dir.mkdir(parents=True, exist_ok=True)
        missioncache_db.atomic_write_json(
            marker_dir / f"{session_id}.json",
            {
                "parent": parent_name,
                "parent_context_path": parent_ctx_path,
                "seen_mtime": parent_mtime,
                "seen_at": datetime.now().astimezone().isoformat(),
            },
        )
    except OSError:
        logger.warning(
            "shared-seen stamp for parent %r failed", parent_name, exc_info=True
        )
        return False
    return True


def _catchup_waiting(project_name: str, session_id: str | None) -> dict | None:
    """The lead broadcasts a catch-up would show this project and it has not
    seen, or None when there are none or the project has no database row.

    Family changes are left out: a fork's resume already shows its parent's
    newest changes, and they include the project's own saves. A broadcast
    that reached ``session_id`` live is not counted, one that reached only
    another session of the project is. Read-only.
    Raises on a database error, for the caller to report.
    """
    from missioncache_db import broadcasts

    db = get_db()
    task = db.get_task_by_name(project_name)
    if task is None:
        return None
    unseen = broadcasts.unseen_broadcasts(db, task, session_id)
    return {"broadcasts": unseen["count"], "since": unseen["since"]} if unseen["count"] else None


@mcp.tool()
def get_context_digest(
    project_name: Annotated[str, Field(description="Project name")],
    seen_mtime: Annotated[
        float | None,
        Field(
            description="For forks: the parent-context mtime this session last "
            "saw (from its shared-seen marker). When passed, parent_digest."
            "changed_since_seen reports whether a parallel session updated the "
            "shared layer since."
        ),
    ] = None,
    session_id: Annotated[
        str | None,
        Field(
            description="Claude session id; lets a fork session's direct read "
            "of its parent's digest restamp the shared-seen marker. "
            + SESSION_ID_RESOLVE_HINT
        ),
    ] = None,
) -> dict:
    """
    Resume digest of a project's context file - read this INSTEAD of the
    full file on /missioncache:load.

    Parses server-side (no file-size limit; works on context files past the
    256KB Read-tool cap) and returns the resume-critical slices: Last
    Updated, Hub / Related-projects header lines, the Waiting on section
    verbatim, Next Steps verbatim, the newest 3 Recent Changes subsections,
    a section index (name + line number) for targeted follow-up reads, the
    file size, and per-project health warnings.

    Also carries the PM layer (DB-side, best-effort): ``due_date`` (the
    project's target date or null) and ``action_items_open`` (open action
    items with an ``overdue`` flag each), with PM health warnings (overdue
    items, due-soon project) merged into ``health_warnings``. ``catchup_waiting``
    counts the lead broadcasts get_catchup would show that did not already
    arrive live in this session ({broadcasts, since}), or is null when none wait. A
    failed count adds a health warning. When the DB
    is unavailable these degrade to null/empty - a resume never fails on
    them.

    For a FORK (context header carries "**Fork of:** <parent>"), also returns
    a ``parent_digest`` block: the parent's name, context file path, Last
    Updated, current mtime, and - when ``seen_mtime`` is passed -
    ``changed_since_seen``. The parent resolves from active/ or completed/,
    so a completed parent's shared layer stays reachable. Best-effort: an
    unresolvable parent yields ``parent_digest: null``, never an error.
    """
    try:
        # Fail fast on junk names and close the pre-validation existence
        # probe: get_missioncache_files joins the name onto settings.root and
        # calls .exists() before _validate_path runs.
        project_files.validate_task_name(project_name)
        files = project_files.get_missioncache_files(project_name)
        if not files.context_file:
            raise MissionCacheFileNotFoundError(
                f"context file for project '{project_name}'"
            )
        _validate_path(files.context_file, "context_file", must_be_under=settings.root)
        path = Path(files.context_file)
        # Couple the mtime to the bytes actually read (same dance as the
        # parent branch below) - the shared-seen stamp must baseline exactly
        # the snapshot the caller consumed, never a racing writer's newer one.
        own_mtime = path.stat().st_mtime
        content = path.read_text(encoding="utf-8")
        if path.stat().st_mtime != own_mtime:
            own_mtime = path.stat().st_mtime
            content = path.read_text(encoding="utf-8")
        digest = context_health.build_digest(content, path)

        # PM layer extras (DB-side, best-effort). Inline import + broad
        # except by design: an older missioncache-db or an unreachable DB
        # degrades the digest to file-only rather than failing the resume.
        digest["due_date"] = None
        digest["action_items_open"] = []
        try:
            from missioncache_db import pm_items

            db = get_db()
            task = db.get_task_by_name(project_name)
            if task is not None:
                digest["due_date"] = getattr(task, "due_date", None)
                digest["action_items_open"] = [
                    {
                        "id": item.id,
                        "label": item.label,
                        "what": item.what,
                        "requested_by": item.requested_by,
                        "assignee": item.assignee,
                        "due_date": item.due_date,
                        "overdue": item.is_overdue(),
                        "source": item.source,
                    }
                    for item in pm_items.list_action_items(
                        db, task_id=task.id, status="open", project_statuses=()
                    )
                ]
                digest["health_warnings"] = digest["health_warnings"] + (
                    pm_items.pm_health_warnings(db, task.id)
                )
        except Exception:
            logger.warning(
                "PM digest extras unavailable for %r; digest is file-only",
                project_name,
                exc_info=True,
            )

        digest["catchup_waiting"] = None
        try:
            digest["catchup_waiting"] = _catchup_waiting(project_name, _resolve_session_id(session_id))
        except Exception:
            logger.warning("catch-up count unavailable for %r", project_name, exc_info=True)
            digest["health_warnings"] = digest["health_warnings"] + [
                "could not count the lead broadcasts this project has not seen"
            ]

        parent_digest = None
        # is_fork lets the caller tell "not a fork" (parent_digest null, no
        # error) from "fork whose parent read failed" (parent_digest null,
        # fork_parent_error set) - the latter must still show the fork banner
        # and prompt a manual re-read, not silently downgrade to a plain resume.
        fork_name = context_health.parse_fork_parent(content)
        is_fork = bool(fork_name and fork_name != project_name)
        # Any project can be a shared layer, a fork included: in a chain
        # A <- B <- C, a C session reading B's digest is consuming its parent.
        # The stamp itself decides, from the caller's own "**Fork of:**" line.
        shared_seen_stamped = _stamp_shared_seen_for_fork_reader(
            project_name, files.context_file, own_mtime, session_id
        )
        fork_parent_error = None
        if is_fork:
            try:
                pfiles = project_files.get_missioncache_files(fork_name)
                if pfiles.context_file:
                    _validate_path(
                        pfiles.context_file, "context_file", must_be_under=settings.root
                    )
                    ppath = Path(pfiles.context_file)
                    # Couple the reported mtime to the bytes actually read:
                    # stat, read, stat again; if an atomic writer replaced the
                    # file mid-read, re-read once so mtime and digest describe
                    # the same snapshot. (A content hash is the v2 contract.)
                    pmtime = ppath.stat().st_mtime
                    pcontent = ppath.read_text(encoding="utf-8")
                    if ppath.stat().st_mtime != pmtime:
                        pmtime = ppath.stat().st_mtime
                        pcontent = ppath.read_text(encoding="utf-8")
                    pdigest = context_health.build_digest(pcontent, ppath)
                    parent_digest = {
                        "name": fork_name,
                        "context_file": pfiles.context_file,
                        "last_updated": pdigest["last_updated"],
                        "context_mtime": pmtime,
                        "changed_since_seen": (
                            pmtime > seen_mtime
                            if seen_mtime is not None
                            else None
                        ),
                    }
                else:
                    fork_parent_error = f"parent project '{fork_name}' has no context file"
            # Narrow: a read/validation failure means "couldn't read the
            # parent", but a programming error (AttributeError/KeyError) or a
            # path-escape rejection should not be relabeled "didn't resolve".
            except (OSError, MissionCacheError, ValueError) as e:
                fork_parent_error = f"could not read parent '{fork_name}': {e}"
                logger.warning(
                    "Fork parent %r of %r did not resolve; parent_digest omitted",
                    fork_name,
                    project_name,
                    exc_info=True,
                )
        return {
            "success": True,
            "file": files.context_file,
            **digest,
            "is_fork": is_fork,
            "parent_digest": parent_digest,
            "fork_parent_error": fork_parent_error,
            # True when this read auto-restamped the calling fork session's
            # shared-seen marker (the caller is a fork of project_name).
            "shared_seen_stamped": shared_seen_stamped,
        }

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error building context digest")
        return {"error": True, "message": str(e)}


@mcp.tool()
def update_tasks_file(
    tasks_file: Annotated[str, Field(description="Path to tasks.md file")],
    completed_tasks: Annotated[
        list[str] | None,
        Field(
            description=(
                "Tasks to mark as [x]. Lead each entry with the checklist "
                "number for a reliable match (e.g. '7' or '7. Implement X'); "
                "trailing prose is ignored. Entries matching no item come "
                "back in the 'unmatched' field."
            )
        ),
    ] = None,
    new_tasks: Annotated[
        list[str] | None, Field(description="New tasks to add")
    ] = None,
    remaining_summary: Annotated[
        str | None, Field(description="New Remaining summary (max 15 words)")
    ] = None,
    notes: Annotated[list[str] | None, Field(description="Notes to add")] = None,
    tasks_remove: Annotated[
        list[dict[str, str]] | None,
        Field(
            description=(
                'Tasks to REMOVE, each {"match": <number or substring>, '
                '"reason": <why>}. Use this for a task that is superseded or '
                "that moved to another project - marking it [x] would claim "
                "work that never happened, and leaving it lets it skew the "
                "progress counter forever. The line leaves the checklist and "
                "a struck-through record with the reason lands under "
                "'## Removed', so the history survives. 'reason' is required. "
                "A task with children is refused; remove them first. A "
                "substring can also match an unnumbered checklist line, such "
                "as a template's '- [ ] Tests pass'. Entries matching no item "
                "come back in 'remove_unmatched'."
            )
        ),
    ] = None,
) -> dict:
    """
    Update a tasks.md file.

    Marks tasks as completed, adds new tasks, removes superseded or moved
    tasks, updates Remaining summary. Returns progress info.
    """
    try:
        _validate_path(tasks_file, "tasks_file", must_be_under=settings.root)
        result = project_files.update_tasks_file(
            tasks_file=tasks_file,
            completed_tasks=completed_tasks,
            new_tasks=new_tasks,
            remaining_summary=remaining_summary,
            notes=notes,
            tasks_remove=tasks_remove,
        )

        # Auto-clear active-task pointers for any items just transitioned
        # to [x], and for any just REMOVED - a pointer at a task that no
        # longer exists is worse than one at a finished task, since the
        # statusline would render a Task: line nothing in the file backs.
        # Without this, the statusline keeps rendering Task: <foo>
        # after the user (or Claude via update_tasks_file) finished it.
        # Project name is the prefix of <name>-tasks.md; legacy unprefixed
        # tasks.md files yield None and skip the sweep (the parent-dir-name
        # fallback would be unsafe for renamed projects).
        completed_numbers = (result.get("completed_numbers") or []) + (
            result.get("removed_numbers") or []
        )
        tasks_path_name = Path(tasks_file).name
        project_name = (
            tasks_path_name[: -len("-tasks.md")]
            if tasks_path_name.endswith("-tasks.md")
            and tasks_path_name != "-tasks.md"
            else None
        )
        cleared_sessions: list[str] = []
        if project_name and completed_numbers:
            cleared_sessions = active_task.remove_task_numbers_everywhere(
                project_name, completed_numbers
            )

        response = {
            "success": True,
            **result,
            "active_pointers_cleared_for_sessions": cleared_sessions,
        }
        # Same notification contract as update_context_file: the tasks file is
        # project state a live peer session works from (the rules put both
        # files in one parallel-session hazard class), so its writers get told
        # who to notify. Legacy unprefixed tasks.md yields project_name None
        # and skips, like the bare context.md case.
        if project_name:
            record_tool_events(
                project_name,
                [("task_done", text, None) for text in result.get("completed_texts") or []],
            )
            peers = live_peer_sessions_for_project(project_name)
            if peers:
                response["live_sessions"] = peers
        return attach_lead_session(response)

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error updating tasks file")
        return {"error": True, "message": str(e)}


@mcp.tool()
def get_missioncache_progress(
    task_id: Annotated[int | None, Field(description="Task ID")] = None,
    tasks_file: Annotated[
        str | None, Field(description="Direct path to tasks.md")
    ] = None,
) -> dict:
    """
    Get progress info from a tasks.md file.

    Returns completion percentage, completed/total items, and remaining summary.
    """
    db = get_db()

    try:
        file_path = tasks_file

        if task_id and not file_path:
            task = db.get_task(task_id)
            if not task:
                raise TaskNotFoundError(task_id)
            # Pass full_path only for subtasks. For a top-level task the
            # column is stale after complete_task moves the dir to
            # completed/<name> without rewriting it, so trusting it would
            # search only the vanished active/<name> path. Letting
            # get_missioncache_files run its active+completed search finds
            # the tasks.md wherever the project now lives.
            full_path = task.full_path if task.parent_id is not None else None
            files = project_files.get_missioncache_files(task.name, full_path=full_path)
            file_path = files.tasks_file
            if not file_path:
                raise MissionCacheFileNotFoundError(
                    task.name, f"No tasks.md found for task '{task.name}'"
                )

        if not file_path:
            return {
                "error": True,
                "code": "VALIDATION_ERROR",
                "message": "Provide task_id or tasks_file",
            }

        if tasks_file:
            _validate_path(file_path, "tasks_file", must_be_under=settings.root)

        path = Path(file_path)
        if not path.exists():
            raise MissionCacheFileNotFoundError(file_path)

        content = path.read_text(encoding="utf-8")
        progress = project_files.parse_task_progress(content)

        return {
            "task_id": task_id,
            "file": file_path,
            "progress": progress.model_dump(),
        }

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error getting progress")
        return {"error": True, "message": str(e)}


@mcp.tool()
def move_to_project(
    source_project: Annotated[
        str, Field(description="Project the content is moving OUT of")
    ],
    target_project: Annotated[
        str, Field(description="Project the content is moving INTO")
    ],
    sections: Annotated[
        list[str] | None,
        Field(
            description=(
                "Whole '## ' sections to move, by their EXACT heading text as "
                "get_context_digest's section_index reports it. Refused when "
                "the target already has a section with that heading."
            )
        ),
    ] = None,
    bullets: Annotated[
        list[dict[str, str]] | None,
        Field(
            description=(
                'Single items to move, each {"section": <section name>, '
                '"match": <substring of the item>}. The item is appended to '
                "the same-named section on the target side."
            )
        ),
    ] = None,
    tasks: Annotated[
        list[dict[str, str]] | None,
        Field(
            description=(
                'Checklist items to move, each {"match": <number or '
                'substring>}. The task keeps its text and its [ ]/[x] state '
                "but takes a NEW number on the target side, because numbers "
                "are per-file. The source keeps a struck-through record "
                "naming where it went, so an old note citing the old number "
                "still resolves to an explanation."
            )
        ),
    ] = None,
    waiting_on: Annotated[
        list[str] | None,
        Field(
            description=(
                "Waiting-on rows to move, each a substring of the What cell. "
                "The row moves with its Who/Since/Gates intact - use this "
                "rather than waiting_on_resolve, which would record an "
                "answer that never came."
            )
        ),
    ] = None,
    note: Annotated[
        str | None,
        Field(description="Optional why, appended to both Recent Changes lines"),
    ] = None,
) -> dict:
    """
    Move context sections, items, waiting-on rows and tasks between two projects.

    Use this when splitting a project or moving a topic that belongs
    somewhere else. Splitting is a MOVE: doing it as a remove call plus an
    add call can half-fail and leave content in both files or neither. This
    holds every affected file's lock for the whole operation and records the
    move in both projects' Recent Changes.

    Anything that matched nothing comes back in 'unmatched' - check it, a
    move never silently drops part of its payload.

    Live sessions on EITHER project are returned in 'live_sessions'; both
    sides changed, so both sides' peers need telling.
    """
    try:
        result = project_files.move_to_project(
            source_project=source_project,
            target_project=target_project,
            sections=sections,
            bullets=bullets,
            tasks=tasks,
            waiting_on=waiting_on,
            note=note,
        )
        response = {"success": True, **result}
        # A move that matched nothing wrote no file, so it records nothing.
        if any(result.get(k) for k in (
            "sections_moved", "bullets_moved", "waiting_on_moved", "tasks_moved"
        )):
            summary = result.get("summary") or "content moved"
            record_tool_events(source_project, [("moved", f"to {target_project}: {summary}", None)])
            record_tool_events(target_project, [("moved", f"from {source_project}: {summary}", None)])

        # Merge both projects' peers, deduped by session id: one session can
        # legitimately be bound to only one of the two, and the caller has to
        # notify every session whose file just changed under it.
        peers: list[dict] = []
        seen: set = set()
        for project in (source_project, target_project):
            for peer in live_peer_sessions_for_project(project):
                key = peer.get("session_id")
                if key in seen:
                    continue
                seen.add(key)
                peers.append(peer)
        if peers:
            response["live_sessions"] = peers
        return attach_lead_session(response)

    except MissionCacheError as e:
        return e.to_dict()
    except Exception as e:
        logger.exception("Error moving between projects")
        return {"error": True, "message": str(e)}
