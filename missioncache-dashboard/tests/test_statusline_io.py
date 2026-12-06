"""File I/O tests for statusline helper functions.

Tests use tmp_path and monkeypatch to isolate filesystem operations.
"""

import json
import os
import pathlib
import subprocess
import sys
import time

import pytest

import missioncache_dashboard.statusline as mod


# ── is_version_reviewed ──────────────────────────────────────────────────


class TestIsVersionReviewed:
    def test_matching_version_returns_true(self, tmp_path, monkeypatch):
        """Returns True when the cached version matches the queried version."""
        reviewed_file = tmp_path / "whats-new-version"
        reviewed_file.write_text("1.2.3")

        monkeypatch.setattr(
            mod, "is_version_reviewed",
            lambda v: reviewed_file.exists() and reviewed_file.read_text().strip() == v,
        )
        # Test the real function by constructing the file where it looks
        cache_dir = tmp_path / ".claude" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "whats-new-version").write_text("1.2.3")

        monkeypatch.undo()  # remove lambda patch

        # Patch Path.home at the pathlib level so the function's
        # Path.home() / ".claude" / "cache" / "whats-new-version" resolves to tmp_path
        monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: tmp_path))

        assert mod.is_version_reviewed("1.2.3") is True

    def test_different_version_returns_false(self, tmp_path, monkeypatch):
        """Returns False when the cached version differs from the queried version."""
        cache_dir = tmp_path / ".claude" / "cache"
        cache_dir.mkdir(parents=True)
        (cache_dir / "whats-new-version").write_text("1.2.3")

        monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: tmp_path))

        assert mod.is_version_reviewed("2.0.0") is False

    def test_missing_file_returns_false(self, tmp_path, monkeypatch):
        """Returns False when the version cache file doesn't exist."""
        monkeypatch.setattr(pathlib.Path, "home", staticmethod(lambda: tmp_path))

        assert mod.is_version_reviewed("1.0.0") is False


# ── get_version_info upgrade-arrow direction ─────────────────────────────


class TestGetVersionInfo:
    """The arrow always points at the newer version.

    Standard case (running < latest): running -> latest+age.
    Equal, or running ahead of the cached latest: no arrow.
    """

    def _seed_cache(self, tmp_path, monkeypatch, latest_version: str):
        """Seed a fresh version-cache.json so the function never hits GitHub."""
        cache_file = tmp_path / "version-cache.json"
        cache_file.write_text(json.dumps({
            "__latest__": {
                "version": latest_version,
                "published_at": "2026-04-27T12:00:00+00:00",
                "checked_at": time.time(),
            }
        }))
        monkeypatch.setattr(mod, "STATE_DIR", tmp_path)

    def test_running_behind_latest_shows_upgrade(self, tmp_path, monkeypatch):
        """Standard case: newer version available, age stays on latest."""
        self._seed_cache(tmp_path, monkeypatch, "2.1.122")
        running, upgrade = mod.get_version_info("2.1.121")
        assert running == "2.1.121"
        assert upgrade.startswith("v2.1.122")

    def test_running_ahead_of_cached_latest_hides_arrow(self, tmp_path, monkeypatch):
        """Reported bug: the cache said 2.1.288 while 2.1.289 was running and
        released, and the statusline showed ``v2.1.288 -> v2.1.289``. Being
        ahead of the cache is not an upgrade, so no arrow."""
        self._seed_cache(tmp_path, monkeypatch, "2.1.288")
        assert mod.get_version_info("2.1.289") == ("2.1.289", "")

    def test_running_equals_latest_hides_arrow(self, tmp_path, monkeypatch):
        """Up-to-date sessions show no upgrade indicator."""
        self._seed_cache(tmp_path, monkeypatch, "2.1.121")
        running, upgrade = mod.get_version_info("2.1.121")
        assert running == "2.1.121"
        assert upgrade == ""

    def test_empty_running_returns_empty_pair(self, tmp_path, monkeypatch):
        """No running version means the function can't compare anything."""
        self._seed_cache(tmp_path, monkeypatch, "2.1.121")
        assert mod.get_version_info("") == ("", "")


# ── get_health_status caching ────────────────────────────────────────────


