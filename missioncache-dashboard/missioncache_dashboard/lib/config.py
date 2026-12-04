"""Dashboard configuration loaded from ~/.claude/missioncache-dashboard-config.json.

Precedence: environment variable > config file > hardcoded default.
Read on every call. The file is tiny and sits in the OS page cache, and
settings are accessed rarely enough that a stale-cache failure mode would
cost more than the cache would save.

Schema (all keys optional; missing keys use defaults):

    {
      "jira_urls":     {"PROJ-": "https://example.com/jira/browse/", ...},
      "author_emails": ["me@example.com", "work@example.com"],
      "repos":         {"/abs/path": {"display_name": "My Project", "hidden": false}},
      "dashboard_url": "http://localhost:8787",
      "statusline": {
          "codex":                  true,
          "subscription_usage":     true,
          "usage_api":              true,
          "subscription_type":      true,
          "claude_status":          true,
          "claude_status_services": ["Code", "Claude API"],
          "model_suspensions":      false,
          "addons_after_status":    false,
          "prompt_cache":           true
      }
    }

Writes go through an atomic tempfile + os.replace pattern so a crash
mid-save cannot leave a half-written config on disk.
"""

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from missioncache_db import replace_with_retry

CONFIG_FILE = Path.home() / ".claude" / "missioncache-dashboard-config.json"

_DEFAULT_STATUSLINE: dict[str, Any] = {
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

DEFAULTS: dict[str, Any] = {
    "jira_urls": {},
    "author_emails": [],
    "repos": {},
    "dashboard_url": "http://localhost:8787",
    "statusline": _DEFAULT_STATUSLINE,
    # User statusline addons. Empty by default so a fresh install renders a
    # clean statusline; a distinct top-level key from `statusline` so the
    # statusline-settings save (which fully replaces that section) never wipes it.
    "statusline_addons": [],
    # Calendar sources for the agenda. The schema is owned by
    # missioncache_db.agenda (the reader); this is the writer's default.
    "calendar": {"sources": [], "cache_ttl_seconds": 900, "timezone": None},
}


def _read() -> dict[str, Any]:
    """Return the config file contents merged over defaults.

    A missing file, a file with invalid JSON, or a read error all return
    the defaults - the dashboard must keep running even if the config is
    temporarily broken.
    """
    if not CONFIG_FILE.exists():
        return dict(DEFAULTS)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            file_data = json.load(f)
    except (json.JSONDecodeError, OSError):
        return dict(DEFAULTS)
    if not isinstance(file_data, dict):
        return dict(DEFAULTS)
    return {**DEFAULTS, **file_data}


def _write(data: dict[str, Any]) -> None:
    """Atomically write to CONFIG_FILE via tempfile + os.replace.

    Writes a sorted, 2-space-indented JSON file with a trailing newline
    so `cat` output and diff-friendliness are maximized.
    """
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        dir=CONFIG_FILE.parent,
        prefix=".missioncache-dashboard-config.",
        suffix=".tmp",
        delete=False,
    ) as tf:
        json.dump(data, tf, indent=2, sort_keys=True)
        tf.write("\n")
        tempname = tf.name
    replace_with_retry(tempname, CONFIG_FILE)


class ConfigUnreadable(ValueError):
    """The config file is there and is not a JSON object, so it cannot be
    changed without losing what it holds."""


def _stored() -> dict[str, Any]:
    """The file as stored, with no defaults added. {} when there is none."""
    if not CONFIG_FILE.exists():
        return {}
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except (json.JSONDecodeError, OSError) as e:
        raise ConfigUnreadable(f"{CONFIG_FILE} could not be read: {e}") from None
    if not isinstance(data, dict):
        raise ConfigUnreadable(f"{CONFIG_FILE} is not a JSON object")
    return data


