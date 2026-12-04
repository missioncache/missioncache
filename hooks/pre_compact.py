#!/usr/bin/env python3
"""
PreCompact hook - capture session state before compaction.

Snapshots the last few user prompts and assistant text turns into context.md
under a `### <timestamp>` Pre-Compact Snapshot subsection so something
state-bearing actually survives compaction. Uses an atomic flock-protected
read-modify-write so concurrent saves do not race.

DB calls (find_task_for_cwd, process_heartbeats) are wrapped in
bounded retry-with-backoff because under active MCP server load the hook
can collide with other writers and silently fail (sqlite3 OperationalError:
database is locked). On terminal failure the hook writes a sticky error
file at ~/.claude/hooks/state/last-precompact-error.json that /missioncache:load
surfaces on next resume.
"""

import contextlib
import errno
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

# Bundled missioncache-db path for marketplace installs (no system pip install).
_BUNDLED_MISSIONCACHE_DB = Path(__file__).resolve().parent.parent / "missioncache-db"
if _BUNDLED_MISSIONCACHE_DB.is_dir() and str(_BUNDLED_MISSIONCACHE_DB) not in sys.path:
    sys.path.insert(0, str(_BUNDLED_MISSIONCACHE_DB))

ERROR_FILE = (
    Path.home() / ".claude" / "hooks" / "state" / "last-precompact-error.json"
)
SNAPSHOT_PREFIX = "Pre-Compact Snapshot"
MAX_TURNS = 5
MAX_TURN_CHARS = 800
# The context file keeps one line per snapshot; the turns go to the journal.
SNAPSHOT_LINE_PROMPT_CHARS = 120
RETRY_ATTEMPTS = 3
RETRY_BASE_DELAY = 0.4  # exponential backoff between retries


# ── Atomic write helpers (deliberately inlined MIRROR of
#    missioncache_db.filelock + project_files._atomic_update_text: the hooks
#    test harness mocks missioncache_db wholesale, so a shared import would
#    return a MagicMock here. If locking semantics change, change
#    missioncache_db/filelock.py and this mirror together.) ────────────────

try:  # POSIX
    import fcntl

    _HAVE_FCNTL = True
except ImportError:  # Windows
    import msvcrt

    _HAVE_FCNTL = False

_WIN_RETRY_INTERVAL = 0.25


@contextlib.contextmanager
def _file_lock(path):
    """Exclusive cross-process lock on the ``<path>.lock`` sidecar (never deleted)."""
    lock_path = path.with_name(path.name + ".lock")
    # No mkdir of the parent, as in missioncache_db/filelock.py: recreating a
    # moved project's directory to hold a lock leaves a stray folder behind.
    # "a", never "w" - see missioncache_db/filelock.py (truncate-before-lock).
    with open(lock_path, "a", encoding="utf-8") as lockfd:
        if _HAVE_FCNTL:
            fcntl.flock(lockfd.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lockfd.fileno(), fcntl.LOCK_UN)
        else:
            fileno = lockfd.fileno()
            while True:
                try:
                    lockfd.seek(0)
                    msvcrt.locking(fileno, msvcrt.LK_LOCK, 1)
                    break
                except OSError as e:
                    if e.errno not in (errno.EDEADLK, errno.EACCES):
                        raise
                    time.sleep(_WIN_RETRY_INTERVAL)
            try:
                yield
            finally:
                with contextlib.suppress(OSError):
                    lockfd.seek(0)
                    msvcrt.locking(fileno, msvcrt.LK_UNLCK, 1)


def _replace_with_retry(src, dst, attempts=8):
    """MIRROR of missioncache_db.replace_with_retry (hook self-containment)."""
    delay = 0.01
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            # Retry is a Windows sharing-violation workaround. On POSIX a
            # PermissionError here (read-only mount, immutable dir) never
            # clears, so raise immediately instead of sleeping through the
            # backoff inside a hook's 5-10s budget.
            if os.name != "nt" or attempt == attempts - 1:
                raise
            time.sleep(delay)
            delay *= 2


def _write_atomic(path, text):
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    _replace_with_retry(tmp_path, path)


def _atomic_update_text(path, transform, before=None):
    """Read-modify-write under flock with os.replace for crash safety.

    ``before`` runs inside the same lock, ahead of the write. The snapshot
    uses it to append to the journal first, the order every journal writer
    keeps, so a crash between the two leaves an extra journal entry rather
    than a pointer to text that was never written.
    """
    with _file_lock(path):
        if before is not None:
            before()
        content = path.read_text(encoding="utf-8")
        new_content = transform(content)
        _write_atomic(path, new_content)
        return new_content


# ── DB retry + sticky error ──────────────────────────────────────────────


