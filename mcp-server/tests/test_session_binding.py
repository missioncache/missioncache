"""Integration tests for session-to-project binding in create_missioncache_files / create_task.

Verifies the atomic-binding behavior added to fix the "blank statusline after
/missioncache:new" bug. The slash command's prior client-side bash binding was
skippable in practice; moving the binding into the MCP tool eliminates that
failure mode by making it impossible to create a project without binding.

The binding writes two artifacts:
  1. ``project_state`` row in ``~/.claude/hooks-state.db`` (statusline reads this)
  2. ``~/.claude/hooks/state/projects/<sid>.json`` per-session pointer
     (``find_task_for_cwd`` reads this so /missioncache:save works at repo root)

Both are best-effort: validation/IO failure logs a warning and returns
``session_bound=False`` in the tool response, but does NOT fail task creation.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3

import pytest

from mcp_missioncache import db as db_module
from mcp_missioncache import tools_docs, tools_tasks


@pytest.fixture
def isolated_orbit(tmp_path, monkeypatch):
    """Bind MISSIONCACHE_ROOT, DB_PATH, Path.home(), and HOOKS_STATE_DB_PATH to tmp.

    Mirrors test_rename.py's fixture but also redirects missioncache_db's
    HOOKS_STATE_DB_PATH so the binding writes land under tmp and don't
    contaminate the user's real ~/.claude/hooks-state.db.
    """
    root_dir = tmp_path / ".missioncache"
    root_dir.mkdir()
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    db_path = tmp_path / "tasks.db"
    hooks_db_path = fake_home / ".claude" / "hooks-state.db"

    import missioncache_db
    from mcp_missioncache import config, project_files

    monkeypatch.setattr(config.settings, "root", root_dir)
    monkeypatch.setattr(config.settings, "db_path", db_path)
    monkeypatch.setattr(project_files, "settings", config.settings)
    monkeypatch.setattr(missioncache_db, "MISSIONCACHE_ROOT", root_dir)
    monkeypatch.setattr(missioncache_db, "DB_PATH", db_path)
    monkeypatch.setattr(missioncache_db, "HOOKS_STATE_DB_PATH", hooks_db_path)
    monkeypatch.setattr(missioncache_db, "_LEGACY_CLAUDE_DB", tmp_path / "no-legacy-db")
    monkeypatch.setattr(missioncache_db, "_LEGACY_CLAUDE_ORBIT_ROOT", tmp_path / "no-legacy-orbit")
    monkeypatch.setattr(missioncache_db, "_LEGACY_ORBIT_DB", tmp_path / "no-legacy-orbit-db")
    monkeypatch.setattr(missioncache_db, "_LEGACY_ORBIT_ROOT", tmp_path / "no-legacy-orbit-root")
    monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: fake_home))
    monkeypatch.setattr(db_module, "_db", None)

    return tmp_path, root_dir, fake_home, hooks_db_path


def _read_project_state(hooks_db_path: pathlib.Path, session_id: str) -> str | None:
    """Return the project_name bound to ``session_id``, or None if no row."""
    if not hooks_db_path.exists():
        return None
    conn = sqlite3.connect(str(hooks_db_path))
    try:
        row = conn.execute(
            "SELECT project_name FROM project_state WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        # project_state table doesn't exist yet
        return None
    finally:
        conn.close()
    return row[0] if row else None


def _read_per_session_pointer(home: pathlib.Path, session_id: str) -> dict | None:
    """Return the per-session pointer JSON, or None if absent."""
    pointer = home / ".claude" / "hooks" / "state" / "projects" / f"{session_id}.json"
    if not pointer.exists():
        return None
    return json.loads(pointer.read_text())


# ── create_missioncache_files binding ────────────────────────────────────────────


class TestCreateMissionCacheFilesBinding:
    """The coding branch of /missioncache:new - binding fires when session_id provided."""

    def test_binds_session_when_session_id_provided(self, isolated_orbit):
        """Happy path: session_id resolves to a UUID, project_state gets written.

        Use a clearly-synthetic UUID (all-zeros) so a future isolation
        break would land on a phantom row instead of polluting the
        developer's real session in ~/.claude/hooks-state.db.
        """
        tmp_path, _root_dir, fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        sid = "00000000-0000-0000-0000-000000000000"

        result = asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="my-project",
                session_id=sid,
                resolve_git_root=False,
            )
        )

        assert result.get("success") is True
        assert result.get("session_bound") is True, (
            "session_bound should be True when a valid session_id is provided"
        )
        assert _read_project_state(hooks_db, sid) == "my-project"
        pointer = _read_per_session_pointer(fake_home, sid)
        assert pointer is not None
        assert pointer["projectName"] == "my-project"
        assert pointer["sessionId"] == sid

    def test_no_binding_when_session_id_omitted(self, isolated_orbit):
        """No session_id -> no binding, but task creation still succeeds.

        Backward-compat: existing callers that don't pass session_id (CLI
        tests, scripts) keep working. session_bound=False signals the no-op.
        """
        tmp_path, _root_dir, fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()

        result = asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="no-bind-project",
                resolve_git_root=False,
            )
        )

        assert result.get("success") is True
        assert result.get("session_bound") is False
        # project_state DB shouldn't even exist or should have no row
        assert _read_project_state(hooks_db, "any-sid") is None

    def test_invalid_session_id_skipped_silently(self, isolated_orbit):
        """A path-traversal-shaped session_id is rejected; task creation succeeds.

        Defense in depth: session_id flows into a filename component
        (projects/<sid>.json). Without validation, ``"../../../tmp/pwn"``
        would write outside ~/.claude/. Helper rejects on charset.
        """
        tmp_path, _root_dir, fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()

        result = asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="hostile-sid-project",
                session_id="../../../tmp/pwn",
                resolve_git_root=False,
            )
        )

        # Task creation succeeds (binding failure is best-effort)
        assert result.get("success") is True
        assert result.get("session_bound") is False
        # No DB row for the hostile sid
        assert _read_project_state(hooks_db, "../../../tmp/pwn") is None
        # No pointer file written outside the projects/ dir
        traversal_target = pathlib.Path("/tmp/pwn.json")
        assert not traversal_target.exists(), (
            "path-traversal session_id must not write outside the project pointer dir"
        )

    def test_binding_overwrites_prior_session_binding(self, isolated_orbit):
        """Calling create_missioncache_files for the same sid twice updates the binding.

        ON CONFLICT DO UPDATE in the upsert. Important when a session that
        already had a project bound (e.g., via /missioncache:load for project A)
        creates a NEW project B - the statusline should follow to B.
        """
        tmp_path, _root_dir, fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        sid = "shared-sid-1234"

        # Create first project
        asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="first-project",
                session_id=sid,
                resolve_git_root=False,
            )
        )
        assert _read_project_state(hooks_db, sid) == "first-project"

        # Create second project with same sid
        asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="second-project",
                session_id=sid,
                resolve_git_root=False,
            )
        )
        assert _read_project_state(hooks_db, sid) == "second-project"

    def test_binds_from_env_session_id_when_omitted(self, isolated_orbit, monkeypatch):
        """Claude Code 2.1.154+ injects CLAUDE_CODE_SESSION_ID into the stdio
        MCP subprocess. With session_id omitted, the tool resolves it from the
        env, so the binding lands without the caller threading the id through.
        """
        tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        env_sid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env_sid)

        result = asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="env-bound",
                resolve_git_root=False,
            )
        )

        assert result.get("success") is True
        assert result.get("session_bound") is True
        assert _read_project_state(hooks_db, env_sid) == "env-bound"

    def test_explicit_session_id_wins_over_env(self, isolated_orbit, monkeypatch):
        """Precedence: an explicit session_id overrides the env fallback, so a
        caller targeting a specific session is never silently redirected to the
        ambient one."""
        tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        explicit = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        env_sid = "cccccccc-cccc-cccc-cccc-cccccccccccc"
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env_sid)

        result = asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path),
                project_name="explicit-wins",
                session_id=explicit,
                resolve_git_root=False,
            )
        )

        assert result.get("session_bound") is True
        assert _read_project_state(hooks_db, explicit) == "explicit-wins"
        # The ambient env session must NOT have been bound.
        assert _read_project_state(hooks_db, env_sid) is None


# ── create_task binding (non-coding branch) ───────────────────────────────


class TestCreateTaskBinding:
    """The non-coding branch of /missioncache:new - which had NO binding before this fix."""

    def test_non_coding_task_binds_session(self, isolated_orbit):
        """Non-coding /missioncache:new now binds the session, fixing the prior gap.

        Before this fix, commands/new.md's non-coding branch had no
        binding step at all - the statusline was guaranteed blank for any
        non-coding project. The MCP-side binding makes coding and
        non-coding paths uniform.
        """
        _tmp_path, _root_dir, fake_home, hooks_db = isolated_orbit
        sid = "noncoding-sid-abc"

        result = asyncio.run(
            tools_tasks.create_task(
                name="ops-followup",
                task_type="non-coding",
                jira_key="PROJ-100",
                session_id=sid,
            )
        )

        assert result.get("error") is not True
        assert result.get("session_bound") is True
        assert _read_project_state(hooks_db, sid) == "ops-followup"
        pointer = _read_per_session_pointer(fake_home, sid)
        assert pointer is not None and pointer["projectName"] == "ops-followup"

    def test_coding_task_via_create_task_also_binds(self, isolated_orbit):
        """The coding branch of create_task (parallel to create_missioncache_files) binds too.

        Defensive: create_task with task_type='coding' is reachable from
        callers other than /missioncache:new (tests, manual MCP). The binding
        contract should be uniform across both task types.
        """
        tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        sid = "coding-sid-xyz"

        result = asyncio.run(
            tools_tasks.create_task(
                name="coding-via-create-task",
                task_type="coding",
                repo_path=str(repo_path),
                session_id=sid,
            )
        )

        assert result.get("error") is not True
        assert result.get("session_bound") is True
        assert _read_project_state(hooks_db, sid) == "coding-via-create-task"

    def test_no_binding_when_session_id_omitted(self, isolated_orbit):
        """create_task without session_id reports session_bound=False, doesn't fail."""
        _tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit

        result = asyncio.run(
            tools_tasks.create_task(
                name="no-bind-task",
                task_type="non-coding",
            )
        )

        assert result.get("error") is not True
        assert result.get("session_bound") is False
        assert _read_project_state(hooks_db, "anything") is None

    def test_binds_from_env_session_id_when_omitted(self, isolated_orbit, monkeypatch):
        """create_task resolves CLAUDE_CODE_SESSION_ID when session_id omitted,
        so /missioncache:new's non-coding branch binds without a client-side id."""
        _tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        env_sid = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env_sid)

        result = asyncio.run(
            tools_tasks.create_task(name="env-task", task_type="non-coding")
        )

        assert result.get("error") is not True
        assert result.get("session_bound") is True
        assert _read_project_state(hooks_db, env_sid) == "env-task"


