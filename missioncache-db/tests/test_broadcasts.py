"""Tests for lead broadcasts and project catch-up (missioncache_db.broadcasts).

Spec source: the design approved for /missioncache:broadcast and
/missioncache:catchup (lead-broadcast branch), as revised after review.

- A broadcast is stored once. Too long (text 1000, topic 120, source 300,
  12 tags of 40, recipients) is refused, never cut. Control and bidi
  characters are stripped.
- With no projects it reaches every project's catch-up. With projects it
  reaches only those.
- A catch-up returns broadcasts since the project's cursor and the
  recent_change events of its parent, forks and sibling forks, never its own
  and never an unrelated project's. The first one covers 7 days.
- Reading changes nothing. ack_catchup moves the cursor, only forward, and the
  cursor follows a rename and goes with the project on delete.
- A backlog comes in pages per log, with has_more, and nothing is skipped.
- Event text is scrubbed on the way out.
- prune deletes broadcasts older than N days (N at least 1).
"""

import pytest

from missioncache_db import TaskDB, broadcasts, events


@pytest.fixture
def db(tmp_path):
    db = TaskDB(db_path=tmp_path / "test.db")
    db.initialize()
    yield db
    db.close()


def _project(db, name, parent=None):
    task = db.create_task(name, task_type="non-coding")
    if parent is not None:
        with db.connection() as conn:
            conn.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (parent.id, task.id))
            conn.commit()
    return db.get_task(task.id)


def _change(db, task, text, kind="recent_change"):
    events.record_events(db, task.name, [(kind, text, None)], task_id=task.id)


def _caught_up(db, name):
    """One catch-up, shown and acknowledged, as the command does it."""
    result = broadcasts.catchup(db, name)
    broadcasts.ack_catchup(db, name, **result["ack"])
    return result


def _topics(result):
    return [b["topic"] for b in result["broadcasts"]]


def _age(db, table, where, days):
    with db.connection() as conn:
        conn.execute(
            f"UPDATE {table} SET created_at = datetime('now', 'localtime', ?) WHERE {where}",
            (f"-{days} days",),
        )
        conn.commit()


def _stored_topics(db):
    with db.connection() as conn:
        return [r[0] for r in conn.execute("SELECT topic FROM lead_broadcasts ORDER BY id")]


class TestRecordBroadcast:
    def test_every_field_round_trips(self, db):
        _project(db, "solo")
        row = broadcasts.record_broadcast(
            db, "api keys renewed", "Keys on staging were renewed at 09:00.",
            source="https://example.com/post/1", tags=["Staging", "keys", "staging"],
            sent_to=["api-release-check"], source_session="s-lead",
        )
        shown = broadcasts.catchup(db, "solo")["broadcasts"]
        assert shown == [row]
        assert (row["topic"], row["text"], row["source"], row["source_session"]) == (
            "api keys renewed", "Keys on staging were renewed at 09:00.", "https://example.com/post/1", "s-lead")
        assert row["tags"] == ["staging", "keys"], "tags are lowercased, then de-duplicated"
        assert row["sent_to"] == ["api-release-check"]
        assert row["projects"] is None

    def test_control_and_bidi_characters_are_stripped_from_every_field(self, db):
        row = broadcasts.record_broadcast(
            db, "t\x1b[31m", "a\u202eb\x07c", source="s\u2066rc", tags=["x\x1by"], sent_to=["p\u200bq"])
        assert (row["topic"], row["text"], row["source"]) == ("t [31m", "a b c", "s rc")
        assert (row["tags"], row["sent_to"]) == (["x y"], ["p q"])

    @pytest.mark.parametrize("field, value, limit", [
        ("text", "x" * 1001, "1000"),
        ("topic", "x" * 121, "120"),
        ("source", "x" * 301, "300"),
        ("tags", ["x" * 41], "40"),
        ("tags", [f"t{i}" for i in range(13)], "12"),
        ("sent_to", [f"s{i}" for i in range(51)], "50"),
    ])
    def test_too_long_is_refused_not_cut(self, db, field, value, limit):
        kwargs = {"topic": "t", "text": "news", field: value}
        with pytest.raises(ValueError, match=limit):
            broadcasts.record_broadcast(db, **kwargs)
        assert _stored_topics(db) == []

    def test_exactly_at_the_limit_is_kept(self, db):
        row = broadcasts.record_broadcast(db, "x" * 120, "y" * 1000, source="z" * 300)
        assert len(row["text"]) == 1000

    def test_empty_text_or_topic_refused(self, db):
        with pytest.raises(ValueError, match="empty"):
            broadcasts.record_broadcast(db, "topic", "   ")
        with pytest.raises(ValueError, match="topic"):
            broadcasts.record_broadcast(db, "", "text")
        assert _stored_topics(db) == []

    def test_unknown_or_empty_audience_refused(self, db):
        with pytest.raises(ValueError, match="no project named missing"):
            broadcasts.record_broadcast(db, "t", "news", projects=["missing"])
        with pytest.raises(ValueError, match="every project"):
            broadcasts.record_broadcast(db, "t", "news", projects=[])
        assert _stored_topics(db) == []