class TestGetHealthStatusCache:
    def test_fresh_cache_returns_cached_incidents(self, tmp_path, monkeypatch):
        """When cache is fresh (within TTL), returns cached incidents without HTTP."""
        cache_file = tmp_path / "health-cache.json"
        cached_data = {
            "timestamp": time.time(),  # fresh
            "incidents": [{"service": "OK"}],
        }
        cache_file.write_text(json.dumps(cached_data))

        monkeypatch.setattr(mod, "HEALTH_CACHE", cache_file)

        result = mod.get_health_status()
        assert result == [{"service": "OK"}]

    def test_a_cache_past_the_keep_limit_is_not_returned(self, tmp_path, monkeypatch):
        """When the cache is expired and older than the keep limit, the
        function does NOT return stale data.

        It attempts an HTTP fetch (which we let fail). A failed check is
        unknown, so nothing is shown, never "OK" (decided 2026-12-03). An
        incident younger than the keep limit is kept, see
        test_statusline_failures.TestHealth.
        """
        cache_file = tmp_path / "health-cache.json"
        stale_data = {
            "timestamp": time.time() - mod._KEEP_ON_FAILURE_MAX - 100,  # past the keep limit
            "incidents": [{"service": "Code", "name": "Stale incident"}],
        }
        cache_file.write_text(json.dumps(stale_data))

        monkeypatch.setattr(mod, "HEALTH_CACHE", cache_file)
        # Patch urlopen to raise so we don't make real HTTP calls
        monkeypatch.setattr(
            "urllib.request.urlopen",
            lambda *a, **kw: (_ for _ in ()).throw(Exception("no network")),
        )

        result = mod.get_health_status()
        # Should NOT contain the stale incident, and must not claim OK
        assert result == []

    def test_cached_model_notice_filtered_when_toggle_off(self, tmp_path, monkeypatch):
        """A fresh cache holding a model-suspension incident is filtered on
        read when the toggle is off - no need to wait for the cache to expire."""
        cache_file = tmp_path / "health-cache.json"
        cache_file.write_text(json.dumps({
            "timestamp": time.time(),  # fresh
            "incidents": [
                {"service": "Both", "name": "suspended access", "is_model_notice": True},
            ],
        }))
        monkeypatch.setattr(mod, "HEALTH_CACHE", cache_file)
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "model_suspensions", False)

        assert mod.get_health_status() == [{"service": "OK"}]

    def test_cached_model_notice_shown_when_toggle_on(self, tmp_path, monkeypatch):
        """With the toggle on, the same cached notice is returned as-is."""
        cache_file = tmp_path / "health-cache.json"
        incidents = [{"service": "Both", "name": "suspended access", "is_model_notice": True}]
        cache_file.write_text(json.dumps({"timestamp": time.time(), "incidents": incidents}))
        monkeypatch.setattr(mod, "HEALTH_CACHE", cache_file)
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "model_suspensions", True)

        assert mod.get_health_status() == incidents

    def test_incident_affecting_three_services_labels_all(self, tmp_path, monkeypatch):
        """When 3+ monitored services are affected, the label lists every one
        instead of collapsing to just the first service."""
        monkeypatch.setattr(mod, "HEALTH_CACHE", tmp_path / "no-cache.json")
        monkeypatch.setattr(mod, "HEALTH_COMPONENTS", {
            "yyzkbfz2thpt": "Code",
            "k8w3r06qmzrp": "Claude API",
            "rwppv331jlwc": "claude.ai",
        })
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "claude_status", True)
        payload = {
            "incidents": [{
                "name": "Big outage",
                "status": "investigating",
                "components": [
                    {"id": "yyzkbfz2thpt"},
                    {"id": "k8w3r06qmzrp"},
                    {"id": "rwppv331jlwc"},
                ],
                "incident_updates": [
                    {"status": "investigating", "body": "looking into it",
                     "created_at": "2025-01-02T11:00:00Z"},
                ],
            }]
        }

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(payload).encode()

        monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: _Resp())

        result = mod.get_health_status()
        assert len(result) == 1
        assert result[0]["service"] == "Code, Claude API, claude.ai"


# ── _atomic_write_json ────────────────────────────────────────────────────


class TestAtomicWriteJson:
    """Cache files are written via tmp+rename so concurrent statusline runs in
    multiple Claude Code tabs cannot observe a half-written file. Each test
    targets a distinct guarantee: durability, parent-dir creation, no tmp
    leftover, OS-error tolerance, stale-tmp cleanup."""

    def test_writes_payload_atomically(self, tmp_path):
        """Happy path: file lands with valid JSON, no .tmp leftover."""
        target = tmp_path / "cache.json"
        mod._atomic_write_json(target, {"x": 1, "y": "z"})

        assert target.exists()
        assert json.loads(target.read_text()) == {"x": 1, "y": "z"}
        # No tmp leftovers in the directory.
        leftovers = [p for p in tmp_path.iterdir() if ".tmp." in p.name]
        assert leftovers == []

    def test_creates_missing_parent_dir(self, tmp_path):
        """Parent dir is created on demand; new directory tree is materialized.

        Also verifies no .tmp leftover in the (newly-created) parent dir,
        catching the case where leftover-detection only inspects the original
        ``tmp_path`` rather than the live destination directory.
        """
        target = tmp_path / "nested" / "subdir" / "cache.json"
        mod._atomic_write_json(target, {"k": "v"})

        assert target.exists()
        assert json.loads(target.read_text()) == {"k": "v"}
        leftovers = [p for p in target.parent.iterdir() if ".tmp." in p.name]
        assert leftovers == []

    def test_overwrites_existing_file(self, tmp_path):
        """Subsequent writes replace the previous payload (not append)."""
        target = tmp_path / "cache.json"
        target.write_text(json.dumps({"old": True}))

        mod._atomic_write_json(target, {"fresh": True})
        assert json.loads(target.read_text()) == {"fresh": True}

    def test_sweeps_stale_tmp_leftover_from_prior_crash(self, tmp_path, monkeypatch):
        """A leftover ``cache.json.tmp.NNNN`` older than 1h is unlinked.

        Pid-suffixed tmp files leak when the process is SIGKILL'd between
        write_text and os.replace; pid is unstable across reboots so an
        external janitor would otherwise be needed. Here we simulate the leak
        by creating a stale tmp and asserting the next write sweeps it.
        """
        target = tmp_path / "cache.json"
        stale_tmp = tmp_path / "cache.json.tmp.99999"
        stale_tmp.write_text("garbage from a prior crash")
        # Backdate 2h so it falls outside the 1h cleanup window.
        old_time = time.time() - 7200
        os.utime(stale_tmp, (old_time, old_time))

        mod._atomic_write_json(target, {"fresh": True})

        assert target.exists()
        assert not stale_tmp.exists(), "stale tmp from prior crash should be swept"

    def test_does_not_sweep_recent_concurrent_tmp(self, tmp_path):
        """A tmp file under 1h old (likely a concurrent writer's in-flight
        tmp) is left alone; the cleanup window only catches genuinely-stale
        leftovers from crashed runs."""
        target = tmp_path / "cache.json"
        recent_tmp = tmp_path / "cache.json.tmp.99998"
        recent_tmp.write_text("concurrent writer's in-flight payload")

        mod._atomic_write_json(target, {"fresh": True})

        assert target.exists()
        assert recent_tmp.exists(), "fresh tmp must not be swept"

    def test_silent_on_replace_oserror(self, tmp_path, monkeypatch):
        """OSError during ``os.replace`` (e.g. read-only fs) must not raise.

        Patching ``os.replace`` is narrower than patching all of
        ``Path.write_text`` - only the rename leg fails, the tmp gets written
        first, so we also catch any leak. The statusline fires on every
        prompt; bubbling OSError would crash render path. The four cache
        call sites pass json-safe shapes; TypeError is deliberately NOT
        swallowed - silent type-corruption of caches is worse than crashing.
        """
        target = tmp_path / "cache.json"

        def _boom(*args, **kwargs):
            raise OSError("read-only fs simulated")

        monkeypatch.setattr(os, "replace", _boom)

        # Must NOT raise - statusline render path stays alive.
        mod._atomic_write_json(target, {"k": "v"})
        # File was never written (replace failed).
        assert not target.exists()


