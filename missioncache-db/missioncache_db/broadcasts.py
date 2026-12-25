"""Lead broadcasts and project catch-up.

The lead session sends an update (a decision, an outage, news from another
session) to the live sessions it concerns and stores it here once. A project
session that was closed when the update went out reads it later with
``catchup``: the broadcasts since its cursor, plus the Recent Changes its
parent, its forks and its sibling forks recorded in the event log.

A broadcast meant for everyone has no audience, and the reading session
judges whether it matters, so a project created after it still sees it. A
broadcast sent to named projects carries their task ids and reaches only
them.

The lead also passes a logged change of one project on to others, on its own
judgment (``from_event_ids``). Nobody reads those before they go out, so the
limits on them are checked here and not only stated in the lead's
instructions. They hold for a lead that names its events: a plain broadcast is
the user's own and has none, and ``user_approved`` is the lead's word, which
the row keeps as a tag.

Reading changes nothing. The session acknowledges what it showed with
``ack_catchup``, so a catch-up lost to a crash or a compaction is shown
again. The cursor holds two ids, one per log, keyed by task id so it follows
the project across a rename, and it only moves forward. Ids, not times, so a
write in the same second as the catch-up is never skipped.

The family is one level of ``tasks.parent_id``, and only ``recent_change``
events count. The tables are created with the rest of the schema in
``missioncache_db.SCHEMA_SQL``, and their rows live only in the local
tasks.db: export and the dashboard leave them out.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any, Iterable, Optional

from . import events
from .lead_board import _one_line, _scrub

TEXT_MAX_CHARS = 1000
TOPIC_MAX_CHARS = 120
SOURCE_MAX_CHARS = 300
MAX_TAGS = 12
TAG_MAX_CHARS = 40
MAX_RECIPIENTS = 50
RECIPIENT_MAX_CHARS = 120
# A project with no cursor yet catches up on this many days.
FIRST_CATCHUP_DAYS = 7
# Rows per log in one catch-up. When more are waiting, ``has_more`` says so
# and the next catch-up, after an acknowledgement, shows the next part.
CATCHUP_LIMIT = 25
# What the lead may pass on by itself. Past these it needs the user's yes,
# and the row then carries USER_APPROVED_TAG.
USER_APPROVED_TAG = "user-approved"
# Projects one logged change may reach, over all the sends that carry it.
MAX_PASS_ON_PROJECTS = 5
# Changes in one send: a new project gets what the others already know at once.
MAX_PASS_ON_EVENTS = 5
MAX_PASS_ON_PER_HOUR = 5
LIST_LIMIT = 50
# Text shaped like a credential. A yes from the user still lets it through.
_SECRET_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY|\bAKIA[0-9A-Z]{16}\b|\bgh[pousr]_\w{20,}|\bxox[a-z]-[\w-]{10,}"
    r"|\bsk-[\w-]{20,}|\beyJ[\w-]{10,}\.|://[^\s/:@]+:[^\s/@]+@"
    r"|\bbearer\s+(?=\S*\d)[\w.~+/=-]{16,}|\bauthorization[\"']?\s*:\s*\S"
    r"|(?:password|passwd|secret|token|api[ _-]?key)(?:_\w+)?[\"']?\s*[:=]\s*\S",
    re.IGNORECASE,
)

_BROADCAST_COLUMNS = "id, topic, text, source, tags, sent_to, audience, from_events, source_session, created_at"
_EVENT_COLUMNS = "id, project, task_id, kind, what, ticket, section, source_session, created_at"


def _line(value: Any) -> str:
    return _one_line(str(value or ""))


def _checked_list(values: Optional[Iterable[Any]], what: str, max_items: int, max_chars: int,
                  lower: bool = False) -> list[str]:
    """Clean, de-duplicated items. Too many or too long is refused, never cut."""
    out: list[str] = []
    for value in values or []:
        item = _line(value)
        item = item.lower() if lower else item
        if len(item) > max_chars:
            raise ValueError(f"a {what} is at most {max_chars} characters, {item[:20]!r}... is longer")
        if item and item not in out:
            out.append(item)
    if len(out) > max_items:
        raise ValueError(f"at most {max_items} {what}s")
    return out


def record_broadcast(
    db,
    topic: str,
    text: str,
    source: Optional[str] = None,
    tags: Optional[Iterable[str]] = None,
    sent_to: Optional[Iterable[str]] = None,
    projects: Optional[Iterable[str]] = None,
    source_session: Optional[str] = None,
    from_event_ids: Optional[Iterable[int]] = None,
    user_approved: bool = False,
) -> dict[str, Any]:
    """Store one broadcast and return it. Anything too long is refused, never
    cut: a cut can drop the line that changes what it means. ``projects``
    limits the catch-up audience to those projects. Without it, every project
    sees the broadcast.

    ``from_event_ids`` passes logged changes on to other projects, up to
    MAX_PASS_ON_EVENTS in one broadcast. The events name the source and open
    the text, so a reader sees whose record it is. They need ``projects``,
    and _check_pass_on holds the limits on them."""
    topic, text, source = _line(topic), _line(text), _line(source)
    if not topic:
        raise ValueError("a broadcast needs a topic")
    if not text:
        raise ValueError("nothing to broadcast: the text is empty")
    for value, limit, what in (
        (topic, TOPIC_MAX_CHARS, "topic"), (text, TEXT_MAX_CHARS, "broadcast"), (source, SOURCE_MAX_CHARS, "source"),
    ):
        if len(value) > limit:
            raise ValueError(f"a {what} is at most {limit} characters, this one is longer")
    tag_list = _checked_list(tags, "tag", MAX_TAGS, TAG_MAX_CHARS, lower=True)
    if USER_APPROVED_TAG in tag_list:
        raise ValueError(f"the tag {USER_APPROVED_TAG} is set by the tool, leave it out")
    recipients = _checked_list(sent_to, "recipient", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS)
    tasks = None
    if projects is not None:
        names = _checked_list(projects, "project", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS)
        if not names:
            raise ValueError("projects is empty: leave it out to reach every project")
    with db.connection() as conn:
        # Take the write lock before the checks, so two calls cannot both pass them.
        conn.execute("BEGIN IMMEDIATE")
        if projects is not None:
            tasks = {name: _tasks_named(conn, name) for name in names}
            missing = [name for name, ids in tasks.items() if not ids]
            if missing:
                raise ValueError(f"no project named {', '.join(missing)}")
            shared = [name for name, ids in tasks.items() if len(ids) > 1]
            if shared:
                raise ValueError(
                    f"more than one open project is named {', '.join(shared)}: leave it out, or rename one")
        passed = None
        if from_event_ids is not None:
            if source:
                raise ValueError("leave source out with from_event_ids: the events are the source")
            if tasks is None:
                raise ValueError("passing an event on needs projects: name the ones it concerns")
            passed = _pass_on_events(conn, from_event_ids)
            receivers = {ids[0]: name for name, ids in tasks.items()}
            if _check_pass_on(conn, passed, receivers, "\n".join([topic, text, *tag_list]), user_approved):
                tag_list.append(USER_APPROVED_TAG)
            # Added after the length checks: the limits are on what the caller wrote.
            source = ", ".join(f"{e['project']} event {e['id']}" for e in passed)
            owners = list(dict.fromkeys(e["project"] for e in passed))
            text = f"{owners[0]} recorded: {text}" if len(owners) == 1 else f"Recorded by {', '.join(owners)}: {text}"
        # RETURNING needs SQLite 3.35 (2021), older than any Python 3.11 build ships.
        row = conn.execute(
            "INSERT INTO lead_broadcasts (topic, text, source, tags, sent_to, audience, from_events, source_session) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?, ?) RETURNING {_BROADCAST_COLUMNS}",
            (topic, text, source or None, json.dumps(tag_list), json.dumps(recipients),
             json.dumps([ids[0] for ids in tasks.values()]) if tasks else None,
             json.dumps([e["id"] for e in passed]) if passed else None, source_session),
        ).fetchone()
        conn.commit()
    return _broadcast_dict(row)


def _tasks_named(conn, name: str) -> list[int]:
    """The ids a project name can mean: every open project with it, because a
    name is unique per repo only, else the newest finished one."""
    rows = conn.execute("SELECT id, status FROM tasks WHERE name = ? ORDER BY id DESC", (name,)).fetchall()
    return [r["id"] for r in rows if r["status"] in ("active", "paused")] or [r["id"] for r in rows[:1]]


def _pass_on_events(conn, event_ids: Iterable[int]) -> list[dict[str, Any]]:
    """The events to pass on, each with its project's current name."""
    ids = list(dict.fromkeys(int(i) for i in event_ids))
    if not ids:
        raise ValueError("from_event_ids is empty: name the event to pass on")
    if len(ids) > MAX_PASS_ON_EVENTS:
        raise ValueError(f"at most {MAX_PASS_ON_EVENTS} events in one send")
    out = []
    for event_id in ids:
        row = conn.execute(
            "SELECT e.id, e.task_id, COALESCE(t.name, e.project) AS project "
            "FROM events e LEFT JOIN tasks t ON t.id = e.task_id WHERE e.id = ?", (event_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"no event with id {event_id}")
        out.append({"id": row["id"], "task_id": row["task_id"], "project": _line(row["project"])})
    return out


def _check_pass_on(conn, passed: list[dict[str, Any]], names: dict[int, str], text: str,
                   user_approved: bool) -> bool:
    """Refuse a send the lead may not make by itself. ``names`` maps the
    receiving projects' task ids to their names.

    Never: an event back to the project that logged it, or to a project that
    already got it. Only with ``user_approved``: an event past
    MAX_PASS_ON_PROJECTS projects, a send past MAX_PASS_ON_PER_HOUR, or a text
    or a tag that looks like it holds a secret. Returns whether the yes was needed."""
    for event in passed:
        # By id: a new project can have the name of the finished one that logged it.
        if event["task_id"] in names or (event["task_id"] is None and event["project"] in names.values()):
            raise ValueError(f"event {event['id']} came from {event['project']}: do not send it back there")
    earlier = conn.execute(
        "SELECT id, from_events, audience, created_at >= datetime('now', 'localtime', '-1 hour') AS recent "
        "FROM lead_broadcasts WHERE from_events IS NOT NULL ORDER BY id"
    ).fetchall()
    reached: dict[int, set[int]] = {event["id"]: set() for event in passed}
    repeats = []
    for row in earlier:
        audience = set(json.loads(row["audience"] or "[]"))
        for event_id in reached.keys() & set(json.loads(row["from_events"])):
            reached[event_id] |= audience
            again = [name for task_id, name in names.items() if task_id in audience]
            if again:
                repeats.append(f"event {event_id} already went to {', '.join(again)} (broadcast {row['id']})")
    if repeats:
        raise ValueError("; ".join(repeats) + ". Leave those out and store the rest")
    needs_yes = []
    if any(len(got | names.keys()) > MAX_PASS_ON_PROJECTS for got in reached.values()):
        needs_yes.append(f"one change would reach more than {MAX_PASS_ON_PROJECTS} projects")
    if sum(row["recent"] for row in earlier) >= MAX_PASS_ON_PER_HOUR:
        needs_yes.append(f"{MAX_PASS_ON_PER_HOUR} sends went out in the last hour")
    if _SECRET_RE.search(text):
        needs_yes.append("the text looks like it holds a secret")
    if needs_yes and not user_approved:
        raise ValueError(f"{', and '.join(needs_yes)}: ask the user first, then pass user_approved")
    return bool(needs_yes)


def list_broadcasts(db, limit: int = 10, since: Optional[str] = None) -> list[dict[str, Any]]:
    """What the lead sent, newest first, with ``projects`` as names instead of
    ids. A project drops out of the list when it was deleted, or when its name
    means another project now, which was not told. Read-only."""
    limit = max(1, min(int(limit), LIST_LIMIT))
    since = events.normalize_since(since)
    with db.connection() as conn:
        rows = conn.execute(
            f"SELECT {_BROADCAST_COLUMNS} FROM lead_broadcasts WHERE created_at >= ? ORDER BY id DESC LIMIT ?",
            (since or "", limit),
        ).fetchall()
        names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM tasks")}
        told = {i for r in rows for i in json.loads(r["audience"] or "[]")}
        names = {i: names[i] for i in told if i in names and i in _tasks_named(conn, names[i])}
    out = [_broadcast_dict(r) for r in rows]
    for row in out:
        if row["projects"] is not None:
            row["projects"] = [names[i] for i in row["projects"] if i in names]
    return _scrub(out)


def project_sessions(db, task_ids: Iterable[int], exclude_session_id: Optional[str] = None) -> list[dict[str, Any]]:
    """``{project, title}`` for each live session a broadcast to these projects
    can be sent to, under the name Claude Code shows for it now.

    A session is left out, and reads the update in its catch-up, when its name
    cannot be checked or when its binding does not carry the project's id: a
    new project can take the name of a completed one that still has a session.
    """
    from . import live_sessions_for_project, read_session_binding, resume_sessions

    out = []
    for task in filter(None, map(db.get_task, task_ids)):
        for session in live_sessions_for_project(task.name, exclude_session_id=exclude_session_id):
            _, binding = read_session_binding(session["session_id"])
            shown = resume_sessions.shown_name(session["session_id"])
            if shown and (binding or {}).get("taskId") == task.id:
                out.append({"project": task.name, "title": shown[0]})
    return out


def mark_delivered(db, broadcast_id: int, delivered_to: Iterable[str]) -> dict[str, Any]:
    """Add the session titles a stored broadcast reached to its ``sent_to``
    and return the broadcast. Called after the sends, so ``sent_to`` holds
    deliveries and a send that failed leaves the broadcast waiting in that
    project's catch-up. The id of the session behind each title is kept too: a
    title passes from one session of a project to the next. It is None when no
    single live session had the title since before the broadcast was stored,
    a title taken in that same second included.
    Hearing an update twice is better than missing it."""
    from . import live_sessions_all, resume_sessions

    shown = {s["session_id"]: resume_sessions.shown_name(s["session_id"]) for s in live_sessions_all()}
    with db.connection() as conn:
        # Take the write lock before reading, so two calls cannot both read
        # the same list and the later write drop the earlier one's titles.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT sent_to, delivered_sessions, created_at FROM lead_broadcasts WHERE id = ?", (broadcast_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"no broadcast with id {broadcast_id}")
        new = _checked_list(delivered_to, "recipient", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS)
        merged = _checked_list(
            [*json.loads(row["sent_to"] or "[]"), *new], "recipient", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS
        )
        sessions = json.loads(row["delivered_sessions"] or "{}")
        for title in new:
            holders = [
                sid for sid, name in shown.items()
                if name and name[0] == title and name[1] and name[1] < row["created_at"]
            ]
            sessions[title] = holders[0] if len(holders) == 1 else sessions.get(title)
        row = conn.execute(
            "UPDATE lead_broadcasts SET sent_to = ?, delivered_sessions = ? "
            f"WHERE id = ? RETURNING {_BROADCAST_COLUMNS}",
            (json.dumps(merged), json.dumps(sessions), broadcast_id),
        ).fetchone()
        conn.commit()
    return _broadcast_dict(row)


def _broadcast_dict(r) -> dict[str, Any]:
    return {
        "id": r["id"], "topic": r["topic"], "text": r["text"], "source": r["source"],
        "tags": json.loads(r["tags"] or "[]"), "sent_to": json.loads(r["sent_to"] or "[]"),
        "projects": json.loads(r["audience"]) if r["audience"] else None,
        "from_events": json.loads(r["from_events"]) if r["from_events"] else None,
        "source_session": r["source_session"], "created_at": r["created_at"],
    }


def _page(conn, sql: str, params: dict[str, Any]) -> tuple[list, bool]:
    """Oldest rows first, one extra row to tell whether more are waiting."""
    rows = conn.execute(sql + " ORDER BY id ASC LIMIT :limit", {**params, "limit": CATCHUP_LIMIT + 1}).fetchall()
    return rows[:CATCHUP_LIMIT], len(rows) > CATCHUP_LIMIT


def _window(conn, task_id: int) -> tuple:
    """Where a project's catch-up starts: after its acknowledged cursor, or
    FIRST_CATCHUP_DAYS back when it never caught up."""
    seen = conn.execute(
        "SELECT broadcast_id, event_id, updated_at FROM catchup_cursors WHERE task_id = ?",
        (task_id,),
    ).fetchone()
    if seen:
        return seen, seen["updated_at"], "id > :start", seen["broadcast_id"], seen["event_id"]
    since = (datetime.now() - timedelta(days=FIRST_CATCHUP_DAYS)).strftime("%Y-%m-%d %H:%M:%S")
    return None, since, "created_at >= :start", since, since


def unseen_broadcasts(db, task, session_id: Optional[str] = None) -> dict[str, Any]:
    """How many broadcasts a catch-up would show ``task`` that did not reach
    it live, counted over the whole window rather than one page, and the id
    of the ``newest`` one. Read-only.

    With ``session_id`` the question is what that session has not had, whoever
    else of the project got it, and what it sent itself does not count.
    Without it, a delivery to any session of the project counts."""
    with db.connection() as conn:
        _, since, window, start, _ = _window(conn, task.id)
        rows = conn.execute(
            f"SELECT id, sent_to, delivered_sessions, created_at FROM lead_broadcasts WHERE {window} "
            "AND (audience IS NULL OR EXISTS (SELECT 1 FROM json_each(audience) WHERE value = :me)) "
            "AND (:session IS NULL OR source_session IS NOT :session)",
            {"start": start, "me": task.id, "session": session_id},
        ).fetchall()
        session = conn.execute(
            "SELECT first_seen_at FROM resume_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
    started = session["first_seen_at"] if session else ""
    waiting = [r["id"] for r in rows if not _was_delivered(r, task.name, session_id, started)]
    return {"count": len(waiting), "since": since, "newest": max(waiting, default=0)}


def _was_delivered(row, project: str, session_id: Optional[str], started: str) -> bool:
    """Whether a broadcast reached ``session_id`` live, or any session of the
    project when no session asks. A row from before session ids were kept
    counts for every session of the project that had ``started`` by then."""
    from . import is_project_session_title

    titles = [t for t in json.loads(row["sent_to"] or "[]") if is_project_session_title(project, t)]
    if not session_id:
        return bool(titles)
    sessions = json.loads(row["delivered_sessions"] or "{}")
    if session_id in sessions.values():
        return True
    return row["created_at"] >= started and any(t not in sessions for t in titles)


def catchup(db, project_name: str) -> dict[str, Any]:
    """What ``project_name`` missed since its last acknowledged catch-up:
    broadcasts and its family's Recent Changes, the oldest part first when a
    backlog is cut, newest first inside it. Changes nothing: pass the
    returned ``ack`` to ``ack_catchup`` once the rows were shown."""
    task = db.get_task_by_name(project_name)
    if task is None:
        raise ValueError(f"no project named {project_name!r}")
    with db.connection() as conn:
        # Read the log heads first, so a write that lands while we read is
        # shown next time rather than skipped.
        heads = conn.execute(
            "SELECT (SELECT COALESCE(MAX(id), 0) FROM lead_broadcasts) AS broadcast, "
            "(SELECT COALESCE(MAX(id), 0) FROM events) AS event"
        ).fetchone()
        seen, since, window, broadcast_from, event_from = _window(conn, task.id)

        broadcast_rows, more_broadcasts = _page(
            conn,
            f"SELECT {_BROADCAST_COLUMNS} FROM lead_broadcasts WHERE {window} AND id <= :head "
            "AND (audience IS NULL OR EXISTS (SELECT 1 FROM json_each(audience) WHERE value = :me))",
            {"start": broadcast_from, "head": heads["broadcast"], "me": task.id},
        )
        # The family: the parent, the project's forks and its sibling forks.
        # A NULL parent matches nothing.
        event_rows, more_events = _page(
            conn,
            f"SELECT {_EVENT_COLUMNS} FROM events WHERE kind = 'recent_change' AND {window} "
            "AND id <= :head AND task_id IN (SELECT id FROM tasks WHERE id != :me "
            "AND (id = :parent OR parent_id = :me OR parent_id = :parent))",
            {"start": event_from, "head": heads["event"], "me": task.id, "parent": task.parent_id},
        )

    # Acknowledging moves each cursor to the last row shown when more are
    # waiting, else to the head read above, so nothing is skipped.
    ack = {
        "broadcast_id": broadcast_rows[-1]["id"] if more_broadcasts else heads["broadcast"],
        "event_id": event_rows[-1]["id"] if more_events else heads["event"],
    }
    # Event text is written by any session: scrub it on the way out as the
    # lead board does. Broadcasts are cleaned on the way in, and again here.
    return _scrub({
        "project": task.name,
        "since": since,
        "first_catchup": seen is None,
        "broadcasts": [_broadcast_dict(r) for r in reversed(broadcast_rows)],
        "family_changes": [dict(r) for r in reversed(event_rows)],
        "has_more": more_broadcasts or more_events,
        "ack": ack,
    })


def ack_catchup(db, project_name: str, broadcast_id: int, event_id: int) -> dict[str, Any]:
    """Record that ``project_name`` was shown everything up to these ids.
    The cursor never moves back, so an old or repeated acknowledgement is
    harmless."""
    task = db.get_task_by_name(project_name)
    if task is None:
        raise ValueError(f"no project named {project_name!r}")
    broadcast_id, event_id = int(broadcast_id), int(event_id)
    if broadcast_id < 0 or event_id < 0:
        raise ValueError("ids are never negative")
    with db.connection() as conn:
        row = conn.execute(
            "INSERT INTO catchup_cursors (task_id, broadcast_id, event_id) VALUES (?, ?, ?) "
            "ON CONFLICT(task_id) DO UPDATE SET "
            "broadcast_id = MAX(broadcast_id, excluded.broadcast_id), "
            "event_id = MAX(event_id, excluded.event_id), updated_at = excluded.updated_at "
            "RETURNING broadcast_id, event_id",
            (task.id, broadcast_id, event_id),
        ).fetchone()
        conn.commit()
    return {"project": task.name, "broadcast_id": row["broadcast_id"], "event_id": row["event_id"]}


def prune_broadcasts(db, days: int = events.DEFAULT_RETENTION_DAYS) -> int:
    """Delete broadcasts older than ``days`` (at least 1) and return how many went."""
    days = int(days)
    if days < 1:
        raise ValueError(f"days must be at least 1, got {days}")
    with db.connection() as conn:
        cursor = conn.execute(
            "DELETE FROM lead_broadcasts WHERE julianday('now', 'localtime') - julianday(created_at) > ?",
            (days,),
        )
        conn.commit()
        return cursor.rowcount
