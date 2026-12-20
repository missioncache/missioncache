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

_BROADCAST_COLUMNS = "id, topic, text, source, tags, sent_to, audience, source_session, created_at"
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
) -> dict[str, Any]:
    """Store one broadcast and return it. Anything too long is refused, never
    cut: a cut can drop the line that changes what it means. ``projects``
    limits the catch-up audience to those projects. Without it, every project
    sees the broadcast."""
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
    recipients = _checked_list(sent_to, "recipient", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS)
    audience = None
    if projects is not None:
        names = _checked_list(projects, "project", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS)
        if not names:
            raise ValueError("projects is empty: leave it out to reach every project")
        tasks = [(name, db.get_task_by_name(name)) for name in names]
        missing = [name for name, task in tasks if task is None]
        if missing:
            raise ValueError(f"no project named {', '.join(missing)}")
        audience = json.dumps([task.id for _, task in tasks])
    with db.connection() as conn:
        # RETURNING needs SQLite 3.35 (2021), older than any Python 3.11 build ships.
        row = conn.execute(
            "INSERT INTO lead_broadcasts (topic, text, source, tags, sent_to, audience, source_session) "
            f"VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING {_BROADCAST_COLUMNS}",
            (topic, text, source or None, json.dumps(tag_list), json.dumps(recipients), audience, source_session),
        ).fetchone()
        conn.commit()
    return _broadcast_dict(row)


def mark_delivered(db, broadcast_id: int, delivered_to: Iterable[str]) -> dict[str, Any]:
    """Add the session titles a stored broadcast reached to its ``sent_to``
    and return the broadcast. Called after the sends, so ``sent_to`` holds
    deliveries and a send that failed leaves the broadcast waiting in that
    project's catch-up."""
    with db.connection() as conn:
        # Take the write lock before reading, so two calls cannot both read
        # the same list and the later write drop the earlier one's titles.
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT sent_to FROM lead_broadcasts WHERE id = ?", (broadcast_id,)).fetchone()
        if row is None:
            conn.rollback()
            raise ValueError(f"no broadcast with id {broadcast_id}")
        merged = _checked_list(
            [*json.loads(row["sent_to"] or "[]"), *delivered_to], "recipient", MAX_RECIPIENTS, RECIPIENT_MAX_CHARS
        )
        row = conn.execute(
            f"UPDATE lead_broadcasts SET sent_to = ? WHERE id = ? RETURNING {_BROADCAST_COLUMNS}",
            (json.dumps(merged), broadcast_id),
        ).fetchone()
        conn.commit()
    return _broadcast_dict(row)


def _broadcast_dict(r) -> dict[str, Any]:
    return {
        "id": r["id"], "topic": r["topic"], "text": r["text"], "source": r["source"],
        "tags": json.loads(r["tags"] or "[]"), "sent_to": json.loads(r["sent_to"] or "[]"),
        "projects": json.loads(r["audience"]) if r["audience"] else None,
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


def unseen_broadcasts(db, task) -> dict[str, Any]:
    """How many broadcasts a catch-up would show ``task`` that did not reach
    one of its sessions live, counted over the whole window rather than one
    page. Sessions are known by title only, so a delivery to a project named
    like this one's second session (``<name>-2``) reads as a delivery here.
    Read-only."""
    from . import is_project_session_title

    with db.connection() as conn:
        _, since, window, start, _ = _window(conn, task.id)
        rows = conn.execute(
            f"SELECT sent_to FROM lead_broadcasts WHERE {window} "
            "AND (audience IS NULL OR EXISTS (SELECT 1 FROM json_each(audience) WHERE value = :me))",
            {"start": start, "me": task.id},
        ).fetchall()
    count = sum(
        not any(is_project_session_title(task.name, t) for t in json.loads(r["sent_to"] or "[]"))
        for r in rows
    )
    return {"count": count, "since": since}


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