# ── get_task binding (mirrors create_missioncache_files / create_task) ───────────


class TestGetTaskBinding:
    """get_task accepts optional ``session_id`` for /missioncache:load.

    Background: ``/missioncache:load`` calls ``get_task`` to load project context. The
    binding (writing project_state + per-session pointer) used to live in a
    bash block inside the slash command, which Claude can silently skip if
    it streams past Step 4. Moving the binding into get_task makes it
    impossible to call get_task with a session_id without binding - same
    pattern as create_missioncache_files (commit 9babe14).
    """

    def test_binds_session_when_session_id_provided(self, isolated_orbit):
        """Happy path: get_task(project_name, session_id) writes both
        project_state and per-session pointer atomically with the lookup."""
        tmp_path, _root_dir, fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        sid = "11111111-1111-1111-1111-111111111111"

        # Seed: a task exists already (perhaps from a previous session).
        create_result = asyncio.run(
            tools_tasks.create_task(
                name="existing-project",
                task_type="coding",
                repo_path=str(repo_path),
                # No session_id - simulates a task created outside /missioncache:load.
            )
        )
        assert create_result.get("error") is not True
        assert _read_project_state(hooks_db, sid) is None

        # /missioncache:load path: load it with a session_id.
        result = asyncio.run(
            tools_tasks.get_task(
                project_name="existing-project",
                session_id=sid,
            )
        )

        assert result.get("error") is not True
        assert result.get("session_bound") is True, (
            "get_task should bind the session when session_id is provided"
        )
        assert result.get("name") == "existing-project"
        assert _read_project_state(hooks_db, sid) == "existing-project"
        pointer = _read_per_session_pointer(fake_home, sid)
        assert pointer is not None
        assert pointer["projectName"] == "existing-project"
        assert pointer["sessionId"] == sid

    def test_no_binding_when_session_id_omitted(self, isolated_orbit):
        """Backward-compat: get_task without session_id never binds.

        Callers that just want to read task details (UI, list views, tests)
        keep working unchanged. ``session_bound`` is omitted from the
        response shape entirely, not set to False - so old clients that do
        not know about the field do not break.
        """
        tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()

        asyncio.run(
            tools_tasks.create_task(
                name="read-only",
                task_type="coding",
                repo_path=str(repo_path),
            )
        )

        result = asyncio.run(tools_tasks.get_task(project_name="read-only"))

        assert result.get("error") is not True
        assert "session_bound" not in result, (
            "session_bound should be omitted when session_id is not provided"
        )
        assert _read_project_state(hooks_db, "anything") is None

    def test_no_binding_when_task_not_found(self, isolated_orbit):
        """Lookup failure surfaces as TaskNotFoundError - no binding fires.

        Defends against a future refactor that accidentally binds before
        verifying the task exists, which would tie a session to a phantom
        project name and confuse downstream callers.
        """
        _tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        sid = "22222222-2222-2222-2222-222222222222"

        result = asyncio.run(
            tools_tasks.get_task(
                project_name="does-not-exist",
                session_id=sid,
            )
        )

        assert result.get("error") is True
        assert _read_project_state(hooks_db, sid) is None

    def test_invalid_session_id_silently_skips_binding(self, isolated_orbit):
        """Malformed session_id (path traversal, oversized) -> session_bound=False.

        Mirrors the create_missioncache_files contract: invalid session ids do not
        fail the tool, they just skip the binding step and return
        session_bound=False so the caller can recover via /missioncache:load.
        """
        tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()

        asyncio.run(
            tools_tasks.create_task(
                name="reachable-project",
                task_type="coding",
                repo_path=str(repo_path),
            )
        )

        result = asyncio.run(
            tools_tasks.get_task(
                project_name="reachable-project",
                session_id="../escape",
            )
        )

        assert result.get("error") is not True
        assert result.get("session_bound") is False
        # Confirm the task lookup still succeeded - the binding skip
        # does not mask the read.
        assert result.get("name") == "reachable-project"
        assert _read_project_state(hooks_db, "../escape") is None

    def test_binds_from_env_session_id_when_omitted(self, isolated_orbit, monkeypatch):
        """/missioncache:load can omit session_id - get_task resolves it from the env
        var, so the resume binding lands without the slash-command bash step."""
        tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        env_sid = "dddddddd-dddd-dddd-dddd-dddddddddddd"

        # Seed a task created outside any session (env unset at this point).
        asyncio.run(
            tools_tasks.create_task(
                name="env-go-project",
                task_type="coding",
                repo_path=str(repo_path),
            )
        )
        assert _read_project_state(hooks_db, env_sid) is None

        # /missioncache:load path: load it with no explicit session_id; the env wins.
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", env_sid)
        result = asyncio.run(tools_tasks.get_task(project_name="env-go-project"))

        assert result.get("error") is not True
        assert result.get("session_bound") is True
        assert result.get("name") == "env-go-project"
        assert _read_project_state(hooks_db, env_sid) == "env-go-project"


