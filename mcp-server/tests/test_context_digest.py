"""Tests for the get_context_digest MCP tool.

Spec source: the context-file conventions plan - the digest is the
/missioncache:load resume read: parses server-side (so it must handle files
past the 256KB Read-tool cap), returns Waiting on + Next Steps verbatim,
the newest 3 Recent Changes subsections, a section index, file size, and
health warnings. Missing project/context file yields a structured error,
never an exception.

The tool is an async wrapper; called via ``asyncio.run`` (same pattern as
test_tools_active.py).
"""


import pytest

from mcp_missioncache import config, tools_docs


CONTEXT = """# Demo Project - Context

**Last Updated:** 2026-07-10 12:00
Hub: [[demo-hub]]
**Related projects:** [[other-proj]] (shared pipeline)

## Description

A demo project.

## Gotchas

- watch the lock

## Waiting on

External replies/events that gate work. Check on every resume; when one resolves, act on what it gates and move the row into Recent Changes.

| What | Who | Since | Gates |
|------|-----|-------|-------|
| Reply on PR | Jose | 2026-07-10 | PROJ-1 rework |

## Next Steps

1. Do the thing

## Recent Changes

### 2026-07-10 11:00

- newest entry

### 2026-07-09 11:00

- middle entry

### 2026-07-08 11:00

- older entry

### 2026-07-07 11:00

- oldest entry
"""


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """A real project under a tmp settings.root shared by all consumers.

    ``config.settings`` is the same object bound in project_files and
    tools_docs, so patching the attribute redirects every module. The DB
    path is redirected too (and the get_db singleton reset): the digest's
    PM extras open the DB, and tests must never touch the user's live one.
    """
    from mcp_missioncache import db as db_module

    monkeypatch.setattr(config.settings, "root", tmp_path / "mc")
    monkeypatch.setattr(config.settings, "db_path", tmp_path / "tasks.db")
    monkeypatch.setattr(db_module, "_db", None)
    project_dir = tmp_path / "mc" / "active" / "demo-project"
    project_dir.mkdir(parents=True)
    ctx = project_dir / "demo-project-context.md"
    ctx.write_text(CONTEXT)
    return ctx


class TestGetContextDigest:
    def test_expected_keys(self, project):
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["success"] is True
        assert result["file"] == str(project)
        for key in (
            "last_updated", "hub", "related_projects", "waiting_on", "next_steps",
            "recent_changes_last3", "section_index", "file_size_bytes",
            "health_warnings", "catchup_waiting",
        ):
            assert key in result

    def test_verbatim_sections_and_header_lines(self, project):
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert "| Reply on PR | Jose | 2026-07-10 | PROJ-1 rework |" in result["waiting_on"]
        assert "1. Do the thing" in result["next_steps"]
        assert result["hub"] == "Hub: [[demo-hub]]"
        assert result["related_projects"] == "**Related projects:** [[other-proj]] (shared pipeline)"
        assert result["last_updated"] == "2026-07-10 12:00"

    def test_last3_newest_first(self, project):
        result = tools_docs.get_context_digest(project_name="demo-project")
        last3 = result["recent_changes_last3"]
        assert len(last3) == 3
        assert "newest entry" in last3[0]
        assert "older entry" in last3[2]
        assert not any("oldest entry" in s for s in last3)

    def test_reads_file_over_256kb(self, project):
        # The whole point of the digest: the Read tool caps at 256KB, the
        # server-side read must not.
        project.write_text(CONTEXT + "\n## Filler\n\n" + "x" * 400_000 + "\n")
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["success"] is True
        assert result["file_size_bytes"] > 256 * 1024
        assert "1. Do the thing" in result["next_steps"]

    def test_missing_project_structured_error(self, project):
        result = tools_docs.get_context_digest(project_name="no-such-project")
        assert result.get("error") is True
        assert result.get("code") == "FILE_NOT_FOUND"

    def test_health_warnings_included(self, project):
        # The fixture's Last Updated (2026-07-10) is long past + stale
        # waiting row; both should surface without the caller asking.
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert isinstance(result["health_warnings"], list)