def _retry_db(fn):
    """Run fn with bounded retry on 'database is locked' OperationalErrors.

    Other OperationalErrors (e.g. malformed schema) bubble up immediately.
    """
    last_err = None
    for attempt in range(RETRY_ATTEMPTS):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            if "database is locked" not in str(e).lower():
                raise
            last_err = e
            if attempt < RETRY_ATTEMPTS - 1:
                time.sleep(RETRY_BASE_DELAY * (2**attempt))
    if last_err is not None:
        raise last_err
    return None


def _write_sticky_error(reason, task_name=None):
    """Write a sticky error file that /missioncache:load surfaces on next resume."""
    try:
        ERROR_FILE.parent.mkdir(parents=True, exist_ok=True)
        ERROR_FILE.write_text(
            json.dumps(
                {
                    "timestamp": datetime.now().isoformat(),
                    "task_name": task_name,
                    "reason": reason,
                }
            )
        )
    except Exception:
        # Recursion-safe fallback: if the sticky-error write itself fails
        # there is nowhere left to log to. Swallow.
        pass


def _session_binding_state(session_id):
    """Return ``(binding_exists, project_name_or_None)`` for this session.

    Reads through missioncache_db.read_session_binding - the single owner of
    the binding path/format - so this check cannot drift from the file the
    resolution path actually reads. The two-part return distinguishes the
    benign case (no file: session simply not bound) from the bug cases
    (file present but resolution failed, or file present but unreadable).
    """
    if not session_id:
        return (False, None)
    try:
        from missioncache_db import read_session_binding  # type: ignore[import-not-found]
        exists, data = read_session_binding(session_id)
    except Exception:
        return (False, None)
    name = (data or {}).get("projectName") or None
    return (exists, name)


def _clear_sticky_error():
    """Remove sticky error after a successful PreCompact run."""
    if ERROR_FILE.exists():
        try:
            ERROR_FILE.unlink()
        except Exception:
            pass


def _safe_db_call(label, fn, task_name=None, sticky=True):
    """Run ``fn`` through ``_retry_db`` and absorb terminal failures.

    Returns ``fn()`` on success, ``None`` if the retry budget was exhausted
    or any other exception escaped. By default the failure is recorded in the
    sticky error file so /missioncache:load can surface it; pass ``sticky=False`` for
    benign deferrals (heartbeat aggregation, where the work just stays queued).
    """
    try:
        return _retry_db(fn)
    except Exception as e:
        reason = f"{label}: {e}"
        if sticky:
            _write_sticky_error(reason, task_name=task_name)
        print(f"missioncache pre_compact: {reason}", file=sys.stderr)
        return None


# ── Transcript snapshot extraction ───────────────────────────────────────


def _extract_text(content):
    """Pull plain text out of a Claude message ``content`` field.

    Content can be a bare string OR a list of {type, text/thinking/...}
    blocks (the same shape the activity_tracker hook handles for image
    attachments). Only ``text`` blocks contribute to the snapshot;
    thinking, tool_use, and tool_result blocks are skipped.
    """
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    texts = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "text":
            continue
        text = block.get("text")
        if text:
            texts.append(text)
    return "\n".join(texts)


# Turns Claude Code injects that nobody typed. Current transcripts mark them
# with an origin kind or a rowSource. Older ones carry neither, so the text
# Claude Code wraps them in is matched as well.
_MACHINE_ORIGIN_KINDS = {"task-notification"}
_MACHINE_ROW_SOURCES = {"recorded", "harness"}
_MACHINE_TEXT_PREFIXES = (
    "Another Claude session sent a message",
    "<teammate-message",
    "<cross-session-message",
    "<task-notification",
    "[Request interrupted",
    "<local-command-stdout",
    "<bash-stdout",
)


def _is_typed_prompt(rec, text):
    """True unless the user record is a turn nobody typed: a peer message, a
    task notice, an interruption marker or a compaction summary."""
    if rec.get("isMeta") or rec.get("isCompactSummary"):
        return False
    origin = rec.get("origin")
    if isinstance(origin, dict) and origin.get("kind") in _MACHINE_ORIGIN_KINDS:
        return False
    if rec.get("rowSource") in _MACHINE_ROW_SOURCES:
        return False
    return not text.lstrip().startswith(_MACHINE_TEXT_PREFIXES)


def _read_recent_turns(transcript_path):
    """Return (user_prompts, assistant_replies), each capped at MAX_TURNS."""
    user_prompts: list[str] = []
    assistant_replies: list[str] = []

    if not transcript_path:
        return user_prompts, assistant_replies
    p = Path(transcript_path)
    if not p.exists():
        return user_prompts, assistant_replies

    try:
        with p.open() as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                rtype = rec.get("type")
                if rtype == "user":
                    text = _extract_text(rec.get("message", {}).get("content", ""))
                    if text.strip() and _is_typed_prompt(rec, text):
                        user_prompts.append(text)
                elif rtype == "assistant":
                    text = _extract_text(rec.get("message", {}).get("content", ""))
                    if text.strip():
                        assistant_replies.append(text)
    except Exception:
        # A truncated or corrupted transcript should not break the hook.
        pass

    return user_prompts[-MAX_TURNS:], assistant_replies[-MAX_TURNS:]


