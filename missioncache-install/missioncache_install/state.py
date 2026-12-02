"""State tracking via ~/.claude/missioncache-install.state.json.

Records what the installer did so --update and --uninstall know what to
operate on. Every write timestamps updated_at; reads tolerate corruption
by moving the bad file aside.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


STATE_FILE = Path.home() / ".claude" / "missioncache-install.state.json"
STATE_SCHEMA_VERSION = 1

# Component IDs renamed during the orbit->missioncache transition. Older
# installs persisted the orbit-named keys; on load we rewrite them in place
# so --update and --uninstall continue to find tracked components.
_LEGACY_COMPONENT_KEY_MAP = {
    "orbit_db": "missioncache_db",
    "orbit_auto": "missioncache_auto",
}


def load() -> dict[str, Any]:
    """Load state from disk. Returns a fresh empty state if missing or corrupt."""
    if not STATE_FILE.exists():
        return _empty_state()
    try:
        state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        corrupt = STATE_FILE.with_suffix(".json.corrupt")
        STATE_FILE.rename(corrupt)
        return _empty_state()
    return _migrate_legacy_component_keys(state)


def _migrate_legacy_component_keys(state: dict[str, Any]) -> dict[str, Any]:
    """Rename legacy orbit-named component keys to the missioncache names.

    Only rewrites when the old key is present and the new key is absent so
    a partially-migrated state never clobbers fresh entries. Persists back
    to STATE_FILE only when at least one key was renamed.
    """
    components = state.get("components")
    if not isinstance(components, dict):
        return state
    changed = False
    for old_key, new_key in _LEGACY_COMPONENT_KEY_MAP.items():
        if old_key in components and new_key not in components:
            components[new_key] = components.pop(old_key)
            changed = True
    if changed:
        save(state)
    return state


def save(state: dict[str, Any]) -> None:
    """Persist state to disk. Stamps updated_at."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = _now_iso()
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


# Components recorded by this process. The state file also holds records from
# earlier runs, so it cannot say what THIS run installed.
recorded_now: set[str] = set()


def record_component(component: str, info: dict[str, Any]) -> None:
    """Record that a component was installed with the given metadata."""
    state = load()
    state.setdefault("components", {})[component] = info
    save(state)
    recorded_now.add(component)


def remove_component(component: str) -> dict[str, Any] | None:
    """Remove a component entry. Returns its prior metadata, or None if absent."""
    state = load()
    info = state.get("components", {}).pop(component, None)
    save(state)
    return info


def installed_components() -> list[str]:
    """List components currently tracked in state."""
    return list(load().get("components", {}).keys())


def failed_components() -> list[str]:
    """List components whose last install attempt failed (for --update retry)."""
    return list(load().get("failed_components", []))


def update_failures(attempted: list[str], failed: list[str]) -> None:
    """Record install outcomes so --update can retry failures.

    Components in ``attempted`` leave the failed set unless they are in
    ``failed``. Components outside ``attempted`` keep their prior status,
    so a partial install (component subset) never erases the failure record
    of components it did not touch.
    """
    st = load()
    prior = set(st.get("failed_components", []))
    now = (prior - set(attempted)) | set(failed)
    if now:
        st["failed_components"] = sorted(now)
    else:
        st.pop("failed_components", None)
    save(st)


def set_mode(mode: str) -> None:
    """Record install mode (pypi or local)."""
    state = load()
    state["mode"] = mode
    save(state)


def _empty_state() -> dict[str, Any]:
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "installed_at": _now_iso(),
        "mode": "pypi",
        "components": {},
    }


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