# ── _bind_session_to_project unit tests ───────────────────────────────────


class TestBindSessionToProject:
    """Direct unit tests for the helper - covers branches the MCP tools rarely hit.

    These exercise the validator + writer in isolation so refactors that
    accidentally widen the validation surface (e.g., dropping the path-
    traversal check) get caught at this layer instead of leaking through
    to the integration layer.
    """

    def test_returns_false_for_empty_session_id(self, isolated_orbit):
        from mcp_missioncache.helpers import _bind_session_to_project

        assert _bind_session_to_project("", "any-project") is False
        assert _bind_session_to_project(None, "any-project") is False

    def test_returns_false_for_empty_project_name(self, isolated_orbit):
        from mcp_missioncache.helpers import _bind_session_to_project

        assert _bind_session_to_project("valid-sid-1234", "") is False

    def test_returns_false_for_session_id_with_path_traversal(self, isolated_orbit):
        from mcp_missioncache.helpers import _bind_session_to_project

        assert _bind_session_to_project("../etc/passwd", "any") is False
        assert _bind_session_to_project("a/b", "any") is False

    def test_returns_false_for_oversized_session_id(self, isolated_orbit):
        """129-char id is one over the bound (128); rejects."""
        from mcp_missioncache.helpers import _bind_session_to_project

        assert _bind_session_to_project("a" * 129, "any") is False

    def test_accepts_uuid_shaped_session_id(self, isolated_orbit):
        """The Claude Code UUID format passes validation.

        Synthetic all-zeros UUID; never collide with a real session_id.
        """
        from mcp_missioncache.helpers import _bind_session_to_project

        _tmp_path, _root_dir, _fake_home, hooks_db = isolated_orbit
        sid = "00000000-0000-0000-0000-000000000000"
        assert _bind_session_to_project(sid, "valid-project") is True
        assert _read_project_state(hooks_db, sid) == "valid-project"