def _truncate(text):
    if len(text) <= MAX_TURN_CHARS:
        return text
    return text[:MAX_TURN_CHARS] + "..."


def _build_snapshot_body(user_prompts, assistant_replies):
    """Format the snapshot subsection body (everything below the ### heading)."""
    lines = [f"**{SNAPSHOT_PREFIX}** (auto-saved before compaction)", ""]

    if user_prompts:
        lines.append("Recent user prompts (oldest first):")
        lines.append("")
        for i, prompt in enumerate(user_prompts):
            lines.append(_truncate(prompt))
            if i < len(user_prompts) - 1:
                lines.append("")
                lines.append("---")
                lines.append("")
        lines.append("")

    if assistant_replies:
        lines.append("Recent assistant responses (oldest first):")
        lines.append("")
        for i, reply in enumerate(assistant_replies):
            lines.append(_truncate(reply))
            if i < len(assistant_replies) - 1:
                lines.append("")
                lines.append("---")
                lines.append("")
        lines.append("")

    if not user_prompts and not assistant_replies:
        lines.append(
            "(no recent turns captured - transcript empty or unreadable)"
        )
        lines.append("")

    return "\n".join(lines)


def _snapshot_line(user_prompts, journal_name):
    """The one Recent Changes line that points at the snapshot in the journal."""
    if user_prompts:
        last = " ".join(user_prompts[-1].split())
        if len(last) > SNAPSHOT_LINE_PROMPT_CHARS:
            last = last[:SNAPSHOT_LINE_PROMPT_CHARS] + "..."
        what = f'Last prompt: "{last}".'
    else:
        what = "No recent turns captured."
    return f"- {SNAPSHOT_PREFIX}. {what} Full text in `{journal_name}`."


def _journal_appender(journal_path, project_name, timestamp, snapshot_body, context_health):
    """Build the in-lock step that appends the full snapshot to the journal."""

    def append():
        entry = f"### {timestamp}\n\n{context_health.sanitize_bullet(snapshot_body).strip()}\n"
        existing = journal_path.read_text(encoding="utf-8") if journal_path.exists() else None
        _write_atomic(
            journal_path,
            context_health.appended(existing, context_health.journal_header(project_name), entry),
        )

    return append


# ── context.md transform ─────────────────────────────────────────────────


def _make_transform(timestamp, snapshot_body, context_health):
    """Build the in-memory transform fn for ``_atomic_update_text``.

    Updates **Last Updated** and prepends a ``### <timestamp>`` Pre-Compact
    Snapshot subsection via ``context_health.prepend_recent_changes`` - the
    one shared owner of the prepend shape (fence-aware, ^-anchored,
    tolerates the legacy ``## Recent Changes (timestamp)`` heading). The
    module is passed in by ``main()``, which lazy-imports it next to TaskDB
    so this file keeps zero module-level missioncache_db imports.

    Deliberately does NOT enforce the Recent Changes cap / journal rollover
    (that lives in project_files.update_context_file) - the cap re-enforces
    on the next update_context_file call. A compaction snapshot can
    therefore leave the section temporarily over cap; that is expected.

    The body is the one-line pointer from ``_snapshot_line``; the turns
    themselves go to the journal. Up to ten turns of raw transcript, about
    8KB, used to land in Recent Changes on every compaction. It still goes
    through ``context_health.sanitize_bullet``, as the journal entry does:
    the snapshot quotes transcript text, and a column-0 ``## `` in it ended
    the section early in 8 of 64 live snapshots before that was added.
    """
    snapshot_body = context_health.sanitize_bullet(snapshot_body)

    def transform(content):
        # Anchor to the start of a line and stamp only the first match so an
        # embedded snapshot body that quotes a `**Last Updated:**` line does
        # not get rewritten - the real header is always the first one.
        content = re.sub(
            r"^\*\*Last Updated:\*\* .+",
            f"**Last Updated:** {timestamp}",
            content,
            count=1,
            flags=re.MULTILINE,
        )
        return context_health.prepend_recent_changes(
            content, timestamp, snapshot_body
        )

    return transform


# ── main ─────────────────────────────────────────────────────────────────


def _read_stdin_payload():
    """Best-effort parse of the hook stdin JSON. Returns dict (possibly empty)."""
    try:
        if sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
        if not raw:
            return {}
        return json.loads(raw)
    except Exception:
        return {}


