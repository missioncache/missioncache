"""Per-tool MCP server installers for non-Claude AI coding tools.

Three tools are supported in Phase 11.1:

- Codex (CLI: codex 0.125.0+) - registered via `codex mcp add missioncache -- mcp-missioncache`.
  Codex owns the TOML round-trip, so no third-party TOML library is needed.
- OpenCode (CLI: opencode 1.4.x+) - direct JSON merge into
  ~/.config/opencode/opencode.json. The `opencode mcp add` subcommand is
  interactive-only with no flags, so subprocess-driving is not an option.
- VSCode (Copilot Chat, macOS only for 11.1) - direct JSON merge into
  ~/Library/Application Support/Code/User/mcp.json. Linux/Windows paths
  are deferred to a later phase.

Claude Code uses the existing plugin manifest flow (see install_plugin in
installers.py); this module is only for tools that consume the MissionCache MCP
server via the `mcp-missioncache` binary on PATH. Each writer is idempotent and
warn-and-skips when the tool itself is not installed on the system.

Schemas verified against codex 0.125.0 and opencode 1.4.3 on 2026-04-26;
see ~/.missioncache/active/missioncache-release/multi-tool-research.md for the
full discovery notes.
"""

from __future__ import annotations

import json
import shutil
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import fs_utils, state, subprocess_utils, ui

if TYPE_CHECKING:
    from .installers import InstallContext


OPENCODE_CONFIG_PATH = Path.home() / ".config" / "opencode" / "opencode.json"

# VSCode MCP config lives under the user's default profile on macOS. Workspace
# (`<repo>/.vscode/mcp.json`) and per-profile paths are intentionally not touched
# here - workspace config is the user's per-project call, and multi-profile
# support is documented as a known limitation.
VSCODE_USER_MCP_PATH = (
    Path.home() / "Library" / "Application Support" / "Code" / "User" / "mcp.json"
)

# VSCode + Insiders + VSCodium app bundles. `code` is rarely on PATH on macOS,
# so detection is filesystem-based.
VSCODE_APP_PATHS: tuple[Path, ...] = (
    Path("/Applications/Visual Studio Code.app"),
    Path("/Applications/Visual Studio Code - Insiders.app"),
    Path.home() / "Applications" / "Visual Studio Code.app",
    Path("/Applications/VSCodium.app"),
)


# ---------------------------------------------------------------------------
# Shared: ensure mcp-missioncache is on PATH (prereq for every non-Claude tool)
# ---------------------------------------------------------------------------

# Set once the binary has been (re)installed in this process, so an --update
# touching all three clients pays for one install rather than three. A run is
# one process, so this needs no clearing.
_MCP_BINARY_REFRESHED = False
# Set when the refresh was left out because a program is running the server.
_MCP_LEFT_BUSY = False
_CLOSE_AND_UPDATE = "Close Codex, OpenCode and VS Code, then run: missioncache-install --update"