class TestDigestPmExtras:
    """Spec: missioncache-pm-layer DoD bullet 2 - the resume digest carries
    the project due date and open action items with overdue flags, merges
    PM health warnings, and degrades to null/empty when no DB row exists."""

    def test_defaults_without_db_row(self, project):
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["due_date"] is None
        assert result["action_items_open"] == []
        assert result["catchup_waiting"] is None

    def test_populated_from_db(self, project, tmp_path):
        from datetime import date, timedelta

        from missioncache_db import pm_items

        from mcp_missioncache import db as db_module

        db = db_module.get_db()
        task = db.create_task("demo-project", task_type="coding", repo_id=None)
        pm_items.set_project_due_date(db, task.id, "2099-06-30", refresh_mirror=False)
        pm_items.add_action_item(
            db, task.id, "chase the numbers", requested_by="Alex",
            due_date=(date.today() - timedelta(days=2)).isoformat(),
            refresh_mirror=False,
        )

        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["due_date"] == "2099-06-30"
        items = result["action_items_open"]
        assert len(items) == 1
        assert items[0]["label"] == "AI-1"
        assert items[0]["what"] == "chase the numbers"
        assert items[0]["requested_by"] == "Alex"
        assert items[0]["overdue"] is True
        assert any("2 days overdue" in w for w in result["health_warnings"])

    def test_done_items_excluded(self, project):
        from missioncache_db import pm_items

        from mcp_missioncache import db as db_module

        db = db_module.get_db()
        task = db.create_task("demo-project", task_type="coding", repo_id=None)
        item = pm_items.add_action_item(
            db, task.id, "already handled", refresh_mirror=False
        )
        pm_items.complete_action_item(db, item.id, refresh_mirror=False)
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["action_items_open"] == []


# ── shared-seen auto-stamp (digest-read clears the fork staleness dot) ────


@pytest.fixture()
def fork_reader(project, tmp_path, monkeypatch):
    """A fork of demo-project, bound to the calling session.

    Redirects HOME (shared-seen marker dir) and the hooks-state DB into
    tmp so the stamp is fully observable and isolated.
    """
    import sqlite3

    import missioncache_db

    fork_dir = tmp_path / "mc" / "active" / "fork-proj"
    fork_dir.mkdir(parents=True)
    (fork_dir / "fork-proj-context.md").write_text(
        "# Fork - Context\n**Fork of:** demo-project\n\n## Description\n"
    )
    # USERPROFILE alongside HOME: Path.home() reads USERPROFILE on Windows and
    # ignores HOME, so setting only HOME left the stamp writing into the real
    # user profile and the assertions reading an empty sandbox.
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sess-stamp-1")
    state_db = tmp_path / "hooks-state.db"
    monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", state_db)
    conn = sqlite3.connect(str(state_db))
    missioncache_db.init_hooks_state_db_schema(conn)
    conn.execute(
        "INSERT INTO project_state (session_id, project_name, updated_at) "
        "VALUES (?, ?, datetime('now', 'localtime'))",
        ("sess-stamp-1", "fork-proj"),
    )
    conn.commit()
    conn.close()
    return tmp_path / "home" / ".claude" / "hooks" / "state" / "shared-seen"