def main():
    """Save context before compaction."""
    payload = _read_stdin_payload()
    # A subagent that compacts fires PreCompact with the parent's session id
    # and its own agent_id (Claude Code 2.1.323). Its snapshot would land in
    # the parent's project files, so a subagent writes nothing.
    if payload.get("agent_id"):
        return
    transcript_path = payload.get("transcript_path")
    cwd = payload.get("cwd") or os.getcwd()
    session_id = payload.get("session_id") or os.environ.get("CLAUDE_SESSION_ID")

    try:
        from missioncache_db import MISSIONCACHE_ROOT  # type: ignore[import-not-found]
        from missioncache_db import TaskDB  # type: ignore[import-not-found]
        from missioncache_db import context_health  # type: ignore[import-not-found]
    except ImportError:
        # No missioncache-db on sys.path - cannot resolve task. Bail quietly.
        return

    try:
        db = TaskDB()
    except Exception as e:
        _write_sticky_error(f"TaskDB init failed: {e}")
        print(f"missioncache pre_compact: TaskDB init failed: {e}", file=sys.stderr)
        return

    task = _safe_db_call(
        "find_task_for_cwd", lambda: db.find_task_for_cwd(cwd, session_id)
    )
    if not task or not task.full_path:
        # Distinguish "session is simply not on a project" (benign, stay
        # quiet) from "session HAS a binding on file but resolution came
        # back empty" (bug condition: stale taskId, duplicate active name,
        # archived task, corrupt binding). This exact bail hid the cwd-veto
        # resolution bug silently - never bail without checking the binding.
        binding_exists, bound_name = _session_binding_state(session_id)
        if binding_exists:
            if bound_name:
                _write_sticky_error(
                    f"session is bound to '{bound_name}' but task resolution "
                    "returned nothing (project completed/archived elsewhere? "
                    "duplicate active name?)",
                    task_name=bound_name,
                )
            else:
                _write_sticky_error(
                    "session binding file exists but is unreadable or names "
                    f"no project (session {session_id}) - snapshots are not "
                    "being saved; re-run /missioncache:load to rebind"
                )
        return

    # MissionCache files live under MISSIONCACHE_ROOT (~/.missioncache by
    # default, env-overridable), NOT under the repo path - task.full_path
    # already carries the "active/<name>" segment. Joining onto repo.path
    # here was pre-migration path math that made this dir check fail
    # silently, so no snapshot landed for any post-migration task (verified
    # 2026-07-15: zero Pre-Compact Snapshot sections anywhere under
    # ~/.missioncache). Same resolution as task_tracker.py and the MCP
    # server's settings.root, though those hardcode the home default.
    task_dir = MISSIONCACHE_ROOT / task.full_path
    if not task_dir.exists():
        # Legitimate for manual/global tasks (no files dir by design), but an
        # active/ task SHOULD have one - surface it rather than repeating the
        # silent bail that hid the path bug for months.
        if task.full_path.startswith("active/"):
            _write_sticky_error(
                f"task dir missing for snapshot: {task_dir}", task_name=task.name
            )
        return

    context_file = None
    for cf in [task_dir / f"{task.name}-context.md", task_dir / "context.md"]:
        if cf.exists():
            context_file = cf
            break
    if not context_file:
        if task.full_path.startswith("active/"):
            _write_sticky_error(
                f"no context file for snapshot in {task_dir}", task_name=task.name
            )
        return

    # Build the snapshot from transcript
    user_prompts, assistant_replies = _read_recent_turns(transcript_path)
    snapshot_body = _build_snapshot_body(user_prompts, assistant_replies)

    # Atomic write to context.md. Stamp the timestamp at the actual write
    # site so we record the moment the snapshot landed, not whenever the
    # hook started.
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    journal_path = context_health.derive_journal_path(context_file)
    try:
        _atomic_update_text(
            context_file,
            _make_transform(
                timestamp, _snapshot_line(user_prompts, journal_path.name), context_health
            ),
            before=_journal_appender(
                journal_path, task.name, timestamp, snapshot_body, context_health
            ),
        )
    except Exception as e:
        _write_sticky_error(
            f"context.md write failed: {e}", task_name=task.name
        )
        print(f"missioncache pre_compact write error: {e}", file=sys.stderr)
        return

    # Aggregate heartbeats. Failure here is benign (heartbeats stay queued
    # for the next aggregation pass) so we suppress the sticky error - the
    # snapshot is the load-bearing thing and it already landed.
    _safe_db_call(
        "process_heartbeats",
        lambda: db.process_heartbeats(),
        task_name=task.name,
        sticky=False,
    )

    # Clear any prior sticky error - this run succeeded
    _clear_sticky_error()

    print(f"Pre-compact snapshot saved for task: {task.name}", file=sys.stderr)


if __name__ == "__main__":
    main()