# ── TTL constants ─────────────────────────────────────────────────────────


class TestStatuslineCacheTTLs:
    """Cache TTLs must stay short enough that the 10s statusline refreshInterval
    sees fresh data within the user's first re-render after work activity.

    Tests assert UPPER bounds (``<=``), not exact values: a future tightening
    to 30s should pass these tests rather than break them. Only a regression
    to the pre-fix 180s/300s/21600s values is treated as a failure.

    ``_LATEST_RELEASE_TTL`` is intentionally LONG (6h) because GitHub's
    unauthenticated releases API is rate-limited at 60/h per IP - tighter
    TTLs risk lockouts on shared NATs.
    """

    def test_usage_ttl_at_most_60s(self):
        assert mod.USAGE_TTL <= 60, "regression: USAGE_TTL is too high for 10s refresh"

    def test_codex_usage_ttl_at_most_60s(self):
        assert mod.CODEX_USAGE_TTL <= 60, "regression: CODEX_USAGE_TTL is too high"

    def test_health_ttl_at_most_60s(self):
        assert mod.HEALTH_TTL <= 60, "regression: HEALTH_TTL is too high"

    def test_latest_release_ttl_respects_github_rate_limit(self):
        """Must stay >= 1h to keep the 60/h GitHub limit safe on shared NATs."""
        assert mod._LATEST_RELEASE_TTL >= 3600, (
            "_LATEST_RELEASE_TTL too aggressive; GitHub releases API is 60/h per IP"
        )


# ── _read_tasks_content ───────────────────────────────────────────────────


class TestReadTasksContent:
    def test_reads_real_tasks_file(self, tmp_path):
        """Reads the tasks.md file; parses to the expected fraction."""
        project_dir = tmp_path / "my-project"
        project_dir.mkdir()
        (project_dir / "my-project-tasks.md").write_text(
            "- [x] 1. done\n"
            "- [x] 2. done\n"
            "- [ ] 3. todo\n"
            "- [ ] 4. todo\n"
            "- [ ] 5. todo\n"
        )
        content = mod._read_tasks_content(project_dir, "my-project")

        assert mod._parse_task_progress(content) == "[2/5]"

    def test_template_placeholder_returns_tbd(self, tmp_path):
        """A fresh project with only the template placeholder parses to [TBD]."""
        project_dir = tmp_path / "fresh-project"
        project_dir.mkdir()
        (project_dir / "fresh-project-tasks.md").write_text("- [ ] TBD\n")
        content = mod._read_tasks_content(project_dir, "fresh-project")

        assert mod._parse_task_progress(content) == "[TBD]"

    def test_missing_file_returns_empty(self, tmp_path):
        """Missing tasks file returns empty content (statusline falls back)."""
        project_dir = tmp_path / "nonexistent"
        # Do NOT create the directory or file.

        assert mod._read_tasks_content(project_dir, "nonexistent") == ""

    def test_unreadable_path_returns_empty(self, tmp_path):
        """An OSError while reading returns empty (defensive fallback)."""
        # Point the helper at a directory where the "tasks file" is itself a
        # directory - read_text() raises OSError (IsADirectoryError).
        project_dir = tmp_path / "weird"
        project_dir.mkdir()
        (project_dir / "weird-tasks.md").mkdir()  # collision

        assert mod._read_tasks_content(project_dir, "weird") == ""


# ── get_project_info (project_state binding -> name + progress) ────────────