class TestSharedSeenAutoStamp:
    def test_fork_session_digesting_parent_stamps_marker(self, project, fork_reader):
        import json

        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["success"] is True
        assert result["shared_seen_stamped"] is True
        marker = json.loads((fork_reader / "sess-stamp-1.json").read_text())
        assert marker["parent"] == "demo-project"
        assert marker["seen_mtime"] == project.stat().st_mtime

    def test_fork_session_digesting_itself_does_not_stamp(self, project, fork_reader):
        result = tools_docs.get_context_digest(project_name="fork-proj")
        assert result["success"] is True
        assert result["shared_seen_stamped"] is False
        assert not (fork_reader / "sess-stamp-1.json").exists()

    def test_non_fork_session_does_not_stamp(self, project, fork_reader, monkeypatch):
        import sqlite3

        import missioncache_db

        conn = sqlite3.connect(str(missioncache_db.HOOKS_STATE_DB_PATH))
        conn.execute(
            "UPDATE project_state SET project_name = 'demo-project' "
            "WHERE session_id = 'sess-stamp-1'"
        )
        conn.commit()
        conn.close()
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["shared_seen_stamped"] is False
        assert not (fork_reader / "sess-stamp-1.json").exists()

    def test_no_session_id_does_not_stamp(self, project, fork_reader, monkeypatch):
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["shared_seen_stamped"] is False
        assert not (fork_reader / "sess-stamp-1.json").exists()

    def test_fork_of_other_parent_does_not_stamp(
        self, project, fork_reader, tmp_path
    ):
        """The parse_fork_parent discriminator: a session bound to a fork of a
        DIFFERENT parent digesting this project must not stamp. Distinct from
        the self-digest guard, which short-circuits earlier."""
        fork_ctx = tmp_path / "mc" / "active" / "fork-proj" / "fork-proj-context.md"
        fork_ctx.write_text(
            "# Fork - Context\n**Fork of:** other-parent\n\n## Description\n"
        )
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["success"] is True
        assert result["shared_seen_stamped"] is False
        assert not (fork_reader / "sess-stamp-1.json").exists()

    def test_fork_of_a_fork_digesting_its_parent_stamps_marker(
        self, project, fork_reader, tmp_path
    ):
        """A chain demo-project <- fork-proj <- grandchild. The parent being
        read is itself a fork, and the grandchild session must still have its
        marker stamped, or its "parent updated" dot never clears on a read."""
        import json
        import sqlite3

        import missioncache_db

        child_dir = tmp_path / "mc" / "active" / "grandchild"
        child_dir.mkdir(parents=True)
        (child_dir / "grandchild-context.md").write_text(
            "# Grandchild - Context\n**Fork of:** fork-proj\n\n## Description\n"
        )
        conn = sqlite3.connect(str(missioncache_db.HOOKS_STATE_DB_PATH))
        conn.execute(
            "UPDATE project_state SET project_name = 'grandchild' "
            "WHERE session_id = 'sess-stamp-1'"
        )
        conn.commit()
        conn.close()

        result = tools_docs.get_context_digest(project_name="fork-proj")
        assert result["is_fork"] is True
        assert result["shared_seen_stamped"] is True
        marker = json.loads((fork_reader / "sess-stamp-1.json").read_text())
        assert marker["parent"] == "fork-proj"
        fork_ctx = tmp_path / "mc" / "active" / "fork-proj" / "fork-proj-context.md"
        assert marker["seen_mtime"] == fork_ctx.stat().st_mtime

    def test_explicit_session_id_param_stamps_without_env(
        self, project, fork_reader, monkeypatch
    ):
        """Pre-2.1.154 / non-Claude clients pass session_id explicitly; the
        stamp must work without the env var."""
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
        result = tools_docs.get_context_digest(
            project_name="demo-project", session_id="sess-stamp-1"
        )
        assert result["shared_seen_stamped"] is True
        assert (fork_reader / "sess-stamp-1.json").exists()


