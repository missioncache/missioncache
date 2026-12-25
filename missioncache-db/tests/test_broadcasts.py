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
- The lead passes a logged change on (from_event_ids) within limits the code
  holds, see TestPassOn.
- prune deletes broadcasts older than N days (N at least 1).
"""

from datetime import datetime, timedelta

import pytest

import missioncache_db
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


class TestPassOn:
    """Spec: the lead passes a logged change on to other projects by its own
    judgment (from_event_ids). It names its source, needs named projects, never
    goes back to the project it came from, reaches a project once, and past 5
    projects or 5 sends an hour it needs the user's yes."""

    @pytest.fixture
    def event(self, db):
        gateway = _project(db, "api-gateway")
        for name in ("billing", "search", "docs", "mobile", "web", "ops"):
            _project(db, name)

        def add(text="Robin approved the v2 schema"):
            _change(db, gateway, text)
            return events.list_events(db, limit=1)[0]["id"]

        return add

    @staticmethod
    def _send(db, event_id, projects=("billing",), **kwargs):
        return broadcasts.record_broadcast(
            db, "schema", "The v2 schema is approved.", projects=projects, from_event_ids=[event_id], **kwargs)

    def test_the_row_names_the_event_it_came_from(self, db, event):
        event_id = event()
        row = self._send(db, event_id, tags=["schema"])
        assert row["source"] == f"api-gateway event {event_id}"
        assert row["text"] == "api-gateway recorded: The v2 schema is approved."
        assert (row["tags"], row["from_events"]) == (["schema"], [event_id])
        assert _topics(broadcasts.catchup(db, "billing")) == ["schema"]
        assert _topics(broadcasts.catchup(db, "search")) == []

    @pytest.mark.parametrize("kwargs, match", [
        ({"projects": None}, "needs projects"),
        ({"projects": []}, "projects is empty"),
        ({"projects": ["billing", "api-gateway"]}, "do not send it back"),
        ({"projects": ["api-gateway"], "user_approved": True}, "do not send it back"),
        ({"source": "https://example.com/1"}, "leave source out"),
        ({"tags": ["User-Approved"]}, "set by the tool"),
        ({"projects": ["billing", "search", "docs", "mobile", "web", "ops"]}, "more than 5 projects"),
    ])
    def test_refused(self, db, event, kwargs, match):
        with pytest.raises(ValueError, match=match):
            self._send(db, event(), **kwargs)
        assert _stored_topics(db) == []

    def test_an_unknown_event_is_refused(self, db, event):
        with pytest.raises(ValueError, match="no event with id 999"):
            self._send(db, 999)

    def test_the_renamed_source_project_is_still_the_source(self, db, event):
        event_id = event()
        db.rename_task(db.get_task_by_name("api-gateway").id, "gateway")
        with pytest.raises(ValueError, match="do not send it back"):
            self._send(db, event_id, projects=["gateway"])

    def test_one_event_reaches_a_project_once(self, db, event):
        first, second = event(), event("Robin moved the date")
        self._send(db, first)
        with pytest.raises(ValueError, match="already went to billing"):
            self._send(db, first, projects=["search", "billing"], user_approved=True)
        self._send(db, first, projects=["search"])
        self._send(db, second)
        assert len(_stored_topics(db)) == 3

    def test_a_rename_does_not_open_the_event_again(self, db, event):
        event_id = event()
        self._send(db, event_id)
        with db.connection() as conn:
            conn.execute("UPDATE events SET project = 'gateway'")
            conn.commit()
        with pytest.raises(ValueError, match="already went to billing"):
            self._send(db, event_id)

    def test_the_users_yes_allows_more_projects(self, db, event):
        assert len(self._send(db, event(), projects=["billing", "search", "docs", "mobile", "web"])["projects"]) == 5
        row = self._send(
            db, event(), projects=["billing", "search", "docs", "mobile", "web", "ops"], user_approved=True)
        assert len(row["projects"]) == 6
        assert row["tags"] == [broadcasts.USER_APPROVED_TAG]

    def test_the_project_limit_counts_earlier_sends_of_the_same_change(self, db, event):
        event_id = event()
        self._send(db, event_id, projects=["billing", "search", "docs"])
        with pytest.raises(ValueError, match="more than 5 projects"):
            self._send(db, event_id, projects=["mobile", "web", "ops"])
        assert self._send(db, event_id, projects=["mobile", "web"])["tags"] == []
        with pytest.raises(ValueError, match="more than 5 projects"):
            self._send(db, event_id, projects=["ops"])
        assert self._send(db, event("other"), projects=["ops"])["id"]

    @pytest.mark.parametrize("text, secret", [
        ("The new token: abc123", True),
        ("api_key=abc123", True),
        ("Use ghp_" + "a" * 36, True),
        ("-----BEGIN RSA PRIVATE KEY----- x", True),
        ("access_token=abc123", True),
        ("aws_secret_access_key = abc", True),
        ('{"password": "abc123"}', True),
        ("Authorization: Basic abc", True),
        ("sent with bearer abcdef0123456789abcdef", True),
        ("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.x", True),
        ("postgres://app:abc123@db.example.com/x", True),
        ("The staging token was renewed", False),
        ("Bearer authentication-is-required now", False),
        ("See https://example.com:8443/tokens and mail a@example.com", False),
        ("Password reset works again", False),
    ])
    def test_a_secret_needs_the_users_yes(self, db, event, text, secret):
        def send(**kwargs):
            return broadcasts.record_broadcast(
                db, "keys", text, projects=["billing"], from_event_ids=[event()], **kwargs)

        if secret:
            with pytest.raises(ValueError, match="holds a secret"):
                send()
        assert send(user_approved=True)["tags"] == (["user-approved"] if secret else [])

    def test_a_secret_in_a_tag_needs_it_too(self, db, event):
        event_id = event()
        with pytest.raises(ValueError, match="holds a secret"):
            self._send(db, event_id, tags=["staging", "Token=example"])
        assert self._send(db, event_id, tags=["staging"])["tags"] == ["staging"]

    def test_the_limits_are_on_what_the_lead_wrote(self, db, event):
        """The source and the prefix the tool adds do not use up the length."""
        row = broadcasts.record_broadcast(
            db, "t", "x" * broadcasts.TEXT_MAX_CHARS, projects=["billing"], from_event_ids=[event()])
        assert len(row["text"]) > broadcasts.TEXT_MAX_CHARS

    def test_an_ordinary_broadcast_cannot_pose_as_a_pass_on(self, db, event):
        event_id = event()
        broadcasts.record_broadcast(
            db, "t", "x", source=f"api-gateway event {event_id}", tags=["passed-on"], projects=["billing"])
        assert self._send(db, event_id)["from_events"] == [event_id]

    def test_a_sixth_send_in_an_hour_needs_the_users_yes(self, db, event):
        # An ordinary broadcast is the user's own and is not counted or stopped.
        for topic in ("outage", "back"):
            broadcasts.record_broadcast(db, topic, "Queue news.", projects=["billing"])
        for i in range(5):
            self._send(db, event(f"change {i}"))
        sixth = event("change 5")
        with pytest.raises(ValueError, match="last hour"):
            self._send(db, sixth)
        broadcasts.record_broadcast(db, "outage", "Queue down.")
        self._send(db, sixth, user_approved=True)

    @pytest.mark.parametrize("minutes, refused", [(59, True), (61, False)])
    def test_the_limit_covers_the_last_hour(self, db, event, minutes, refused):
        for i in range(5):
            self._send(db, event(f"change {i}"))
        with db.connection() as conn:
            conn.execute(
                "UPDATE lead_broadcasts SET created_at = datetime('now', 'localtime', ?)", (f"-{minutes} minutes",))
            conn.commit()
        if refused:
            with pytest.raises(ValueError, match="last hour"):
                self._send(db, event("change 5"))
        else:
            self._send(db, event("change 5"))

    def test_a_new_project_gets_earlier_changes_in_one_send(self, db, event):
        """A passed-on row has an audience, so a project created later never
        sees it: the same events go out again, to the new project only."""
        first = event("Robin approved the v2 schema")
        self._send(db, first)
        _change(db, db.get_task_by_name("search"), "The index is rebuilt")
        second = events.list_events(db, limit=1)[0]["id"]
        _project(db, "late")
        assert _topics(broadcasts.catchup(db, "late")) == []

        pack = broadcasts.record_broadcast(
            db, "what is known", "Schema approved, index rebuilt.", projects=["late"], from_event_ids=[first, second])
        assert pack["source"] == f"api-gateway event {first}, search event {second}"
        assert pack["text"].startswith("Recorded by api-gateway, search: ")
        assert _topics(broadcasts.catchup(db, "late")) == ["what is known"]
        # Every event of the pack counts as sent there, the first and the last.
        for event_id in (first, second):
            with pytest.raises(ValueError, match=f"event {event_id} already went to late"):
                self._send(db, event_id, projects=["late"])

    def test_a_pack_is_refused_whole(self, db, event):
        ids = [event(f"change {i}") for i in range(6)]

        def send(event_ids, project="billing"):
            broadcasts.record_broadcast(db, "t", "x", projects=[project], from_event_ids=event_ids)

        with pytest.raises(ValueError, match="at most 5 events"):
            send(ids)
        with pytest.raises(ValueError, match="from_event_ids is empty"):
            send([])
        _change(db, db.get_task_by_name("billing"), "own news")
        own = events.list_events(db, limit=1)[0]["id"]
        with pytest.raises(ValueError, match="do not send it back"):
            send([ids[0], own])
        assert _stored_topics(db) == []
        send(ids[:5])