class TestGetProjectInfo:
    """End-to-end statusline resolution: a project_state binding plus a
    tasks.md file must yield BOTH the project name and the subtask count.

    This is the behavior that ``/missioncache:new`` depends on: after the command
    binds the current session to the freshly-created project, the next
    statusline render must show ``<name> [0/N]`` automatically. The bug it
    guards against is a binding written under the wrong session_id (stale
    cwd-pointer), which makes ``get_project_info`` find nothing and return
    an empty ``ProjectInfo`` - no name, and therefore no count either.
    """

    @staticmethod
    def _seed_binding(tmp_path, monkeypatch, session_id, project_name):
        """Point HOOKS_STATE_DB + MISSIONCACHE_ACTIVE at tmp_path and write a fresh
        project_state row for (session_id, project_name)."""
        import sqlite3
        from datetime import datetime

        db_path = tmp_path / "hooks-state.db"
        monkeypatch.setattr(mod, "HOOKS_STATE_DB", db_path)
        orbit_active = tmp_path / ".missioncache" / "active"
        monkeypatch.setattr(mod, "MISSIONCACHE_ACTIVE", orbit_active)

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE project_state ("
                "session_id TEXT PRIMARY KEY, project_name TEXT, updated_at TEXT)"
            )
            conn.execute(
                "INSERT INTO project_state (session_id, project_name, updated_at) "
                "VALUES (?, ?, ?)",
                (
                    session_id,
                    project_name,
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return orbit_active

    @staticmethod
    def _install_fake_taskdb(monkeypatch, *, task_status=None, raises=False):
        """Inject a fake ``missioncache_db`` module so the dir-missing branch's
        lazy ``from missioncache_db import TaskDB`` resolves to a controllable
        stub instead of the user's real tasks DB.

        ``task_status`` is the status the DB reports for the queried name
        (None means no such active task). ``raises=True`` makes ``TaskDB()``
        construction fail, modeling an unavailable DB.
        """
        import sys
        import types

        fake = types.ModuleType("missioncache_db")

        class FakeTaskDB:
            def __init__(self, *args, **kwargs):
                if raises:
                    raise RuntimeError("db unavailable")

            def get_task_by_name(self, name, status=None):
                if task_status is None:
                    return None
                if status is not None and status != task_status:
                    return None
                return types.SimpleNamespace(status=task_status)

        fake.TaskDB = FakeTaskDB
        monkeypatch.setitem(sys.modules, "missioncache_db", fake)

    def test_binding_plus_tasks_file_yields_name_and_progress(
        self, tmp_path, monkeypatch
    ):
        """The /missioncache:new success path: bound session + tasks file -> the
        statusline shows the project name and the [0/N] subtask count."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "sess-new", "my-feature"
        )
        proj_dir = orbit_active / "my-feature"
        proj_dir.mkdir(parents=True)
        (proj_dir / "my-feature-tasks.md").write_text(
            "- [ ] 1. First subtask\n"
            "- [ ] 2. Second subtask\n"
            "- [ ] 3. Third subtask\n"
        )

        info = mod.get_project_info("sess-new", duration_sec=120)

        assert info.name == "my-feature"
        assert info.progress.strip() == "[0/3]"

    def test_fresh_project_with_tbd_placeholder_shows_tbd_count(
        self, tmp_path, monkeypatch
    ):
        """A project created without subtasks (TBD placeholder) still shows
        the name and a [TBD] count, not a blank statusline."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "sess-tbd", "empty-feature"
        )
        proj_dir = orbit_active / "empty-feature"
        proj_dir.mkdir(parents=True)
        (proj_dir / "empty-feature-tasks.md").write_text("- [ ] TBD\n")

        info = mod.get_project_info("sess-tbd", duration_sec=120)

        assert info.name == "empty-feature"
        assert info.progress.strip() == "[TBD]"

    def test_wrong_session_id_yields_empty_projectinfo(
        self, tmp_path, monkeypatch
    ):
        """The bug being fixed: when the binding is written under a different
        session_id than the statusline's, get_project_info finds nothing -
        no name AND no count. This is what a stale-cwd-pointer binding in
        /missioncache:new produced before the env-var-first resolver fix."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "bound-under-wrong-sid", "my-feature"
        )
        proj_dir = orbit_active / "my-feature"
        proj_dir.mkdir(parents=True)
        (proj_dir / "my-feature-tasks.md").write_text("- [ ] 1. task\n")

        # Statusline renders for the REAL session, which has no row.
        info = mod.get_project_info("real-session-sid", duration_sec=120)

        assert info.name == ""
        assert info.progress == ""

    def test_completed_project_dir_missing_yields_empty_projectinfo(
        self, tmp_path, monkeypatch
    ):
        """A project_state binding survives after a project is archived (only
        /missioncache:done removes it, and it can miss the stdin session_id).
        When the bound project no longer has an active directory,
        get_project_info must drop it instead of pinning a bare name for the
        rest of the session."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "sess-done", "archived-feature"
        )
        # Active dir exists and holds other projects, but the bound project's
        # directory has moved to completed/ (not present here).
        orbit_active.mkdir(parents=True)
        (orbit_active / "some-other-project").mkdir()
        # DB reports no active task by that name (it was archived), so the
        # dir-missing branch drops it.
        self._install_fake_taskdb(monkeypatch, task_status=None)

        info = mod.get_project_info("sess-done", duration_sec=120)

        assert info.name == ""
        assert info.progress == ""

    def test_directoryless_active_project_still_shown(
        self, tmp_path, monkeypatch
    ):
        """A non-coding task created via create_task has no directory under
        ~/.missioncache/active/, yet it is a live project. When the tasks DB
        reports it active, the statusline keeps showing the name - with no
        progress suffix, since there is no tasks.md to count."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "sess-noncoding", "quick-chore"
        )
        # active/ exists and holds other (coding) projects, but the bound
        # project has no directory of its own.
        orbit_active.mkdir(parents=True)
        (orbit_active / "some-coding-project").mkdir()
        self._install_fake_taskdb(monkeypatch, task_status="active")

        info = mod.get_project_info("sess-noncoding", duration_sec=120)

        assert info.name == "quick-chore"
        assert info.progress == ""

    def test_directoryless_completed_project_dropped(
        self, tmp_path, monkeypatch
    ):
        """A directoryless project the DB reports completed is dropped, so a
        finished non-coding task stops pinning the statusline."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "sess-noncoding-done", "old-chore"
        )
        orbit_active.mkdir(parents=True)
        self._install_fake_taskdb(monkeypatch, task_status="completed")

        info = mod.get_project_info("sess-noncoding-done", duration_sec=120)

        assert info.name == ""
        assert info.progress == ""

    def test_directoryless_db_unavailable_dropped(
        self, tmp_path, monkeypatch
    ):
        """When the tasks DB is unavailable, a directoryless binding is dropped
        - the safe default: never pin a bare name we cannot confirm is
        active."""
        orbit_active = self._seed_binding(
            tmp_path, monkeypatch, "sess-nodb", "mystery"
        )
        orbit_active.mkdir(parents=True)
        self._install_fake_taskdb(monkeypatch, raises=True)

        info = mod.get_project_info("sess-nodb", duration_sec=120)

        assert info.name == ""
        assert info.progress == ""


# ── update_session_state (single-row read consolidation) ───────────────────