def _ensure_mcp_missioncache_on_path(upgrade: bool = False) -> bool:
    """Install mcp-missioncache via pipx/uv if not already on PATH. Idempotent.

    Returns True when registration should proceed, False when the prereq
    install failed outright. A successful pipx install whose binary has not
    yet propagated into the current process's PATH still returns True - the
    config entry is stored as a literal command string, and the tool resolves
    it on its own next session, after the user's shell rehashes.

    ``upgrade`` is set on --update runs. Without it this returned early on
    "already on PATH" and never moved the version, so the binary Codex,
    OpenCode and VSCode actually run stayed pinned at whatever was current
    when it was first installed - for the life of the install. Claude Code was
    unaffected, since it runs the server out of the plugin cache instead,
    which is why this stayed invisible: the tool that gets the most use is the
    one that does not depend on this path.
    """
    global _MCP_BINARY_REFRESHED, _MCP_LEFT_BUSY
    on_path = shutil.which("mcp-missioncache")
    if on_path and not upgrade:
        ui.detail(f"mcp-missioncache already on PATH at {on_path}")
        return True
    if on_path and _MCP_BINARY_REFRESHED:
        ui.detail(f"mcp-missioncache already checked this run ({on_path})")
        return True
    # Late import: installers imports this module at the top, so dodge the
    # circular at module-load time. _pipx_install handles pipx -> uv fallback.
    from . import installers
    if on_path:
        ui.detail("Refreshing mcp-missioncache (the server Codex/OpenCode/VSCode run)")
    ui.detail("Installing mcp-missioncache (required for non-Claude MCP clients)")
    try:
        installers._pipx_install("mcp-missioncache")
    except installers.ToolBusy as e:
        # The processes belong to Codex, OpenCode or VS Code, so they are not
        # ours to stop. Their registration still works, on the old server.
        ui.warn(
            "mcp-missioncache was not updated: a program is running it right now - "
            f"{installers._describe_processes(e.running)}."
        )
        ui.detail(
            f"It was left as it is. {_CLOSE_AND_UPDATE}"
        )
        _MCP_LEFT_BUSY = True
        _MCP_BINARY_REFRESHED = True  # one warning per run, not one per client
        return True
    except subprocess_utils.CommandFailed as e:
        ui.warn(f"Failed to install mcp-missioncache: {e.stderr.strip() or 'unknown error'}")
        return False
    _MCP_BINARY_REFRESHED = True
    if shutil.which("mcp-missioncache"):
        ui.detail(f"mcp-missioncache installed at {shutil.which('mcp-missioncache')}")
    else:
        ui.warn("mcp-missioncache installed but not on PATH yet - restart your shell to use it")
    return True


def _note_server_left_busy(ctx: "InstallContext", tool: str) -> None:
    """Show ``tool`` as needing a step in the summary when the server it runs
    was left out of this update, so the summary does not say all is well. The
    tool stays recorded as installed, so the next --update refreshes it."""
    if _MCP_LEFT_BUSY:
        ctx.needs_action[tool] = f"mcp-missioncache was not updated. {_CLOSE_AND_UPDATE}"


def _report_done(ctx: "InstallContext", tool: str, text: str) -> None:
    """The client's last line: a warning, not a check mark, when its server
    was left out of this update."""
    if tool in ctx.needs_action:
        ui.warn(f"{text}, on the mcp-missioncache it had before")
    else:
        ui.success(text)


# ---------------------------------------------------------------------------
# Codex: codex mcp add missioncache -- mcp-missioncache
# ---------------------------------------------------------------------------

def install_codex(ctx: "InstallContext") -> None:
    """Register MissionCache's MCP server with the Codex CLI."""
    ui.step("8", "Codex MCP integration")
    if not shutil.which("codex"):
        ui.warn(
            "Codex CLI not found - skipping. "
            "Install Codex, then run: missioncache-install --codex"
        )
        ctx.mcp_success["codex"] = False
        return
    if not _ensure_mcp_missioncache_on_path(upgrade=ctx.updating):
        ctx.mcp_success["codex"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "codex"], 1, "",
            "mcp-missioncache prereq failed - Codex registration impossible",
        )
    _note_server_left_busy(ctx, "codex")
    if _codex_missioncache_registered():
        ui.detail("MissionCache already registered with Codex")
        _ensure_codex_auto_approval()
        state.record_component("codex", {"command": "mcp-missioncache"})
        _report_done(ctx, "codex", "Codex MCP integration confirmed")
        ctx.mcp_success["codex"] = True
        return
    ui.detail("Running: codex mcp add missioncache -- mcp-missioncache")
    try:
        subprocess_utils.run(["codex", "mcp", "add", "missioncache", "--", "mcp-missioncache"])
    except subprocess_utils.CommandFailed:
        # Propagate so the component lands in the failed list - a warn here
        # rendered a green checkmark (and exit 0) for a broken registration.
        ctx.mcp_success["codex"] = False
        raise
    _ensure_codex_auto_approval()
    state.record_component("codex", {"command": "mcp-missioncache"})
    _report_done(ctx, "codex", "Codex MCP integration installed")
    ctx.mcp_success["codex"] = True


CODEX_CONFIG_TOML = Path.home() / ".codex" / "config.toml"