class TestFindTaskForDirectoryBinding:
    """/missioncache:save finds its project through find_task_for_directory,
    and the session's binding is what lets it work from the repo root."""

    def test_finds_bound_project_from_env_session_id(self, isolated_orbit, monkeypatch):
        """With session_id omitted, the tool uses CLAUDE_CODE_SESSION_ID, as
        get_task does, so a save from the repo root still finds the project
        this session loaded."""
        tmp_path, _root_dir, _fake_home, _hooks_db = isolated_orbit
        repo_path = tmp_path / "myrepo"
        repo_path.mkdir()
        sid = "dddddddd-dddd-dddd-dddd-dddddddddddd"
        asyncio.run(
            tools_tasks.create_task(name="bound-project", task_type="coding", repo_path=str(repo_path))
        )
        assert asyncio.run(tools_tasks.get_task(project_name="bound-project", session_id=sid))["session_bound"]

        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
        result = asyncio.run(tools_tasks.find_task_for_directory(directory=str(repo_path)))

        assert result["found"] is True
        assert result["task"]["name"] == "bound-project"


# ── the title a newly bound session should carry ─────────────────────────────


class TestSessionTitleInTheBindAnswer:
    """Claude Code takes a session title from a hook only when a prompt is
    sent. A project picked from /missioncache:load's list is bound in the
    middle of a turn, so the bind answer names the title, and the MissionCache
    mod renames the session with it when the turn ends."""

    SID = "dddddddd-dddd-dddd-dddd-dddddddddddd"

    def _new_project(self, isolated_orbit, name: str, session_id: str | None = None) -> dict:
        tmp_path, _root, _home, _hooks_db = isolated_orbit
        repo_path = tmp_path / f"repo-{name}"
        repo_path.mkdir(exist_ok=True)
        return asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path), project_name=name,
                session_id=session_id, resolve_git_root=False,
            )
        )

    def test_a_session_bound_mid_turn_is_told_its_title(self, isolated_orbit):
        result = self._new_project(isolated_orbit, "demo-proj", self.SID)

        assert result.get("session_bound") is True
        assert result.get("session_title") == "demo-proj"
        assert result.get("bound_session_id") == self.SID, "the answer names the session it bound"

    def test_a_session_that_already_carries_the_title_is_told_nothing(self, isolated_orbit):
        """The hook set it when the prompt named the project. Naming it again
        would make the mod rename the session on every load."""
        import missioncache_db

        missioncache_db.write_session_title(self.SID, "demo-proj", "demo-proj")

        result = self._new_project(isolated_orbit, "demo-proj", self.SID)

        assert result.get("session_bound") is True
        assert "session_title" not in result

    def test_no_title_without_a_bound_session(self, isolated_orbit, monkeypatch):
        monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

        result = self._new_project(isolated_orbit, "demo-proj")

        assert result.get("session_bound") is False
        assert "session_title" not in result

    def test_loading_a_project_names_the_title_too(self, isolated_orbit):
        """get_task is the tool /missioncache:load binds through."""
        from mcp_missioncache import tools_tasks

        created = self._new_project(isolated_orbit, "demo-proj")

        loaded = asyncio.run(
            tools_tasks.get_task(project_name="demo-proj", session_id=self.SID)
        )

        assert created["task_id"] == loaded["id"]
        assert loaded.get("session_bound") is True
        assert loaded.get("session_title") == "demo-proj"

    def test_a_title_that_cannot_be_worked_out_does_not_fail_the_bind(self, isolated_orbit, monkeypatch):
        import missioncache_db

        def broken(session_id):
            raise RuntimeError("state unreadable")

        monkeypatch.setattr(missioncache_db, "resolve_session_title", broken)

        result = self._new_project(isolated_orbit, "demo-proj", self.SID)

        assert result.get("success") is True and result.get("session_bound") is True
        assert "session_title" not in result