class TestUpdateSessionState:
    """One UPSERT+SELECT on the session_state row returns the last-prompt
    timestamp and the iTerm action together, so the render path
    stops opening extra connections to the same row."""

    @staticmethod
    def _make_db(tmp_path, monkeypatch):
        import sqlite3

        db_path = tmp_path / "hooks-state.db"
        monkeypatch.setattr(mod, "HOOKS_STATE_DB", db_path)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "CREATE TABLE session_state ("
                "session_id TEXT PRIMARY KEY, context_percent INTEGER, "
                "context_tokens TEXT, edit_count INTEGER, last_prompt_at TEXT, "
                "action TEXT, updated_at TEXT)"
            )
            conn.commit()
        finally:
            conn.close()
        return db_path

    def test_returns_last_prompt_and_action(self, tmp_path, monkeypatch):
        import sqlite3

        db_path = self._make_db(tmp_path, monkeypatch)
        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "INSERT INTO session_state "
                "(session_id, edit_count, last_prompt_at, action) VALUES (?, ?, ?, ?)",
                ("sess-1", 7, "2025-01-02T14:05:00", "Editing foo.py"),
            )
            conn.commit()
        finally:
            conn.close()

        last_prompt_at, action = mod.update_session_state(
            "sess-1", 42, "↑1/↓2"
        )

        assert last_prompt_at == "2025-01-02T14:05:00"
        assert action == "Editing foo.py"

    def test_new_session_gets_safe_defaults(self, tmp_path, monkeypatch):
        self._make_db(tmp_path, monkeypatch)
        last_prompt_at, action = mod.update_session_state(
            "brand-new", 10, "0"
        )
        assert last_prompt_at == ""
        assert action == "Claude Code"

    def test_no_session_id_returns_defaults(self, tmp_path, monkeypatch):
        self._make_db(tmp_path, monkeypatch)
        assert mod.update_session_state("", 0, "0") == ("", "Claude Code")


# ── get_addon_value (cache + run_cmd) ────────────────────────────────────


class TestGetAddonValue:
    def _addon(self, **kw):
        base = {"id": "demo", "enabled": True, "label": "L", "icon": ">",
                "color": "version", "command": ["echo", "x"], "ttl": 60, "timeout": 5,
                "placement": {"mode": "row", "group": "g", "order": 0, "target": None}}
        base.update(kw)
        return base

    def test_fresh_cache_returns_without_running(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        cache = tmp_path / "addon-demo-cache.json"
        cache.write_text(json.dumps({
            "cached_at": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(),
            "parsed": {"value": "cached"},
        }))
        # Track whether the command ran with a flag + a distinguishable
        # sentinel: a throwing stub would be swallowed and return the same
        # stale value, hiding a missing short-circuit.
        ran = []
        monkeypatch.setattr(mod, "run_cmd", lambda *a, **k: ran.append(1) or '{"value":"SENTINEL"}')
        assert mod.get_addon_value(self._addon()) == {"value": "cached"}
        assert not ran, "fresh cache must short-circuit before running the command"

    def test_expired_reruns_and_rewrites(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        cache = tmp_path / "addon-demo-cache.json"
        old = __import__("datetime").datetime(2000, 1, 1, tzinfo=__import__("datetime").timezone.utc)
        cache.write_text(json.dumps({"cached_at": old.isoformat(), "parsed": {"value": "old"}}))
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: "fresh")
        assert mod.get_addon_value(self._addon()) == {"value": "fresh"}
        # cache rewritten with the fresh value
        assert json.loads(cache.read_text())["parsed"] == {"value": "fresh"}

    def test_command_failure_returns_stale(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        cache = tmp_path / "addon-demo-cache.json"
        # Past the TTL, inside the keep limit (a value older than the limit
        # is dropped, see test_statusline_failures.TestAddon).
        dt = __import__("datetime")
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=600)).isoformat()
        cache.write_text(json.dumps({"cached_at": old, "parsed": {"value": "stale"}}))
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: None)  # command failed
        assert mod.get_addon_value(self._addon()) == {"value": "stale"}

    def test_no_cache_and_failure_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: None)
        assert mod.get_addon_value(self._addon()) is None

    def test_no_cache_success_writes_and_returns(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: '{"value":"v","color":"ctx"}')
        assert mod.get_addon_value(self._addon()) == {"value": "v", "color": "ctx"}
        assert (tmp_path / "addon-demo-cache.json").exists()


class TestGetAddonValueCorruptCache:
    def _addon(self, **kw):
        base = {"id": "demo", "enabled": True, "label": "L", "icon": ">",
                "color": "version", "command": ["echo", "x"], "ttl": 60, "timeout": 5,
                "placement": {"mode": "row", "group": "g", "order": 0, "target": None}}
        base.update(kw)
        return base

    def test_non_dict_cache_file_does_not_crash(self, tmp_path, monkeypatch):
        # A cache file holding a JSON scalar/array must not raise AttributeError;
        # get_addon_value should ignore it and run the command instead.
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        (tmp_path / "addon-demo-cache.json").write_text("42")  # valid JSON, not a dict
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: "fresh")
        assert mod.get_addon_value(self._addon()) == {"value": "fresh"}

    def test_non_dict_cache_and_command_failure_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        (tmp_path / "addon-demo-cache.json").write_text("[1,2,3]")
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: None)
        assert mod.get_addon_value(self._addon()) is None


class TestAddonRenderHeight:
    """End-to-end: the statusline emits a deterministic line count regardless
    of addon fetch results (the fixed-height invariant), driven via a real
    subprocess so ADDONS binds from a controlled config."""

    STDIN = json.dumps({
        "session_id": "t", "model": {"display_name": "Opus"},
        "workspace": {"current_dir": os.getcwd()},
        "cost": {"total_duration_ms": 1000},
        "context": {"used_percentage": 10},
    })

    def _render(self, tmp_path, addons):
        import subprocess
        home = tmp_path / f"home-{len(addons)}-{abs(hash(json.dumps(addons)))}"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "missioncache-dashboard-config.json").write_text(
            json.dumps({"statusline_addons": addons}))
        # USERPROFILE alongside HOME so Path.home() redirects on Windows too
        # (Windows ignores HOME).
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), NO_COLOR="1")
        code = "import missioncache_dashboard.statusline as s; s.main()"
        # sys.executable is the interpreter running the suite, which has the
        # package importable - robust regardless of how pytest was invoked.
        r = subprocess.run([sys.executable, "-c", code],
                           input=self.STDIN, capture_output=True, text=True, env=env)
        return r.stdout, r.stderr

    def _addon(self, **kw):
        # sys.executable print, not /bin/echo: cross-platform (the addon runner
        # is platform-neutral; the sample command should be too).
        base = {"id": "a", "label": "A", "icon": ">", "color": "version",
                "command": [sys.executable, "-c", "print('hi')"],
                "placement": {"mode": "row", "group": "g", "order": 1}}
        base.update(kw)
        return base

    def test_clean_default_line_count(self, tmp_path):
        out, _ = self._render(tmp_path, [])
        assert out.count("\n") == 7  # no codex on the test HOME

    def test_one_row_addon_adds_exactly_one_line_and_shows_cell(self, tmp_path):
        base, _ = self._render(tmp_path, [])
        one, _ = self._render(tmp_path, [self._addon()])
        assert one.count("\n") == base.count("\n") + 1
        assert "A: hi" in one and "A: hi" not in base

    def test_broken_addon_keeps_blank_line_and_does_not_crash(self, tmp_path):
        base, _ = self._render(tmp_path, [])
        brk, err = self._render(tmp_path, [self._addon(command=["/nonexistent/xyz"])])
        assert brk.count("\n") == base.count("\n") + 1  # blank line still emitted
        assert "Traceback" not in err