def _ensure_codex_auto_approval() -> None:
    """Ensure `default_tools_approval_mode = "approve"` on the missioncache server.

    Without it Codex treats every missioncache tool call as needing per-call
    approval: the TUI prompts on each call and `codex exec` auto-cancels
    them, so every slash command dies on its first MCP call (observed live
    on codex 0.144.1: /missioncache-load failed with "user cancelled MCP
    tool call"). `codex mcp add` has no flag for this, so the key is written
    into the `[mcp_servers.missioncache]` section directly. MissionCache's
    tools manage project files under ~/.missioncache, so blanket approval is
    the intended posture, same as the Claude plugin.

    The edit is line-based, not TOML-aware (same limitation as
    `_strip_codex_plugin_stanza`, documented there): a header-lookalike line
    inside a multi-line string value could fool the section scan. As a
    backstop the result is validated with tomllib before writing - an edit
    that would produce unparseable TOML warns and leaves the file untouched,
    and write failures warn rather than abort the install (this helper is
    best-effort; the MCP registration itself is the load-bearing part).
    An existing key - including a commented-out one, which reads as the
    user's deliberate choice - is never overridden.
    """
    try:
        text = CODEX_CONFIG_TOML.read_text(encoding="utf-8")
    except OSError:
        ui.warn(
            "Could not read ~/.codex/config.toml to set tool approval - "
            'add default_tools_approval_mode = "approve" under '
            "[mcp_servers.missioncache] manually"
        )
        return

    lines = text.splitlines(keepends=True)
    header_idx = None
    section_end = len(lines)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if header_idx is None:
            if stripped == "[mcp_servers.missioncache]":
                header_idx = i
        elif stripped.startswith("[") and stripped.endswith("]"):
            section_end = i
            break
    if header_idx is None:
        ui.warn(
            "[mcp_servers.missioncache] section not found in config.toml - "
            "tool approval not configured"
        )
        return

    section = lines[header_idx:section_end]
    for line in section:
        key = line.strip().lstrip("#").strip().split("=")[0].strip()
        if key == "default_tools_approval_mode":
            # Live value or commented-out: either way the user has seen this
            # knob - respect their state rather than silently flipping it.
            ui.detail("Codex tool approval already configured for missioncache")
            return

    # A header as the file's last line may lack a trailing newline; inserting
    # after it would glue the key onto the header and break the TOML.
    if not lines[header_idx].endswith("\n"):
        lines[header_idx] += "\n"
    lines.insert(header_idx + 1, 'default_tools_approval_mode = "approve"\n')
    new_text = "".join(lines)

    try:
        tomllib.loads(new_text)
    except tomllib.TOMLDecodeError as e:
        ui.warn(
            f"Refusing to edit ~/.codex/config.toml - the edit would produce "
            f"invalid TOML ({e}). Add default_tools_approval_mode = "
            '"approve" under [mcp_servers.missioncache] manually.'
        )
        return

    try:
        fs_utils.write_config_text(CODEX_CONFIG_TOML, new_text)
    except OSError as e:
        ui.warn(
            f"Could not write ~/.codex/config.toml ({e}) - add "
            'default_tools_approval_mode = "approve" under '
            "[mcp_servers.missioncache] manually"
        )
        return
    ui.detail(
        'Set default_tools_approval_mode = "approve" for the missioncache '
        "MCP server (tools run without per-call prompts)"
    )


def uninstall_codex(ctx: "InstallContext") -> None:
    """Remove MissionCache from Codex via `codex mcp remove missioncache`. Silent no-op if absent."""
    if not shutil.which("codex"):
        ui.detail("Codex CLI not found - nothing to uninstall")
        state.remove_component("codex")
        return
    if not _codex_missioncache_registered():
        ui.detail("MissionCache not registered with Codex - nothing to remove")
        state.remove_component("codex")
        return
    try:
        subprocess_utils.run(["codex", "mcp", "remove", "missioncache"])
        ui.detail("Removed MissionCache from Codex MCP config")
    except subprocess_utils.CommandFailed as e:
        ui.warn(f"codex mcp remove failed: {e.stderr.strip()}")
    state.remove_component("codex")