def _update(key: str, value: Any) -> None:
    """Read-modify-write a single top-level key.

    Only what was stored, plus the key, is written back. Writing the defaults
    too would record choices nobody made: the statusline's ``usage_api``
    defaults to on, and a stored ``true`` reads as a person's answer. For the
    same reason a file that cannot be read is left alone, by ConfigUnreadable:
    it may hold a "no" that a fresh file would lose.
    """
    data = _stored()
    data[key] = value
    _write(data)


# ============ Tier 1 getters / setters ============


def get_jira_urls() -> dict[str, str]:
    """Return the JIRA prefix-to-base-URL mapping."""
    return dict(_read()["jira_urls"])


def set_jira_urls(mapping: dict[str, str]) -> None:
    """Replace the JIRA URL mapping and persist to disk."""
    _update("jira_urls", dict(mapping))


def get_author_emails() -> list[str]:
    """Return the configured author email allowlist.

    When this list is empty, callers should fall back to per-repo
    `git config user.email` for backwards compatibility.
    """
    return list(_read()["author_emails"])


def set_author_emails(emails: list[str]) -> None:
    """Replace the author email allowlist and persist to disk."""
    _update("author_emails", list(emails))


def get_repo_overrides() -> dict[str, dict[str, Any]]:
    """Return per-repo display overrides keyed by absolute path.

    Each value is a dict with `display_name` (str | None) and `hidden` (bool).
    Repos not in the map use their default short_name and are visible.
    """
    return dict(_read()["repos"])


def set_repo_overrides(overrides: dict[str, dict[str, Any]]) -> None:
    """Replace the repo overrides map and persist to disk."""
    _update("repos", dict(overrides))


def get_dashboard_url() -> str:
    """Return the dashboard URL.

    Precedence: MISSIONCACHE_DASHBOARD_URL env var, config file, hardcoded default.
    """
    return os.environ.get("MISSIONCACHE_DASHBOARD_URL") or _read()["dashboard_url"]


def get_statusline_config() -> dict[str, Any]:
    """Return the statusline visibility + status-services config.

    Any keys missing from the on-disk config fall back to per-key defaults,
    so partial configs written by older dashboards stay valid.
    """
    raw = _read().get("statusline")
    if not isinstance(raw, dict):
        return dict(_DEFAULT_STATUSLINE)
    merged = dict(_DEFAULT_STATUSLINE)
    for k in _DEFAULT_STATUSLINE:
        if k in raw:
            merged[k] = raw[k]
    return merged


def set_statusline_config(cfg: dict[str, Any]) -> None:
    """Merge the given keys into the statusline config and persist to disk.

    Merges over the on-disk section rather than replacing it, so a client that
    omits a key (an older dashboard tab that predates it) leaves that key's
    stored value untouched instead of resetting it to the field default.
    """
    current = _stored().get("statusline")
    merged = dict(current) if isinstance(current, dict) else {}
    merged.update(cfg)
    _update("statusline", merged)


def get_statusline_addons() -> list[dict[str, Any]]:
    """Return the user's statusline addon list (empty by default)."""
    raw = _read().get("statusline_addons")
    return list(raw) if isinstance(raw, list) else []


def set_statusline_addons(addons: list[dict[str, Any]]) -> None:
    """Replace the statusline addon list and persist to disk.

    Writes its own top-level key via _update, so it never rewrites the
    `statusline` section (and vice versa).
    """
    _update("statusline_addons", list(addons))


def get_calendar_config() -> dict[str, Any]:
    """Return the calendar section, normalized.

    Delegates to ``missioncache_db.agenda.read_calendar_config`` so the schema
    has exactly one owner: the reader that consumes it.
    """
    from missioncache_db import agenda

    return agenda.read_calendar_config()


def set_calendar_config(cfg: dict[str, Any]) -> None:
    """Replace the calendar section and persist to disk.

    Its own top-level key via _update, so it never touches `statusline` or
    `statusline_addons` and they never touch it.
    """
    _update("calendar", dict(cfg))