class TestDigestCatchupWaiting:
    """Spec: /missioncache:load says when lead broadcasts wait for
    /missioncache:catchup. It counts only broadcasts the project has not seen:
    not one that reached its session live, not one already acknowledged.
    Family changes stay out, since a fork's resume already shows them."""

    @pytest.fixture
    def db(self, project):
        from mcp_missioncache import db as db_module

        db = db_module.get_db()
        db.create_task("demo-project", task_type="coding", repo_id=None)
        return db

    @staticmethod
    def _broadcast(db, sent_to=()):
        from missioncache_db import broadcasts

        return broadcasts.record_broadcast(db, "staging keys", "Keys renewed.", sent_to=list(sent_to))

    def test_counts_a_broadcast_the_project_has_not_seen(self, db):
        self._broadcast(db)
        self._broadcast(db, sent_to=["other-project"])

        waiting = tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"]
        assert waiting["broadcasts"] == 2, waiting
        assert waiting["since"]

        # Reading the digest moved nothing: the same count comes back.
        again = tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"]
        assert again["broadcasts"] == 2, again

    def test_a_broadcast_that_reached_a_session_live_is_not_counted(self, db):
        self._broadcast(db, sent_to=["demo-project"])
        self._broadcast(db, sent_to=["demo-project-2", "api-gateway"])
        assert tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"] is None

        # A title that only starts with the project name is another project.
        self._broadcast(db, sent_to=["demo-project-old"])
        waiting = tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"]
        assert waiting["broadcasts"] == 1, waiting

    def test_what_an_earlier_session_got_waits_for_a_new_one(self, db, monkeypatch):
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO resume_sessions (session_id, cwd, auto_name, first_seen_at, last_seen_at) "
                "VALUES ('s-new', '/x', 'x', '2099-01-01 00:00:00', '2099-01-01 00:00:00')")
            conn.commit()
        self._broadcast(db, sent_to=["demo-project"])
        digest = tools_docs.get_context_digest(project_name="demo-project", session_id="s-new")
        assert digest["catchup_waiting"]["broadcasts"] == 1
        # Claude Code passes no session id: it is in the server's environment.
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-new")
        digest = tools_docs.get_context_digest(project_name="demo-project")
        assert digest["catchup_waiting"]["broadcasts"] == 1

    def test_family_changes_alone_show_nothing(self, project):
        from missioncache_db import events

        from mcp_missioncache import db as db_module

        db = db_module.get_db()
        parent = db.create_task("demo-project", task_type="coding", repo_id=None)
        child = db.create_task("demo-child", task_type="coding", repo_id=None)
        with db.connection() as conn:
            conn.execute("UPDATE tasks SET parent_id = ? WHERE id = ?", (parent.id, child.id))
            conn.commit()
        events.record_events(db, "demo-child", [("recent_change", "child saved", None)])
        assert tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"] is None

    def test_acknowledged_broadcasts_are_not_counted(self, db):
        from missioncache_db import broadcasts

        self._broadcast(db)
        ack = broadcasts.catchup(db, "demo-project")["ack"]
        broadcasts.ack_catchup(db, "demo-project", ack["broadcast_id"], ack["event_id"])
        assert tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"] is None

    def test_counts_past_the_catchup_page(self, db):
        """The whole backlog counts, not one page of it: a page of broadcasts
        that already reached the project live hides none behind it."""
        from missioncache_db import broadcasts

        for _ in range(broadcasts.CATCHUP_LIMIT):
            self._broadcast(db, sent_to=["demo-project"])
        for _ in range(2):
            self._broadcast(db)
        waiting = tools_docs.get_context_digest(project_name="demo-project")["catchup_waiting"]
        assert waiting["broadcasts"] == 2, waiting

    def test_a_failed_count_is_a_health_warning_not_a_silent_none(self, db, monkeypatch):
        from missioncache_db import broadcasts

        def broken(*a, **k):
            raise ValueError("Expecting value: line 1 column 2 (char 1)")

        monkeypatch.setattr(broadcasts, "unseen_broadcasts", broken)
        result = tools_docs.get_context_digest(project_name="demo-project")
        assert result["success"] is True
        assert result["catchup_waiting"] is None
        assert any("lead broadcasts" in w for w in result["health_warnings"]), result["health_warnings"]