def test_a_name_two_open_projects_share_is_refused(db, tmp_path):
    """Names are unique per repo only. A completed one with the name is fine,
    also when it is the newer one and the open one is paused."""
    both = []
    for repo in ("one", "two"):
        (tmp_path / repo).mkdir()
        both.append(db.create_task("billing", task_type="coding", repo_id=db.add_repo(str(tmp_path / repo))))
    first, task = both
    with pytest.raises(ValueError, match="more than one open project is named billing"):
        broadcasts.record_broadcast(db, "t", "news", projects=["billing"])
    assert _stored_topics(db) == []
    db.update_task_status(first.id, "paused")
    with pytest.raises(ValueError, match="more than one open project"):
        broadcasts.record_broadcast(db, "t", "news", projects=["billing"])
    db.update_task_status(task.id, "completed")
    assert broadcasts.record_broadcast(db, "t", "news", projects=["billing"])["projects"] == [first.id]
    # The catch-up of that name reads the same project.
    assert _topics(broadcasts.catchup(db, "billing")) == ["t"]


def test_a_new_project_with_a_finished_ones_name_is_another_project(db):
    """It was not told, so the lead must not see its name in what it sent, and
    what the finished one logged can go to it."""
    old = _project(db, "billing")
    broadcasts.record_broadcast(db, "t", "news", projects=["billing"])
    _change(db, old, "Schema approved")
    event_id = events.list_events(db, limit=1)[0]["id"]
    db.update_task_status(old.id, "completed")
    assert broadcasts.list_broadcasts(db)[0]["projects"] == ["billing"]
    new = _project(db, "billing")
    assert broadcasts.list_broadcasts(db)[0]["projects"] == []
    row = broadcasts.record_broadcast(db, "t2", "news", projects=["billing"], from_event_ids=[event_id])
    assert row["projects"] == [new.id]