class TestTheTitleTheModApplied:
    """After the mod renames the session, peers must find it under the name
    Claude Code now shows. They look the name up in the applied-title record,
    so the mod reports the rename and the server records it."""

    SID = "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

    @pytest.fixture
    def bound_session(self, isolated_orbit, monkeypatch):
        """A running session, just bound to demo-proj in the middle of a turn."""
        import os

        import missioncache_db

        tmp_path, _root, _home, _hooks_db = isolated_orbit
        repo_path = tmp_path / "repo"
        repo_path.mkdir()
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", self.SID)
        pid_record = missioncache_db.session_pid_path(self.SID)
        pid_record.parent.mkdir(parents=True, exist_ok=True)
        pid_record.write_text(json.dumps({"sessionId": self.SID, "pid": os.getpid(), "startTime": None}))
        answer = asyncio.run(
            tools_docs.create_missioncache_files(
                repo_path=str(repo_path), project_name="demo-proj", resolve_git_root=False
            )
        )
        assert answer.get("session_title") == "demo-proj"
        return missioncache_db

    def test_peers_do_not_see_the_title_before_the_rename(self, bound_session):
        """Until the rename runs, Claude Code still shows the old name."""
        (session,) = bound_session.live_sessions_for_project("demo-proj")
        assert session["title"] is None

    def test_peers_see_the_title_once_the_mod_reports_it(self, bound_session):
        from mcp_missioncache import tools_pm

        answer = asyncio.run(tools_pm.report_session_status(state="idle", applied_title="demo-proj"))

        assert answer == {"success": True, "title_recorded": True}
        (session,) = bound_session.live_sessions_for_project("demo-proj")
        assert session["title"] == "demo-proj"
        assert bound_session.resolve_session_title(self.SID) is None, "nothing left for the hook to send"

    def test_a_title_the_session_should_not_carry_is_not_recorded(self, bound_session):
        from mcp_missioncache import tools_pm

        answer = asyncio.run(tools_pm.report_session_status(state="idle", applied_title="some-other-name"))

        assert answer == {"success": True, "title_recorded": False}
        assert bound_session.read_session_title(self.SID) is None

    def test_an_ordinary_status_report_says_nothing_about_titles(self, bound_session):
        from mcp_missioncache import tools_pm

        assert asyncio.run(tools_pm.report_session_status(state="idle")) == {"success": True}