class TestAudience:
    def test_named_projects_only_reach_those(self, db):
        _project(db, "alpha")
        _project(db, "beta")
        broadcasts.record_broadcast(db, "for alpha", "only alpha", projects=["alpha"])
        broadcasts.record_broadcast(db, "for all", "everyone")
        assert _topics(broadcasts.catchup(db, "alpha")) == ["for all", "for alpha"]
        assert _topics(broadcasts.catchup(db, "beta")) == ["for all"]

    def test_the_audience_follows_a_rename(self, db):
        task = _project(db, "alpha")
        broadcasts.record_broadcast(db, "for alpha", "only alpha", projects=["alpha"])
        db.rename_task(task.id, "alpha-2")
        assert _topics(broadcasts.catchup(db, "alpha-2")) == ["for alpha"]


class TestCatchup:
    def test_first_catchup_shows_broadcasts_and_family_changes_only(self, db):
        parent = _project(db, "platform")
        _project(db, "platform-api", parent)
        sibling = _project(db, "platform-ui", parent)
        me = db.get_task_by_name("platform-api")
        unrelated = _project(db, "garden")
        _change(db, parent, "parent decided X")
        _change(db, sibling, "sibling shipped Y")
        _change(db, me, "my own change")
        _change(db, unrelated, "not family")
        _change(db, parent, "parent closed a row", kind="waiting_resolved")
        broadcasts.record_broadcast(db, "outage", "Queue down 10:00-10:30.")

        result = broadcasts.catchup(db, "platform-api")

        assert result["first_catchup"] is True
        assert result["project"] == "platform-api"
        assert _topics(result) == ["outage"]
        assert [c["what"] for c in result["family_changes"]] == ["sibling shipped Y", "parent decided X"]

    def test_parent_sees_its_forks(self, db):
        parent = _project(db, "platform")
        fork = _project(db, "platform-api", parent)
        _change(db, fork, "fork found Z")
        assert [c["what"] for c in broadcasts.catchup(db, "platform")["family_changes"]] == ["fork found Z"]

    def test_first_catchup_covers_seven_days(self, db):
        parent = _project(db, "platform")
        _project(db, "platform-api", parent)
        broadcasts.record_broadcast(db, "old", "eight days ago")
        broadcasts.record_broadcast(db, "recent", "six days ago")
        _change(db, parent, "old change")
        _change(db, parent, "recent change")
        _age(db, "lead_broadcasts", "topic = 'old'", 8)
        _age(db, "lead_broadcasts", "topic = 'recent'", 6)
        _age(db, "events", "what = 'old change'", 8)
        _age(db, "events", "what = 'recent change'", 6)

        result = broadcasts.catchup(db, "platform-api")

        assert _topics(result) == ["recent"]
        assert [c["what"] for c in result["family_changes"]] == ["recent change"]

    def test_reading_changes_nothing(self, db):
        _project(db, "solo")
        broadcasts.record_broadcast(db, "news", "something")
        assert _topics(broadcasts.catchup(db, "solo")) == ["news"]
        assert _topics(broadcasts.catchup(db, "solo")) == ["news"], "a catch-up never acknowledged is shown again"

    def test_after_an_ack_only_what_is_new(self, db):
        parent = _project(db, "platform")
        _project(db, "platform-api", parent)
        _change(db, parent, "old change")
        broadcasts.record_broadcast(db, "old", "old news")
        _caught_up(db, "platform-api")

        _change(db, parent, "new change")
        broadcasts.record_broadcast(db, "new", "new news")
        result = broadcasts.catchup(db, "platform-api")

        assert result["first_catchup"] is False
        assert _topics(result) == ["new"]
        assert [c["what"] for c in result["family_changes"]] == ["new change"]

    def test_ack_never_moves_back(self, db):
        _project(db, "solo")
        broadcasts.record_broadcast(db, "one", "first")
        stale = broadcasts.catchup(db, "solo")["ack"]
        broadcasts.record_broadcast(db, "two", "second")
        _caught_up(db, "solo")
        assert broadcasts.ack_catchup(db, "solo", **stale)["broadcast_id"] > stale["broadcast_id"]
        assert _topics(broadcasts.catchup(db, "solo")) == []

    def test_ack_refuses_negative_ids(self, db):
        _project(db, "solo")
        with pytest.raises(ValueError, match="negative"):
            broadcasts.ack_catchup(db, "solo", -1, 0)

    def test_cursor_follows_a_rename(self, db):
        task = _project(db, "old-name")
        broadcasts.record_broadcast(db, "before", "seen before the rename")
        _caught_up(db, "old-name")
        db.rename_task(task.id, "new-name")
        broadcasts.record_broadcast(db, "after", "after the rename")
        result = broadcasts.catchup(db, "new-name")
        assert result["first_catchup"] is False
        assert _topics(result) == ["after"]

    def test_cursor_goes_with_a_deleted_project(self, db):
        task = _project(db, "gone")
        _caught_up(db, "gone")
        db.delete_task(task.id)
        with db.connection() as conn:
            assert conn.execute("SELECT COUNT(*) FROM catchup_cursors").fetchone()[0] == 0

    def test_event_text_is_scrubbed_on_the_way_out(self, db):
        parent = _project(db, "platform")
        _project(db, "platform-api", parent)
        _change(db, parent, "ok\x1b[31m red \u202eevil")
        assert [c["what"] for c in broadcasts.catchup(db, "platform-api")["family_changes"]] == ["ok [31m red evil"]

    def test_unknown_project_refused(self, db):
        with pytest.raises(ValueError, match="no project"):
            broadcasts.catchup(db, "missing")