class TestMainCrashGuard:
    """main() wraps _run() in the crash guard. The installed entry point calls
    main() directly, so an unhandled exception must log a traceback and still
    emit the fixed-height fallback rather than rendering blank."""

    def test_exception_in_run_logs_and_falls_back(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(pathlib.Path, "home", lambda: tmp_path)

        def boom():
            raise RuntimeError("render exploded")

        monkeypatch.setattr(mod, "_run", boom)
        mod.main()
        out = capsys.readouterr().out
        # Fallback still emitted (non-empty), not a blank render.
        assert out.strip("\n") != "" or out.count("\n") > 0
        log = tmp_path / ".claude" / "logs" / "statusline-errors.log"
        assert log.exists()
        assert "render exploded" in log.read_text(encoding="utf-8")

    def test_clean_run_does_not_write_error_log(self, tmp_path, monkeypatch):
        monkeypatch.setattr(pathlib.Path, "home", lambda: tmp_path)
        monkeypatch.setattr(mod, "_run", lambda: None)
        mod.main()
        assert not (tmp_path / ".claude" / "logs" / "statusline-errors.log").exists()


# ── get_git_info ─────────────────────────────────────────────────────────


class TestGetGitInfo:
    def test_status_does_not_take_the_index_lock(self, monkeypatch):
        """The status call must opt out of optional locks, or every render
        holds .git/index.lock and collides with the user's own git commands."""
        calls = []

        def fake(cmd, timeout=5):
            calls.append(cmd)
            return "/tmp/repo" if "--show-toplevel" in cmd else "x"

        monkeypatch.setattr(mod, "run_cmd", fake)
        mod.get_git_info()
        status = [c for c in calls if "status" in c]
        assert status == [["git", "--no-optional-locks", "status", "--porcelain"]]

    def test_reports_repo_branch_and_dirty_state(self, tmp_path, monkeypatch):
        def git(*args):
            subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

        git("init", "-q", "-b", "main")
        git("-c", "user.name=t", "-c", "user.email=t@example.com",
            "commit", "-q", "--allow-empty", "-m", "init")
        monkeypatch.chdir(tmp_path)
        assert mod.get_git_info() == (tmp_path.name, "main", False)
        (tmp_path / "new.txt").write_text("x")
        assert mod.get_git_info() == (tmp_path.name, "main", True)


def _forbid_token_and_network(monkeypatch, tmp_path, usage_line=True):
    """Any read of the sign-in token, or call to the usage API, fails the test."""
    def forbidden(*a, **k):
        raise AssertionError("the token was read or the usage API was called")

    monkeypatch.setattr(mod, "_get_oauth_token", forbidden)
    monkeypatch.setattr(mod.urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(mod, "USAGE_CACHE", tmp_path / "usage-cache.json")
    monkeypatch.delenv("CLAUDE_CODE_USE_FOUNDRY", raising=False)
    monkeypatch.setitem(mod.STATUSLINE_CONFIG, "subscription_usage", usage_line)
    monkeypatch.setitem(mod.STATUSLINE_CONFIG, "usage_api", True)


class TestUsageLineOff:
    """docs/privacy.md: with "Claude subscription usage" turned off, the
    sign-in token is not read and Anthropic is not called."""

    def test_no_token_read_and_no_call(self, monkeypatch, tmp_path):
        _forbid_token_and_network(monkeypatch, tmp_path, usage_line=False)
        usage = mod.get_usage_data()
        assert usage == {}, "nothing to show, and not None: that would be the signed-out badge"
        # The plan badge still reads as signed in, not as the free tier.
        assert mod._detect_subscription(usage)[2] != "mode_free"

    def test_the_line_on_still_reads_the_token(self, monkeypatch, tmp_path):
        """The guard above is real: with the line on, the same call goes
        through to the token."""
        _forbid_token_and_network(monkeypatch, tmp_path)
        with pytest.raises(AssertionError):
            mod.get_usage_data()


class TestUsageApiOption:
    """docs/privacy.md: the sign-in token is read only while "Model weekly
    limit and extra credits" is on. An install from before the option keeps it on,
    so an update takes no row away."""

    def test_off_reads_no_token_and_makes_no_call(self, monkeypatch, tmp_path):
        _forbid_token_and_network(monkeypatch, tmp_path)
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "usage_api", False)
        assert mod.get_usage_data() == {}

    def test_off_ignores_numbers_cached_while_it_was_on(self, monkeypatch, tmp_path):
        _forbid_token_and_network(monkeypatch, tmp_path)
        cache = tmp_path / "usage-cache.json"
        cache.write_text(json.dumps({
            "cached_at": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(),
            "data": {"five_hour": {"utilization": 12, "resets_at": ""}},
        }))
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "usage_api", False)
        assert mod.get_usage_data() == {}

    @pytest.mark.parametrize("setting", ["usage_api", "subscription_usage"])
    @pytest.mark.parametrize("value", ["false", "true", 1, "no", None, 0])
    def test_only_a_real_true_lets_the_sign_in_be_read(self, monkeypatch, tmp_path, setting, value):
        """A hand-edited file can hold "false" as a string. A string must not
        read as consent, whatever it says."""
        _forbid_token_and_network(monkeypatch, tmp_path)
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, setting, value)
        assert mod.get_usage_data() == {}

    def test_off_keeps_the_foundry_session_line(self, monkeypatch, tmp_path):
        """That line comes from the environment, not from the token."""
        _forbid_token_and_network(monkeypatch, tmp_path)
        monkeypatch.setenv("CLAUDE_CODE_USE_FOUNDRY", "1")
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "usage_api", False)
        assert mod.get_usage_data() == {"is_foundry": True}

    def test_a_config_from_before_the_option_keeps_it_on(self, monkeypatch, tmp_path):
        old_config = tmp_path / "config.json"
        old_config.write_text(json.dumps({"statusline": {"codex": True, "subscription_usage": True}}))
        monkeypatch.setattr(mod, "_DASHBOARD_CONFIG_FILE", old_config)
        assert mod._load_statusline_config()["usage_api"] is True


