"""Integration tests for session_start, pre_compact, and the prompt hooks.

Tests mock missioncache_db and use tmp_path for file I/O.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from functools import partial
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


# ── shared helpers ────────────────────────────────────────────────────────


def _patch_stdin_payload(monkeypatch, payload: dict) -> None:
    """Replace ``sys.stdin`` with a real OS pipe carrying ``payload`` as JSON.

    ``session_start.get_session_context`` polls ``sys.stdin`` via
    ``select.select`` to peek without blocking. ``select.select`` requires
    a real file descriptor (``fileno()``), which ``io.StringIO`` does not
    expose - hence the OS pipe instead of a StringIO. The write end is
    closed immediately so ``json.load`` sees EOF after the payload.
    """
    import os as _os
    import sys as _sys

    r, w = _os.pipe()
    _os.write(w, json.dumps(payload).encode())
    _os.close(w)
    monkeypatch.setattr(_sys, "stdin", _os.fdopen(r, "r"))


# ── session_start ─────────────────────────────────────────────────────────


class TestSessionStart:
    def test_find_task_for_cwd_integration(self, tmp_path, monkeypatch, capsys):
        """session_start calls find_task_for_cwd and outputs context for a match."""
        # Redirect Path.home() so state-file writes land in tmp_path, not
        # the real ~/.claude/hooks/state/ (prevents test pollution).
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        # Build a mock task
        mock_task = SimpleNamespace(
            id=1,
            name="my-task",
            status="active",
            jira_key=None,
            repo_id=10,
            full_path="active/my-task",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        mock_db.get_task_time.return_value = 0
        mock_db.format_duration.return_value = "0m"

        monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-42")
        monkeypatch.setattr("os.getcwd", lambda: "/fake/repo")

        # Real (empty) data root: a bare MagicMock root would make every
        # .exists() truthy on the MISSIONCACHE_ROOT resolution path.
        with patch.dict("sys.modules", {"missioncache_db": MagicMock(TaskDB=lambda: mock_db, MISSIONCACHE_ROOT=tmp_path / "mcroot-empty")}):
            # Re-import to pick up mocked module
            import importlib
            import hooks.session_start as mod

            importlib.reload(mod)
            mod.main()

        output = capsys.readouterr().out
        assert "my-task" in output
        assert "Active Task Detected" in output

    def test_writes_cwd_session_pointer(self, tmp_path, monkeypatch):
        """write_cwd_session_pointer records {sessionId, cwd, updatedAt} keyed by cwd."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        fake_cwd = tmp_path / "some" / "repo"
        fake_cwd.mkdir(parents=True)
        monkeypatch.chdir(fake_cwd)

        import importlib
        import hooks.session_start as mod

        importlib.reload(mod)
        mod.write_cwd_session_pointer("abc-123")

        from hooks import session_start as _ss
        cwd_key = _ss._cwd_key(fake_cwd)
        pointer_file = tmp_path / ".claude" / "hooks" / "state" / "cwd-session" / f"{cwd_key}.json"
        assert pointer_file.exists()

        data = json.loads(pointer_file.read_text())
        assert data["sessionId"] == "abc-123"
        assert data["cwd"] == str(fake_cwd)
        assert "updatedAt" in data

    def test_cwd_session_pointer_skipped_when_no_session_id(self, tmp_path, monkeypatch):
        """Empty session_id is a no-op - no file created."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.chdir(tmp_path)

        import importlib
        import hooks.session_start as mod

        importlib.reload(mod)
        mod.write_cwd_session_pointer("")

        pointer_dir = tmp_path / ".claude" / "hooks" / "state" / "cwd-session"
        # Directory should not be created when session_id is empty.
        assert not pointer_dir.exists()

    def test_outputs_context_message(self, tmp_path, monkeypatch, capsys):
        """session_start prints context including task name and status."""
        # Redirect Path.home() so state-file writes land in tmp_path, not
        # the real ~/.claude/hooks/state/ (prevents test pollution).
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        mock_task = SimpleNamespace(
            id=5,
            name="context-task",
            status="active",
            jira_key="PROJ-999",
            repo_id=1,
            full_path="active/context-task",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        mock_db.get_task_time.return_value = 3600
        mock_db.format_duration.return_value = "1h 0m"

        monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-99")
        monkeypatch.setattr("os.getcwd", lambda: "/repo")

        # Real (empty) data root - see test_find_task_for_cwd_integration.
        with patch.dict("sys.modules", {"missioncache_db": MagicMock(TaskDB=lambda: mock_db, MISSIONCACHE_ROOT=tmp_path / "mcroot-empty")}):
            import importlib
            import hooks.session_start as mod

            importlib.reload(mod)
            mod.main()

        output = capsys.readouterr().out
        assert "context-task" in output
        assert "PROJ-999" in output
        assert "1h 0m" in output


class TestSessionStartStrictBinding:
    """A session is bound to a project ONLY by an explicit action
    (/missioncache:load, /missioncache:new) or by sitting under
    ~/.missioncache/active/<task>/. The old "inherit whatever project last
    ran in this cwd" path was removed because a repo root is shared across
    unrelated work: inheriting on cwd alone silently mis-attributed
    heartbeats/time to a repo-mate task and self-perpetuated across sessions.

    These tests pin the new contract: resume does NOT auto-bind, and instead
    surfaces a one-line hint nudging the user to /missioncache:load.
    """

    @staticmethod
    def _redirect_state(monkeypatch, home: Path) -> Path:
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        db_path = home / ".claude" / "hooks-state.db"
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", db_path)
        return db_path

    @classmethod
    def _seed_project_state(cls, home: Path, rows: list[tuple[str, str]]) -> Path:
        import sqlite3 as _sqlite3
        from missioncache_db import init_hooks_state_db_schema  # type: ignore[import-not-found]

        db_path = home / ".claude" / "hooks-state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = _sqlite3.connect(str(db_path))
        try:
            init_hooks_state_db_schema(conn)
            conn.executemany(
                "INSERT INTO project_state (session_id, project_name) VALUES (?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        return db_path

    def _reload_module(self):
        import importlib
        import hooks.session_start as mod

        importlib.reload(mod)
        return mod

    # ── regression: resume no longer auto-inherits a repo-mate project ────

    def test_resume_does_not_inherit_previous_cwd_owner_project(
        self, tmp_path, monkeypatch
    ):
        """THE bug: a new session resuming at a repo root where a previous
        session was bound to project X must NOT inherit X - neither in
        project_state nor as a projects/<sid>.json pointer. This is what
        leaked unrelated sessions' heartbeats onto a repo-mate task.
        """
        import sqlite3 as _sqlite3

        db_path = self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "new-sid", "source": "resume"}
        )

        # Previous session "prev-sid" owned this cwd and was bound to "avc".
        # Under the old inherit logic, new-sid would copy "avc".
        from hooks import session_start as _ss
        cwd_key = _ss._cwd_key(cwd)
        pointer_dir = tmp_path / ".claude" / "hooks" / "state" / "cwd-session"
        pointer_dir.mkdir(parents=True, exist_ok=True)
        (pointer_dir / f"{cwd_key}.json").write_text(
            json.dumps({"sessionId": "prev-sid", "cwd": str(cwd), "updatedAt": "x"})
        )
        self._seed_project_state(tmp_path, [("prev-sid", "avc")])

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = []  # keep the hint path quiet here
        # get_task_by_name=None makes the OLD inherit's cwd-compat gate fall to
        # its conservative "inherit anyway" branch, so the old code WOULD bind
        # avc onto new-sid. This is what makes the assertion below a real
        # regression check: it fails against the pre-fix code, passes after.
        mock_db.get_task_by_name.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        # new-sid must have NO project_state row...
        conn = _sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT project_name FROM project_state WHERE session_id = ?",
                ("new-sid",),
            ).fetchone()
        finally:
            conn.close()
        assert row is None, "resume must NOT auto-bind a repo-mate project"

        # ...and NO per-session pointer (which would route heartbeats).
        pointer = (
            tmp_path / ".claude" / "hooks" / "state" / "projects" / "new-sid.json"
        )
        assert not pointer.exists(), "resume must NOT write projects/<sid>.json"

    def test_resume_emits_hint_when_repo_has_active_projects(
        self, tmp_path, monkeypatch, capsys
    ):
        """Replacement for the inherit: on an unbound resume, nudge the user
        to /missioncache:load instead of guessing."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "new-sid", "source": "resume"}
        )

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = [
            SimpleNamespace(id=7, path=str(cwd), short_name="repo")
        ]
        mock_db.get_active_tasks.return_value = [
            SimpleNamespace(name="billing-migration"),
            SimpleNamespace(name="nightly-ci"),
        ]
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "billing-migration" in out
        assert "/missioncache:load" in out
        # It must call get_active_tasks scoped to the matched repo, not globally.
        mock_db.get_active_tasks.assert_called_once_with(7)

    def test_fork_emits_hint_when_unbound(self, tmp_path, monkeypatch, capsys):
        """Spec: a fork (source "fork" since Claude Code 2.1.214) is a
        continuation like resume, so an unbound fork gets the same bind hint."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(monkeypatch, {"session_id": "fork-sid", "source": "fork"})

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = [
            SimpleNamespace(id=7, path=str(cwd), short_name="repo")
        ]
        mock_db.get_active_tasks.return_value = [SimpleNamespace(name="billing-migration")]
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "billing-migration" in out
        assert "/missioncache:load" in out

    def test_subagent_session_start_prints_nothing(self, tmp_path, monkeypatch, capsys):
        """Spec: Claude Code 2.1.323 sends agent_id on the post-compaction
        SessionStart of a subagent, with the parent's session id. The
        parent's project block and pointers are not the subagent's, so the
        hook must stay silent and write nothing for it."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch,
            {"session_id": "parent-sid", "source": "compact", "agent_id": "agent-1"},
        )

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = SimpleNamespace(
            id=1, name="alpha", status="active", jira_key=None, full_path=None
        )
        mock_db.get_task_time.return_value = 0
        mock_db.format_duration.return_value = "0m"
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        assert capsys.readouterr().out == ""
        assert not mock_db.find_task_for_cwd.called
        pointer_dir = tmp_path / ".claude" / "hooks" / "state" / "cwd-session"
        assert not pointer_dir.exists() or not any(pointer_dir.iterdir())

    def test_compact_emits_hint_when_unbound(self, tmp_path, monkeypatch, capsys):
        """A compact normally keeps the same session_id, so a bound session
        resolves via find_task_for_cwd and skips this branch. But if a
        compacted session has no binding (e.g. never bound, or a future
        Claude Code re-mints the id on compact), it gets the same nudge as
        resume rather than a silent blank statusline."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "new-sid", "source": "compact"}
        )

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = [
            SimpleNamespace(id=7, path=str(cwd), short_name="repo")
        ]
        mock_db.get_active_tasks.return_value = [
            SimpleNamespace(name="billing-migration")
        ]
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "billing-migration" in out
        assert "/missioncache:load" in out

    def test_no_hint_on_startup(self, tmp_path, monkeypatch, capsys):
        """The hint is scoped to continuation events (resume/compact). A fresh
        startup in a repo with active projects stays silent (no inherit, no
        nudge)."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "new-sid", "source": "startup"}
        )

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = [
            SimpleNamespace(id=7, path=str(cwd), short_name="repo")
        ]
        mock_db.get_active_tasks.return_value = [SimpleNamespace(name="avc")]
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "/missioncache:load" not in out
        mock_db.get_active_tasks.assert_not_called()

    def test_no_hint_when_task_resolves(self, tmp_path, monkeypatch, capsys):
        """When find_task_for_cwd resolves a task (explicit pointer or cwd under
        ~/.missioncache/active/<task>/), the Active Task path runs and no hint
        fires - the session is legitimately bound."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(parents=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "new-sid", "source": "resume"}
        )

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = SimpleNamespace(
            id=1, name="bound-task", status="active", jira_key=None,
            repo_id=None, full_path="active/bound-task",
        )
        mock_db.get_task_time.return_value = 0
        mock_db.format_duration.return_value = "0m"
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "Active Task Detected" in out
        assert "/missioncache:load <name>" not in out
        mock_db.get_active_tasks.assert_not_called()

    # ── _resume_hint_for_cwd unit tests ───────────────────────────────────

    def test_hint_none_when_cwd_outside_all_repos(self, tmp_path):
        mod = self._reload_module()
        db = MagicMock()
        db.get_repos.return_value = [
            SimpleNamespace(id=1, path=str(tmp_path / "other"), short_name="other")
        ]
        assert mod._resume_hint_for_cwd(db, str(tmp_path / "elsewhere")) is None

    def test_hint_none_when_repo_has_no_active_tasks(self, tmp_path):
        mod = self._reload_module()
        cwd = tmp_path / "repo"
        cwd.mkdir()
        db = MagicMock()
        db.get_repos.return_value = [
            SimpleNamespace(id=1, path=str(cwd), short_name="repo")
        ]
        db.get_active_tasks.return_value = []
        assert mod._resume_hint_for_cwd(db, str(cwd)) is None

    def test_hint_picks_most_specific_repo(self, tmp_path):
        mod = self._reload_module()
        parent = tmp_path / "work"
        child = parent / "repo"
        child.mkdir(parents=True)
        db = MagicMock()
        db.get_repos.return_value = [
            SimpleNamespace(id=1, path=str(parent), short_name="work"),
            SimpleNamespace(id=2, path=str(child), short_name="repo"),
        ]
        db.get_active_tasks.return_value = [SimpleNamespace(name="t")]
        result = mod._resume_hint_for_cwd(db, str(child))
        assert result is not None
        # most-specific repo (child, id=2) drives the active-task lookup
        db.get_active_tasks.assert_called_once_with(2)
        assert "repo" in result

    def test_hint_caps_listed_projects(self, tmp_path):
        mod = self._reload_module()
        cwd = tmp_path / "repo"
        cwd.mkdir()
        db = MagicMock()
        db.get_repos.return_value = [
            SimpleNamespace(id=1, path=str(cwd), short_name="repo")
        ]
        db.get_active_tasks.return_value = [
            SimpleNamespace(name=f"t{i}") for i in range(8)
        ]
        result = mod._resume_hint_for_cwd(db, str(cwd))
        assert result is not None
        assert "`t0`" in result and "`t4`" in result
        assert "`t5`" not in result
        assert "(+3 more)" in result


class TestGetSessionContextValidation:
    """Direct unit tests for ``get_session_context`` validation + precedence.

    These tests exercise ``get_session_context`` in isolation to lock the
    security and precedence invariants (path-traversal rejection, env-var vs
    stdin precedence) that the surrounding ``main()`` flow relies on.
    """

    def _reload_module(self):
        import importlib
        import hooks.session_start as mod

        importlib.reload(mod)
        return mod

    def test_rejects_path_traversal_session_id(self, monkeypatch):
        """A stdin session_id with path separators is dropped to None.

        Defense against CWE-22: ``session_id`` is interpolated into
        ``projects/<sid>.json`` in ``write_session_project``. A payload
        like ``"../../../tmp/pwn"`` would otherwise produce a write
        outside ``~/.claude/hooks/state/projects/``. The validator
        rejects on charset mismatch (``/`` and ``.`` are outside
        ``[A-Za-z0-9_-]``).
        """
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch,
            {"session_id": "../../../tmp/pwn", "source": "resume"},
        )

        mod = self._reload_module()
        sid, source, _tp, _aid = mod.get_session_context()
        assert sid is None
        # source still propagates - the source field is documented as a
        # plain enum string and isn't a security boundary.
        assert source == "resume"

    def test_rejects_oversized_session_id(self, monkeypatch):
        """A multi-megabyte session_id is dropped to None.

        Bounds the value flowing into DB rows (project_state),
        filesystem writes (projects/<sid>.json), and breadcrumb stderr
        output. 257 chars (one over the limit) is sufficient to verify
        the boundary.
        """
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch,
            {"session_id": "a" * 257, "source": "resume"},
        )

        mod = self._reload_module()
        sid, _source, _tp, _aid = mod.get_session_context()
        assert sid is None

    def test_rejects_non_string_session_id(self, monkeypatch):
        """A JSON integer session_id is dropped to None.

        Claude Code emits string UUIDs, but the JSON contract doesn't
        enforce type at the wire layer. A buggy or hostile producer
        could send ``"session_id": 12345``. ``isinstance(value, str)``
        guards downstream code that assumes string operations on the id.
        """
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch,
            {"session_id": 12345, "source": "resume"},
        )

        mod = self._reload_module()
        sid, _source, _tp, _aid = mod.get_session_context()
        assert sid is None

    def test_accepts_uuid_shaped_session_id(self, monkeypatch):
        """A standard UUID-shaped session_id passes validation.

        Sanity check the validator isn't over-tight; the actual
        Claude-Code-issued shape (8-4-4-4-12 lowercase hex with hyphens)
        must still get through. Synthetic all-zeros UUID so it never
        collides with a real developer session_id even if the test ever
        loses its isolation.
        """
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch,
            {
                "session_id": "00000000-0000-0000-0000-000000000000",
                "source": "resume",
            },
        )

        mod = self._reload_module()
        sid, source, _tp, _aid = mod.get_session_context()
        assert sid == "00000000-0000-0000-0000-000000000000"
        assert source == "resume"

    def test_stdin_wins_for_session_id_when_both_set(self, monkeypatch):
        """stdin session_id wins over the env var; source comes from stdin.

        stdin carries the identity of the event this hook is handling,
        so it is the authority. The env var is ambient - a parent
        process can hand it down - and only fills in when stdin has no
        session_id. Binding a SessionStart event to an inherited
        identity would attribute the wrong session's time and write the
        wrong ``projects/<sid>.json`` pointer.

        ``source`` is asserted alongside because a regression that
        returns early on the env var path (skipping the stdin read)
        would drop it, which is the failure this test also guards.
        """
        monkeypatch.setenv("CLAUDE_SESSION_ID", "env-sid")
        _patch_stdin_payload(
            monkeypatch,
            {"session_id": "stdin-sid", "source": "resume"},
        )

        mod = self._reload_module()
        sid, source, _tp, _aid = mod.get_session_context()
        assert sid == "stdin-sid"
        assert source == "resume"

    def test_invalid_stdin_session_id_does_not_fall_back_to_env(self, monkeypatch):
        """A hostile stdin session_id yields None, not the env value.

        stdin winning must be fail-closed, not fail-over: the traversal
        payload wins the precedence check and is then dropped by the
        validation gate. Falling back to ``env-sid`` here would mean a
        hostile producer could steer the hook onto an arbitrary other
        session's identity just by sending an invalid one.
        """
        monkeypatch.setenv("CLAUDE_SESSION_ID", "env-sid")
        _patch_stdin_payload(
            monkeypatch,
            {"session_id": "../../../tmp/pwn", "source": "resume"},
        )

        mod = self._reload_module()
        sid, source, _tp, _aid = mod.get_session_context()
        assert sid is None
        assert source == "resume"

    def test_env_var_fills_in_when_stdin_has_no_session_id(self, monkeypatch):
        """The env var still fills in when stdin carries no session_id.

        The fallback is what keeps manual invocation working (and any
        launcher that hands the hook a payload without the field). It
        is a fallback, not a preference - this is the only shape in
        which it is allowed to decide the identity.
        """
        monkeypatch.setenv("CLAUDE_SESSION_ID", "env-sid")
        _patch_stdin_payload(monkeypatch, {"source": "resume"})

        mod = self._reload_module()
        sid, source, _tp, _aid = mod.get_session_context()
        assert sid == "env-sid"
        assert source == "resume"

    def test_invalid_env_var_session_id_is_dropped(self, monkeypatch):
        """A path-traversal env var is also rejected (env isn't a trust shortcut).

        Validation runs at the function exit boundary, so the env var
        path goes through the same gate as the stdin path. A user who
        manually exports ``CLAUDE_SESSION_ID="../etc/passwd"`` doesn't
        get to bypass the filename-safety check.
        """
        monkeypatch.setenv("CLAUDE_SESSION_ID", "../../../tmp/pwn")
        # No stdin payload - exercise the env-var-only path.

        mod = self._reload_module()
        sid, _source, _tp, _aid = mod.get_session_context()
        assert sid is None


# ── pre_compact ───────────────────────────────────────────────────────────


class TestPreCompact:
    """Tests for the redesigned PreCompact hook (MAJOR-13).

    The hook now:
    1. Reads JSONL transcript, captures last N user/assistant turns into
       a Pre-Compact Snapshot subsection.
    2. Wraps DB calls in retry-with-backoff for sqlite lock contention.
    3. Writes a sticky error file on terminal failure for /missioncache:load to
       surface on next resume.
    """

    def _setup_task(self, tmp_path, ctx_seed=None):
        """Build a task dir + mock task/repo. Returns (task_dir, ctx_file, mocks).

        The task dir lives under the DATA ROOT (tmp mcroot), NOT under the
        repo path - matching the real ~/.missioncache layout. The original
        fixture placed it under the mock repo path, which replicated the
        legacy path join the hook wrongly used, so every test passed while
        the hook silently no-oped in production (found 2026-07-15).
        """
        task_dir = tmp_path / "mcroot" / "active" / "compact-task"
        task_dir.mkdir(parents=True)
        ctx_file = task_dir / "compact-task-context.md"
        ctx_file.write_text(
            ctx_seed
            or "# Context\n\n**Last Updated:** 2025-01-01 00:00\n\n## Recent Changes\n\n### Old\n\n- prior change\n"
        )

        mock_task = SimpleNamespace(
            id=1,
            name="compact-task",
            repo_id=1,
            full_path="active/compact-task",
        )
        # No repo mock on purpose: the hook must never resolve MissionCache
        # files through the repo, and it no longer reads repos at all.
        return task_dir, ctx_file, mock_task

    def _run(self, monkeypatch, mock_db, transcript_path=None, tmp_path=None, session_id=None, extra=None):
        """Reload pre_compact with stdin payload and mock missioncache_db.

        The mock carries the REAL context_health module: the hook routes its
        Recent Changes prepend through
        ``missioncache_db.context_health.prepend_recent_changes``, and the
        tests assert on real file content, so that path must not be mocked.
        MISSIONCACHE_ROOT is a real path (the fixture's data root) - a
        MagicMock here would make every ``.exists()`` truthy and mask
        resolution bugs.
        """
        from missioncache_db import context_health as real_context_health
        from missioncache_db import read_session_binding as real_read_session_binding

        payload = {"transcript_path": str(transcript_path) if transcript_path else "", "cwd": "/fake/cwd"}
        if session_id:
            payload["session_id"] = session_id
        payload.update(extra or {})
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
        with patch.dict(
            "sys.modules",
            {
                "missioncache_db": MagicMock(
                    TaskDB=lambda: mock_db,
                    context_health=real_context_health,
                    # Real function on purpose: the bound-vs-unbound sticky
                    # tests verify real binding-file path construction and
                    # parsing (a MagicMock here would unpack garbage and
                    # silently take the no-binding path).
                    read_session_binding=real_read_session_binding,
                    MISSIONCACHE_ROOT=(tmp_path or Path("/nonexistent")) / "mcroot",
                )
            },
        ):
            import importlib
            import hooks.pre_compact as mod

            importlib.reload(mod)
            mod.main()
            return mod

    def test_updates_context_timestamp_and_writes_snapshot(
        self, tmp_path, monkeypatch
    ):
        """Hook stamps timestamp and prepends a Pre-Compact Snapshot subsection."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path)

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        mock_db.process_heartbeats.return_value = 0

        self._run(monkeypatch, mock_db, tmp_path=tmp_path)

        content = ctx_file.read_text()
        assert "2025-01-01 00:00" not in content
        assert "**Last Updated:**" in content
        # New snapshot marker (replaces the legacy "Auto-saved before compaction")
        assert "Pre-Compact Snapshot" in content

    def test_subagent_compaction_writes_nothing(self, tmp_path, monkeypatch):
        """Spec: Claude Code 2.1.323 sends agent_id on PreCompact when a
        subagent compacts, with the parent's session id. The snapshot would
        be the parent's and land in the parent's project, so nothing is
        written (three such snapshots landed in a real project on 2026-12-03)."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path)
        before = ctx_file.read_text()

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        self._run(monkeypatch, mock_db, tmp_path=tmp_path, extra={"agent_id": "agent-7"})

        assert ctx_file.read_text() == before
        assert not (ctx_file.parent / "compact-task-journal.md").exists()
        mock_db.find_task_for_cwd.assert_not_called()

    def test_last_prompt_is_what_the_user_typed(self, tmp_path, monkeypatch):
        """The snapshot's "Last prompt" names the last prompt the person
        typed. Peer-session messages, task notices and the compaction summary
        are turns nobody typed (a 2026-12-03 snapshot named a peer agent's
        message). Record shapes are the ones Claude Code 2.1.335
        writes: a typed prompt carries origin kind "human", a peer message
        rowSource "recorded" and no origin. Shapes were counted across 1,295
        local transcripts on 2026-12-04, older versions included."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text("\n".join(json.dumps(r) for r in [
            {"type": "user", "message": {"role": "user", "content": "legacy typed prompt"}},
            {"type": "user", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "plan the release"}},
            {"type": "user", "rowSource": "recorded",
             "message": {"role": "user", "content": "Another Claude session sent a message: PEER-XYZ"}},
            {"type": "user", "rowSource": "recorded", "origin": {"kind": "task-notification"},
             "message": {"role": "user", "content": "<task-notification>TASK-XYZ"}},
            {"type": "user", "isCompactSummary": True,
             "message": {"role": "user", "content": "This session is being continued SUMMARY-XYZ"}},
            # Before Claude Code 2.1.332 a peer message carried neither field.
            {"type": "user",
             "message": {"role": "user", "content": "Another Claude session sent a message: OLDPEER-XYZ"}},
            {"type": "user", "rowSource": "harness",
             "message": {"role": "user", "content": "[Request interrupted by user] INTERRUPT-XYZ"}},
            # A prompt submitted by a plugin on the person's Run is kept.
            {"type": "user", "origin": {"kind": "plugin"},
             "message": {"role": "user", "content": "PLUGIN-RUN prompt"}},
            {"type": "user", "origin": {"kind": "human"},
             "message": {"role": "user", "content": "plan the release"}},
            # Marked only by their fields, with text no prefix matches, and
            # last, so "Last prompt" shows whether the fields are read.
            {"type": "user", "rowSource": "recorded",
             "message": {"role": "user", "content": "FIELD-PEER please rebase"}},
            {"type": "user", "origin": {"kind": "task-notification"},
             "message": {"role": "user", "content": "FIELD-TASK job finished"}},
        ]))

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        self._run(monkeypatch, mock_db, transcript_path=transcript, tmp_path=tmp_path)

        content = ctx_file.read_text()
        assert 'Last prompt: "plan the release"' in content
        journal = (ctx_file.parent / "compact-task-journal.md").read_text()
        assert "legacy typed prompt" in journal
        assert "PLUGIN-RUN prompt" in journal
        for noise in ("PEER-XYZ", "TASK-XYZ", "SUMMARY-XYZ", "OLDPEER-XYZ", "INTERRUPT-XYZ",
                      "FIELD-PEER", "FIELD-TASK"):
            assert noise not in journal

    def test_snapshot_includes_recent_user_and_assistant_turns(
        self, tmp_path, monkeypatch
    ):
        """Snapshot body contains the recent user prompts and assistant text."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path)

        # Build a fixture JSONL transcript with 2 user prompts + 2 assistant
        # responses, plus one isMeta system-injected user (should be skipped)
        # and one assistant tool_use block (should be skipped).
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            "\n".join(
                [
                    json.dumps({
                        "type": "user",
                        "isMeta": True,
                        "message": {"role": "user", "content": "<system-injected>"},
                    }),
                    json.dumps({
                        "type": "user",
                        "message": {"role": "user", "content": "fix the bug in foo.py"},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "thinking",
                                    "thinking": "THINKING-BLOCK-XYZZY",
                                },
                                {"type": "text", "text": "I will fix it now."},
                            ],
                        },
                    }),
                    json.dumps({
                        "type": "user",
                        "message": {"role": "user", "content": "also add tests"},
                    }),
                    json.dumps({
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "tool_use", "name": "Edit"},
                                {"type": "text", "text": "Tests added in test_foo.py"},
                            ],
                        },
                    }),
                ]
            )
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task

        self._run(monkeypatch, mock_db, transcript_path=transcript, tmp_path=tmp_path)

        # The turns go to the journal; the context file keeps one line.
        journal = (ctx_file.parent / "compact-task-journal.md").read_text()
        assert "fix the bug in foo.py" in journal
        assert "also add tests" in journal
        assert "I will fix it now." in journal
        assert "Tests added in test_foo.py" in journal
        # Filtered noise must NOT appear
        assert "system-injected" not in journal
        assert "THINKING-BLOCK-XYZZY" not in journal  # thinking block dropped

        content = ctx_file.read_text()
        assert "I will fix it now." not in content
        assert 'Last prompt: "also add tests".' in content
        assert "`compact-task-journal.md`" in content

    def test_the_context_entry_is_one_line_and_each_compaction_appends(
        self, tmp_path, monkeypatch
    ):
        """Up to ten turns of transcript used to land in Recent Changes on
        every compaction. Now each snapshot is one line there, and the
        journal keeps every snapshot, not only the last."""
        from missioncache_db import context_health as ch

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path)
        transcript = tmp_path / "transcript.jsonl"
        long_reply = "word " * 400
        transcript.write_text(
            "\n".join([
                json.dumps({"type": "user", "message": {"role": "user", "content": "first ask"}}),
                json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": long_reply}]}}),
            ])
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        self._run(monkeypatch, mock_db, transcript_path=transcript, tmp_path=tmp_path)
        self._run(monkeypatch, mock_db, transcript_path=transcript, tmp_path=tmp_path)

        content = ctx_file.read_text()
        newest_heading, newest_body = ch.parse_recent_changes_subsections(content)[0]
        assert len(newest_body.strip().splitlines()) == 1
        assert "word word" not in content
        journal = (ctx_file.parent / "compact-task-journal.md").read_text()
        assert journal.startswith("# compact-task - Journal")
        assert journal.count("**Pre-Compact Snapshot**") == 2

    def test_a_reply_carrying_markdown_headings_cannot_break_the_section(
        self, tmp_path, monkeypatch
    ):
        """The 2026-09-04 damage class, at its source.

        The snapshot is raw transcript text, so an assistant reply routinely
        carries column-0 '## ' headings and _truncate can cut inside a code
        fence. Written verbatim, the heading ended the Recent Changes section
        and stranded every entry below it (measured: 8 of 64 live snapshots,
        across 7 projects), and the dangling fence hid every later section
        from the parsers. The body must be sanitized before it is written.
        """
        from missioncache_db import context_health as ch

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        seed = (
            "# Context\n\n**Last Updated:** 2025-01-01 00:00\n\n"
            "## Recent Changes\n\n### 2026-01-01 00:00\n\n- an earlier entry\n\n"
            "## Key Files\n\n| File | Purpose |\n|------|---------|\n"
        )
        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path, ctx_seed=seed)

        poisoned_reply = (
            "## Updated: compact-task\n\n"
            "**Session binding:** abc\n\n"
            "## 2026-08-14 a heading that looks dated\n\n"
            "```markdown\n"
            "- truncated mid-fence..."
        )
        transcript = tmp_path / "transcript.jsonl"
        transcript.write_text(
            json.dumps({
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": poisoned_reply}],
                },
            })
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        self._run(monkeypatch, mock_db, transcript_path=transcript, tmp_path=tmp_path)

        content = ctx_file.read_text()
        assert ch.orphaned_recent_changes(content) == []
        assert len(ch.parse_recent_changes_subsections(content)) == 2
        assert ch.unbalanced_fence_line(content) is None
        assert ch.extract_section(content, "Key Files") is not None
        # The reply is in the journal, still readable as headings, and it
        # cannot act as structure there either.
        journal = (ctx_file.parent / "compact-task-journal.md").read_text()
        assert "### Updated: compact-task" in journal
        assert "**Session binding:** abc" in journal
        assert ch.unbalanced_fence_line(journal) is None
        assert [l for l in journal.splitlines() if l.startswith("## ")] == []

    def test_db_lock_writes_sticky_error(self, tmp_path, monkeypatch):
        """OperationalError('database is locked') after retry → sticky error file,
        no context.md write."""
        import sqlite3

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        # Speed up the test by zeroing out the retry delay
        monkeypatch.setattr("time.sleep", lambda *_: None)

        _task_dir, ctx_file, _ = self._setup_task(tmp_path)
        original_content = ctx_file.read_text()

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.side_effect = sqlite3.OperationalError(
            "database is locked"
        )

        mod = self._run(monkeypatch, mock_db, tmp_path=tmp_path)

        assert mod.ERROR_FILE.exists(), "sticky error file should be written"
        sticky = json.loads(mod.ERROR_FILE.read_text())
        assert "database is locked" in sticky["reason"]
        assert "find_task_for_cwd" in sticky["reason"]
        # context.md should be untouched - DB lookup never succeeded
        assert ctx_file.read_text() == original_content

    def test_bound_session_unresolvable_writes_sticky_error(
        self, tmp_path, monkeypatch
    ):
        """A session WITH a binding on file whose resolution returns None is a
        bug condition (duplicate name, archived task, stale binding) and must
        surface via the sticky error, not repeat the silent bail that hid the
        cwd-veto resolution bug (found 2026-07-16)."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        binding_dir = tmp_path / ".claude" / "hooks" / "state" / "projects"
        binding_dir.mkdir(parents=True)
        (binding_dir / "sess-x.json").write_text(
            json.dumps({"projectName": "ghost-proj", "sessionId": "sess-x"})
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None

        mod = self._run(monkeypatch, mock_db, tmp_path=tmp_path, session_id="sess-x")

        assert mod.ERROR_FILE.exists(), (
            "bound-but-unresolvable session must write a sticky error"
        )
        sticky = json.loads(mod.ERROR_FILE.read_text())
        assert "ghost-proj" in sticky["reason"]
        assert sticky["task_name"] == "ghost-proj"

    def test_unbound_session_no_task_stays_silent(self, tmp_path, monkeypatch):
        """A session with NO binding and no task is the benign everyday case
        (session simply not on a project) - no sticky error."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None

        mod = self._run(monkeypatch, mock_db, tmp_path=tmp_path, session_id="sess-y")

        assert not mod.ERROR_FILE.exists(), (
            "unbound session must not write a sticky error"
        )

    def test_corrupt_binding_writes_sticky_error(self, tmp_path, monkeypatch):
        """A binding file that EXISTS but cannot be parsed is a bug condition
        (the session was bound; snapshots are not being saved) - it must
        alarm, not masquerade as the benign unbound case."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        binding_dir = tmp_path / ".claude" / "hooks" / "state" / "projects"
        binding_dir.mkdir(parents=True)
        (binding_dir / "sess-z.json").write_text("{corrupt json!")

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None

        mod = self._run(monkeypatch, mock_db, tmp_path=tmp_path, session_id="sess-z")

        assert mod.ERROR_FILE.exists(), (
            "present-but-unreadable binding must write a sticky error"
        )
        sticky = json.loads(mod.ERROR_FILE.read_text())
        assert "unreadable" in sticky["reason"]
        assert "sess-z" in sticky["reason"]

    def test_successful_run_clears_prior_sticky_error(
        self, tmp_path, monkeypatch
    ):
        """A successful run removes any leftover sticky error file from a
        previous failed compaction so /missioncache:load does not surface stale warnings."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        _task_dir, _ctx_file, mock_task = self._setup_task(tmp_path)

        # Pre-seed a sticky error from a previous failed run. Build the path
        # the same way the module will (so the assertion can use mod.ERROR_FILE
        # for the same-target check as the other sticky-error tests).
        error_dir = tmp_path / ".claude" / "hooks" / "state"
        error_dir.mkdir(parents=True)
        (error_dir / "last-precompact-error.json").write_text(
            json.dumps({"timestamp": "old", "task_name": "compact-task", "reason": "old failure"})
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task

        mod = self._run(monkeypatch, mock_db, tmp_path=tmp_path)

        assert not mod.ERROR_FILE.exists(), (
            "successful run must clear prior sticky error file"
        )

    def test_db_lock_recovers_on_retry(self, tmp_path, monkeypatch):
        """Lock once, succeed on second attempt → no sticky error, snapshot lands."""
        import sqlite3

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr("time.sleep", lambda *_: None)

        _task_dir, ctx_file, mock_task = self._setup_task(tmp_path)
        original = ctx_file.read_text()

        mock_db = MagicMock()
        # First call raises locked, second call returns the task
        mock_db.find_task_for_cwd.side_effect = [
            sqlite3.OperationalError("database is locked"),
            mock_task,
        ]

        mod = self._run(monkeypatch, mock_db, tmp_path=tmp_path)

        assert ctx_file.read_text() != original, "snapshot should have landed"
        assert "Pre-Compact Snapshot" in ctx_file.read_text()
        assert not mod.ERROR_FILE.exists(), (
            "retry success must not leave a sticky error"
        )



# ── task_tracker ──────────────────────────────────────────────────────────


class TestTaskTracker:
    """Tests for the UserPromptSubmit divergence detection hook."""

    def _setup_project(
        self,
        tmp_path: Path,
        monkeypatch,
        tasks_content: str,
        context_content: str,
        *,
        context_newer: bool = True,
    ) -> SimpleNamespace:
        """Create fake MissionCache project files under tmp_path's fake HOME.

        Points Path.home() at tmp_path so the hook's orbit_root resolution
        (~/.missioncache) lands in our sandbox. Returns a fake task object
        ready to be plugged into `mock_db.find_task_for_cwd.return_value`.
        """
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        orbit_dir = tmp_path / ".missioncache" / "active" / "fake-task"
        orbit_dir.mkdir(parents=True)

        tasks_file = orbit_dir / "fake-task-tasks.md"
        context_file = orbit_dir / "fake-task-context.md"
        tasks_file.write_text(tasks_content)
        context_file.write_text(context_content)

        # Force mtime ordering: context is always newer by default.
        if context_newer:
            os.utime(tasks_file, (1000, 1000))
            os.utime(context_file, (2000, 2000))
        else:
            os.utime(tasks_file, (2000, 2000))
            os.utime(context_file, (1000, 1000))

        return SimpleNamespace(
            id=1,
            name="fake-task",
            repo_id=1,
            full_path="active/fake-task",
        )

    def _run_tracker(self, monkeypatch, stdin_data, mock_db=None):
        """Helper to run task_tracker.main() with given stdin and mock DB.

        ``MISSIONCACHE_ROOT`` is supplied off the patched ``Path.home()`` rather
        than left to the MagicMock: the tracker resolves the data root through
        it, and a bare MagicMock root would make every ``.exists()`` truthy and
        every ``read_text()`` a mock. The callers below either go through
        ``_setup_project`` or patch ``Path.home`` themselves before this runs, so
        this lands on the same sandbox they already built.
        """
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(stdin_data)))

        module_patch = {
            "missioncache_db": MagicMock(
                TaskDB=lambda: mock_db,
                MISSIONCACHE_ROOT=Path.home() / ".missioncache",
            )
        }
        with patch.dict("sys.modules", module_patch):
            import importlib
            import hooks.task_tracker as mod

            importlib.reload(mod)
            mod.main()

    def test_waiting_broadcasts_are_said_once(self, tmp_path, monkeypatch, capsys):
        """Also with no tasks file and after a clear of the divergence state, and
        a newer broadcast is said again. A load marks nothing as said, because
        it can still be cancelled."""
        import importlib

        import hooks.task_tracker as mod
        import missioncache_db
        from missioncache_db import TaskDB, broadcasts

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        db = TaskDB(db_path=tmp_path / "t.db")
        db.initialize()
        task = db.create_task("billing", task_type="non-coding")
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: db)
        search = db.create_task("search", task_type="non-coding")
        bound = [task]
        monkeypatch.setattr(db, "find_task_for_cwd", lambda cwd, sid: bound[0])
        importlib.reload(mod)

        def prompt(text, **extra):
            data = {"session_id": "s1", "cwd": str(tmp_path), "prompt": text, **extra}
            monkeypatch.setattr("sys.stdin", StringIO(json.dumps(data)))
            mod.main()
            return capsys.readouterr().out

        assert prompt("hello") == ""
        broadcasts.record_broadcast(db, "one", "news")
        assert prompt("a peer message", source="system") == ""
        assert "1 update(s) from the lead session wait for billing" in prompt("hello")
        mod._clear_divergence_state(mod._divergence_state_file("s1"))
        assert prompt("hello") == ""
        broadcasts.record_broadcast(db, "two", "news")
        assert "2 update(s)" in prompt("hello")
        broadcasts.record_broadcast(db, "three", "news")
        assert prompt("/missioncache:load billing") == ""
        assert "3 update(s)" in prompt("hello")
        assert prompt("hello") == ""
        # The other project was not told, and going back repeats nothing.
        bound[0] = search
        assert prompt("/missioncache:catchup search") == ""
        assert "3 update(s) from the lead session wait for search" in prompt("hello")
        bound[0] = task
        assert prompt("hello") == ""

    def test_a_broadcast_is_news_to_the_session_it_did_not_reach(self, tmp_path, monkeypatch, capsys):
        """The hook asks for its own session, not for the project."""
        import importlib

        import hooks.task_tracker as mod
        import missioncache_db
        from missioncache_db import TaskDB, broadcasts

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        db = TaskDB(db_path=tmp_path / "t.db")
        db.initialize()
        task = db.create_task("billing", task_type="non-coding")
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: db)
        monkeypatch.setattr(db, "find_task_for_cwd", lambda cwd, sid: task)
        monkeypatch.setattr(missioncache_db, "live_sessions_all", lambda: [{"session_id": "s1"}])
        monkeypatch.setattr(
            missioncache_db.resume_sessions, "shown_name", lambda sid: ("billing", "2020-01-01 00:00:00"))
        importlib.reload(mod)
        row = broadcasts.record_broadcast(db, "one", "news")
        broadcasts.mark_delivered(db, row["id"], ["billing"])
        for sid, told in (("s1", False), ("s2", True)):
            data = {"session_id": sid, "cwd": str(tmp_path), "prompt": "hello"}
            monkeypatch.setattr("sys.stdin", StringIO(json.dumps(data)))
            mod.main()
            assert ("1 update(s)" in capsys.readouterr().out) is told

    def test_no_active_project_silent(self, monkeypatch, capsys):
        """Returns silently when there's no MissionCache project for the cwd."""
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": "/tmp", "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert out == ""

    def test_missing_tasks_file_silent(self, tmp_path, monkeypatch, capsys):
        """Returns silently when the tasks file doesn't exist."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        orbit_dir = tmp_path / ".claude" / "orbit" / "active" / "fake-task"
        orbit_dir.mkdir(parents=True)
        # Only create context file, no tasks file
        (orbit_dir / "fake-task-context.md").write_text("### Task 1: something")

        task = SimpleNamespace(
            id=1, name="fake-task", repo_id=1, full_path="active/fake-task"
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        assert capsys.readouterr().out == ""

    def test_missing_context_file_silent(self, tmp_path, monkeypatch, capsys):
        """Returns silently when the context file doesn't exist."""
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        orbit_dir = tmp_path / ".claude" / "orbit" / "active" / "fake-task"
        orbit_dir.mkdir(parents=True)
        (orbit_dir / "fake-task-tasks.md").write_text("- [ ] 1. Task one")

        task = SimpleNamespace(
            id=1, name="fake-task", repo_id=1, full_path="active/fake-task"
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        assert capsys.readouterr().out == ""

    def test_divergence_fires_regardless_of_mtime_order(
        self, tmp_path, monkeypatch, capsys
    ):
        """Warn on divergence even if tasks file was touched more recently.

        Motivation: a Claude session can mark one task complete (touching
        the tasks file) while leaving other tasks with context-file findings
        still unchecked. In this state, tasks_mtime > context_mtime but the
        divergence is still real.
        """
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=(
                "- [x] 1. Done task\n"
                "- [ ] 2. Divergent task\n"
            ),
            context_content=(
                "### Task 1: Done task\nfindings\n"
                "### Task 2: Divergent task\nfindings\n"
            ),
            context_newer=False,  # tasks file is newer
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "Task 2: Divergent task" in out
        assert "Task 1:" not in out

    def test_no_divergence_all_marked(self, tmp_path, monkeypatch, capsys):
        """No warning when every heading has a matching [x] in tasks file."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [x] 1. First task\n",
            context_content="### Task 1: First task\nfindings\n",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        assert capsys.readouterr().out == ""

    def test_single_divergence(self, tmp_path, monkeypatch, capsys):
        """Warns when context has a heading for an unchecked task."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 2. Framework wiring review\n",
            context_content="### Task 2: Framework wiring review\ndetailed findings\n",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "records work on tasks still unchecked" in out
        assert "Task 2: Framework wiring review" in out
        assert "update_tasks_file" in out

    def test_multiple_divergence(self, tmp_path, monkeypatch, capsys):
        """Warns about all divergent tasks, not just one."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=(
                "- [ ] 2. Framework review\n"
                "- [ ] 3. Helper review\n"
                "- [ ] 4. Templates review\n"
            ),
            context_content=(
                "### Task 2: Framework review\nfindings\n"
                "### Task 3: Helper review\nfindings\n"
                "### Task 4: Templates review\nfindings\n"
            ),
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "Task 2: Framework review" in out
        assert "Task 3: Helper review" in out
        assert "Task 4: Templates review" in out

    def test_partial_divergence(self, tmp_path, monkeypatch, capsys):
        """Only warns about tasks that have headings AND are still unchecked."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=(
                "- [x] 1. Done task\n"
                "- [ ] 2. Pending with heading\n"
                "- [ ] 3. Pending without heading\n"
            ),
            context_content=(
                "### Task 1: Done task\nfindings\n"
                "### Task 2: Pending with heading\nfindings\n"
            ),
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "Task 2: Pending with heading" in out
        # Task 1 is done - not flagged
        assert "Task 1:" not in out
        # Task 3 has no heading - not flagged
        assert "Task 3:" not in out

    def test_skip_slash_command(self, monkeypatch, capsys):
        """Skips divergence check for slash commands."""
        mock_db = MagicMock()

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": "/tmp", "prompt": "/missioncache:save"},
            mock_db,
        )

        assert capsys.readouterr().out == ""
        # Should never have called the DB
        mock_db.find_task_for_cwd.assert_not_called()

    def test_skip_subagent(self, monkeypatch, capsys):
        """Skips divergence check when running in a subagent context."""
        mock_db = MagicMock()

        self._run_tracker(
            monkeypatch,
            {
                "session_id": "s1",
                "cwd": "/tmp",
                "prompt": "hello",
                "agent_id": "sub-42",
            },
            mock_db,
        )

        assert capsys.readouterr().out == ""
        mock_db.find_task_for_cwd.assert_not_called()

    @pytest.mark.parametrize("source", ["system", "loop_wakeup", "schedule_wakeup", "poll_event"])
    def test_skip_turns_nobody_typed(self, monkeypatch, capsys, source):
        """Spec: UserPromptSubmit `source` (types for 2.1.334) marks peer
        messages, task notices and wakeups as machine-injected. Those turns
        are not the user working on the project, so no reminder fires."""
        mock_db = MagicMock()
        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": "/tmp", "prompt": "hello", "source": source},
            mock_db,
        )
        assert capsys.readouterr().out == ""
        mock_db.find_task_for_cwd.assert_not_called()

    @pytest.mark.parametrize("source", ["user", "sdk", None, "some_future_source"])
    def test_typed_turns_still_checked(self, monkeypatch, source):
        """A typed prompt, an SDK prompt, a payload without the field (it is
        still rolling out) or a source added later keeps today's behaviour."""
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        payload = {"session_id": "s1", "cwd": "/tmp", "prompt": "hello"}
        if source:
            payload["source"] = source
        self._run_tracker(monkeypatch, payload, mock_db)
        mock_db.find_task_for_cwd.assert_called()

    def test_skip_empty_prompt(self, monkeypatch, capsys):
        """Skips divergence check for empty prompts."""
        mock_db = MagicMock()

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": "/tmp", "prompt": "   "},
            mock_db,
        )

        assert capsys.readouterr().out == ""
        mock_db.find_task_for_cwd.assert_not_called()

    def test_heading_without_description_counts(
        self, tmp_path, monkeypatch, capsys
    ):
        """A bare `### Task N` heading (no colon) still triggers a warning."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 5. Review thing\n",
            context_content="### Task 5\nsome findings without colon\n",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "Task 5: Review thing" in out

    def test_subtask_layout_divergence(self, tmp_path, monkeypatch, capsys):
        """Subtask directories use plain tasks.md/context.md (no prefix).

        Mirrors the layout that missioncache_db's scan_repo treats as a subtask
        marker. Verifies the hook falls back to the non-prefixed filenames
        when the prefixed form is absent.
        """
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        # Subtask dir: active/parent-task/sub-task with plain tasks.md/context.md
        subtask_dir = (
            tmp_path / ".missioncache" / "active" / "parent-task" / "sub-task"
        )
        subtask_dir.mkdir(parents=True)
        (subtask_dir / "tasks.md").write_text(
            "- [x] 1. Done subtask item\n"
            "- [ ] 2. Divergent subtask item\n"
        )
        (subtask_dir / "context.md").write_text(
            "### Task 1: Done subtask item\nfindings\n"
            "### Task 2: Divergent subtask item\nfindings\n"
        )

        task = SimpleNamespace(
            id=2,
            name="sub-task",
            repo_id=1,
            full_path="active/parent-task/sub-task",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "Task 2: Divergent subtask item" in out
        # Task 1 is done - not flagged
        assert "Task 1:" not in out

    def test_divergence_deduped_within_session(
        self, tmp_path, monkeypatch, capsys
    ):
        """Same divergence set surfaces once per session, not on every prompt."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 2. Framework wiring review\n",
            context_content="### Task 2: Framework wiring review\nfindings\n",
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}

        # First prompt: divergence surfaces.
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "Task 2: Framework wiring review" in capsys.readouterr().out

        # Second prompt, identical divergence state: stays silent.
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert capsys.readouterr().out == ""

    def test_divergence_refires_when_set_changes(
        self, tmp_path, monkeypatch, capsys
    ):
        """A changed divergent set re-surfaces within the same session."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 2. First\n- [ ] 3. Second\n",
            context_content="### Task 2: First\nf\n### Task 3: Second\nf\n",
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}

        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "Task 2: First" in capsys.readouterr().out

        # Same set again -> silent.
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert capsys.readouterr().out == ""

        # Mark task 2 done: divergent set shrinks to {3}, so it re-fires.
        tasks_file = (
            tmp_path
            / ".missioncache"
            / "active"
            / "fake-task"
            / "fake-task-tasks.md"
        )
        tasks_file.write_text("- [x] 2. First\n- [ ] 3. Second\n")
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        out = capsys.readouterr().out
        assert "Task 3: Second" in out
        assert "Task 2:" not in out

    def test_divergence_refires_after_clearing_and_recurring(
        self, tmp_path, monkeypatch, capsys
    ):
        """Clearing then re-introducing the same divergence re-fires the reminder."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 2. Framework wiring review\n",
            context_content="### Task 2: Framework wiring review\nfindings\n",
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}
        tasks_file = (
            tmp_path
            / ".missioncache"
            / "active"
            / "fake-task"
            / "fake-task-tasks.md"
        )

        # First divergence fires and records state.
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "Task 2: Framework wiring review" in capsys.readouterr().out

        # Divergence clears (box checked): silent, and stored state is reset.
        tasks_file.write_text("- [x] 2. Framework wiring review\n")
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert capsys.readouterr().out == ""

        # Same divergence recurs (box unchecked again): fires again.
        tasks_file.write_text("- [ ] 2. Framework wiring review\n")
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "Task 2: Framework wiring review" in capsys.readouterr().out

    def test_hierarchical_numbering_divergence(
        self, tmp_path, monkeypatch, capsys
    ):
        """Hierarchical task numbers (1.2.) match both pending and heading regexes."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [x] 1.1. Done sub\n- [ ] 1.2. Wire the thing\n",
            context_content=(
                "### Task 1.1: Done sub\nf\n### Task 1.2: Wire the thing\nf\n"
            ),
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "Task 1.2: Wire the thing" in out
        assert "Task 1.1:" not in out

    # ── staleness signal (context saved after tasks last changed) ─────────

    _STALE_TASKS = (
        "# Fake - Tasks\n\n"
        "**Last Updated:** 2026-07-21 10:00\n\n"
        "- [ ] 1. First thing\n"
        "- [ ] 2. Second thing\n"
        "- [ ] Unnumbered extra\n"
    )
    _STALE_CONTEXT = (
        "# Fake - Context\n"
        "**Last Updated:** 2026-07-21 12:30\n\n"
        "## Recent Changes\n\n"
        "### 2026-07-21 12:30\nProgress recorded here\n"
    )

    def test_stale_fires_when_context_saved_after_tasks(
        self, tmp_path, monkeypatch, capsys
    ):
        """Context header newer than tasks header + pending items = staleness
        reminder naming both timestamps and the pending count."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS,
            context_content=self._STALE_CONTEXT,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "tasks file may be stale" in out
        assert "2026-07-21 12:30" in out
        assert "2026-07-21 10:00" in out
        assert "3 item(s) unchecked" in out
        assert "update_tasks_file" in out
        # One line: the pending tasks are not listed, the tasks file has them.
        assert "First thing" not in out
        assert out.strip().count("\n") == 0

    def test_stale_silent_when_tasks_header_newer(
        self, tmp_path, monkeypatch, capsys
    ):
        """Tasks header newer than context header = silent, even though the
        context file's MTIME is newer (headers take priority over mtime)."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS.replace(
                "2026-07-21 10:00", "2026-07-21 13:00"
            ),
            context_content=self._STALE_CONTEXT,
            context_newer=True,  # mtime says context is newer; header wins
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        assert capsys.readouterr().out == ""

    def test_stale_deduped_per_context_stamp(
        self, tmp_path, monkeypatch, capsys
    ):
        """The staleness reminder fires once per context save, not per prompt."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS,
            context_content=self._STALE_CONTEXT,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}

        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "tasks file may be stale" in capsys.readouterr().out

        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert capsys.readouterr().out == ""

    def test_stale_refires_after_new_context_save_and_clears_on_catchup(
        self, tmp_path, monkeypatch, capsys
    ):
        """Full lifecycle: fire -> tasks catch up (silent, marker cleared) ->
        a later context save re-fires."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS,
            context_content=self._STALE_CONTEXT,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}
        project_dir = tmp_path / ".missioncache" / "active" / "fake-task"
        tasks_file = project_dir / "fake-task-tasks.md"
        context_file = project_dir / "fake-task-context.md"

        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "tasks file may be stale" in capsys.readouterr().out

        # Tasks file updated after the context save: silent.
        tasks_file.write_text(
            self._STALE_TASKS.replace("2026-07-21 10:00", "2026-07-21 12:45")
        )
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert capsys.readouterr().out == ""

        # A later context save makes it stale again: re-fires.
        context_file.write_text(
            self._STALE_CONTEXT.replace("2026-07-21 12:30", "2026-07-21 14:00")
        )
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "tasks file may be stale" in capsys.readouterr().out

    def test_stale_mtime_fallback_when_headers_missing(
        self, tmp_path, monkeypatch, capsys
    ):
        """Without Last Updated headers, mtime ordering drives the signal."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 1. Only pending thing\n",
            context_content="## Recent Changes\n\nsome progress\n",
            context_newer=True,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "tasks file may be stale" in out
        assert "1 item(s) unchecked" in out

    def test_precise_divergence_wins_over_staleness(
        self, tmp_path, monkeypatch, capsys
    ):
        """When both signals are present, only the precise block is printed."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS,
            context_content=self._STALE_CONTEXT
            + "\n### Task 1: First thing\nfindings\n",
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        out = capsys.readouterr().out
        assert "records work on tasks still unchecked" in out
        assert "tasks file may be stale" not in out

    def test_stale_equal_headers_tiebreak_on_mtime(
        self, tmp_path, monkeypatch, capsys
    ):
        """Equal minute-resolution headers fall back to mtime ordering."""
        equal_tasks = self._STALE_TASKS.replace(
            "2026-07-21 10:00", "2026-07-21 12:30"
        )
        # Context mtime newer than tasks: stale fires despite equal headers.
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=equal_tasks,
            context_content=self._STALE_CONTEXT,
            context_newer=True,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )
        assert "tasks file may be stale" in capsys.readouterr().out

        # Tasks mtime newer (the normal context-then-tasks save flow): silent.
        project_dir = tmp_path / ".missioncache" / "active" / "fake-task"
        os.utime(project_dir / "fake-task-tasks.md", (3000, 3000))
        self._run_tracker(
            monkeypatch,
            {"session_id": "s2", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )
        assert capsys.readouterr().out == ""

    def test_stale_refires_for_second_save_in_same_minute(
        self, tmp_path, monkeypatch, capsys
    ):
        """Two context saves sharing a header minute are distinct save
        generations (mtime_ns dedup), so the second still gets its reminder."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS,
            context_content=self._STALE_CONTEXT,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}
        context_file = (
            tmp_path / ".missioncache" / "active" / "fake-task"
            / "fake-task-context.md"
        )

        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "tasks file may be stale" in capsys.readouterr().out

        # Re-save the context with the SAME header stamp (new mtime_ns).
        context_file.write_text(self._STALE_CONTEXT + "\nmore progress\n")
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert "tasks file may be stale" in capsys.readouterr().out

    def test_stale_fires_after_ignored_precise_when_new_save_lands(
        self, tmp_path, monkeypatch, capsys
    ):
        """An unchanged (ignored) precise divergence set must not starve the
        staleness signal: a later context save still surfaces it."""
        context_with_heading = (
            self._STALE_CONTEXT + "\n### Task 1: First thing\nfindings\n"
        )
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content=self._STALE_TASKS,
            context_content=context_with_heading,
        )
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task
        stdin = {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"}
        context_file = (
            tmp_path / ".missioncache" / "active" / "fake-task"
            / "fake-task-context.md"
        )

        # First prompt: precise block only (it stamps this save generation).
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        out = capsys.readouterr().out
        assert "records work on tasks still unchecked" in out
        assert "tasks file may be stale" not in out

        # Same state again: fully silent.
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        assert capsys.readouterr().out == ""

        # A NEW context save (same divergent set, still stale): the staleness
        # reminder fires even though the precise set never changed.
        context_file.write_text(
            context_with_heading.replace("2026-07-21 12:30", "2026-07-21 14:00")
        )
        self._run_tracker(monkeypatch, dict(stdin), mock_db)
        out = capsys.readouterr().out
        assert "tasks file may be stale" in out
        assert "records work on tasks still unchecked" not in out

    def test_legacy_list_state_file_still_dedups(
        self, tmp_path, monkeypatch, capsys
    ):
        """A pre-existing list-shaped dedup file (old format) suppresses the
        same precise divergence set instead of being discarded."""
        task = self._setup_project(
            tmp_path,
            monkeypatch,
            tasks_content="- [ ] 2. Framework wiring review\n",
            context_content="### Task 2: Framework wiring review\nfindings\n",
            # Tasks mtime newer: keeps the staleness signal out of the
            # picture so this test isolates the precise-signal dedup.
            context_newer=False,
        )
        state_dir = tmp_path / ".claude" / "hooks" / "state"
        state_dir.mkdir(parents=True)
        (state_dir / "divergence-s1.json").write_text("[2]")

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = task

        self._run_tracker(
            monkeypatch,
            {"session_id": "s1", "cwd": str(tmp_path), "prompt": "hello"},
            mock_db,
        )

        assert capsys.readouterr().out == ""


# ── session_start task discipline reminder ────────────────────────────────


class TestSessionStartTaskDiscipline:
    """Verify the session_start hook includes the trimmed task-tracking pointer."""

    def test_output_includes_discipline_reminder(
        self, tmp_path, monkeypatch, capsys
    ):
        """session_start output points at /missioncache:load and update_tasks_file,
        and the MissionCache-files Tip renders iff the task dir resolves under
        the DATA ROOT. The task dir lives under mcroot and a decoy exists
        under the repo path, so a regression to the legacy repo-path join
        cannot pass: the mock module would lack a usable MISSIONCACHE_ROOT
        only if resolution went through the repo again (mutation guard for
        the session_start half of the 2026-07-15 path fix)."""
        # Redirect Path.home() to tmp_path so the hook's state-file writes
        # (pending-task.json, projects/<session>.json) land in our sandbox
        # instead of polluting the real ~/.claude/hooks/state/.
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        # Real on-disk task dir under the DATA ROOT - never under the repo.
        mcroot = tmp_path / "mcroot"
        task_dir = mcroot / "active" / "my-task"
        task_dir.mkdir(parents=True)
        # Deliberately NO active/my-task under the repo path: the legacy
        # repo-join world must find nothing.
        repo_path = tmp_path / "repo"
        repo_path.mkdir()

        mock_task = SimpleNamespace(
            id=1,
            name="my-task",
            status="active",
            jira_key=None,
            repo_id=10,
            full_path="active/my-task",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        mock_db.get_task_time.return_value = 0
        mock_db.format_duration.return_value = "0m"

        monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-discipline-test")
        monkeypatch.setattr("os.getcwd", lambda: str(repo_path))

        with patch.dict(
            "sys.modules",
            {
                "missioncache_db": MagicMock(
                    TaskDB=lambda: mock_db,
                    MISSIONCACHE_ROOT=mcroot,
                )
            },
        ):
            import importlib
            import hooks.session_start as mod

            importlib.reload(mod)
            mod.main()

        output = capsys.readouterr().out
        assert "/missioncache:load" in output
        assert "update_tasks_file" in output
        # The Tip block proves the dir resolved under MISSIONCACHE_ROOT.
        assert "**MissionCache files:**" in output
        assert str(task_dir) in output

    def test_taskcreate_note_is_unconditional(
        self, tmp_path, monkeypatch, capsys
    ):
        """The 'ignore built-in TaskCreate/task tools' note fires whenever a
        task is active, even when the task's files dir does not resolve (so
        the MissionCache-files Tip block is skipped). The task_tracker reminders
        do not repeat it, so session_start is the one place it is stated.
        """
        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)

        # The data root exists but holds no dir for this task -> the Tip
        # block never runs, so the note must come from the unconditional
        # line, not the Tip.
        mock_task = SimpleNamespace(
            id=1,
            name="my-task",
            status="active",
            jira_key=None,
            repo_id=None,
            full_path="active/my-task",
        )

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = mock_task
        mock_db.get_task_time.return_value = 0
        mock_db.format_duration.return_value = "0m"

        monkeypatch.setenv("CLAUDE_SESSION_ID", "sess-unconditional")
        monkeypatch.setattr("os.getcwd", lambda: str(tmp_path))

        with patch.dict(
            "sys.modules",
            {
                "missioncache_db": MagicMock(
                    TaskDB=lambda: mock_db,
                    # Real (empty) path: a MagicMock root would make
                    # .exists() truthy and wrongly render the Tip.
                    MISSIONCACHE_ROOT=tmp_path / "mcroot-empty",
                )
            },
        ):
            import importlib
            import hooks.session_start as mod

            importlib.reload(mod)
            mod.main()

        output = capsys.readouterr().out
        # The Tip block did not run (task dir absent under the data root)...
        assert "**MissionCache files:**" not in output
        # ...but the unconditional TaskCreate note still appears.
        assert "TaskCreate" in output
        assert "update_tasks_file" in output


class TestParallelSessionDetection:
    """Tests for ``_read_cwd_pointer_sid``, ``_detect_parallel_sessions``,
    ``_projects_for_sessions``, ``_format_collision_warning``, and the
    main() integration that uses them to (a) skip ambiguous resume-pickup
    and (b) surface a warning to Claude's context.

    Failure mode being guarded against: when two Claude sessions are alive
    in the same cwd, the cwd-session pointer is last-writer-wins. Resuming
    either session inherits via that pointer and can bind the wrong project
    silently. The fix detects parallel sessions via transcript jsonl mtime
    in ``~/.claude/projects/<cwd-key>/`` and refuses to auto-pickup when
    *another* session beyond the resumed-from one is recently active. The
    resumed-from session itself is excluded from parallel detection - its
    transcript is often still fresh from end-of-session writes but it is
    the conversation being continued, not a parallel session.
    """

    def test_prune_transcript_window_covers_the_hook_window(self):
        """``prune-sessions`` must never delete a pid record this path would
        still read.

        The two constants live in different packages - the threshold is the
        hook's own policy, the prune window is missioncache-db's - so nothing
        but this assertion stops them drifting apart. Raise
        ``_PARALLEL_THRESHOLD_SECONDS`` above the prune window and a dead
        session inside the widened window loses the record that proves it dead,
        which brings it back here as a phantom (unknowns are kept below).
        """
        import missioncache_db  # type: ignore[import-not-found]

        import hooks.session_start as mod

        assert (
            missioncache_db.PRUNE_TRANSCRIPT_WINDOW_SECONDS
            >= mod._PARALLEL_THRESHOLD_SECONDS
        )

    @staticmethod
    def _redirect_state(monkeypatch, home: Path) -> Path:
        """Redirect Path.home() + HOOKS_STATE_DB_PATH into a tmp home."""
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        db_path = home / ".claude" / "hooks-state.db"
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", db_path)
        return db_path

    @staticmethod
    def _seed_transcript(
        home: Path,
        cwd: Path,
        session_id: str,
        mtime_offset_seconds: float = 0.0,
    ) -> Path:
        """Create a ``~/.claude/projects/<cwd-key>/<sid>.jsonl`` transcript
        with mtime set to ``now + mtime_offset_seconds``.

        Negative offsets backdate the transcript to simulate stale sessions.
        """
        from hooks import session_start as _ss
        cwd_key = _ss._cwd_key(cwd)
        proj_dir = home / ".claude" / "projects" / cwd_key
        proj_dir.mkdir(parents=True, exist_ok=True)
        jsonl = proj_dir / f"{session_id}.jsonl"
        jsonl.write_text("{}\n")
        if mtime_offset_seconds:
            t = time.time() + mtime_offset_seconds
            os.utime(jsonl, (t, t))
        return jsonl

    @classmethod
    def _seed_project_state(cls, home: Path, rows: list[tuple[str, str]]) -> Path:
        """Seed project_state with (sid, project) rows using the real schema."""
        import sqlite3 as _sqlite3
        from missioncache_db import init_hooks_state_db_schema  # type: ignore[import-not-found]

        db_path = home / ".claude" / "hooks-state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = _sqlite3.connect(str(db_path))
        try:
            init_hooks_state_db_schema(conn)
            conn.executemany(
                "INSERT INTO project_state (session_id, project_name) VALUES (?, ?)",
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        return db_path

    def _reload_module(self):
        import importlib
        import hooks.session_start as mod

        importlib.reload(mod)
        return mod

    # ── _detect_parallel_sessions ─────────────────────────────────────────

    def test_detect_returns_empty_when_proj_dir_missing(self, tmp_path, monkeypatch):
        """No transcripts dir at all (fresh cwd Claude has never written in)."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "fresh-cwd"
        cwd.mkdir()
        mod = self._reload_module()
        assert mod._detect_parallel_sessions(cwd, "my-sid") == []

    def test_detect_excludes_own_session(self, tmp_path, monkeypatch):
        """My own transcript must NOT appear in the parallel list."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        self._seed_transcript(tmp_path, cwd, "my-sid")
        mod = self._reload_module()
        assert mod._detect_parallel_sessions(cwd, "my-sid") == []

    def test_detect_returns_other_fresh_sessions(self, tmp_path, monkeypatch):
        """A fresh transcript for another sid is detected."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        self._seed_transcript(tmp_path, cwd, "my-sid")
        self._seed_transcript(tmp_path, cwd, "other-sid")
        mod = self._reload_module()
        result = mod._detect_parallel_sessions(cwd, "my-sid")
        assert result == ["other-sid"]

    def test_detect_excludes_stale_transcripts(self, tmp_path, monkeypatch):
        """Transcripts older than the threshold are not 'parallel'."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        self._seed_transcript(tmp_path, cwd, "my-sid")
        # 30 minutes ago > 10 minute threshold.
        self._seed_transcript(
            tmp_path, cwd, "stale-sid", mtime_offset_seconds=-30 * 60
        )
        mod = self._reload_module()
        assert mod._detect_parallel_sessions(cwd, "my-sid") == []

    # ── PID liveness: _session_is_alive + _detect filtering ───────────────

    @staticmethod
    def _seed_pid_record(
        home: Path, session_id: str, pid: int, start_time: str | None = None
    ) -> Path:
        """Write a ``~/.claude/hooks/state/session-pids/<sid>.json`` record
        mirroring what ``write_session_pid`` produces."""
        rec_dir = home / ".claude" / "hooks" / "state" / "session-pids"
        rec_dir.mkdir(parents=True, exist_ok=True)
        rec = rec_dir / f"{session_id}.json"
        rec.write_text(
            json.dumps(
                {
                    "sessionId": session_id,
                    "pid": pid,
                    "startTime": start_time,
                    "updatedAt": datetime.now().astimezone().isoformat(),
                }
            )
        )
        return rec

    _REAPED: list = []  # holds Windows process handles so pids cannot recycle

    @classmethod
    def _dead_pid(cls) -> int:
        """A pid verified dead, resilient to Windows pid recycling (the Popen
        object keeps the pid reserved; the loop verifies instead of assumes)."""
        from missioncache_db import proc as _proc

        for _ in range(10):
            p = subprocess.Popen([sys.executable, "-c", ""])
            p.wait()
            cls._REAPED.append(p)
            if _proc.process_alive(p.pid) is False:
                return p.pid
        raise AssertionError("could not obtain a reliably dead pid")

    def test_session_is_alive_none_when_no_record(self, tmp_path, monkeypatch):
        """No pid record -> None (unknown), so the caller falls back to mtime."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        assert mod._session_is_alive("never-recorded") is None

    def test_session_is_alive_true_for_live_pid(self, tmp_path, monkeypatch):
        """A recorded pid that is still running -> True."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        # This test process is unquestionably alive; no start time, so the
        # reuse guard is skipped and liveness rests on os.kill alone.
        self._seed_pid_record(tmp_path, "live-sid", os.getpid(), start_time=None)
        assert mod._session_is_alive("live-sid") is True

    def test_session_is_alive_true_when_start_time_matches(self, tmp_path, monkeypatch):
        """Live pid AND a matching recorded start time -> True (not a reuse)."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        from missioncache_db import proc

        start = proc.process_start_token(os.getpid())
        self._seed_pid_record(tmp_path, "live-sid", os.getpid(), start_time=start)
        assert mod._session_is_alive("live-sid") is True

    def test_session_is_alive_false_for_dead_pid(self, tmp_path, monkeypatch):
        """A recorded pid whose process has exited -> False (the fix's core)."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        self._seed_pid_record(tmp_path, "dead-sid", self._dead_pid(), start_time=None)
        assert mod._session_is_alive("dead-sid") is False

    def test_session_is_alive_false_on_pid_reuse(self, tmp_path, monkeypatch):
        """Live pid but a start time that no longer matches -> False: the pid
        was recycled by an unrelated process after the session exited."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        self._seed_pid_record(
            tmp_path, "reused-sid", os.getpid(), start_time="Thu Jan  1 00:00:00 1970"
        )
        assert mod._session_is_alive("reused-sid") is False

    def test_detect_drops_dead_candidate(self, tmp_path, monkeypatch):
        """A fresh transcript whose session is proven dead is NOT parallel.

        This is the regression the fix targets: /clear-then-relaunch (or
        quit-and-reopen) leaves the just-closed session's transcript fresh,
        but its pid is gone, so it must not trip the warning.
        """
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        self._seed_transcript(tmp_path, cwd, "my-sid")
        self._seed_transcript(tmp_path, cwd, "dead-sid")  # fresh mtime
        mod = self._reload_module()
        self._seed_pid_record(tmp_path, "dead-sid", self._dead_pid(), start_time=None)
        assert mod._detect_parallel_sessions(cwd, "my-sid") == []

    def test_detect_keeps_live_candidate(self, tmp_path, monkeypatch):
        """A fresh transcript whose session is provably alive stays parallel."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        self._seed_transcript(tmp_path, cwd, "my-sid")
        self._seed_transcript(tmp_path, cwd, "live-sid")
        mod = self._reload_module()
        self._seed_pid_record(tmp_path, "live-sid", os.getpid(), start_time=None)
        assert mod._detect_parallel_sessions(cwd, "my-sid") == ["live-sid"]

    def test_detect_keeps_candidate_without_pid_record(self, tmp_path, monkeypatch):
        """Migration safety: a fresh transcript with no pid record (session
        predating the feature) is kept, preserving the mtime-only behavior."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        self._seed_transcript(tmp_path, cwd, "my-sid")
        self._seed_transcript(tmp_path, cwd, "legacy-sid")  # no pid record
        mod = self._reload_module()
        assert mod._detect_parallel_sessions(cwd, "my-sid") == ["legacy-sid"]

    # ── PID record path-traversal guard (CWE-22) ──────────────────────────

    def test_write_session_pid_rejects_path_like_id(self, tmp_path, monkeypatch):
        """A path-like session id is rejected before a filename is built, so
        no pid record is written - the session id never escapes the state dir.
        Pid resolution is forced to succeed so id validation is the only gate.
        """
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        monkeypatch.setattr(mod, "_resolve_session_pid", lambda: os.getpid())
        mod.write_session_pid("../escape")
        state_dir = tmp_path / ".claude" / "hooks" / "state"
        pid_dir = state_dir / "session-pids"
        assert not (state_dir / "escape.json").exists()
        assert not pid_dir.exists() or list(pid_dir.glob("*.json")) == []

    def test_write_session_pid_writes_for_valid_id(self, tmp_path, monkeypatch):
        """Positive control so the rejection test isn't vacuous: a valid id
        does produce a record inside the state dir."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        monkeypatch.setattr(mod, "_resolve_session_pid", lambda: os.getpid())
        mod.write_session_pid("valid-sid-123")
        rec = (
            tmp_path / ".claude" / "hooks" / "state" / "session-pids"
            / "valid-sid-123.json"
        )
        assert rec.exists()

    def test_session_is_alive_rejects_path_like_id(self, tmp_path, monkeypatch):
        """A path-like candidate id returns None (unknown -> mtime fallback)
        rather than reading a file outside the state dir."""
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        assert mod._session_is_alive("../escape") is None
        assert mod._session_is_alive("a/b") is None

    # ── _projects_for_sessions ────────────────────────────────────────────

    def test_projects_for_sessions_maps_bound_sids(self, tmp_path, monkeypatch):
        self._redirect_state(monkeypatch, tmp_path)
        self._seed_project_state(
            tmp_path, [("sid-a", "alpha"), ("sid-b", "beta"), ("sid-c", "")]
        )
        mod = self._reload_module()
        result = mod._projects_for_sessions(["sid-a", "sid-b", "sid-c", "sid-d"])
        # sid-c has empty name (filtered), sid-d has no row.
        assert result == {"sid-a": "alpha", "sid-b": "beta"}

    def test_projects_for_sessions_empty_input(self, tmp_path, monkeypatch):
        """Empty input must not issue a SQL query - guards against an
        IN () syntax error that some SQLite versions reject."""
        self._redirect_state(monkeypatch, tmp_path)
        self._seed_project_state(tmp_path, [])
        mod = self._reload_module()
        assert mod._projects_for_sessions([]) == {}

    # ── _format_collision_warning ─────────────────────────────────────────

    def test_format_warning_mentions_my_project_when_bound(self, tmp_path, monkeypatch):
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        warning = mod._format_collision_warning(
            "alpha", {"other-sid-abc": "beta"}
        )
        assert "alpha" in warning
        assert "beta" in warning
        assert "other-si" in warning  # truncated sid prefix
        assert "/missioncache:load" in warning

    def test_format_warning_handles_unbound_self(self, tmp_path, monkeypatch):
        self._redirect_state(monkeypatch, tmp_path)
        mod = self._reload_module()
        warning = mod._format_collision_warning(None, {"sid-x-12345": "beta"})
        assert "beta" in warning
        assert "/missioncache:load" in warning

    # ── main() integration: skip pickup under ambiguity ───────────────────


    # ── main() integration: warning emission ──────────────────────────────

    def test_main_emits_warning_when_parallel_session_has_different_project(
        self, tmp_path, monkeypatch, capsys
    ):
        """The warning fires on stdout (Claude's context) when another active
        session is bound to a different project than this one."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "collision-repo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "my-sid", "source": "startup"}
        )

        # My session is bound to "alpha"; another active session has "beta".
        self._seed_project_state(
            tmp_path, [("my-sid", "alpha"), ("other-sid", "beta")]
        )
        self._seed_transcript(tmp_path, cwd, "other-sid")

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "Parallel MissionCache Session Warning" in out
        # Structural assertions: "alpha" must appear as the bound-self
        # project (in the intro line), "beta" as the bullet for the other
        # session. Bare token checks would also pass if alpha/beta swapped
        # roles, which is the exact contract we want this test to enforce.
        assert "bound to MissionCache project `alpha`" in out
        assert "- `beta`" in out

    def test_main_no_warning_when_parallel_session_has_same_project(
        self, tmp_path, monkeypatch, capsys
    ):
        """Two sessions on the same project is still a parallel-work risk
        but not a *name collision* - the user explicitly asked for the
        warning to fire only on different project names. Keeping it scoped
        avoids noise on the harmless same-project case.
        """
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "same-project-repo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "my-sid", "source": "startup"}
        )

        self._seed_project_state(
            tmp_path, [("my-sid", "alpha"), ("other-sid", "alpha")]
        )
        self._seed_transcript(tmp_path, cwd, "other-sid")

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "Parallel MissionCache Session Warning" not in out

    def test_main_no_warning_when_no_parallel_sessions(
        self, tmp_path, monkeypatch, capsys
    ):
        """Sanity check: solo session, no warning."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "solo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "my-sid", "source": "startup"}
        )

        self._seed_project_state(tmp_path, [("my-sid", "alpha")])

        mod = self._reload_module()
        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "Parallel MissionCache Session Warning" not in out

    # ── PID liveness: no warning on a serial handoff (the reported bug) ────

    @pytest.mark.parametrize("source", ["clear", "startup"])
    def test_main_no_warning_when_prior_session_is_dead(
        self, tmp_path, monkeypatch, capsys, source
    ):
        """The reported recurrence: save -> /clear -> new session, and
        quit -> relaunch. The prior session's transcript is seconds-fresh but
        its process is gone. Same setup as the different-project warning test,
        except the other session is proven dead, so NO warning must fire.

        Parametrized over the two `source` values that exercise this path
        (`clear` and a fresh `startup`); neither gets the resume-only
        exclusion, so liveness is the only thing that suppresses the warning.
        """
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "handoff-repo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(monkeypatch, {"session_id": "my-sid", "source": source})

        # Different project on the other session: would warn if it were alive.
        self._seed_project_state(
            tmp_path, [("my-sid", "alpha"), ("prev-sid", "beta")]
        )
        self._seed_transcript(tmp_path, cwd, "prev-sid")  # fresh mtime

        mod = self._reload_module()
        # Don't depend on the live process tree for our own pid write.
        monkeypatch.setattr(mod, "_resolve_session_pid", lambda: None)
        # The prior session's recorded pid is dead -> proven not parallel.
        self._seed_pid_record(tmp_path, "prev-sid", self._dead_pid(), start_time=None)

        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "Parallel MissionCache Session Warning" not in out

    def test_main_still_warns_when_prior_session_alive(
        self, tmp_path, monkeypatch, capsys
    ):
        """Guard against over-suppression: a genuinely concurrent session
        (live pid, different project) must STILL warn."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "concurrent-repo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(
            monkeypatch, {"session_id": "my-sid", "source": "startup"}
        )

        self._seed_project_state(
            tmp_path, [("my-sid", "alpha"), ("other-sid", "beta")]
        )
        self._seed_transcript(tmp_path, cwd, "other-sid")

        mod = self._reload_module()
        monkeypatch.setattr(mod, "_resolve_session_pid", lambda: None)
        # Other session's recorded pid is this (alive) test process.
        self._seed_pid_record(tmp_path, "other-sid", os.getpid(), start_time=None)

        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

        out = capsys.readouterr().out
        assert "Parallel MissionCache Session Warning" in out
        assert "- `beta`" in out

    # ── fork: a forked session continues its parent's conversation ───────

    def _run_fork(self, tmp_path, monkeypatch, own_pid, transcript_age=0.0, parent_start=None):
        """A fork whose parent ``parent-sid`` is alive (this test process)
        and owned the cwd until the fork started. ``own_pid`` is the pid the
        fork's own session resolves to. ``parent_start`` is the start time
        in the parent's record; a value that does not match makes it a
        recycled pid."""
        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "fork-repo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)

        self._seed_project_state(
            tmp_path, [("fork-sid", "alpha"), ("parent-sid", "beta")]
        )
        self._seed_transcript(tmp_path, cwd, "parent-sid", mtime_offset_seconds=-transcript_age)

        mod = self._reload_module()
        monkeypatch.setattr(mod, "_resolve_session_pid", lambda: own_pid)
        self._seed_pid_record(tmp_path, "parent-sid", os.getpid(), start_time=parent_start)
        mod.write_cwd_session_pointer("parent-sid")
        _patch_stdin_payload(
            monkeypatch, {"session_id": "fork-sid", "source": "fork"}
        )

        import missioncache_db  # type: ignore[import-not-found]

        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = []
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()

    @pytest.mark.parametrize(
        "own_pid, warns",
        [(None, False), (os.getpid(), False), (os.getpid() + 100000, True)],
        ids=["own_pid_unknown", "same_process", "parent_in_another_process"],
    )
    def test_fork_warns_only_about_a_parent_in_another_process(
        self, tmp_path, monkeypatch, capsys, own_pid, warns
    ):
        """Spec: since Claude Code 2.1.214 a fork starts with source "fork"
        (hooks.md SessionStart sources). A fork made inside the running
        session shares its parent's process, so the parent is the
        conversation being continued. A fork opened in a second terminal
        while the parent still runs is two live sessions in one folder. When
        the fork's own process is unknown it is treated like a resume."""
        self._run_fork(tmp_path, monkeypatch, own_pid)
        out = capsys.readouterr().out
        assert ("Parallel MissionCache Session Warning" in out) is warns
        assert ("`beta`" in out) is warns  # the parent's project is named

    @pytest.mark.parametrize(
        "parent_start, warns",
        [(None, True), ("Thu Jan  1 00:00:00 1970", False)],
        ids=["parent_alive", "parent_pid_recycled"],
    )
    def test_fork_warns_about_a_live_parent_however_old_its_transcript(
        self, tmp_path, monkeypatch, capsys, parent_start, warns
    ):
        """A parent that still runs in another terminal is a parallel
        session even when it has not written for longer than the freshness
        window. A pid that now belongs to another process is not."""
        self._run_fork(
            tmp_path, monkeypatch, os.getpid() + 100000,
            transcript_age=3600, parent_start=parent_start,
        )
        out = capsys.readouterr().out
        assert ("Parallel MissionCache Session Warning" in out) is warns

    # ── Codex P1: exclude resumed-from session from parallel detection ────


    # ── Compact source coverage ───────────────────────────────────────────


    # ── _detect_parallel_sessions boundary at the freshness threshold ─────

    @pytest.mark.parametrize(
        "offset_seconds,expected_in_parallel",
        [
            (-599, True),   # 1s inside the window
            (-600, True),   # exactly at the boundary (>= comparison)
            (-601, False),  # 1s outside the window
        ],
        ids=["inside_by_1s", "exactly_at_threshold", "outside_by_1s"],
    )
    def test_detect_threshold_boundary(
        self, tmp_path, monkeypatch, offset_seconds, expected_in_parallel
    ):
        """Lock in the ``>=`` semantics of the freshness threshold so a
        future edit changing it to ``>`` (or shifting the constant) is
        caught. Pin ``time.time`` to a fixed value so the seed's mtime and
        the production code's threshold agree (without this, wall-clock
        advance between the two calls makes the exactly-at-threshold case
        flaky).
        """
        import time as _time

        frozen_now = 1_700_000_000.0
        monkeypatch.setattr(_time, "time", lambda: frozen_now)

        self._redirect_state(monkeypatch, tmp_path)
        cwd = tmp_path / "boundary"
        cwd.mkdir()
        self._seed_transcript(
            tmp_path, cwd, "other-sid", mtime_offset_seconds=offset_seconds
        )

        mod = self._reload_module()
        result = mod._detect_parallel_sessions(cwd, "my-sid")
        if expected_in_parallel:
            assert result == ["other-sid"]
        else:
            assert result == []

    # ── _projects_for_sessions DB error paths ─────────────────────────────

    def test_projects_for_sessions_returns_empty_on_connect_error(
        self, tmp_path, monkeypatch, capsys
    ):
        """``sqlite3.Error`` (non-OperationalError) raised by connect()
        must NOT propagate. A breadcrumb fires so silent degradation is
        visible in the session transcript JSONL under ``~/.claude/projects/``.
        """
        import sqlite3 as _sqlite3

        self._redirect_state(monkeypatch, tmp_path)

        def _broken_connect(*args, **kwargs):
            raise _sqlite3.DatabaseError("simulated DB corruption")

        monkeypatch.setattr(_sqlite3, "connect", _broken_connect)

        mod = self._reload_module()
        assert mod._projects_for_sessions(["sid-a"]) == {}
        err = capsys.readouterr().err
        assert "project_state connect failed" in err

    def test_projects_for_sessions_returns_empty_on_query_error(
        self, tmp_path, monkeypatch, capsys
    ):
        """If the DB connects but the query raises a non-OperationalError
        (schema drift, programming error), return ``{}`` with a stderr
        breadcrumb. sqlite3.Connection is immutable in 3.11+, so use a
        fake connection returned by a patched connect().
        """
        import sqlite3 as _sqlite3

        self._redirect_state(monkeypatch, tmp_path)

        class _FakeConn:
            def execute(self, *args, **kwargs):
                raise _sqlite3.DatabaseError("simulated schema drift")

            def close(self):
                pass

        monkeypatch.setattr(_sqlite3, "connect", lambda *a, **kw: _FakeConn())

        mod = self._reload_module()
        assert mod._projects_for_sessions(["sid-a"]) == {}
        err = capsys.readouterr().err
        assert "project_state batch lookup failed" in err

    def test_projects_for_sessions_silent_on_operational_error(
        self, tmp_path, monkeypatch, capsys
    ):
        """OperationalError (lock contention, missing-table-on-fresh-install)
        is the expected-recoverable case and must stay silent - it self-heals
        on the next SessionStart fire. Locks in the OperationalError /
        broader-Error split documented in the docstring.
        """
        import sqlite3 as _sqlite3

        self._redirect_state(monkeypatch, tmp_path)

        def _locked_connect(*args, **kwargs):
            raise _sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(_sqlite3, "connect", _locked_connect)

        mod = self._reload_module()
        assert mod._projects_for_sessions(["sid-a"]) == {}
        err = capsys.readouterr().err
        assert "project_state" not in err


# ── activity_tracker ──────────────────────────────────────────────────────


class TestActivityTracker:
    """Tests for the UserPromptSubmit heartbeat hook (activity_tracker.py).

    The hook is a thin wrapper around a subprocess invocation; its contract
    is exactly the argv, env, and exception-swallowing behavior. These tests
    are the rename tripwire for the bundled-missioncache-db wiring: any mechanical
    rename sweep that renames the ``missioncache_db`` module or the bundled
    ``missioncache-db`` directory must update the literals here too, or the hook
    breaks silently on every prompt.
    """

    def _reload_module(self):
        import importlib
        import hooks.activity_tracker as mod

        importlib.reload(mod)
        return mod

    def _feed_stdin(self, monkeypatch, payload: dict) -> None:
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))

    def test_invokes_missioncache_db_heartbeat_auto_with_exact_argv(self, monkeypatch):
        """argv must be exactly [sys.executable, "-m", "missioncache_db", "heartbeat-auto"].

        This is the rename tripwire. The literal "missioncache_db" is the Python
        module name spawned by the subprocess; the literal "heartbeat-auto"
        is the CLI subcommand on that module. A rename sweep that misses
        either string here would silently break time tracking for every
        prompt without raising - the hook swallows OSError from a missing
        module.
        """
        recorded: dict = {}

        def _recorder(argv, **kwargs):
            recorded["argv"] = argv
            recorded["kwargs"] = kwargs
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", _recorder)
        self._feed_stdin(
            monkeypatch,
            {"prompt": "do something real", "session_id": "sid-x", "cwd": "/tmp"},
        )

        mod = self._reload_module()
        mod.main()

        assert recorded["argv"] == [sys.executable, "-m", "missioncache_db", "heartbeat-auto"]

    @pytest.mark.parametrize(
        "source,expect_heartbeat",
        [("system", False), ("loop_wakeup", False), ("schedule_wakeup", False),
         ("poll_event", False), ("user", True), (None, True), ("some_future_source", True)],
    )
    def test_heartbeat_only_for_typed_turns(self, monkeypatch, source, expect_heartbeat):
        """Spec: UserPromptSubmit `source` (types for 2.1.334): `system` and
        the wakeups are machine-injected turns, so they record no time. An
        absent field (still rolling out) keeps recording."""
        calls: list = []
        monkeypatch.setattr(
            subprocess, "run",
            lambda argv, **kw: calls.append(argv) or SimpleNamespace(returncode=0, stdout=b"", stderr=b""),
        )
        payload = {"prompt": "do something real", "session_id": "sid-x", "cwd": "/tmp"}
        if source:
            payload["source"] = source
        self._feed_stdin(monkeypatch, payload)
        self._reload_module().main()
        assert bool(calls) is expect_heartbeat

    def test_subprocess_env_carries_bundled_missioncache_db_on_pythonpath(self, monkeypatch):
        """PYTHONPATH passed to the subprocess must contain the bundled
        ``missioncache-db`` directory path segment.

        The marketplace install ships missioncache-db source inside the plugin tree
        rather than installing it to site-packages, so the subprocess can
        only import it if the bundled dir is on PYTHONPATH. A rename of
        either the bundled dir name or the env-var injection logic must
        be caught here.
        """
        recorded: dict = {}

        def _recorder(argv, **kwargs):
            recorded["env"] = kwargs.get("env")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", _recorder)
        self._feed_stdin(
            monkeypatch,
            {"prompt": "do something real", "session_id": "sid-x", "cwd": "/tmp"},
        )

        mod = self._reload_module()
        mod.main()

        env = recorded["env"]
        assert env is not None, "subprocess.run must be called with an explicit env="
        assert "PYTHONPATH" in env
        bundled = str(mod._BUNDLED_MISSIONCACHE_DB)
        # The bundled dir must appear as a discrete segment of PYTHONPATH
        # (split on os.pathsep) so existing PYTHONPATH entries can coexist
        # without breaking the subprocess import.
        segments = env["PYTHONPATH"].split(os.pathsep)
        assert bundled in segments, (
            f"PYTHONPATH segments {segments!r} must include bundled missioncache-db dir "
            f"{bundled!r} so the subprocess can import the module."
        )

    def test_subprocess_env_carries_claude_session_id(self, monkeypatch):
        """CLAUDE_SESSION_ID is the only signal the heartbeat subprocess has
        for which session this prompt belongs to. Lock the env var name and
        the value pass-through so a rename of the env var (or accidentally
        dropping the wiring) is caught.
        """
        recorded: dict = {}

        def _recorder(argv, **kwargs):
            recorded["env"] = kwargs.get("env")
            return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

        monkeypatch.setattr(subprocess, "run", _recorder)
        self._feed_stdin(
            monkeypatch,
            {"prompt": "real work", "session_id": "abc-123", "cwd": "/tmp"},
        )

        mod = self._reload_module()
        mod.main()

        assert recorded["env"]["CLAUDE_SESSION_ID"] == "abc-123"

    def test_oserror_from_subprocess_is_swallowed(self, monkeypatch):
        """The hook contract documents ``except (TimeoutExpired, OSError): pass``
        so a missing python interpreter, broken venv, or fork() failure does
        not crash Claude Code on prompt submit. Without this test, a refactor
        that narrows the except clause would slip through review and start
        propagating exceptions on every prompt.
        """

        def _exploder(argv, **kwargs):
            raise OSError("simulated fork failure")

        monkeypatch.setattr(subprocess, "run", _exploder)
        self._feed_stdin(
            monkeypatch,
            {"prompt": "work", "session_id": "sid-x", "cwd": "/tmp"},
        )

        mod = self._reload_module()
        # Must not raise. The hook is a fire-and-forget side effect; any
        # exception here would interrupt the user's prompt submission.
        mod.main()