def test_the_sessions_to_send_to_are_bound_to_the_project_by_id(db, monkeypatch):
    """A completed project's session is still bound to a name that a new
    project took, and a project can be named like another one's second session."""
    old = _project(db, "billing")
    db.update_task_status(old.id, "completed")
    new, second = _project(db, "billing"), _project(db, "billing-2")
    live = {"billing": ["s-old", "s-new", "s-no-id", "s-unbound", "s-no-name"], "billing-2": ["s-second"]}
    bound = {"s-old": {"taskId": old.id}, "s-new": {"taskId": new.id}, "s-no-id": {"projectName": "billing"},
             "s-no-name": {"taskId": new.id}, "s-second": {"taskId": second.id}}
    monkeypatch.setattr(missioncache_db, "live_sessions_for_project", lambda name, exclude_session_id=None: [
        {"session_id": sid, "title": "billing-2"} for sid in live[name] if sid != exclude_session_id])
    monkeypatch.setattr(missioncache_db, "read_session_binding", lambda sid: (sid in bound, bound.get(sid)))
    monkeypatch.setattr(missioncache_db.resume_sessions, "shown_name",
                        lambda sid: None if sid == "s-no-name" else (f"name of {sid}", LONG_AGO))
    assert broadcasts.project_sessions(db, [new.id]) == [{"project": "billing", "title": "name of s-new"}]
    assert broadcasts.project_sessions(db, [new.id, second.id], "s-new") == [
        {"project": "billing-2", "title": "name of s-second"}]


