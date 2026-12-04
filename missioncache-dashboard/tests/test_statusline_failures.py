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
        old = _ago(mod._USAGE_KEEP_MAX + 60)
        mod.CODEX_USAGE_CACHE.write_text(json.dumps(
            {"cached_at": old, "parsed": {"codex_installed": True, "session_pct": "95"}}))
        _counting_urlopen(monkeypatch, error=_http_429())
        assert mod.get_codex_usage() == {"codex_installed": True}

    def test_repeated_failures_do_not_make_the_value_look_new(self, monkeypatch):
        fetched = _ago(mod._USAGE_KEEP_MAX - 30)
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
        old = _ago(mod._USAGE_KEEP_MAX + 60)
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


class TestHealth:
    @pytest.fixture(autouse=True)
    def _health(self, tmp_path, monkeypatch):
        monkeypatch.setitem(mod.STATUSLINE_CONFIG, "claude_status", True)
        monkeypatch.setattr(mod, "HEALTH_CACHE", tmp_path / "health-cache.json")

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


class TestAddon:
    def test_failure_runs_once_per_ttl(self, tmp_path, monkeypatch):
        monkeypatch.setattr(mod, "SCRIPTS_DIR", tmp_path)
        ran = []
        monkeypatch.setattr(mod, "run_cmd", lambda cmd, timeout=5: ran.append(1) or None)
        addon = {"id": "demo", "command": ["false"], "ttl": 60, "timeout": 5}
        assert mod.get_addon_value(addon) is None
        assert mod.get_addon_value(addon) is None
        assert len(ran) == 1
