"""Tests for missioncache-dashboard/lib/config.py."""

import json

import pytest

from missioncache_dashboard.lib import config


@pytest.fixture
def tmp_config(tmp_path, monkeypatch):
    """Redirect CONFIG_FILE to a temp dir and clear env vars for each test."""
    tmp_file = tmp_path / "missioncache-dashboard-config.json"
    monkeypatch.setattr(config, "CONFIG_FILE", tmp_file)
    monkeypatch.delenv("MISSIONCACHE_DASHBOARD_URL", raising=False)
    return tmp_file


class TestDefaults:
    def test_missing_file_returns_defaults(self, tmp_config):
        assert config.get_jira_urls() == {}
        assert config.get_author_emails() == []
        assert config.get_repo_overrides() == {}
        assert config.get_dashboard_url() == "http://localhost:8787"

    def test_empty_file_returns_defaults(self, tmp_config):
        tmp_config.write_text("{}")
        assert config.get_jira_urls() == {}
        assert config.get_author_emails() == []

    def test_corrupt_file_returns_defaults(self, tmp_config):
        tmp_config.write_text("{not: valid, json,,,")
        assert config.get_jira_urls() == {}
        assert config.get_dashboard_url() == "http://localhost:8787"

    def test_non_dict_root_returns_defaults(self, tmp_config):
        tmp_config.write_text("[1, 2, 3]")
        assert config.get_jira_urls() == {}


class TestJiraUrls:
    def test_set_and_get(self, tmp_config):
        config.set_jira_urls({"PROJ-": "https://example.com/browse/"})
        assert config.get_jira_urls() == {"PROJ-": "https://example.com/browse/"}

    def test_set_persists_to_disk(self, tmp_config):
        config.set_jira_urls({"GC-": "https://x/y/"})
        on_disk = json.loads(tmp_config.read_text())
        assert on_disk["jira_urls"] == {"GC-": "https://x/y/"}

    def test_set_overwrites_previous(self, tmp_config):
        config.set_jira_urls({"A-": "https://a/"})
        config.set_jira_urls({"B-": "https://b/"})
        assert config.get_jira_urls() == {"B-": "https://b/"}

    def test_get_returns_copy(self, tmp_config):
        config.set_jira_urls({"X-": "https://x/"})
        result = config.get_jira_urls()
        result["Y-"] = "https://y/"
        assert config.get_jira_urls() == {"X-": "https://x/"}


class TestAuthorEmails:
    def test_set_and_get(self, tmp_config):
        config.set_author_emails(["a@b.com", "c@d.com"])
        assert config.get_author_emails() == ["a@b.com", "c@d.com"]

    def test_set_empty(self, tmp_config):
        config.set_author_emails(["a@b.com"])
        config.set_author_emails([])
        assert config.get_author_emails() == []


class TestRepoOverrides:
    def test_set_and_get(self, tmp_config):
        overrides = {
            "/path/to/repo": {"display_name": "My Repo", "hidden": False},
            "/path/to/other": {"display_name": None, "hidden": True},
        }
        config.set_repo_overrides(overrides)
        assert config.get_repo_overrides() == overrides


class TestDashboardUrl:
    def test_default(self, tmp_config):
        assert config.get_dashboard_url() == "http://localhost:8787"

    def test_file_value(self, tmp_config):
        tmp_config.write_text('{"dashboard_url": "http://localhost:9999"}')
        assert config.get_dashboard_url() == "http://localhost:9999"

    def test_env_var_overrides_file(self, tmp_config, monkeypatch):
        tmp_config.write_text('{"dashboard_url": "http://localhost:9999"}')
        monkeypatch.setenv("MISSIONCACHE_DASHBOARD_URL", "http://from-env:1234")
        assert config.get_dashboard_url() == "http://from-env:1234"

    def test_env_var_overrides_default(self, tmp_config, monkeypatch):
        monkeypatch.setenv("MISSIONCACHE_DASHBOARD_URL", "http://from-env:1234")
        assert config.get_dashboard_url() == "http://from-env:1234"