class TestUsageApiOffRender:
    """docs/statusline.md: with the setting off, the usage line still shows the
    session and weekly numbers when Claude Code passes them in, and the
    sign-in is not read. Driven through a real render in a subprocess."""

    STDIN = json.dumps({
        "session_id": "t", "model": {"display_name": "Opus"},
        "workspace": {"current_dir": os.getcwd()},
        "cost": {"total_duration_ms": 1000},
        "context": {"used_percentage": 10},
        "rate_limits": {
            "five_hour": {"used_percentage": 40, "resets_at": 1900000000},
            "seven_day": {"used_percentage": 12, "resets_at": 1900000000},
        },
    })

    def _render(self, tmp_path, usage_api):
        """Returns (output, whether the Keychain was asked for the sign-in)."""
        home = tmp_path / f"home-{usage_api}"
        (home / ".claude").mkdir(parents=True)
        (home / ".claude" / "missioncache-dashboard-config.json").write_text(
            json.dumps({"statusline": {"usage_api": usage_api}}))
        # Stands in for macOS `security`: records that it was called, finds nothing.
        fake_bin = tmp_path / f"bin-{usage_api}"
        fake_bin.mkdir()
        asked = tmp_path / f"keychain-asked-{usage_api}"
        security = fake_bin / "security"
        security.write_text(f"#!/bin/sh\ntouch '{asked}'\nexit 1\n")
        security.chmod(0o755)
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), NO_COLOR="1",
                   PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}")
        for name in ("CLAUDE_OAUTH_TOKEN", "CLAUDE_CODE_USE_FOUNDRY", "CLAUDE_CODE_USE_BEDROCK",
                     "CLAUDE_CODE_USE_VERTEX", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            env.pop(name, None)
        code = "import missioncache_dashboard.statusline as s; s.main()"
        r = subprocess.run([sys.executable, "-c", code],
                           input=self.STDIN, capture_output=True, text=True, env=env)
        return r.stdout, asked.exists()

    def test_off_still_shows_the_numbers_claude_code_passes_in(self, tmp_path):
        out, _ = self._render(tmp_path, usage_api=False)
        assert "Session:" in out and "40%" in out
        assert "Weekly:" in out and "12%" in out

    def test_session_and_weekly_percentages_line_up(self, tmp_path):
        """Each usage cell puts its percentage at the same offset from the start
        of its label, so cells stacked under each other line up."""
        out, _ = self._render(tmp_path, usage_api=False)
        offsets = {label: out[out.index(label):].index("%") for label in ("Session:", "Weekly:")}
        assert offsets["Session:"] == offsets["Weekly:"]

    @pytest.mark.skipif(sys.platform != "darwin", reason="the sign-in is in the Keychain on macOS only")
    def test_off_never_asks_the_keychain(self, tmp_path):
        _, asked_when_on = self._render(tmp_path, usage_api=True)
        assert asked_when_on, "the stand-in must see the read, or the next line proves nothing"
        _, asked_when_off = self._render(tmp_path, usage_api=False)
        assert not asked_when_off


class TestUsageAndContextText:
    """The usage percentages line up when the lines sit under each other, and
    the context cell says how big the window is when Claude Code sends it."""

    def test_usage_labels_share_one_width(self):
        widths = {mod.display_width(mod._usage_label(n, 9)) for n in ("Session", "Weekly", "Opus", "Fable")}
        assert widths == {9}

    @pytest.mark.parametrize("size, shown", [(200_000, "200K"), (1_000_000, "1M"), (128_000, "128K"), (190_000, "190K"), (850, "850"), (999_500, "1.0M"), (1_500_000, "1.5M")])
    def test_window_size_reads_the_way_people_say_it(self, size, shown):
        assert mod._fmt_window(size) == shown

    def _render(self, tmp_path, context_window, columns=200, cwd=None):
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        (home / ".claude" / "missioncache-dashboard-config.json").write_text(
            json.dumps({"statusline": {"usage_api": False}}))
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), NO_COLOR="1",
                   COLUMNS=str(columns))
        stdin = json.dumps({
            "session_id": "t", "model": {"display_name": "Opus"},
            "workspace": {"current_dir": cwd or os.getcwd()},
            "cost": {"total_duration_ms": 1000},
            "context_window": context_window,
            # A usage row with three cells, so a too-wide column 2 shows.
            "rate_limits": {
                "five_hour": {"used_percentage": 40, "resets_at": 1900000000},
                "seven_day": {"used_percentage": 12, "resets_at": 1900000000},
            },
        })
        code = "import missioncache_dashboard.statusline as s; s.main()"
        return subprocess.run([sys.executable, "-c", code], input=stdin, cwd=cwd,
                              capture_output=True, text=True, env=env).stdout

    # Spec: Claude Code statusline docs, "Context window fields": in a local
    # session used_percentage is total_input_tokens as a percentage of the
    # auto-compact window, or of context_window_size when auto-compact is
    # off. Before v2.1.336 it was a percentage of context_window_size.

    def test_the_percentage_is_against_the_auto_compact_window(self, tmp_path):
        out = self._render(tmp_path, {
            "used_percentage": 40, "context_window_size": 1_000_000,
            "total_input_tokens": 190_000,
        })
        assert "Context: 40% to compact · 190K/1M" in out

    def test_the_tokens_are_the_input_not_the_output(self, tmp_path):
        """Without total_input_tokens the three input parts add up to it. A
        long answer's output does not count."""
        out = self._render(tmp_path, {
            "used_percentage": 40, "context_window_size": 1_000_000,
            "current_usage": {"input_tokens": 300, "cache_creation_input_tokens": 9_700,
                              "cache_read_input_tokens": 180_000, "output_tokens": 50_000},
        })
        assert "Context: 40% to compact · 190K/1M" in out

    @pytest.mark.parametrize("pct", [19, 20])
    def test_a_full_window_percentage_does_not_claim_auto_compact(self, tmp_path, pct):
        """With auto-compact off, or before 2.1.336, used_percentage is the
        tokens over the full window, so nothing says auto-compact is near."""
        out = self._render(tmp_path, {
            "used_percentage": pct, "context_window_size": 1_000_000, "total_input_tokens": 195_000,
        })
        assert f"Context: {pct}% · 195K/1M" in out
        assert "to compact" not in out

    @pytest.mark.parametrize("pct, label", [
        (64, None), (65, "(soon)"), (79, "(soon)"), (80, "(now!)"),
    ])
    def test_the_warning_follows_the_shown_percentage(self, tmp_path, pct, label):
        out = self._render(tmp_path, {
            "used_percentage": pct, "context_window_size": 1_000_000, "total_input_tokens": 200_000,
        })
        cell = f"Context: {pct}% to compact" + (f" {label}" if label else "") + " · 200K/1M"
        assert cell in out
        if label is None:
            assert "Compact" not in out.split(cell, 1)[1].split("\n", 1)[0]

    def test_the_warning_survives_an_80_column_terminal(self, tmp_path):
        """A narrow terminal cuts the row from the end, so the token detail
        goes before the warning does. A long folder name makes the first
        column as wide as a real project row does."""
        cwd = tmp_path / "a-project-folder-name-this-long"
        cwd.mkdir()
        out = self._render(tmp_path, {"used_percentage": 72, "context_window_size": 1_000_000,
                                      "total_input_tokens": 350_000}, columns=80, cwd=str(cwd))
        row = next(line for line in out.splitlines() if "Context:" in line)
        assert mod.display_width(row.split("Context:")[0]) >= 38, row
        assert "Context: 72% to compact (soon)" in row
        assert max(mod.display_width(line) for line in out.splitlines()) <= 80

    @pytest.mark.parametrize("window, cell", [
        ({"used_percentage": 18}, "Context: 18%"),
        ({"used_percentage": 18, "context_window_size": None, "total_input_tokens": 90_000},
         "Context: 18% · 90K"),
        ({"used_percentage": 18, "context_window_size": 0, "total_input_tokens": 90_000},
         "Context: 18% · 90K"),
        ({"used_percentage": 18, "context_window_size": 1_000_000}, "Context: 18%"),
        ({"used_percentage": 140, "total_input_tokens": 90_000}, "Context: 100% (Compact now!) · 90K"),
        ({"used_percentage": float("inf"), "context_window_size": float("inf")}, "Context: 0%"),
    ], ids=["no_size_no_tokens", "null_size", "zero_size", "no_tokens", "over_100", "infinity"])
    def test_a_partial_payload_shows_what_it_has(self, tmp_path, window, cell):
        """A missing, null or zero size names no window, and nothing is made
        up for what Claude Code did not send, so without both the tokens and
        the window nothing proves the percentage is toward auto-compact. The
        cell still renders."""
        out = self._render(tmp_path, window)
        assert cell in out
        assert "to compact" not in out
        assert cell + "/" not in out and " of " not in out.split(cell, 1)[1].split("\n", 1)[0]

    @pytest.mark.parametrize("value, expected", [
        (5, 5), (0, 0), (2.5, 2.5), (-1, None), (None, None), ("200000", None),
        (True, None), (float("inf"), None), (float("nan"), None),
    ])
    def test_a_payload_number_counts_only_when_it_is_real(self, value, expected):
        assert mod._count(value) == expected

    @pytest.mark.parametrize("tokens, cell", [
        (10_000, "Context: 24% of 200K (Estimated)"),
        (130_000, "Context: 84% of 200K (Compact now!)"),
    ])
    def test_without_used_percentage_it_estimates_against_the_full_window(self, tmp_path, tokens, cell):
        """The estimate adds 19% of the window for the system prompt and tools."""
        out = self._render(tmp_path, {"context_window_size": 200_000, "total_input_tokens": tokens})
        assert cell in out

    def test_a_long_context_cell_does_not_widen_the_other_rows(self, tmp_path):
        """The Context cell with its compact warning is much wider than any
        other second cell. It sits last in its row, so it must not set the
        second column's width for the rows above and below it."""
        short = self._render(tmp_path, {"used_percentage": 10, "context_window_size": 1_000_000})
        long = self._render(tmp_path, {"used_percentage": 72, "context_window_size": 1_000_000,
                                       "current_usage": {"input_tokens": 720_000}})
        assert "(Compact soon)" in long
        width = lambda out: max(mod.display_width(line) for line in out.splitlines()
                                if "Context:" not in line)
        assert width(long) == width(short)

class TestOptionsFlag:
    """The installer asks an installed statusline which settings it knows,
    to tell a version that will honor an answer from one that will not."""

    def test_it_names_every_setting_and_renders_nothing(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "argv", ["missioncache-statusline", "--options"])
        monkeypatch.setattr(mod, "_run", lambda: pytest.fail("rendered instead of answering"))
        mod.main()
        assert capsys.readouterr().out.split() == list(mod._DEFAULT_STATUSLINE_CONFIG)
        assert "usage_api" in mod._DEFAULT_STATUSLINE_CONFIG
