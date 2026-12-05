"""A failing source is fetched once per TTL, not on every render.

Spec: the maintainer's 2026-12-03 decision. The
statusline runs on every assistant message, so a source whose failure is not
cached costs its full timeout on every render. A failure is stamped in the
cache with the last known value, the way update_check already does. A failed
Claude status check is unknown, so it shows nothing rather than "OK".
"""

import io
import json
import time
import urllib.error
from datetime import UTC, datetime

import missioncache_dashboard.statusline as mod
import pytest


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _counting_urlopen(monkeypatch, body=None, error=None):
    calls = []

    def _urlopen(req, timeout=None):
        calls.append(req)
        if error is not None:
            raise error
        return _Resp(json.dumps(body).encode())

    monkeypatch.setattr("urllib.request.urlopen", _urlopen)
    return calls


def _ago(seconds):
    return datetime.fromtimestamp(time.time() - seconds, UTC).isoformat()


def _http_429():
    return urllib.error.HTTPError("https://x", 429, "Too Many Requests", {}, None)


class TestCodexUsage:
    @pytest.fixture(autouse=True)
    def _codex(self, tmp_path, monkeypatch):
        auth = tmp_path / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": "t"}}))
        monkeypatch.setattr(mod, "CODEX_ENABLED", True)
        monkeypatch.setattr(mod, "CODEX_AUTH_FILE", auth)
        monkeypatch.setattr(mod, "CODEX_USAGE_CACHE", tmp_path / "codex-cache.json")

    def test_null_rate_limit_is_a_success_and_is_cached(self, monkeypatch):
        """The endpoint answered 200 with "rate_limit": null on 2026-12-03.
        That is an answer with no windows, cached like any other."""
        calls = _counting_urlopen(monkeypatch, body={"plan_type": "plus", "rate_limit": None})
        first = mod.get_codex_usage()
        second = mod.get_codex_usage()
        assert first == second == {"codex_installed": True, "plan_type": "Plus"}
        assert len(calls) == 1

    def test_failure_is_fetched_once_per_ttl(self, monkeypatch):
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_codex_usage() == {"codex_installed": True}
        assert mod.get_codex_usage() == {"codex_installed": True}
        assert len(calls) == 1

    def test_failure_keeps_the_last_value(self, monkeypatch):
        old = _ago(120)
        mod.CODEX_USAGE_CACHE.write_text(json.dumps(
            {"cached_at": old, "parsed": {"codex_installed": True, "session_pct": "12"}}))
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_codex_usage()["session_pct"] == "12"
        assert mod.get_codex_usage()["session_pct"] == "12"
        assert len(calls) == 1

    def test_a_value_past_the_keep_limit_is_dropped(self, monkeypatch):
        """An old number shown as current is worse than none."""
        old = _ago(mod._KEEP_ON_FAILURE_MAX + 60)
        mod.CODEX_USAGE_CACHE.write_text(json.dumps(
            {"cached_at": old, "parsed": {"codex_installed": True, "session_pct": "95"}}))
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_codex_usage() == {"codex_installed": True}

    def test_repeated_failures_do_not_make_the_value_look_new(self, monkeypatch):
        fetched = _ago(mod._KEEP_ON_FAILURE_MAX - 30)
        mod.CODEX_USAGE_CACHE.write_text(json.dumps({
            "cached_at": _ago(120), "fetched_at": fetched,
            "parsed": {"codex_installed": True, "session_pct": "95"}}))
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_codex_usage()["session_pct"] == "95"
        stamped = json.loads(mod.CODEX_USAGE_CACHE.read_text())
        assert stamped["fetched_at"] == fetched


class TestUsageApi:
    @pytest.fixture(autouse=True)
    def _usage(self, tmp_path, monkeypatch):
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "subscription_usage", True)
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "usage_api", True)
        monkeypatch.delenv("CLAUDE_CODE_USE_FOUNDRY", raising=False)
        monkeypatch.setattr(mod, "USAGE_CACHE", tmp_path / "usage-cache.json")
        monkeypatch.setattr(mod, "_get_oauth_token", lambda: "tok")

    def test_failure_is_fetched_once_per_ttl(self, monkeypatch):
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_usage_data() == {"is_oauth": True}
        assert mod.get_usage_data() == {"is_oauth": True}
        assert len(calls) == 1

    def test_failure_keeps_the_last_numbers(self, monkeypatch):
        old = _ago(120)
        mod.USAGE_CACHE.write_text(json.dumps({"cached_at": old, "data": {
            "five_hour": {"utilization": 40, "resets_at": ""}, "seven_day": None, "seven_day_opus": None}}))
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_usage_data()["session_pct"] == "40"
        assert mod.get_usage_data()["session_pct"] == "40"
        assert len(calls) == 1

    def test_numbers_past_the_keep_limit_are_dropped(self, monkeypatch):
        old = _ago(mod._KEEP_ON_FAILURE_MAX + 60)
        mod.USAGE_CACHE.write_text(json.dumps({"cached_at": old, "data": {
            "five_hour": {"utilization": 95, "resets_at": ""}, "seven_day": None, "seven_day_opus": None}}))
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_usage_data() == {"is_oauth": True}