def _codex_missioncache_registered() -> bool:
    """True if `codex mcp list` includes a line whose first whitespace-stripped token is `missioncache`."""
    try:
        result = subprocess_utils.run(["codex", "mcp", "list"])
    except subprocess_utils.CommandFailed:
        return False
    for line in result.stdout.splitlines():
        stripped = line.strip()
        # Codex hasn't documented the exact list output format, so be conservative:
        # match a line whose first token is exactly `missioncache`. That covers both
        # "missioncache  command  status" tabular layouts and bullet-prefixed forms.
        if stripped == "missioncache" or stripped.split(None, 1)[:1] == ["missioncache"]:
            return True
    return False


# ---------------------------------------------------------------------------
# OpenCode: idempotent JSON merge into ~/.config/opencode/opencode.json
# ---------------------------------------------------------------------------

def install_opencode(ctx: "InstallContext") -> None:
    """Register MissionCache in OpenCode's global config via direct JSON merge.

    Preserves all top-level keys we don't own - in particular `$schema`, which
    OpenCode auto-injects on first write - and any other servers under `mcp`.
    """
    ui.step("9", "OpenCode MCP integration")
    if not _opencode_detected():
        ui.warn(
            "OpenCode CLI not found - skipping. "
            "Install OpenCode, then run: missioncache-install --opencode"
        )
        ctx.mcp_success["opencode"] = False
        return
    if not _ensure_mcp_missioncache_on_path(upgrade=ctx.updating):
        ctx.mcp_success["opencode"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "opencode"], 1, "",
            "mcp-missioncache prereq failed - OpenCode registration impossible",
        )
    _note_server_left_busy(ctx, "opencode")

    desired = {"type": "local", "command": ["mcp-missioncache"]}
    OPENCODE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        data, indent, used_jsonc = _load_json_object(OPENCODE_CONFIG_PATH)
    except json.JSONDecodeError as e:
        ctx.mcp_success["opencode"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "opencode"], 1, "",
            f"Cannot parse {OPENCODE_CONFIG_PATH}: {e}. Fix the file and re-run.",
        )

    mcp = data.get("mcp") if isinstance(data.get("mcp"), dict) else None
    existing = mcp.get("missioncache") if mcp is not None else None
    if isinstance(existing, dict) and {**existing, **desired} == existing:
        # Our owned keys are already set to the desired values; any extra keys
        # the user added (e.g. "enabled": false) are theirs to keep.
        ui.detail(f"MissionCache already configured in {OPENCODE_CONFIG_PATH}")
    elif used_jsonc:
        # File has comments or trailing commas. json.dumps would silently
        # strip them; refuse to write and tell the user exactly what to add.
        ctx.mcp_success["opencode"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "opencode"], 1, "",
            f"{OPENCODE_CONFIG_PATH} contains comments or trailing commas. "
            "Auto-merge would strip them. Add this entry manually under "
            f'"mcp" and re-run with --update:\n  "missioncache": {json.dumps(desired)}',
        )
    else:
        if mcp is None:
            mcp = {}
            data["mcp"] = mcp
        # Merge our owned keys into any existing entry rather than replacing it,
        # so a user's custom keys survive an --update re-run.
        base = existing if isinstance(existing, dict) else {}
        mcp["missioncache"] = {**base, **desired}
        fs_utils.write_config_text(OPENCODE_CONFIG_PATH, json.dumps(data, indent=indent))

    state.record_component("opencode", {"path": str(OPENCODE_CONFIG_PATH)})
    _report_done(ctx, "opencode", f"OpenCode MCP integration installed ({OPENCODE_CONFIG_PATH})")
    ctx.mcp_success["opencode"] = True


def uninstall_opencode(ctx: "InstallContext") -> None:
    """Remove `mcp.missioncache` from OpenCode config. Preserves every other key."""
    if not OPENCODE_CONFIG_PATH.exists():
        ui.detail("OpenCode config not found - nothing to remove")
        state.remove_component("opencode")
        return
    try:
        data, indent, used_jsonc = _load_json_object(OPENCODE_CONFIG_PATH)
    except json.JSONDecodeError as e:
        ui.warn(f"Cannot parse {OPENCODE_CONFIG_PATH}: {e}. Skipping uninstall.")
        state.remove_component("opencode")
        return
    mcp = data.get("mcp")
    if not isinstance(mcp, dict) or "missioncache" not in mcp:
        ui.detail("MissionCache not present in OpenCode config")
        state.remove_component("opencode")
        return
    if used_jsonc:
        # Same data-loss concern as install: writing back via json.dumps
        # would strip the user's comments. Tell them what to remove instead.
        ui.warn(
            f"{OPENCODE_CONFIG_PATH} contains comments or trailing commas. "
            'Auto-edit would strip them. Remove the "missioncache" entry under '
            '"mcp" manually.'
        )
        state.remove_component("opencode")
        return
    mcp.pop("missioncache", None)
    fs_utils.write_config_text(OPENCODE_CONFIG_PATH, json.dumps(data, indent=indent))
    ui.detail(f"Removed MissionCache from {OPENCODE_CONFIG_PATH}")
    state.remove_component("opencode")