LONG_AGO = "2020-01-01 00:00:00"


class TestUnseenBySession:
    """Spec: a delivery counts as seen for the session it reached, by id. A
    title passes to the next session of the project. A delivery with no id on
    record counts for the sessions that had started by then."""

    @staticmethod
    def _session(db, sid, started):
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO resume_sessions (session_id, cwd, auto_name, first_seen_at, last_seen_at) "
                "VALUES (?, '/x', 'x', ?, '2030-01-01 00:00:00')", (sid, started))
            conn.commit()

    def test_a_later_session_has_not_seen_what_an_earlier_one_got(self, db):
        task = _project(db, "billing")
        self._session(db, "s-old", "2020-01-01 00:00:00")
        self._session(db, "s-new", "2099-01-01 00:00:00")
        row = broadcasts.record_broadcast(db, "t", "news", sent_to=["billing"])
        assert broadcasts.unseen_broadcasts(db, task, "s-old")["count"] == 0
        new = broadcasts.unseen_broadcasts(db, task, "s-new")
        assert (new["count"], new["newest"]) == (1, row["id"])
        # A session with no start on record keeps the title rule.
        assert broadcasts.unseen_broadcasts(db, task, "s-unknown")["count"] == 0
        assert broadcasts.unseen_broadcasts(db, task)["count"] == 0

    @staticmethod
    def _live(monkeypatch, shown):
        """Live sessions, newest activity first: sid -> (name shown, since)."""
        monkeypatch.setattr(missioncache_db, "live_sessions_all", lambda: [{"session_id": sid} for sid in shown])
        monkeypatch.setattr(missioncache_db.resume_sessions, "shown_name", shown.get)

    def test_only_the_session_it_reached_has_it(self, db, monkeypatch):
        """An older session of the project, closed when the update went out and
        resumed later, did not get it."""
        task = _project(db, "billing")
        for sid in ("s-closed", "s-open"):
            self._session(db, sid, "2020-01-01 00:00:00")
        self._live(monkeypatch, {"s-stale": ("repo-1a", LONG_AGO), "s-open": ("billing", LONG_AGO), "s-odd": None})
        row = broadcasts.record_broadcast(db, "t", "news")
        broadcasts.mark_delivered(db, row["id"], ["billing"])

        def waiting(sid=None, project=task):
            return broadcasts.unseen_broadcasts(db, project, sid)["count"]

        assert (waiting("s-open"), waiting("s-closed"), waiting()) == (0, 1, 0)
        # A later delivery to a second session keeps the first one's.
        self._live(monkeypatch, {"s-closed": ("billing-2", LONG_AGO)})
        broadcasts.mark_delivered(db, row["id"], ["billing-2"])
        assert (waiting("s-open"), waiting("s-closed")) == (0, 0)
        # The session keeps what it got when it moves to another project.
        assert waiting("s-open", _project(db, "search")) == 0

    @pytest.mark.parametrize("shown", [
        {"s-next": ("billing", "2099-01-01 00:00:00")},
        {"s-next": ("billing", LONG_AGO), "s-twin": ("billing", LONG_AGO)},
        {"s-next": ("billing", None)},
        {},
    ], ids=["took the title later", "two share it", "no time on record", "closed"])
    def test_a_delivery_nobody_can_be_named_for_stays_waiting(self, db, monkeypatch, shown):
        """The session that got it closed, and another one holds its title when
        the delivery is recorded: that one did not get the update."""
        task = _project(db, "billing")
        self._session(db, "s-next", "2020-01-01 00:00:00")
        row = broadcasts.record_broadcast(db, "t", "news")
        self._live(monkeypatch, shown)
        broadcasts.mark_delivered(db, row["id"], ["billing"])
        assert broadcasts.unseen_broadcasts(db, task, "s-next")["count"] == 1
        assert broadcasts.unseen_broadcasts(db, task)["count"] == 0

    def test_a_title_taken_in_the_same_second_proves_nothing(self, db, monkeypatch):
        task = _project(db, "billing")
        row = broadcasts.record_broadcast(db, "t", "news")
        self._live(monkeypatch, {"s-next": ("billing", row["created_at"])})
        broadcasts.mark_delivered(db, row["id"], ["billing"])
        assert broadcasts.unseen_broadcasts(db, task, "s-next")["count"] == 1

    def test_recording_a_delivery_again_keeps_the_session(self, db, monkeypatch):
        task = _project(db, "billing")
        row = broadcasts.record_broadcast(db, "t", "news")
        self._live(monkeypatch, {"s-open": ("billing", LONG_AGO)})
        broadcasts.mark_delivered(db, row["id"], ["billing"])
        self._live(monkeypatch, {})
        broadcasts.mark_delivered(db, row["id"], ["billing"])
        assert broadcasts.unseen_broadcasts(db, task, "s-open")["count"] == 0

    def test_a_table_from_before_the_columns_gets_them(self, tmp_path):
        path = tmp_path / "old.db"
        db = TaskDB(db_path=path)
        broadcasts.record_broadcast(db, "t", "old news", sent_to=["billing"])
        with db.connection() as conn:
            for column in ("from_events", "delivered_sessions"):
                conn.execute(f"ALTER TABLE lead_broadcasts DROP COLUMN {column}")
            conn.commit()
        db.close()
        db = TaskDB(db_path=path)
        task = _project(db, "billing")
        assert broadcasts.unseen_broadcasts(db, task, "s-any")["count"] == 0
        assert broadcasts.list_broadcasts(db)[0]["from_events"] is None
        db.close()

    def test_the_sender_has_nothing_waiting_from_itself(self, db):
        task = _project(db, "billing")
        broadcasts.record_broadcast(db, "t", "news", source_session="s-lead")
        assert broadcasts.unseen_broadcasts(db, task, "s-lead")["count"] == 0
        assert broadcasts.unseen_broadcasts(db, task, "s-other")["count"] == 1
        # No sender on record: still counted for a known session.
        broadcasts.record_broadcast(db, "t2", "news")
        assert broadcasts.unseen_broadcasts(db, task, "s-lead")["count"] == 1


class TestListBroadcasts:
    def test_newest_first_with_project_names(self, db):
        _project(db, "billing")
        broadcasts.record_broadcast(db, "one", "for billing", projects=["billing"])
        broadcasts.record_broadcast(db, "two", "for all")
        assert [(b["topic"], b["projects"]) for b in broadcasts.list_broadcasts(db)] == [
            ("two", None), ("one", ["billing"])]
        assert [b["topic"] for b in broadcasts.list_broadcasts(db, limit=1)] == ["two"]

    def test_since_leaves_older_ones_out(self, db):
        broadcasts.record_broadcast(db, "old", "x")
        broadcasts.record_broadcast(db, "new", "y")
        _age(db, "lead_broadcasts", "topic = 'old'", 3)
        since = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        assert [b["topic"] for b in broadcasts.list_broadcasts(db, since=since)] == ["new"]
        with pytest.raises(ValueError, match="since"):
            broadcasts.list_broadcasts(db, since="yesterday")