class TestPaging:
    def test_a_broadcast_backlog_comes_in_pages_and_nothing_is_skipped(self, db, monkeypatch):
        monkeypatch.setattr(broadcasts, "CATCHUP_LIMIT", 2)
        _project(db, "solo")
        for i in range(5):
            broadcasts.record_broadcast(db, f"b{i}", "news")
        pages, more = [], []
        for _ in range(3):
            result = _caught_up(db, "solo")
            pages.append(_topics(result))
            more.append(result["has_more"])
        assert pages == [["b1", "b0"], ["b3", "b2"], ["b4"]]
        assert more == [True, True, False]

    def test_an_event_backlog_comes_in_pages_while_broadcasts_are_done(self, db, monkeypatch):
        monkeypatch.setattr(broadcasts, "CATCHUP_LIMIT", 2)
        parent = _project(db, "platform")
        _project(db, "platform-api", parent)
        broadcasts.record_broadcast(db, "only", "one broadcast")
        for i in range(3):
            _change(db, parent, f"e{i}")
        first = _caught_up(db, "platform-api")
        second = _caught_up(db, "platform-api")
        assert ([c["what"] for c in first["family_changes"]], _topics(first), first["has_more"]) == (
            ["e1", "e0"], ["only"], True)
        assert ([c["what"] for c in second["family_changes"]], _topics(second), second["has_more"]) == (
            ["e2"], [], False)


class TestPrune:
    def test_only_broadcasts_past_the_window_are_deleted(self, db):
        for topic in ("old", "edge", "new"):
            broadcasts.record_broadcast(db, topic, f"{topic} news")
        _age(db, "lead_broadcasts", "topic = 'old'", 91)
        _age(db, "lead_broadcasts", "topic = 'edge'", 89)
        assert broadcasts.prune_broadcasts(db, days=90) == 1
        assert _stored_topics(db) == ["edge", "new"]

    def test_days_below_one_refused(self, db):
        broadcasts.record_broadcast(db, "t", "news")
        with pytest.raises(ValueError, match="at least 1"):
            broadcasts.prune_broadcasts(db, days=0)
        assert _stored_topics(db) == ["t"]