class TestStatuslineConfig:
    def test_default(self, tmp_config):
        cfg = config.get_statusline_config()
        assert cfg["codex"] is True
        assert cfg["subscription_usage"] is True
        assert cfg["subscription_type"] is True
        assert cfg["claude_status"] is True
        assert cfg["claude_status_services"] == ["Code", "Claude API"]
        assert cfg["model_suspensions"] is False

    def test_set_and_get(self, tmp_config):
        config.set_statusline_config({
            "codex": False,
            "subscription_usage": True,
            "subscription_type": False,
            "claude_status": True,
            "claude_status_services": ["Code"],
        })
        cfg = config.get_statusline_config()
        assert cfg["codex"] is False
        assert cfg["subscription_type"] is False
        assert cfg["claude_status_services"] == ["Code"]

    def test_partial_set_preserves_unset_keys(self, tmp_config):
        """set merges, so a call that omits a key keeps its stored value."""
        config.set_statusline_config({"codex": True, "addons_after_status": True})
        config.set_statusline_config({"codex": False})
        cfg = config.get_statusline_config()
        assert cfg["codex"] is False              # updated by the second call
        assert cfg["addons_after_status"] is True  # preserved though omitted

    def test_partial_config_fills_defaults(self, tmp_config):
        """An older dashboard may have written only a subset of keys."""
        tmp_config.write_text(json.dumps({"statusline": {"codex": False}}))
        cfg = config.get_statusline_config()
        assert cfg["codex"] is False
        assert cfg["subscription_usage"] is True  # filled from default
        assert cfg["claude_status_services"] == ["Code", "Claude API"]
        assert cfg["model_suspensions"] is False  # filled from default

    def test_non_dict_statusline_returns_all_defaults(self, tmp_config):
        tmp_config.write_text(json.dumps({"statusline": "not-a-dict"}))
        cfg = config.get_statusline_config()
        assert cfg == {
            "codex": True,
            "subscription_usage": True,
            "usage_api": True,
            "subscription_type": True,
            "claude_status": True,
            "claude_status_services": ["Code", "Claude API"],
            "model_suspensions": False,
            "addons_after_status": False,
            "prompt_cache": True,
        }


class TestAtomicWrite:
    def test_concurrent_updates_preserve_both(self, tmp_config):
        """Sequential set_X and set_Y should not clobber each other."""
        config.set_jira_urls({"A-": "https://a/"})
        config.set_author_emails(["me@x.com"])
        assert config.get_jira_urls() == {"A-": "https://a/"}
        assert config.get_author_emails() == ["me@x.com"]

    def test_no_leftover_tempfiles(self, tmp_config):
        config.set_jira_urls({"A-": "https://a/"})
        parent = tmp_config.parent
        tempfiles = list(parent.glob(".missioncache-dashboard-config.*.tmp"))
        assert tempfiles == []


def test_the_dashboard_and_the_statusline_agree_on_the_statusline_defaults():
    """Two packages' worth of code read this section: the Settings page through
    this module, and the statusline through its own copy, which must work with
    no dashboard running. A key added to one and not the other would show one
    value and act on another."""
    from missioncache_dashboard import statusline

    assert config._DEFAULT_STATUSLINE == statusline._DEFAULT_STATUSLINE_CONFIG


class TestSavingASetting:
    """What a save may and may not write. The statusline reads this file too,
    and a stored ``usage_api: true`` reads there as a person's answer."""

    def test_only_what_was_saved_is_written(self, tmp_config):
        """Saving one setting must not record the defaults of the others."""
        config.set_jira_urls({"PROJ-": "https://example.com/browse/"})
        assert json.loads(tmp_config.read_text()) == {"jira_urls": {"PROJ-": "https://example.com/browse/"}}

    def test_a_stored_no_survives_an_unrelated_save(self, tmp_config):
        tmp_config.write_text(json.dumps({"statusline": {"usage_api": False}}))
        config.set_author_emails(["me@example.com"])
        assert json.loads(tmp_config.read_text())["statusline"] == {"usage_api": False}

    def test_saving_statusline_settings_does_not_add_the_ones_left_out(self, tmp_config):
        """The Settings page leaves usage_api out unless it was changed there."""
        config.set_statusline_config({"codex": False})
        assert json.loads(tmp_config.read_text()) == {"statusline": {"codex": False}}

    @pytest.mark.parametrize("content", ["{not json", "[1, 2]"])
    def test_a_file_that_cannot_be_read_is_not_replaced(self, tmp_config, content):
        """It may hold a "no". A fresh file would lose it, and the statusline
        would then use the sign-in again."""
        tmp_config.write_text(content)
        with pytest.raises(config.ConfigUnreadable):
            config.set_jira_urls({"PROJ-": "https://example.com/browse/"})
        assert tmp_config.read_text() == content

    def test_reading_still_works_when_the_file_is_broken(self, tmp_config):
        """The dashboard keeps running on defaults. Only the save is refused."""
        tmp_config.write_text("{not json")
        assert config.get_jira_urls() == {}