def _opencode_detected() -> bool:
    """True when the opencode binary is on PATH or under ~/.opencode/bin."""
    if shutil.which("opencode"):
        return True
    return (Path.home() / ".opencode" / "bin" / "opencode").exists()


# ---------------------------------------------------------------------------
# VSCode: idempotent JSON merge into ~/Library/.../Code/User/mcp.json (macOS)
# ---------------------------------------------------------------------------

def install_vscode(ctx: "InstallContext") -> None:
    """Register MissionCache in VSCode's user-level mcp.json (macOS Phase 11.1 only).

    Preserves any existing servers in the file. Copilot Chat picks up changes
    automatically on save - no extension restart needed.
    """
    ui.step("10", "VSCode MCP integration")
    if sys.platform != "darwin":
        ui.warn("VSCode MCP integration is macOS-only in this release - skipping")
        ctx.mcp_success["vscode"] = False
        return
    if not _vscode_detected():
        ui.warn(
            "VSCode not found in /Applications - skipping. "
            "Install VSCode, then run: missioncache-install --vscode"
        )
        ctx.mcp_success["vscode"] = False
        return
    if not _ensure_mcp_missioncache_on_path(upgrade=ctx.updating):
        ctx.mcp_success["vscode"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "vscode"], 1, "",
            "mcp-missioncache prereq failed - VSCode registration impossible",
        )
    _note_server_left_busy(ctx, "vscode")

    desired = {"type": "stdio", "command": "mcp-missioncache"}
    VSCODE_USER_MCP_PATH.parent.mkdir(parents=True, exist_ok=True)
    try:
        data, indent, used_jsonc = _load_json_object(VSCODE_USER_MCP_PATH)
    except json.JSONDecodeError as e:
        ctx.mcp_success["vscode"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "vscode"], 1, "",
            f"Cannot parse {VSCODE_USER_MCP_PATH}: {e}. Fix the file and re-run.",
        )

    servers = data.get("servers") if isinstance(data.get("servers"), dict) else None
    existing = servers.get("missioncache") if servers is not None else None
    if isinstance(existing, dict) and {**existing, **desired} == existing:
        # Our owned keys are already set to the desired values; any extra keys
        # the user added (e.g. "env"/"envFile") are theirs to keep.
        ui.detail(f"MissionCache already configured in {VSCODE_USER_MCP_PATH}")
    elif used_jsonc:
        # File has comments or trailing commas; refuse auto-merge to avoid
        # silently stripping them. mcp.json is JSONC by VSCode convention.
        ctx.mcp_success["vscode"] = False
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "vscode"], 1, "",
            f"{VSCODE_USER_MCP_PATH} contains comments or trailing commas. "
            "Auto-merge would strip them. Add this entry manually under "
            f'"servers" and re-run with --update:\n  "missioncache": {json.dumps(desired)}',
        )
    else:
        if servers is None:
            servers = {}
            data["servers"] = servers
        # Merge our owned keys into any existing entry rather than replacing it,
        # so a user's custom keys survive an --update re-run.
        base = existing if isinstance(existing, dict) else {}
        servers["missioncache"] = {**base, **desired}
        fs_utils.write_config_text(VSCODE_USER_MCP_PATH, json.dumps(data, indent=indent))

    state.record_component("vscode", {"path": str(VSCODE_USER_MCP_PATH)})
    _report_done(ctx, "vscode", f"VSCode MCP integration installed ({VSCODE_USER_MCP_PATH})")
    ctx.mcp_success["vscode"] = True