# ── session_title hook ────────────────────────────────────────────────────


class TestSessionTitleHook:
    """Spec source: "Cross-session notifications" in rules/missioncache.md and
    the session_title section of docs/hooks.md.

    Claude Code's cross-session SendMessage addresses a peer by its session
    title, so the title has to equal the project name for anything to reach the
    session that owns a project. The contract:

    * Title from the EXPLICIT binding in project_state, so titled sessions and
      the sessions live_sessions_for_project reports are one set.
    * Set once per binding, so a manual /rename survives.
    * Runs on slash commands too, or /missioncache:load could never retitle.
    * Never raises, and stays silent when there is nothing to say.
    """

    @staticmethod
    def _redirect_state(monkeypatch, home: Path):
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        db_path = home / ".claude" / "hooks-state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", db_path)
        monkeypatch.setattr(missioncache_db, "MISSIONCACHE_ROOT", home / ".missioncache")
        return db_path

    @staticmethod
    def _project_dir(home: Path, name: str, where: str = "active") -> None:
        (home / ".missioncache" / where / name).mkdir(parents=True)

    @staticmethod
    def _bind(db_path: Path, session_id: str, project_name: str, alive: bool = True):
        """Bind a session to a project, and by default give it a live pid record.

        The pid record is not optional scaffolding: a session only counts as a
        live peer when its pid proves it is running, so a binding without one
        models a stale row from a session that exited months ago.
        """
        import sqlite3 as _sqlite3

        from missioncache_db import (  # type: ignore[import-not-found]
            init_hooks_state_db_schema,
            session_pid_path,
        )

        conn = _sqlite3.connect(db_path)
        try:
            init_hooks_state_db_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO project_state (session_id, project_name) "
                "VALUES (?, ?)",
                (session_id, project_name),
            )
            conn.commit()
        finally:
            conn.close()

        if alive:
            rec = session_pid_path(session_id)
            rec.parent.mkdir(parents=True, exist_ok=True)
            rec.write_text(
                json.dumps({"sessionId": session_id, "pid": os.getpid(), "startTime": None})
            )

    def _run(self, monkeypatch, capsys, payload: dict) -> dict | None:
        """Run the hook against ``payload``; return the parsed stdout JSON."""
        import importlib

        import hooks.session_title as mod

        importlib.reload(mod)
        monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload)))
        mod.main()
        out = capsys.readouterr().out.strip()
        return json.loads(out) if out else None

    def test_titles_a_bound_session_after_its_project(
        self, tmp_path, monkeypatch, capsys
    ):
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj"
        assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"

    def test_silent_for_an_unbound_session(self, tmp_path, monkeypatch, capsys):
        self._redirect_state(monkeypatch, tmp_path)
        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"}) is None

    def test_does_not_retitle_on_the_next_prompt(self, tmp_path, monkeypatch, capsys):
        """Steady state is silent: same project, same peers, so the computed
        title equals the recorded one and nothing is emitted. This silence is
        what lets a manual /rename survive day to day."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "again"}) is None

    def test_retitles_when_the_bound_project_changes(self, tmp_path, monkeypatch, capsys):
        """A mid-session /missioncache:load moves the binding, so the address
        has to move with it."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        self._bind(db, "sid-a", "other-proj")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "other-proj"

    def test_runs_on_slash_commands(self, tmp_path, monkeypatch, capsys):
        """The other UserPromptSubmit hooks skip slash commands; this one must
        not, or /missioncache:load would never trigger the retitle."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        out = self._run(
            monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:load x"}
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj"

    def test_load_with_a_name_titles_in_the_same_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        """The load command binds the session while it runs, after this hook
        fired. Its argument names the project, so the title must not wait for
        the next prompt."""
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        out = self._run(
            monkeypatch, capsys,
            {"session_id": "sid-a", "prompt": "/missioncache:load demo-proj"},
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj"

    def test_load_moves_the_title_off_the_old_project_at_once(
        self, tmp_path, monkeypatch, capsys
    ):
        db = self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "other-proj")
        self._bind(db, "sid-a", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        out = self._run(
            monkeypatch, capsys,
            {"session_id": "sid-a", "prompt": "/missioncache:load other-proj"},
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "other-proj"

    def test_load_takes_a_suffix_when_a_live_peer_holds_the_name(
        self, tmp_path, monkeypatch, capsys
    ):
        db = self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        self._bind(db, "sid-a", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        out = self._run(
            monkeypatch, capsys,
            {"session_id": "sid-b", "prompt": "/missioncache:load demo-proj"},
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

    def test_new_with_a_free_name_titles_in_the_same_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect_state(monkeypatch, tmp_path)
        out = self._run(
            monkeypatch, capsys,
            {"session_id": "sid-a", "prompt": "/missioncache:new fresh-proj --jira PROJ-1"},
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "fresh-proj"

    def test_fork_titles_after_the_child_in_the_same_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        """The fork binds the session to the child, so the address moves there."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        self._bind(db, "sid-a", "demo-proj")
        out = self._run(
            monkeypatch, capsys,
            {"session_id": "sid-a", "prompt": "/missioncache:fork demo-proj demo-lane --jira PROJ-1"},
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-lane"

    def test_rename_titles_after_the_new_name_in_the_same_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        db = self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        self._bind(db, "sid-a", "demo-proj")
        out = self._run(
            monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:rename demo-core"}
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-core"

    @pytest.mark.parametrize(
        "prompt",
        [
            "/missioncache:load missing-proj",  # not an active project
            "/missioncache:load",  # no name: the command shows a picker
            "/missioncache:new done-proj",  # taken: the command stops to ask
            "/missioncache:new add caching layer",  # a description, not a name
            "/missioncache:new Bad_Name",  # a name the command rejects
            "load demo-proj",  # not the command
            "/missioncache:fork missing-proj lane",  # no such parent
            "/missioncache:fork done-proj done-proj",  # child name taken
            "/missioncache:fork done-proj",  # no child: the command asks
            "/missioncache:rename done-proj",  # taken: the rename refuses
            "/missioncache:rename",  # no name: the command shows usage
        ],
    )
    def test_no_title_from_a_name_the_command_will_not_bind(
        self, tmp_path, monkeypatch, capsys, prompt
    ):
        """Only an exact, usable name counts. Everything else waits for the
        binding the command writes, and titles on the next prompt."""
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "done-proj", where="completed")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": prompt}) is None

    def test_rename_in_an_unbound_session_does_not_title(self, tmp_path, monkeypatch, capsys):
        """The command renames the bound project and stops when there is none."""
        self._redirect_state(monkeypatch, tmp_path)
        out = self._run(
            monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:rename demo-core"}
        )
        assert out is None

    def test_second_live_session_on_one_project_gets_a_suffix(
        self, tmp_path, monkeypatch, capsys
    ):
        """One project can carry two sessions, and then one name cannot serve
        both - the address has to stay distinct."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._bind(db, "sid-b", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        out = self._run(monkeypatch, capsys, {"session_id": "sid-b", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

    def test_a_long_dead_session_does_not_push_us_to_a_suffix(
        self, tmp_path, monkeypatch, capsys
    ):
        """project_state keeps a row for every session that ever loaded the
        project. A months-old row still holding the plain title must not cost
        the only running session its name."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-ancient", "demo-proj", alive=False)
        self._bind(db, "sid-a", "demo-proj")

        from missioncache_db import write_session_title  # type: ignore[import-not-found]

        write_session_title("sid-ancient", "demo-proj", "demo-proj")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj"

    def test_a_suffix_is_kept_after_the_plain_name_frees(
        self, tmp_path, monkeypatch, capsys
    ):
        """A session keeps its number while nobody else holds it, so its
        address does not move under peers that already know it (Tomer,
        2026-12-01: a resumed session must come back with the same number)."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._bind(db, "sid-b", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        out = self._run(monkeypatch, capsys, {"session_id": "sid-b", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

        # sid-a's process dies; the plain name is free again.
        from missioncache_db import session_pid_path  # type: ignore[import-not-found]

        rec = session_pid_path("sid-a")
        rec.write_text(json.dumps({"sessionId": "sid-a", "pid": self._dead_pid_static()}))
        assert self._run(monkeypatch, capsys, {"session_id": "sid-b", "prompt": "hi"}) is None

    def test_a_resumed_session_gets_its_title_back(self, tmp_path, monkeypatch, capsys):
        """Claude Code shows a resumed session under another name while the
        record still says the title was applied, so the hook stayed silent."""
        from missioncache_db import mark_session_title_stale  # type: ignore[import-not-found]

        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"}) is None
        mark_session_title_stale("sid-a")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj"
        # Sent once: the write clears the mark.
        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"}) is None

    def test_a_resumed_session_keeps_its_number(self, tmp_path, monkeypatch, capsys):
        from missioncache_db import mark_session_title_stale, write_session_title  # type: ignore[import-not-found]

        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-b", "demo-proj")
        write_session_title("sid-b", "demo-proj-2", "demo-proj")
        mark_session_title_stale("sid-b")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-b", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

    def test_a_resumed_session_whose_number_was_taken_moves(
        self, tmp_path, monkeypatch, capsys
    ):
        from missioncache_db import mark_session_title_stale, write_session_title  # type: ignore[import-not-found]

        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._bind(db, "sid-b", "demo-proj")
        write_session_title("sid-a", "demo-proj", "demo-proj")
        write_session_title("sid-b", "demo-proj", "demo-proj")  # held while sid-b was closed
        mark_session_title_stale("sid-b")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-b", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

    def test_first_prompt_race_heals_on_the_next_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        """Two sessions racing their first prompt can both take the plain name.
        The recompute turns that from a permanent collision into a one-prompt
        one: the next prompt of either sees the other's record and moves to -2."""
        from missioncache_db import write_session_title  # type: ignore[import-not-found]

        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._bind(db, "sid-b", "demo-proj")
        # Simulate the race outcome: both records claim the plain name.
        write_session_title("sid-a", "demo-proj", "demo-proj")
        write_session_title("sid-b", "demo-proj", "demo-proj")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-b", "prompt": "hi"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

    _REAPED_STATIC: list = []  # Windows pid-recycle guard, same as _dead_pid

    @classmethod
    def _dead_pid_static(cls):
        from missioncache_db import proc as _proc

        for _ in range(10):
            p = subprocess.Popen([sys.executable, "-c", ""])
            p.wait()
            cls._REAPED_STATIC.append(p)
            if _proc.process_alive(p.pid) is False:
                return p.pid
        raise AssertionError("could not obtain a reliably dead pid")

    def test_silent_in_a_subagent(self, tmp_path, monkeypatch, capsys):
        """A subagent is not a session anyone addresses, and titling from one
        would rename the parent it runs under."""
        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        payload = {"session_id": "sid-a", "agent_id": "sub-1", "prompt": "hi"}
        assert self._run(monkeypatch, capsys, payload) is None

    def test_records_what_it_applied(self, tmp_path, monkeypatch, capsys):
        """The recorded title is what the lookup hands callers to address, so
        it must land before the title is announced."""
        from missioncache_db import read_session_title  # type: ignore[import-not-found]

        db = self._redirect_state(monkeypatch, tmp_path)
        self._bind(db, "sid-a", "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "hi"})
        record = read_session_title("sid-a")
        assert record["title"] == "demo-proj"
        assert record["projectName"] == "demo-proj"

    # ── /missioncache:load with no name: the reply that picks a project ──────
    #
    # The command lists the projects and waits. The reply is a prompt of its
    # own, sent before the command binds anything, and Claude Code takes a
    # title from this hook only when a prompt is sent. Without the pick, the
    # session kept its old name until the prompt after that.

    def test_the_reply_that_picks_a_project_titles_the_session(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")

        asked = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:load"})
        picked = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "demo-proj"})

        assert asked is None, "nothing is known yet when the list is asked for"
        assert picked["hookSpecificOutput"]["sessionTitle"] == "demo-proj"

    def test_a_pick_takes_a_suffix_when_a_live_peer_holds_the_name(
        self, tmp_path, monkeypatch, capsys
    ):
        from missioncache_db import write_session_title  # type: ignore[import-not-found]

        db = self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        self._bind(db, "sid-peer", "demo-proj")
        write_session_title("sid-peer", "demo-proj", "demo-proj")

        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:load"})
        picked = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "demo-proj"})

        assert picked["hookSpecificOutput"]["sessionTitle"] == "demo-proj-2"

    def test_a_project_name_typed_on_its_own_is_not_a_pick(
        self, tmp_path, monkeypatch, capsys
    ):
        """Only the reply to the list counts. A prompt that happens to be a
        project's name must not rename a session that is not being bound."""
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")

        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "demo-proj"}) is None

    def test_only_the_very_next_prompt_can_be_the_pick(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")

        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:load"})
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "actually, never mind"})
        later = self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "demo-proj"})

        assert later is None

    def test_a_reply_that_is_not_an_active_project_is_not_a_pick(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        self._project_dir(tmp_path, "old-proj", where="completed")

        for reply in ("2", "the demo one", "old-proj", "no-such-proj"):
            self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:load"})
            assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": reply}) is None, reply

    def test_a_pick_that_comes_too_late_is_not_one(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")
        self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "/missioncache:load"})
        mark = missioncache_db._project_pick_path("sid-a")
        long_ago = time.time() - missioncache_db.PROJECT_PICK_SECONDS - 60
        os.utime(mark, (long_ago, long_ago))

        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "demo-proj"}) is None

    def test_another_session_s_list_does_not_make_this_reply_a_pick(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect_state(monkeypatch, tmp_path)
        self._project_dir(tmp_path, "demo-proj")

        self._run(monkeypatch, capsys, {"session_id": "sid-other", "prompt": "/missioncache:load"})

        assert self._run(monkeypatch, capsys, {"session_id": "sid-a", "prompt": "demo-proj"}) is None

    def test_survives_malformed_stdin(self, monkeypatch, capsys):
        import importlib

        import hooks.session_title as mod

        importlib.reload(mod)
        monkeypatch.setattr(sys, "stdin", StringIO("not json"))
        mod.main()
        assert capsys.readouterr().out == ""


class TestMirrorDrift:
    """Drift guards for the deliberately-inlined hook mirrors, precedent
    test_statusline_fork's regex-equality assertion. The mirrors exist because
    this harness mocks missioncache_db wholesale in other tests; these tests
    import the real package and hold each mirror to its canonical twin.
    """

    CWD_TABLE = [
        "/Users/x/work",             # plain POSIX
        "/Users/x/.claude",          # dot
        "/Users/x/my_project",       # underscore
        r"C:\Users\x\work",          # Windows drive + backslashes
        "/Users/x/שלום/דוד",         # non-ASCII flattens entirely
    ]

    def test_cwd_key_equals_the_canonical_encoder(self):
        import importlib

        import missioncache_db
        import hooks.session_start as mod

        importlib.reload(mod)
        for path in self.CWD_TABLE:
            assert mod._cwd_key(path) == missioncache_db.encode_claude_project_dir(
                path
            ), path

    def test_encoder_pins_the_documented_rule(self):
        import missioncache_db

        assert missioncache_db.encode_claude_project_dir("/a/b_c/.d") == "-a-b-c--d"
        assert (
            missioncache_db.encode_claude_project_dir(r"C:\Users\x")
            == "C--Users-x"
        )

    def test_replace_retry_mirrors_share_the_contract(self):
        """attempts default and backoff shape must match across all copies -
        drift here is invisible until a Windows box hits contention."""
        import inspect

        import importlib
        import hooks.pre_compact as pc
        from missioncache_db import filelock

        importlib.reload(pc)
        canonical = inspect.signature(filelock.replace_with_retry)
        mirror = inspect.signature(pc._replace_with_retry)
        assert (
            canonical.parameters["attempts"].default
            == mirror.parameters["attempts"].default
        )
        # Backoff constants: both start at 0.01 and double - assert via source
        # rather than execution (executing needs a stuck file).
        # The canonical loop is shared by replace_with_retry and move_with_retry.
        canon_src = inspect.getsource(filelock._retry_sharing_violation)
        mirror_src = inspect.getsource(pc._replace_with_retry)
        for token in ("0.01", "delay *= 2", 'os.name != "nt"'):
            assert token in canon_src, token
            assert token in mirror_src, token

    def test_pre_compact_lock_passes_the_cross_process_contract(self, tmp_path):
        """The hook's inlined lock copy against the canonical lock, both ways:
        this process HOLDS via the hook mirror while a real child using the
        canonical filelock must block, and acquires only after release.
        Same mutation-verified safe shape as test_filelock's contract test.
        """
        import importlib
        import subprocess
        import sys as _sys
        import time as _time
        from pathlib import Path as _Path

        import hooks.pre_compact as pc
        from missioncache_db import filelock

        importlib.reload(pc)
        target = tmp_path / "demo-context.md"
        lock_path = tmp_path / "demo-context.md.lock"
        started = tmp_path / "started"
        acquired = tmp_path / "acquired"
        pkg_dir = str(_Path(filelock.__file__).resolve().parents[1])
        child_code = (
            "import sys\n"
            f"sys.path.insert(0, {pkg_dir!r})\n"
            "from pathlib import Path\n"
            "from missioncache_db import filelock\n"
            f"Path({str(started)!r}).write_text('x', encoding='utf-8')\n"
            f"with filelock.exclusive_lock(Path({str(lock_path)!r})):\n"
            f"    Path({str(acquired)!r}).write_text('x', encoding='utf-8')\n"
        )
        child = None

        def _wait_for(path, what, timeout=30):
            deadline = _time.monotonic() + timeout
            while _time.monotonic() < deadline:
                if path.exists():
                    return
                _time.sleep(0.05)
            raise AssertionError(what)

        try:
            with pc._file_lock(target):
                child = subprocess.Popen([_sys.executable, "-c", child_code])
                _wait_for(started, "child never started")
                _time.sleep(1.0)
                assert not acquired.exists(), (
                    "canonical lock acquired while the hook mirror held"
                )
            _wait_for(acquired, "the blocked waiter never acquired after release")
            assert child.wait(timeout=30) == 0
        finally:
            if child and child.poll() is None:
                child.kill()
                child.wait(timeout=30)


# ── lead session: title hook and start hook ──────────────────────────────


class TestLeadSessionTitle:
    """Spec: a lead session (/missioncache:start-leading) bound to a project keeps that
    project's title, and that title is the address `lead_session` hands out.
    Only a lead with no project takes the reserved `missioncache-lead`, which
    like a project title is emitted once and stays silent in the steady state."""

    @staticmethod
    def _redirect(monkeypatch, home: Path):
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        db_path = home / ".claude" / "hooks-state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", db_path)
        return db_path

    @staticmethod
    def _bind(db_path: Path, session_id: str, project_name: str):
        import sqlite3 as _sqlite3
        from missioncache_db import init_hooks_state_db_schema  # type: ignore[import-not-found]

        conn = _sqlite3.connect(db_path)
        try:
            init_hooks_state_db_schema(conn)
            conn.execute(
                "INSERT OR REPLACE INTO project_state (session_id, project_name) VALUES (?, ?)",
                (session_id, project_name),
            )
            conn.commit()
        finally:
            conn.close()

    def _run(self, monkeypatch, capsys, payload: dict):
        import importlib

        import hooks.session_title as mod

        importlib.reload(mod)
        monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload)))
        mod.main()
        out = capsys.readouterr().out.strip()
        return json.loads(out) if out else None

    @staticmethod
    def _row_title(db_path: Path, session_id: str):
        import sqlite3 as _sqlite3

        conn = _sqlite3.connect(db_path)
        try:
            row = conn.execute(
                "SELECT title FROM lead_session WHERE session_id = ?", (session_id,)
            ).fetchone()
        finally:
            conn.close()
        return row[0] if row else None

    def test_a_bound_lead_keeps_its_project_title(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        db_path = self._redirect(monkeypatch, tmp_path)
        self._bind(db_path, "sid-lead", "some-project")
        out = self._run(
            monkeypatch, capsys, {"session_id": "sid-lead", "prompt": "/missioncache:start-leading"}
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "some-project"
        missioncache_db.set_lead_session("sid-lead")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is None
        # The address older MCP servers read from the row is the same title.
        assert self._row_title(db_path, "sid-lead") == "some-project"
        assert missioncache_db.lead_title_for("sid-lead") == "some-project"

    def test_a_lead_whose_binding_goes_takes_the_reserved_title(
        self, tmp_path, monkeypatch, capsys
    ):
        import sqlite3 as _sqlite3

        import missioncache_db  # type: ignore[import-not-found]

        db_path = self._redirect(monkeypatch, tmp_path)
        self._bind(db_path, "sid-lead", "some-project")
        missioncache_db.set_lead_session("sid-lead")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is not None
        conn = _sqlite3.connect(db_path)
        conn.execute("DELETE FROM project_state WHERE session_id = 'sid-lead'")
        conn.commit()
        conn.close()
        out = self._run(monkeypatch, capsys, {"session_id": "sid-lead"})
        assert out["hookSpecificOutput"]["sessionTitle"] == missioncache_db.LEAD_SESSION_TITLE
        assert self._row_title(db_path, "sid-lead") == missioncache_db.LEAD_SESSION_TITLE

    def test_a_bound_lead_showing_the_reserved_title_gets_its_project_back(
        self, tmp_path, monkeypatch, capsys
    ):
        """Upgrade path: a lead titled `missioncache-lead` by an older version
        takes its project title on the next prompt, without /missioncache:stop-leading, and the
        row follows so the address stays right."""
        import missioncache_db  # type: ignore[import-not-found]

        db_path = self._redirect(monkeypatch, tmp_path)
        missioncache_db.write_session_title(
            "sid-lead", missioncache_db.LEAD_SESSION_TITLE, missioncache_db.LEAD_SESSION_TITLE
        )
        missioncache_db.set_lead_session("sid-lead")
        assert self._row_title(db_path, "sid-lead") == missioncache_db.LEAD_SESSION_TITLE
        self._bind(db_path, "sid-lead", "some-project")

        out = self._run(monkeypatch, capsys, {"session_id": "sid-lead"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "some-project"
        assert self._row_title(db_path, "sid-lead") == "some-project"

    def test_lead_title_is_emitted_once(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        missioncache_db.set_lead_session("sid-lead")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is not None
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is None

    def test_a_non_lead_session_is_unaffected(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        db_path = self._redirect(monkeypatch, tmp_path)
        missioncache_db.set_lead_session("sid-lead")
        self._bind(db_path, "sid-worker", "some-project")
        # A worker with no pid record and no peers takes the plain project name.
        out = self._run(monkeypatch, capsys, {"session_id": "sid-worker"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "some-project"

    def test_a_stopped_lead_gives_the_title_back(self, tmp_path, monkeypatch, capsys):
        """`missioncache-lead` is an ADDRESS, not a name to keep.

        Every working session sends its change notices there and
        `attach_lead_session` hands out the bare constant, so a session still
        displaying it after `lead stop` keeps receiving mail meant for whoever
        holds the role now. The lead is unbound by design, so nothing else in
        `resolve_title` would ever speak for it.
        """
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        missioncache_db.set_lead_session("sid-lead")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is not None

        missioncache_db.clear_lead_session("sid-lead")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-lead"})
        assert out is not None, "a demoted lead must be re-titled, not left silent"
        title = out["hookSpecificOutput"]["sessionTitle"]
        assert title != missioncache_db.LEAD_SESSION_TITLE
        assert title == "session-sid-le"

    def test_a_replaced_lead_gives_the_title_back(self, tmp_path, monkeypatch, capsys):
        """Replacement, not just stop. The NEW lead must be the only session
        emitting the constant, or the harness renames it on collision and the
        address in every write-tool response reaches the wrong window."""
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        missioncache_db.set_lead_session("sid-old")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-old"}) is not None

        missioncache_db.set_lead_session("sid-new")
        old_out = self._run(monkeypatch, capsys, {"session_id": "sid-old"})
        assert old_out["hookSpecificOutput"]["sessionTitle"] != missioncache_db.LEAD_SESSION_TITLE
        new_out = self._run(monkeypatch, capsys, {"session_id": "sid-new"})
        assert new_out["hookSpecificOutput"]["sessionTitle"] == missioncache_db.LEAD_SESSION_TITLE

    def test_lead_titles_the_session_in_the_same_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        """`lead set` runs after this hook, so the title must come from the
        command itself, or the lead stays unaddressable until the next prompt."""
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        out = self._run(
            monkeypatch, capsys, {"session_id": "sid-lead", "prompt": "/missioncache:start-leading"}
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == missioncache_db.LEAD_SESSION_TITLE

    def test_stop_leading_gives_the_title_back_in_the_same_prompt(
        self, tmp_path, monkeypatch, capsys
    ):
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        missioncache_db.set_lead_session("sid-lead")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is not None

        # The row is still there: stop-leading clears it only after this hook.
        out = self._run(
            monkeypatch, capsys, {"session_id": "sid-lead", "prompt": "/missioncache:stop-leading"}
        )
        assert out["hookSpecificOutput"]["sessionTitle"] == "session-sid-le"

    def test_a_lead_command_that_never_recorded_the_role_is_undone(
        self, tmp_path, monkeypatch, capsys
    ):
        """The command title is taken on trust. When `lead set` did not record
        the role, the next prompt must not leave the session holding the
        address every working session sends to."""
        import missioncache_db  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        self._run(monkeypatch, capsys, {"session_id": "sid-x", "prompt": "/missioncache:start-leading"})
        out = self._run(monkeypatch, capsys, {"session_id": "sid-x", "prompt": "hello"})
        assert out["hookSpecificOutput"]["sessionTitle"] != missioncache_db.LEAD_SESSION_TITLE

    def test_text_that_only_mentions_the_command_does_not_retitle(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect(monkeypatch, tmp_path)
        out = self._run(
            monkeypatch,
            capsys,
            {"session_id": "sid-x", "prompt": "what does /missioncache:start-leading do?"},
        )
        assert out is None

    def test_the_old_command_name_no_longer_makes_the_lead(self, tmp_path, monkeypatch, capsys):
        """`/missioncache:lead` was renamed to `/missioncache:start-leading`."""
        self._redirect(monkeypatch, tmp_path)
        out = self._run(monkeypatch, capsys, {"session_id": "sid-x", "prompt": "/missioncache:lead"})
        assert out is None, out

    def test_a_demoted_lead_that_is_bound_falls_back_to_its_project(
        self, tmp_path, monkeypatch, capsys
    ):
        """A lead that had also run /missioncache:load led under its project
        title, so ending the role leaves that title alone."""
        import missioncache_db  # type: ignore[import-not-found]

        db_path = self._redirect(monkeypatch, tmp_path)
        self._bind(db_path, "sid-lead", "some-project")
        missioncache_db.set_lead_session("sid-lead")
        out = self._run(monkeypatch, capsys, {"session_id": "sid-lead"})
        assert out["hookSpecificOutput"]["sessionTitle"] == "some-project"

        missioncache_db.clear_lead_session("sid-lead")
        assert self._run(monkeypatch, capsys, {"session_id": "sid-lead"}) is None
        assert missioncache_db.read_session_title("sid-lead")["title"] == "some-project"


def _count_in(db, count, _db, *args):
    """Count in ``db``: the hook opens its own TaskDB, which _run mocks."""
    return count(db, *args)


class TestLeadSessionStartReminder:
    """Spec: the lead role lives in the DB, so after a compaction or resume the
    session-start hook must remind the session it is the lead. A fresh startup
    and a non-lead session get nothing."""

    def _run(self, monkeypatch, capsys, tmp_path, session_id, source):
        import importlib

        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        db_path = tmp_path / ".claude" / "hooks-state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", db_path)
        cwd = tmp_path / "repo"
        cwd.mkdir(exist_ok=True)
        monkeypatch.chdir(cwd)
        monkeypatch.setattr("os.getcwd", lambda: str(cwd))
        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        # A real pipe, not StringIO: get_session_context peeks stdin with
        # select.select, which needs a file descriptor.
        _patch_stdin_payload(monkeypatch, {"session_id": session_id, "source": source})
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        mock_db.get_repos.return_value = []
        mock_db.get_active_tasks.return_value = []
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)

        import hooks.session_start as mod

        importlib.reload(mod)
        mod.main()
        return capsys.readouterr().out

    def test_compact_reminds_the_lead(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", tmp_path / ".claude" / "hooks-state.db")
        (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
        missioncache_db.set_lead_session("sid-lead")
        out = self._run(monkeypatch, capsys, tmp_path, "sid-lead", "compact")
        assert "## Lead session" in out
        # The delta loop is opt-in (Tomer, 2026-09-22). The reminder tells the
        # lead its role survived and offers to restart the loop; it must never
        # instruct a restart, or a role asked for once resumes waking the
        # session on a timer nobody agreed to.
        assert "offer to restart" in out.lower()
        assert "do not schedule it" in out.lower()
        # Claude Code restores unexpired scheduled tasks on resume
        # (scheduled-tasks docs), so the loop may still be running. The
        # reminder must send the lead to CronList before offering a restart,
        # or a second loop doubles every tick.
        assert "CronList" in out
        assert "loop ended" not in out.lower()

    def test_resume_reminds_the_lead(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", tmp_path / ".claude" / "hooks-state.db")
        (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
        missioncache_db.set_lead_session("sid-lead")
        out = self._run(monkeypatch, capsys, tmp_path, "sid-lead", "resume")
        assert "## Lead session" in out
        # The rules for passing a change on come back with the role: the
        # command text that carried them is gone after a compaction.
        assert "Quote what it changes there" in out
        assert "lead-pass-on" not in out, "the markers themselves are not printed"
        assert "### Step 6" not in out, "only the marked part is printed"
        assert "### Step 5 of /missioncache:start-leading" in out, "brief and broadcast look for that name"
        assert len(out) < 9000, "Claude Code cuts a hook's output at 10,000 characters"

    @pytest.mark.parametrize("content", [
        None, "no markers", "<!-- lead-pass-on -->\nstart only", "<!-- lead-pass-on -->\n<!-- /lead-pass-on -->", b"<!-- lead-pass-on -->\xff<!-- /lead-pass-on -->"])
    def test_unreadable_rules_say_to_pass_nothing_on(self, tmp_path, monkeypatch, content):
        import hooks.session_start as mod

        (tmp_path / "hooks").mkdir()
        (tmp_path / "commands").mkdir()
        if content is not None:
            data = content if isinstance(content, bytes) else content.encode()
            (tmp_path / "commands" / "start-leading.md").write_bytes(data)
        monkeypatch.setattr(mod, "__file__", str(tmp_path / "hooks" / "session_start.py"))
        assert "pass nothing on" in mod.lead_pass_on_rules()

    @pytest.mark.parametrize("source, shown", [("resume", True), ("compact", False)])
    def test_a_resumed_lead_hears_how_much_it_missed(self, tmp_path, monkeypatch, capsys, source, shown):
        import missioncache_db
        from missioncache_db import TaskDB, events

        (tmp_path / ".claude").mkdir()
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", tmp_path / ".claude" / "hooks-state.db")
        db = TaskDB(db_path=tmp_path / "log.db")
        db.initialize()
        for sid in ("sid-a", "sid-b", "sid-lead"):
            events.record_events(db, "alpha", [("recent_change", "x", None)], sid)
        monkeypatch.setattr(events, "count_events_after", partial(_count_in, db, events.count_events_after))
        missioncache_db.set_lead_session("sid-lead")
        out = self._run(monkeypatch, capsys, tmp_path, "sid-lead", source)
        assert "Other sessions logged" not in out, "no check yet, so nothing to count from"
        missioncache_db.mark_lead_tick("sid-lead", 0)
        out = self._run(monkeypatch, capsys, tmp_path, "sid-lead", source)
        assert ("Other sessions logged 2 changes since your last check" in out) is shown
        assert "Quote what it changes there" in out

        def upto(event_id):
            missioncache_db.mark_lead_tick("sid-lead", event_id)
            return self._run(monkeypatch, capsys, tmp_path, "sid-lead", source)

        ids = sorted(e["id"] for e in events.list_events(db))
        assert ("Other sessions logged 1 changes" in upto(ids[0])) is shown
        assert "Other sessions logged" not in upto(ids[1]), "only its own row is left"

    def test_a_count_that_fails_is_said_and_keeps_the_reminder(self, tmp_path, monkeypatch, capsys):
        import missioncache_db
        from missioncache_db import events

        (tmp_path / ".claude").mkdir()
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", tmp_path / ".claude" / "hooks-state.db")

        def locked(*args):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(events, "count_events_after", locked)
        missioncache_db.set_lead_session("sid-lead")
        missioncache_db.mark_lead_tick("sid-lead", 0)
        out = self._run(monkeypatch, capsys, tmp_path, "sid-lead", "resume")
        assert "## Lead session" in out and "Quote what it changes there" in out
        assert "could not be read" in out

    def test_the_commands_that_point_at_the_rules_still_match(self):
        """brief --delta and broadcast --pass-on hold no copy of the rules, only
        the name of the step, so a renamed step or flag leaves them pointing nowhere."""
        commands = Path(__file__).resolve().parents[2] / "commands"
        lead = (commands / "start-leading.md").read_text(encoding="utf-8")
        title = "Change Notices, and Passing a Change On"
        assert f"### Step 5: {title}\n" in lead
        assert title in (commands / "brief.md").read_text(encoding="utf-8")
        assert "/missioncache:broadcast --pass-on event <id> to <projects>" in lead
        assert "`--pass-on event <id> to <projects>`" in (commands / "broadcast.md").read_text(encoding="utf-8")

    def test_startup_and_non_lead_stay_silent(self, tmp_path, monkeypatch, capsys):
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", tmp_path / ".claude" / "hooks-state.db")
        (tmp_path / ".claude").mkdir(parents=True, exist_ok=True)
        missioncache_db.set_lead_session("sid-lead")
        assert "## Lead session" not in self._run(monkeypatch, capsys, tmp_path, "sid-lead", "startup")
        assert "## Lead session" not in self._run(monkeypatch, capsys, tmp_path, "sid-other", "compact")


# ── resume lists: the hooks that record and close a session ──────────────


class TestResumeListHooks:
    """Spec source: the approved session-resume plan (resume_sessions module
    docstring): UserPromptSubmit and SessionStart record a session as seen on
    every prompt, also when the title hook has nothing to emit, and SessionEnd
    closes it, placing a project session in Saved. No hook ever raises."""

    @staticmethod
    def _redirect(monkeypatch, home: Path):
        import missioncache_db  # type: ignore[import-not-found]

        monkeypatch.setattr("pathlib.Path.home", lambda: home)
        db_path = home / ".claude" / "hooks-state.db"
        db_path.parent.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", db_path)
        monkeypatch.setattr(missioncache_db, "MISSIONCACHE_ROOT", home / ".missioncache")
        monkeypatch.setattr(missioncache_db, "DB_PATH", home / ".missioncache" / "tasks.db")

    @staticmethod
    def _bind(home: Path, session_id: str, project: str) -> None:
        import sqlite3 as _sqlite3

        from missioncache_db import init_hooks_state_db_schema  # type: ignore[import-not-found]

        conn = _sqlite3.connect(home / ".claude" / "hooks-state.db")
        init_hooks_state_db_schema(conn)
        conn.execute("INSERT INTO project_state (session_id, project_name) VALUES (?, ?)", (session_id, project))
        conn.commit()
        conn.close()

    @staticmethod
    def _row(session_id: str):
        from missioncache_db import resume_sessions  # type: ignore[import-not-found]

        conn = resume_sessions.hook_connect()
        try:
            return resume_sessions.get_session(conn, session_id)
        finally:
            conn.close()

    @staticmethod
    def _run(monkeypatch, module: str, payload: dict) -> None:
        import importlib

        mod = importlib.import_module(f"hooks.{module}")
        importlib.reload(mod)
        monkeypatch.setattr(sys, "stdin", StringIO(json.dumps(payload)))
        mod.main()

    def test_every_prompt_records_the_session_even_when_no_title_is_emitted(
        self, tmp_path, monkeypatch, capsys
    ):
        self._redirect(monkeypatch, tmp_path)
        payload = {"session_id": "sid-a", "prompt": "hi", "cwd": "/work/repo"}
        self._run(monkeypatch, "session_title", payload)
        assert capsys.readouterr().out == ""  # unbound: nothing to emit
        row = self._row("sid-a")
        assert row is not None and row["open"] is True and row["cwd"] == "/work/repo"

    def test_a_subagent_prompt_records_nothing(self, tmp_path, monkeypatch):
        self._redirect(monkeypatch, tmp_path)
        self._run(monkeypatch, "session_title", {"session_id": "sid-a", "agent_id": "x", "cwd": "/w"})
        assert self._row("sid-a") is None

    def test_the_prompt_hook_names_the_row_after_the_title_it_just_wrote(self, tmp_path, monkeypatch):
        self._redirect(monkeypatch, tmp_path)
        self._bind(tmp_path, "sid-a", "demo-proj")
        self._run(monkeypatch, "session_title", {"session_id": "sid-a", "prompt": "hi", "cwd": "/work/repo"})
        row = self._row("sid-a")
        assert row["mc_title"] == "demo-proj" and row["name"] == "demo-proj"

    def test_session_start_records_the_session_and_drops_a_stale_pid(self, tmp_path, monkeypatch):
        """A resume from a launcher the hook cannot resolve keeps the id: the
        old pid record goes, and the row stops pointing at the old process."""
        import missioncache_db  # type: ignore[import-not-found]
        from missioncache_db import resume_sessions  # type: ignore[import-not-found]

        self._redirect(monkeypatch, tmp_path)
        cwd = tmp_path / "repo"
        cwd.mkdir()
        monkeypatch.chdir(cwd)
        pid_file = missioncache_db.session_pid_path("sid-a")
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_file.write_text(json.dumps({"sessionId": "sid-a", "pid": 999999, "startTime": "T0"}))
        conn = resume_sessions.hook_connect()
        resume_sessions.record_seen(conn, "sid-a", str(cwd), None, start=True)
        conn.close()
        assert self._row("sid-a")["pid"] == 999999

        monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
        _patch_stdin_payload(monkeypatch, {"session_id": "sid-a", "source": "resume"})
        import importlib

        mod = importlib.reload(importlib.import_module("hooks.session_start"))
        monkeypatch.setattr(mod, "_resolve_session_pid", lambda: None)
        mock_db = MagicMock()
        mock_db.find_task_for_cwd.return_value = None
        monkeypatch.setattr(missioncache_db, "TaskDB", lambda: mock_db)
        mod.main()
        assert not pid_file.exists()
        row = self._row("sid-a")
        assert row["open"] is True and row["pid"] is None and row["cwd"] == str(cwd)

    def test_session_end_closes_a_project_session_into_saved(self, tmp_path, monkeypatch):
        self._redirect(monkeypatch, tmp_path)
        self._bind(tmp_path, "sid-a", "demo-proj")
        self._run(
            monkeypatch,
            "session_end",
            {"session_id": "sid-a", "cwd": "/work/repo", "reason": "prompt_input_exit"},
        )
        row = self._row("sid-a")
        assert row["open"] is False
        assert row["list"] == "saved"
        assert row["close_reason"] == "prompt_input_exit"

    def test_session_end_never_raises_on_bad_input(self, tmp_path, monkeypatch):
        self._redirect(monkeypatch, tmp_path)
        for raw in ("", "not json", "[]", json.dumps({"session_id": "../etc"})):
            monkeypatch.setattr(sys, "stdin", StringIO(raw))
            import hooks.session_end as mod

            mod.main()


# ── hooks.json ────────────────────────────────────────────────────────────


class TestHooksManifest:
    """The manifest Claude Code reads. Spec: hooks.md (an `async` hook does
    not hold the event, and Claude never sees stderr from a hook that exits
    0) and the maintainer's 2026-12-03 decision: the heartbeat hook prints
    nothing, so it runs async, and the Stop reminder nobody saw is gone."""

    MANIFEST = Path(__file__).resolve().parent.parent / "hooks.json"

    def _commands(self):
        data = json.loads(self.MANIFEST.read_text())
        for event, groups in data["hooks"].items():
            for group in groups:
                for hook in group["hooks"]:
                    yield event, hook

    def test_heartbeat_hook_is_async(self):
        hooks = [h for _e, h in self._commands() if h["args"][-1].endswith("activity_tracker.py")]
        assert len(hooks) == 1 and hooks[0].get("async") is True

    def test_hooks_that_print_context_are_not_async(self):
        # Output of an async hook never reaches Claude, so these must stay sync.
        for _e, h in self._commands():
            if not h["args"][-1].endswith("activity_tracker.py"):
                assert not h.get("async"), h["args"][-1]

    def test_no_stop_hook_and_every_script_exists(self):
        data = json.loads(self.MANIFEST.read_text())
        assert "Stop" not in data["hooks"]
        hooks_dir = self.MANIFEST.parent
        for _e, h in self._commands():
            script = h["args"][-1].replace("${CLAUDE_PLUGIN_ROOT}/hooks/", "")
            assert (hooks_dir / script).is_file(), script