class TestLatestRelease:
    def test_failure_is_fetched_once_per_ttl(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_version_info("2.1.0") == ("2.1.0", "")
        assert mod.get_version_info("2.1.0") == ("2.1.0", "")
        assert len(calls) == 1

    def test_failure_is_retried_after_half_an_hour(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        mod.get_version_info("2.1.0")
        real_time = time.time
        monkeypatch.setattr(mod.time, "time", lambda: real_time() + mod._LATEST_RELEASE_RETRY - 5)
        mod.get_version_info("2.1.0")
        assert len(calls) == 1
        monkeypatch.setattr(mod.time, "time", lambda: real_time() + mod._LATEST_RELEASE_RETRY + 5)
        mod.get_version_info("2.1.0")
        assert len(calls) == 2

    def test_failure_keeps_the_last_known_release(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "STATE_DIR", tmp_path)
        (tmp_path / "version-cache.json").write_text(json.dumps({"__latest__": {
            "version": "2.2.0", "published_at": "2026-04-27T12:00:00+00:00",
            "checked_at": time.time() - mod._LATEST_RELEASE_TTL - 10}}))
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_version_info("2.1.0")[1].startswith("v2.2.0")
        assert mod.get_version_info("2.1.0")[1].startswith("v2.2.0")
        assert len(calls) == 1


_INCIDENT = {"service": "Claude Code", "name": "Elevated errors", "status": "Investigating",
             "body": "", "time_ago": "5m ago", "resolved": False, "is_model_notice": False}


class TestHealth:
    @pytest.fixture(autouse=True)
    def _health(self, tmp_path, monkeypatch):
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "claude_status", True)
        monkeypatch.setattr(mod, "HEALTH_CACHE", tmp_path / "health-cache.json")

    def _seed(self, incidents, age):
        mod.HEALTH_CACHE.write_text(json.dumps({"timestamp": time.time() - age, "incidents": incidents}))

    def test_failed_check_shows_nothing_not_ok(self, monkeypatch):
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == []
        assert mod.get_health_status() == []
        assert len(calls) == 1

    def test_an_answer_without_incidents_is_not_ok(self, monkeypatch):
        """A 200 carrying an error body is a failed check."""
        _counting_urlopen(monkeypatch, body={"error": "rate limited"})
        assert mod.get_health_status() == []

    def test_successful_empty_check_is_ok(self, monkeypatch):
        _counting_urlopen(monkeypatch, body={"incidents": []})
        assert mod.get_health_status() == [{"service": "OK"}]

    def test_an_incident_stays_through_a_failed_check(self, monkeypatch):
        """Usage keeps its numbers for 30 minutes through a failure. An open
        incident is kept the same way, also on the renders that follow."""
        self._seed([_INCIDENT], age=120)
        calls = _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == [_INCIDENT]
        assert mod.get_health_status() == [_INCIDENT]
        assert len(calls) == 1

    def test_an_all_clear_is_not_kept_through_a_failed_check(self, monkeypatch):
        """Unknown is never shown as OK."""
        self._seed([], age=120)
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == []

    def test_an_incident_past_the_keep_limit_is_dropped(self, monkeypatch):
        self._seed([_INCIDENT], age=mod._KEEP_ON_FAILURE_MAX + 60)
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == []

    def test_a_resolved_incident_is_not_kept(self, monkeypatch):
        """A resolved incident is an all-clear in another form."""
        self._seed([dict(_INCIDENT, status="Resolved", resolved=True)], age=120)
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == []

    def test_repeated_failures_do_not_extend_the_keep(self, monkeypatch):
        """A failure carries the time of the good check it kept from, so a
        later failure past the limit drops the incident."""
        mod.HEALTH_CACHE.write_text(json.dumps({
            "timestamp": time.time() - mod.HEALTH_TTL - 1, "incidents": None,
            "kept": [_INCIDENT], "fetched": time.time() - mod._KEEP_ON_FAILURE_MAX - 60,
        }))
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == []

    def test_a_failure_records_when_the_kept_incident_was_fetched(self, monkeypatch):
        """The first failure keeps an incident fetched 25 minutes ago. Ten
        minutes of further failures later it is past the limit and dropped:
        the failures do not restart the clock."""
        self._seed([_INCIDENT], age=mod._KEEP_ON_FAILURE_MAX - 300)
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == [_INCIDENT]
        later = time.time() + 600
        monkeypatch.setattr(time, "time", lambda: later)
        assert mod.get_health_status() == []

    def test_a_late_failure_does_not_undo_a_newer_good_check(self, monkeypatch):
        """Two renders start together. One finishes a good all-clear check
        while the other waits, then the other fails: the all-clear stands."""
        self._seed([_INCIDENT], age=120)

        def _urlopen(req, timeout=None):
            mod.HEALTH_CACHE.write_text(json.dumps({"timestamp": time.time(), "incidents": []}))
            raise _http_429()

        monkeypatch.setattr("urllib.request.urlopen", _urlopen)
        assert mod.get_health_status() == [{"service": "OK"}]
        assert json.loads(mod.HEALTH_CACHE.read_text())["incidents"] == []

    def test_a_malformed_kept_field_shows_nothing(self, monkeypatch):
        mod.HEALTH_CACHE.write_text(json.dumps({
            "timestamp": time.time(), "incidents": None, "kept": {"a": 1}, "fetched": time.time(),
        }))
        assert mod.get_health_status() == []

    def test_a_hidden_model_notice_is_not_turned_into_ok(self, monkeypatch):
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "model_suspensions", False)
        self._seed([dict(_INCIDENT, is_model_notice=True)], age=120)
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_health_status() == []