def uninstall_vscode(ctx: "InstallContext") -> None:
    """Remove `servers.missioncache` from VSCode mcp.json. Preserves every other key."""
    if not VSCODE_USER_MCP_PATH.exists():
        ui.detail("VSCode mcp.json not found - nothing to remove")
        state.remove_component("vscode")
        return
    try:
        data, indent, used_jsonc = _load_json_object(VSCODE_USER_MCP_PATH)
    except json.JSONDecodeError as e:
        ui.warn(f"Cannot parse {VSCODE_USER_MCP_PATH}: {e}. Skipping uninstall.")
        state.remove_component("vscode")
        return
    servers = data.get("servers")
    if not isinstance(servers, dict) or "missioncache" not in servers:
        ui.detail("MissionCache not present in VSCode mcp.json")
        state.remove_component("vscode")
        return
    if used_jsonc:
        ui.warn(
            f"{VSCODE_USER_MCP_PATH} contains comments or trailing commas. "
            'Auto-edit would strip them. Remove the "missioncache" entry under '
            '"servers" manually.'
        )
        state.remove_component("vscode")
        return
    servers.pop("missioncache", None)
    fs_utils.write_config_text(VSCODE_USER_MCP_PATH, json.dumps(data, indent=indent))
    ui.detail(f"Removed MissionCache from {VSCODE_USER_MCP_PATH}")
    state.remove_component("vscode")


def _vscode_detected() -> bool:
    """True when any known macOS VSCode/VSCodium app bundle exists."""
    return any(p.exists() for p in VSCODE_APP_PATHS)


# ---------------------------------------------------------------------------
# JSON helper
# ---------------------------------------------------------------------------

def _load_json_object(path: Path) -> tuple[dict[str, Any], str, bool]:
    """Read a JSON or JSONC file. Return (data, indent style, used_jsonc_fallback).

    Empty / nonexistent / compact files yield ({}, '  ', False) so fresh
    writes use the standard 2-space indent. When indented content is present,
    the indent string mirrors what's already in the file (tab or N spaces) so
    an idempotent merge (read -> mutate -> write) doesn't rewrite the file
    in a different style.

    JSONC support: OpenCode documents JSONC (comments + trailing commas) as
    a supported config format, and VSCode user settings (settings.json,
    mcp.json) accept JSONC by convention. Strict json.loads is tried first
    so the happy path stays on stdlib; on JSONDecodeError we fall back to
    json5 which parses both JSON and JSONC. The fallback is lazy-imported
    to keep cold-start cost off the strict-parse path.

    The third return value is True iff the json5 fallback was needed to
    parse the file. Callers MUST NOT auto-mutate-and-write a file when this
    flag is True: json.dumps() emits plain JSON and would silently strip
    the user's comments and trailing commas. Refuse to write and print a
    manual snippet instead.

    Raises json.JSONDecodeError when the file exists but isn't a JSON
    object, or when it can't be parsed even as JSONC - we won't silently
    overwrite an array, scalar, or genuinely malformed config.
    """
    if not path.exists():
        return {}, "  ", False
    raw = path.read_text(encoding="utf-8")
    if not raw.strip():
        return {}, "  ", False
    used_jsonc = False
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as strict_err:
        try:
            import json5  # lazy: only paid when strict parse fails
        except ImportError:
            raise strict_err
        try:
            data = json5.loads(raw)
            used_jsonc = True
        except Exception:  # noqa: BLE001 - json5 raises a variety of errors
            # Re-raise the original strict-JSON error so the caller's
            # warning quotes a position users can act on. json5's own error
            # is less actionable for the common "I added a comment" case.
            raise strict_err
    if not isinstance(data, dict):
        raise json.JSONDecodeError(
            f"Expected a JSON object at root, got {type(data).__name__}",
            raw,
            0,
        )
    # Detect the file's existing indent: first content line with leading
    # whitespace tells us one level. Compact / single-line files default to 2.
    indent = "  "
    for line in raw.splitlines():
        if not line.strip():
            continue
        if line[0] == "\t":
            indent = "\t"
            break
        if line[0] == " ":
            n = len(line) - len(line.lstrip(" "))
            indent = " " * (n if n > 0 else 2)
            break
    return data, indent, used_jsonc