class TestAddon:
    def test_failure_runs_once_per_ttl(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        ran = []
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: ran.append(1) or None)
        addon = {"id": "demo", "command": ["false"], "ttl": 60, "timeout": 5}
        assert mod.get_addon_value(addon) is None
        assert mod.get_addon_value(addon) is None
        assert len(ran) == 1

    def _addon(self, tmp_path, monkeypatch, output, cache=None, ttl=86400):
        """Run the demo addon once with ``run_cmd`` printing ``output``
        (None is a failure). Returns (value, ran, the cache written)."""
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        path = tmp_path / "addon-demo-cache.json"
        if cache is not None:
            path.write_text(json.dumps(cache))
        ran = []
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: ran.append(1) or output)
        value = mod.get_addon_value({"id": "demo", "command": ["x"], "ttl": ttl, "timeout": 5})
        return value, bool(ran), json.loads(path.read_text())

    def test_a_run_records_whether_it_failed(self, tmp_path, monkeypatch):
        _, _, written = self._addon(tmp_path, monkeypatch, None)
        assert written["failed"] is True
        _, _, written = self._addon(tmp_path, monkeypatch, "3", cache={})
        assert written["failed"] is False

    @pytest.mark.parametrize("failed, age, ttl, runs", [
        (True, mod._ADDON_RETRY + 60, 86400, True),
        (True, mod._ADDON_RETRY - 60, 86400, False),
        (True, 120, 60, True),
        (False, mod._ADDON_RETRY + 60, 86400, False),
        (None, mod._ADDON_RETRY + 60, 86400, True),
    ], ids=["failure_waits_at_most_30_min", "failure_inside_30_min_waits",
            "short_ttl_retries_on_its_own_ttl", "good_value_keeps_its_ttl",
            "cache_from_before_the_flag_counts_as_failed"])
    def test_a_long_ttl_does_not_pin_a_failure(self, tmp_path, monkeypatch, failed, age, ttl, runs):
        # Ages are turned into timestamps here, not at collection, so a slow
        # run does not push a case across its boundary.
        cache = {"cached_at": _ago(age), "parsed": {"value": "old"}, "fetched_at": _ago(60)}
        if failed is not None:
            cache["failed"] = failed
        value, ran, _ = self._addon(tmp_path, monkeypatch, None, cache=cache, ttl=ttl)
        assert ran is runs
        assert value == {"value": "old"}

    def test_a_kept_value_is_dropped_past_the_keep_limit(self, tmp_path, monkeypatch):
        """Usage and health keep a value for 30 minutes through failures. An
        addon broken for longer shows nothing, not its last value as current."""
        cache = {"failed": True, "cached_at": _ago(mod._ADDON_RETRY + 60),
                 "fetched_at": _ago(mod._KEEP_ON_FAILURE_MAX + 60), "parsed": {"value": "old"}}
        value, ran, written = self._addon(tmp_path, monkeypatch, None, cache=cache)
        assert ran and value is None and written["parsed"] is None
