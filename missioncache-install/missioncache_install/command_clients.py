"""Per-tool slash command installers for non-Claude AI coding tools.

Ships MissionCache's canonical slash commands (load, save, new, done, fork,
rename, brief) into Codex, OpenCode, VSCode Copilot Chat and Grok Build alongside the
existing Claude plugin. The MCP server is registered by mcp_clients.py; this
module handles only the slash command surface.

Seven transformations apply to every non-Claude variant. All but the filename
prefix are applied by `_render_for_non_claude`:

1. Filename gets a `missioncache-` prefix (missioncache-load.md etc.) in OpenCode,
   VSCode and Grok Build. Their slash command namespaces are flat, so the
   prefix avoids clashes with other plugins' /go, /save, etc. Codex puts the
   plugin name in front of each plugin skill itself, so its skills are named
   `<name>` and show as `$missioncache:<name>`.
2. The Claude-specific `argument-hint:` frontmatter line is stripped.
3. The MCP tool prefix `mcp__plugin_missioncache_pm__` is rewritten to `mcp__missioncache__`.
   Claude registers MissionCache as a plugin (tools surface as plugin_missioncache_pm__*);
   the other four tools register MissionCache as a top-level MCP server (tools
   surface as missioncache__*).
4. Cross-references between commands are rewritten from `/missioncache:<name>` to
   `/missioncache-<name>` (`$missioncache:<name>` in Codex) so that "Run
   /missioncache:save my-project" prose in command bodies points at a command
   that actually exists in the target tool.
5. `<!-- claude-code-only -->` ... `<!-- /claude-code-only -->` regions are
   dropped - session-id resolution and statusline/binding steps that are
   meaningless in other tools and, worse, can hijack a live Claude session's
   binding via the transcript-mtime fallback.
6. `<!-- non-claude-only ... -->` blocks are revealed. The body sits inside
   the comment because Claude ships these files unrendered, so a marker pair
   would leave it visible there. This is how a command carries a different
   path per tool rather than just a smaller one.
7. A runtime notice is inserted after the frontmatter telling the executing
   model to skip Claude-session machinery and omit session_id arguments.

Per-tool destination summary:

| Tool     | Files                                               | Registration                        |
|----------|-----------------------------------------------------|-------------------------------------|
| OpenCode | ~/.config/opencode/commands/missioncache-<name>.md         | filesystem only (filename = cmd)    |
| VSCode   | ~/.missioncache/vscode/prompts/missioncache-<name>.prompt.md      | chat.promptFilesLocations in user   |
|          |                                                     | settings.json                       |
| Codex    | ~/.missioncache/codex-marketplace/plugins/missioncache/skills/    | codex plugin marketplace add +      |
|          | <name>/SKILL.md (plus marketplace.json + plugin.json) | [plugins."missioncache@missioncache"] stanza in |
|          |                                                     | ~/.codex/config.toml                |
| Grok     | ~/.cursor/skills/missioncache-<name>/SKILL.md (desktop and         | filesystem only (folder = skill)    |
| Build    | terminal apps)                                      |                                     |

Source of truth: MissionCache's repo `commands/*.md`. PyPI mode reads from the
bundled package (built into the wheel via force-include of ../commands).
Local mode reads from the clone so maintainer edits are picked up.
"""

from __future__ import annotations

import errno
import json
import re
import shutil
import sys
from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from . import fs_utils, mcp_clients, state, subprocess_utils, ui
from .mcp_clients import _load_json_object

if TYPE_CHECKING:
    from .installers import InstallContext


# Canonical MissionCache commands. Order matches the existing Claude plugin layout.
#
# The lead commands and `catchup` (`CLAUDE_ONLY_COMMANDS`) are deliberately
# ABSENT. The role is built out of four Claude-Code-only
# mechanisms: the session-title hook that gives it its address, SendMessage
# for the notices, the loop machinery for its tick, and the pid record its own
# liveness check reads. Outside Claude Code a
# designated lead has no address, no loop and no pid row, so `lead show` cannot
# even see it. Rendering it for the other clients also produced a document that
# contradicted itself, because the region resolving the session id is stripped
# and the step below it still referred to the value that region computed.
# `relay` and `broadcast` send from the lead through SendMessage, so they stay
# with them. `catchup` needs only MCP tools, but stays here until it has been
# tried in the other clients.
# `brief` ships: every one of its steps carries a stated fallback.
CANONICAL_COMMANDS: tuple[str, ...] = (
    "load", "save", "new", "done", "fork", "rename", "brief",
)
CLAUDE_ONLY_COMMANDS: tuple[str, ...] = ("start-leading", "stop-leading", "relay", "broadcast", "catchup")

# Per-tool destination paths. Module-level so tests can monkeypatch.
OPENCODE_COMMANDS_DIR = Path.home() / ".config" / "opencode" / "commands"
VSCODE_PROMPTS_DIR = Path.home() / ".missioncache" / "vscode" / "prompts"
VSCODE_USER_SETTINGS_PATH = (
    Path.home() / "Library" / "Application Support" / "Code" / "User" / "settings.json"
)
# The non-Claude render of rules/missioncache.md, listed in OpenCode's
# `instructions`. OpenCode never reads ~/.claude/rules/, so without it the
# rules reach no OpenCode session.
OPENCODE_RULES_PATH = Path.home() / ".missioncache" / "opencode" / "missioncache-rules.md"
CODEX_MARKETPLACE_DIR = Path.home() / ".missioncache" / "codex-marketplace"
# Grok Build kept Cursor's folder after the rename. Its desktop app reads user
# skills from several folders, ~/.cursor/skills and ~/.grok/skills among them.
# Its terminal app reads ~/.cursor by default, through the same
# compatibility switch that gives it ~/.cursor/mcp.json, so one copy here
# serves both apps and stays paired with the server. ~/.agents/skills is left
# alone: OpenCode reads it too and would list every command twice.
GROK_BUILD_SKILLS_DIR = Path.home() / ".cursor" / "skills"
# Frontmatter line that marks a skill folder as written by this installer, so
# one the user made under the same name is never overwritten or deleted.
_GENERATED_SKILL_MARKER = "  generated-by: missioncache-install"
CODEX_CONFIG_TOML = Path.home() / ".codex" / "config.toml"

# Codex plugin manifest version. Independent of missioncache-install's version - the
# plugin is a stable artifact whose bumps signal command-shape changes, not
# installer-tooling changes. Codex caches the plugin by this version, so any
# change to the rendered command content MUST bump it or updated installs
# keep serving the old cached copy.
CODEX_PLUGIN_VERSION = "1.6.0"

# Substitution regex for the MCP tool prefix. Anchored at a word boundary so
# the rewrite only matches the full `mcp__plugin_missioncache_pm__` literal and not
# any partial substring inside a longer identifier.
_MCP_PREFIX_RE = re.compile(r"\bmcp__plugin_missioncache_pm__")

# Cross-reference rewrite. Source command files reference each other by
# Claude-namespaced slug ("/missioncache:save my-project"); in flat-namespace
# tools (OpenCode / VSCode / Grok Build) the corresponding slash command is
# `/missioncache-save`, and the Codex render turns that into `$missioncache:save`.
# The capture restricts to lowercase letters and hyphens so we don't rewrite
# unrelated `:` separators (timestamps, ratios, etc.).
_MISSIONCACHE_SLASH_REF_RE = re.compile(r"/missioncache:([a-z][a-z-]*)")

# Claude-only region markers. Command sources wrap Claude Code-specific
# blocks (session-id resolution bash, statusline/hooks-state.db binding
# steps) in these HTML comments; the non-Claude render drops the whole
# region. Left in place, that bash is not just dead weight in other tools:
# its transcript-mtime fallback resolves to whatever CLAUDE session touched
# the cwd most recently and then WRITES that session's binding - a Codex run
# hijacked a live Claude session's project binding this way (2026-07-16).
_CLAUDE_ONLY_RE = re.compile(
    r"[ \t]*<!--\s*claude-code-only\s*-->.*?<!--\s*/claude-code-only\s*-->[ \t]*\n?",
    re.DOTALL,
)

# Inverse marker, for steps that must exist ONLY outside Claude Code. The body
# lives inside the HTML comment rather than between two marker comments,
# because Claude ships these files unrendered: anything between two markers
# would be visible there. Commented out, Claude sees nothing and only this
# render reveals it.
#
#     <!-- non-claude-only
#     ...instructions for Codex / OpenCode / VSCode...
#     -->
#
# Needed where a command's Claude path and non-Claude path genuinely differ
# rather than one being a subset of the other. /missioncache-rename is the first case:
# Claude resolves the project from the session binding, which does not exist
# in the other tools, so they must ask the user which project instead.
_NON_CLAUDE_ONLY_RE = re.compile(
    r"[ \t]*<!--[ \t]*non-claude-only[ \t]*\n(.*?)\n[ \t]*-->[ \t]*\n?",
    re.DOTALL,
)

# Inserted after frontmatter in every non-Claude render. Belt to the
# markers' braces: covers session_id arguments and any Claude-specific
# reference that survives outside a marked region.
_NON_CLAUDE_NOTICE = (
    "> **Runtime note:** This command is running outside Claude Code, so "
    "Claude's session machinery does not exist here. Skip any step or bash "
    "that resolves a Claude SESSION_ID (`CLAUDE_CODE_SESSION_ID`, "
    "`~/.claude/projects` transcript walks), skip statusline/session "
    "registration steps entirely, and omit every `session_id` argument on "
    "MCP tool calls. Never read or write `~/.claude/hooks/state/` or "
    "`~/.claude/hooks-state.db` - writing them can corrupt a live Claude "
    "Code session's project binding.\n\n"
)

# Codex marketplace add: the CLI lacks an "already registered" exit code, so
# we sniff stderr for an idempotency phrase. Restricted to the unambiguous
# "already <verb>" wordings; anything ambiguous (e.g. "marketplace exists at
# this path with different content" or "already in use by another marketplace")
# is treated as a real failure rather than silently swallowed as success.
# Re-adding the same source exits 0 on codex 0.179.0, so this only matters on
# older versions. A marketplace of the same name "already added from a
# different source" is a real failure, checked first with
# `_CODEX_OTHER_SOURCE_RE` wherever it sits in the text.
# Wordings validated against codex 0.144.1 and 0.179.0.
_CODEX_ALREADY_REGISTERED_RE = re.compile(
    r"\balready (added|registered|installed|exists)\b",
    re.IGNORECASE,
)
_CODEX_OTHER_SOURCE_RE = re.compile(r"\b(different|another|other) (source|location|path)\b", re.IGNORECASE)
# Plugin add uses a narrower sniff: "already exists" is a common phrase in
# REAL failures ("destination already exists and is not empty"), and a false
# positive here converts a broken plugin install into recorded success.
_CODEX_PLUGIN_ALREADY_RE = re.compile(
    r"\balready (added|installed)\b",
    re.IGNORECASE,
)
# Symmetric pattern for the uninstall path: a remove against a non-registered
# marketplace produces one of these wordings; anything else is a real failure.
_CODEX_ABSENT_RE = re.compile(
    r"\b(not found|no such|does not exist|unknown marketplace|not configured or installed)\b",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _mcp_ready_for(tool: str, ctx: "InstallContext") -> bool:
    """Gate slash command install on this-run MCP success for the same tool.

    Slash commands invoke mcp__missioncache__* tools at runtime, so installing them
    without the matching MCP server registration produces a successful-looking
    install with commands that fail when the user runs them. We track per-run
    outcomes in `ctx.mcp_success` (in-memory only - state.json can hold a
    stale prior-run success and we will not trust it for fresh decisions).

    Three cases:

    - ``ctx.mcp_success[tool] is True``: parent ran in this session and
      succeeded (including the "already registered, just confirming" path).
      Proceed.
    - ``ctx.mcp_success[tool] is False``: parent ran and failed. Skip with
      a clear pointer to the failure the user already saw upstream.
    - ``tool not in ctx.mcp_success``: parent did not run in this session
      (e.g. ``--<tool>-commands --no-<tool>``). Skip with a pointer to
      ``missioncache-install --<tool>``, which is idempotent and detects pre-existing
      manual registrations.

    Returns True when the caller should proceed, False when it should return.
    """
    outcome = ctx.mcp_success.get(tool)
    if outcome is True:
        return True
    if outcome is False:
        # Parent ran and FAILED: this component genuinely cannot work, so
        # raise rather than warn-and-return - a silent return here rendered
        # a green checkmark (and exit 0) for commands whose MCP server never
        # registered.
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", f"{tool.replace('_', '-')}-commands"], 1, "",
            f"{tool} MCP registration failed earlier in this run - the "
            "slash commands would have no MCP server to call. Fix the "
            "underlying issue and re-run with --update.",
        )
    # Parent did not run in this session (user's flag choice, e.g.
    # `--codex-commands --no-codex`): a legitimate skip, not a failure.
    flag = tool.replace("_", "-")
    ui.warn(
        f"Skipping {flag} slash commands - {flag} MCP server was not "
        f"registered in this run. Run `missioncache-install --{flag}` first "
        "(idempotent; detects pre-existing manual registrations) so "
        "the commands have an MCP server to call."
    )
    return False


def _read_canonical_command(name: str, ctx: "InstallContext") -> str:
    """Read the source content of a MissionCache command by name (without `.md`).

    PyPI mode: read from bundled package data (missioncache_install.bundled.commands).
    Local mode: read from <repo>/commands/<name>.md so maintainer edits
    immediately flow through to non-Claude tools.
    """
    if ctx.mode == "local":
        from .installers import _require_repo
        path = _require_repo(ctx) / "commands" / f"{name}.md"
        if not path.exists():
            raise FileNotFoundError(f"Local command source missing: {path}")
        return path.read_text(encoding="utf-8")
    files = resources.files("missioncache_install.bundled.commands")
    return (files / f"{name}.md").read_text(encoding="utf-8")


def _write_command_files(
    ctx: "InstallContext",
    dest_dir: Path,
    suffix: str,
    component: str,
) -> list[str]:
    """Render every canonical command into `dest_dir` with the given filename suffix.

    Then removes the files of commands dropped from CANONICAL_COMMANDS, so
    none stays behind as a slash command naming tools the server no longer has.

    Returns the list of paths actually written (omits any source whose
    `_read_canonical_command` raised FileNotFoundError - we warn but continue
    so the caller can compare len(written) vs len(CANONICAL_COMMANDS) and
    emit honest "partial install" messaging instead of a misleading success.
    """
    written: list[str] = []
    for name, content in _read_canonical_commands(ctx).items():
        out_path = dest_dir / f"missioncache-{name}{suffix}"
        out_path.write_text(_render_for_non_claude(content), encoding="utf-8")
        written.append(str(out_path))
    _prune_stale_command_files(component, (dest_dir,), suffix)
    return written


def _read_canonical_commands(ctx: "InstallContext") -> dict[str, str]:
    """Every canonical command's source by name. A missing source is warned
    about and left out, so callers can report a partial install."""
    sources: dict[str, str] = {}
    for name in CANONICAL_COMMANDS:
        try:
            sources[name] = _read_canonical_command(name, ctx)
        except FileNotFoundError as e:
            ui.warn(str(e))
    return sources


def _unlink_command_file(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as e:
        ui.warn(f"Could not remove the old command file {path}: {e}")


def _prune_stale_command_files(
    component: str,
    dest_dirs: tuple[Path, ...],
    suffix: str,
    *,
    key: str = "files",
    remove: Callable[[Path], object] = _unlink_command_file,
) -> None:
    """Delete what a previous install of `component` wrote for commands that
    are no longer in CANONICAL_COMMANDS.

    Only a recorded path (under `key` in the component's state) that sits in
    one of `dest_dirs` and carries our `missioncache-<name><suffix>` name is
    touched, so a hand-edited or stale state file cannot point the delete
    anywhere else. The comparison is by command name, never by this run's
    writes: a command whose source failed to read this time keeps its
    installed file. Names compare case-blind, since macOS and Windows file
    systems do.
    """
    recorded = state.load().get("components", {}).get(component, {}).get(key, [])
    if not isinstance(recorded, list):
        return
    current = {f"missioncache-{name}{suffix}".lower() for name in CANONICAL_COMMANDS}
    for entry in recorded:
        if not isinstance(entry, str):
            continue
        path = Path(entry)
        name = path.name.lower()
        if (
            path.parent not in dest_dirs
            or not name.startswith("missioncache-")
            or not name.endswith(suffix.lower())
            or name in current
        ):
            continue
        remove(path)


def _emit_command_install_outcome(
    *,
    tool: str,
    invocation_prefix: str,
    written: list[str],
    extra_success_clause: str | None = None,
) -> None:
    """Print a green success or yellow degraded message based on real outcome.

    Full success: every CANONICAL_COMMANDS entry was written.
    Degraded: fewer than expected wrote OR the caller passed extra_success_clause=None
    when registration was skipped (handled by caller before calling us).

    The success line lists invocations derived from `written` (not hardcoded),
    so a partial install does NOT enumerate commands the user does not have.
    """
    expected = len(CANONICAL_COMMANDS)
    invocations = ", ".join(
        f"{invocation_prefix}{Path(p).stem.removeprefix('missioncache-').removesuffix('.prompt')}"
        for p in written
    )
    if len(written) < expected:
        ui.warn(
            f"Installed {len(written)}/{expected} {tool} slash commands. "
            "Re-run with --update after fixing missing sources."
        )
        return
    msg = f"Installed {len(written)} {tool} slash commands ({invocations})"
    if extra_success_clause:
        msg = f"{msg}; {extra_success_clause}"
    ui.success(msg)


def _read_canonical_rules(ctx: "InstallContext") -> str:
    """Read rules/missioncache.md, from the clone in local mode, else bundled."""
    if ctx.mode == "local":
        from .installers import _require_repo
        return (_require_repo(ctx) / "rules" / "missioncache.md").read_text(encoding="utf-8")
    files = resources.files("missioncache_install.bundled.rules")
    return (files / "missioncache.md").read_text(encoding="utf-8")


def _render_rules_for_non_claude(content: str) -> str:
    """The rules as another tool should read them: without the plugin's
    ownership line, without the Claude-only regions (cross-session messaging
    and the lead), and with command names in the flat `/missioncache-<name>` form."""
    lines = content.splitlines(keepends=True)
    if lines and "missioncache-plugin:managed" in lines[0]:
        lines = lines[1:]
    return _render_body_for_non_claude("".join(lines)).lstrip("\n")


def _render_body_for_non_claude(content: str) -> str:
    """Steps 4, 5, 2 and 3 of ``_render_for_non_claude``, without frontmatter
    handling or the notice, so rules files can share them."""
    content = _CLAUDE_ONLY_RE.sub("", content)
    if "claude-code-only" in content:
        # An unpaired or typo'd marker fails OPEN: the non-greedy regex
        # simply does not match, and the Claude-session bash (the hijack
        # vector this strip exists for) would leak into the render
        # silently. Fail loudly at build/install time instead.
        raise ValueError(
            "unbalanced <!-- claude-code-only --> markers in command source"
        )
    content = _NON_CLAUDE_ONLY_RE.sub(lambda m: m.group(1) + "\n", content)
    if "non-claude-only" in content:
        # Fails LOUD for the same reason as above, with the damage reversed: an
        # unpaired marker leaves the block commented out, so the tool silently
        # ships a command missing the only path that works there.
        raise ValueError(
            "unbalanced <!-- non-claude-only ... --> marker in command source"
        )
    content = _MCP_PREFIX_RE.sub("mcp__missioncache__", content)
    return _MISSIONCACHE_SLASH_REF_RE.sub(r"/missioncache-\1", content)


def _render_for_non_claude(content: str) -> str:
    """Apply the non-Claude transformations to a command's source content.

    1. Strip the `argument-hint: ...` frontmatter line if present.
    2. Rewrite `mcp__plugin_missioncache_pm__` -> `mcp__missioncache__` everywhere.
    3. Rewrite `/missioncache:<name>` -> `/missioncache-<name>` so cross-references between
       commands ("Run /missioncache:save ...") point at the slash command name
       that actually exists in the target tool.
    4. Drop `<!-- claude-code-only -->` ... `<!-- /claude-code-only -->`
       regions (session-id resolution, statusline/binding steps).
    5. Reveal `<!-- non-claude-only ... -->` blocks, which carry the steps
       that replace what 4 removed.
    6. Insert the non-Claude runtime notice after the frontmatter, covering
       Claude-specific references that survive outside marked regions.

    Frontmatter is the leading `---\\n...---\\n` block. If absent, the
    substitutions still apply to the body and the notice goes on top.
    """
    head = ""
    if content.startswith("---\n"):
        end = content.find("\n---\n", 4)
        if end != -1:
            head_block = content[: end + 5]
            content = content[end + 5:]
            head = "".join(
                line for line in head_block.splitlines(keepends=True)
                if not line.lstrip().startswith("argument-hint:")
            )
    content = _render_body_for_non_claude(content)
    return head + "\n" + _NON_CLAUDE_NOTICE + content.lstrip("\n")


# ---------------------------------------------------------------------------
# OpenCode: filesystem-only install at ~/.config/opencode/commands/
# ---------------------------------------------------------------------------

def install_opencode_commands(ctx: "InstallContext") -> None:
    """Install MissionCache's slash commands as /missioncache-<name> in OpenCode."""
    ui.step("11", "OpenCode slash commands")
    if not mcp_clients._opencode_detected():
        ui.warn(
            "OpenCode CLI not found - skipping. "
            "Install OpenCode, then run: missioncache-install --opencode"
        )
        return
    if not _mcp_ready_for("opencode", ctx):
        return
    OPENCODE_COMMANDS_DIR.mkdir(parents=True, exist_ok=True)
    written = _write_command_files(ctx, OPENCODE_COMMANDS_DIR, ".md", "opencode_commands")
    rules = _install_opencode_rules(ctx)
    record: dict[str, Any] = {"files": written}
    if rules:
        record["rules"] = rules
    state.record_component("opencode_commands", record)
    _emit_command_install_outcome(
        tool="OpenCode",
        invocation_prefix="/missioncache-",
        written=written,
    )


def _install_opencode_rules(ctx: "InstallContext") -> str | None:
    """Write the non-Claude rules and list them in OpenCode's `instructions`.

    Returns the path written, or None when it could not be listed. Never fails
    the command install: the commands work without the rules.
    """
    try:
        text = _render_rules_for_non_claude(_read_canonical_rules(ctx))
    except (OSError, ValueError) as e:
        ui.warn(f"Could not render the MissionCache rules for OpenCode: {e}")
        return None
    OPENCODE_RULES_PATH.parent.mkdir(parents=True, exist_ok=True)
    fs_utils.atomic_write_text(OPENCODE_RULES_PATH, text)
    entry = str(OPENCODE_RULES_PATH)
    if not _edit_opencode_instructions(entry, add=True):
        return None
    ui.detail(f"MissionCache rules listed in OpenCode's instructions ({entry})")
    return entry


def _edit_opencode_instructions(entry: str, *, add: bool) -> bool:
    """Add or remove one entry of the `instructions` array in opencode.json.

    Every other key and every other entry stays. A file with comments is left
    alone, with the line to add or remove printed instead. True when the file
    now matches the request.
    """
    path = mcp_clients.OPENCODE_CONFIG_PATH
    if not add and not path.exists():
        return True
    try:
        data, indent, used_jsonc = _load_json_object(path)
    except json.JSONDecodeError as e:
        ui.warn(f"Cannot parse {path}: {e}. The MissionCache rules were not listed.")
        return False
    current = data.get("instructions")
    items = list(current) if isinstance(current, list) else []
    if current is not None and not isinstance(current, list):
        ui.warn(f'"instructions" in {path} is not a list. The MissionCache rules were not listed.')
        return False
    if (entry in items) == add:
        return True
    if used_jsonc:
        verb = "Add" if add else "Remove"
        ui.warn(
            f"{path} contains comments or trailing commas, so it was not edited. "
            f'{verb} this entry in its "instructions" list by hand: {json.dumps(entry)}'
        )
        return False
    if add:
        items.append(entry)
        data["instructions"] = items
    else:
        items = [i for i in items if i != entry]
        if items:
            data["instructions"] = items
        else:
            data.pop("instructions", None)
    fs_utils.write_config_text(path, json.dumps(data, indent=indent))
    return True


def uninstall_opencode_commands(ctx: "InstallContext") -> None:
    """Remove only the files this installer wrote. Other commands are left alone."""
    info = state.load().get("components", {}).get("opencode_commands", {})
    files = info.get("files", [])
    rules = info.get("rules")
    if isinstance(rules, str) and rules:
        if _edit_opencode_instructions(rules, add=False):
            Path(rules).unlink(missing_ok=True)
            ui.detail("Removed the MissionCache rules from OpenCode")
    removed = 0
    for path in files:
        p = Path(path)
        if p.exists():
            p.unlink()
            removed += 1
    ui.detail(f"Removed {removed} OpenCode command file(s)")
    state.remove_component("opencode_commands")


# ---------------------------------------------------------------------------
# VSCode: ~/.missioncache/vscode/prompts/ + chat.promptFilesLocations registration
# ---------------------------------------------------------------------------

def install_vscode_commands(ctx: "InstallContext") -> None:
    """Install MissionCache slash commands as /missioncache-<name> in VSCode Copilot Chat.

    Files go to a MissionCache-owned directory under ~/.missioncache/. The directory is
    registered in VSCode user settings via `chat.promptFilesLocations`, which
    makes the prompts available across all workspaces without any per-repo
    opt-in. Mirrors the user's existing `chat.instructionsFilesLocations`
    pattern.
    """
    ui.step("12", "VSCode slash commands")
    if sys.platform != "darwin":
        ui.warn("VSCode commands install is macOS-only in this release - skipping")
        return
    if not mcp_clients._vscode_detected():
        ui.warn(
            "VSCode not found in /Applications - skipping. "
            "Install VSCode, then run: missioncache-install --vscode"
        )
        return
    if not _mcp_ready_for("vscode", ctx):
        return

    VSCODE_PROMPTS_DIR.mkdir(parents=True, exist_ok=True)
    written = _write_command_files(ctx, VSCODE_PROMPTS_DIR, ".prompt.md", "vscode_commands")

    settings_status = _register_vscode_prompts_location()
    state.record_component(
        "vscode_commands",
        {
            "files": written,
            "settings_status": settings_status,
            "prompts_dir": str(VSCODE_PROMPTS_DIR),
        },
    )

    expected = len(CANONICAL_COMMANDS)
    if len(written) < expected or settings_status == "failed":
        # Partial install or settings registration failed - warn rather than mislead.
        problems: list[str] = []
        if len(written) < expected:
            problems.append(f"{len(written)}/{expected} prompt files written")
        if settings_status == "failed":
            problems.append(
                "chat.promptFilesLocations registration was skipped (settings.json "
                "could not be parsed); add the entry manually or fix settings.json "
                "and re-run --update"
            )
        ui.warn("VSCode slash commands install incomplete: " + "; ".join(problems))
        return
    extra = (
        f"registered {VSCODE_PROMPTS_DIR} in chat.promptFilesLocations"
        if settings_status == "registered"
        else "chat.promptFilesLocations was already registered"
    )
    _emit_command_install_outcome(
        tool="VSCode",
        invocation_prefix="/missioncache-",
        written=written,
        extra_success_clause=extra,
    )


def _register_vscode_prompts_location() -> str:
    """Idempotently add the MissionCache prompts dir to chat.promptFilesLocations.

    Preserves all other top-level keys (chat.instructionsFilesLocations,
    user theme, etc.) and the file's existing indent style.

    Return values distinguish three outcomes the caller must surface
    differently to the user:

    - ``"registered"``: the file was modified to add the MissionCache entry.
    - ``"already-present"``: the entry was already correct; no write needed.
    - ``"failed"``: the file could not be parsed (JSONC comments, syntax
      error). The MissionCache entry was NOT added; the user must intervene.
    """
    location_key = str(VSCODE_PROMPTS_DIR)

    if not VSCODE_USER_SETTINGS_PATH.exists():
        VSCODE_USER_SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
        fs_utils.write_config_text(VSCODE_USER_SETTINGS_PATH, "{}\n")

    try:
        data, indent, used_jsonc = _load_json_object(VSCODE_USER_SETTINGS_PATH)
    except json.JSONDecodeError as e:
        # VSCode settings.json is JSONC by convention but truly malformed
        # input still raises. Fail loud rather than overwrite.
        ui.warn(
            f"Cannot parse {VSCODE_USER_SETTINGS_PATH}: {e}. "
            "chat.promptFilesLocations registration skipped - add the entry "
            f"manually: {{\"chat.promptFilesLocations\": {{\"{location_key}\": true}}}}"
        )
        return "failed"

    locations = data.get("chat.promptFilesLocations")
    if isinstance(locations, dict) and locations.get(location_key) is True:
        ui.detail(
            f"chat.promptFilesLocations already registered for {VSCODE_PROMPTS_DIR}"
        )
        return "already-present"

    if used_jsonc:
        # settings.json with comments is the common case for VSCode users.
        # Refuse to write rather than strip their formatting.
        ui.warn(
            f"{VSCODE_USER_SETTINGS_PATH} contains comments or trailing commas. "
            "Auto-merge would strip them. Add this entry manually: "
            f'"chat.promptFilesLocations": {{"{location_key}": true}}'
        )
        return "failed"

    if not isinstance(locations, dict):
        locations = {}
        data["chat.promptFilesLocations"] = locations
    locations[location_key] = True
    fs_utils.write_config_text(VSCODE_USER_SETTINGS_PATH, json.dumps(data, indent=indent))
    ui.detail(f"Registered {VSCODE_PROMPTS_DIR} in chat.promptFilesLocations")
    return "registered"


def uninstall_vscode_commands(ctx: "InstallContext") -> None:
    """Reverse install: delete prompt files, remove settings entry, prune dir."""
    info = state.load().get("components", {}).get("vscode_commands", {})
    files = info.get("files", [])
    removed = 0
    for path in files:
        p = Path(path)
        if p.exists():
            p.unlink()
            removed += 1

    location_key = info.get("prompts_dir", str(VSCODE_PROMPTS_DIR))
    if VSCODE_USER_SETTINGS_PATH.exists():
        try:
            data, indent, used_jsonc = _load_json_object(VSCODE_USER_SETTINGS_PATH)
            locations = data.get("chat.promptFilesLocations")
            if isinstance(locations, dict) and location_key in locations:
                if used_jsonc:
                    ui.warn(
                        f"{VSCODE_USER_SETTINGS_PATH} contains comments or "
                        "trailing commas. Auto-edit would strip them. Remove "
                        f'"{location_key}" from "chat.promptFilesLocations" '
                        "manually."
                    )
                else:
                    locations.pop(location_key, None)
                    fs_utils.write_config_text(
                        VSCODE_USER_SETTINGS_PATH, json.dumps(data, indent=indent)
                    )
                    ui.detail("Removed MissionCache entry from chat.promptFilesLocations")
        except json.JSONDecodeError as e:
            ui.warn(
                f"Cannot parse {VSCODE_USER_SETTINGS_PATH}: {e}. "
                "chat.promptFilesLocations entry not removed - delete manually."
            )

    _rmdir_if_empty(VSCODE_PROMPTS_DIR)

    ui.detail(f"Removed {removed} VSCode prompt file(s)")
    state.remove_component("vscode_commands")


# ---------------------------------------------------------------------------
# Codex: full plugin marketplace under ~/.missioncache/codex-marketplace/
# ---------------------------------------------------------------------------

def install_codex_commands(ctx: "InstallContext") -> None:
    """Install MissionCache slash commands as a Codex plugin via local marketplace.

    Codex doesn't accept loose markdown commands - they have to be packaged as
    a plugin. We build a real plugin under ~/.missioncache/codex-marketplace/, register
    it via `codex plugin marketplace add`, and activate it by writing the
    `[plugins."missioncache@missioncache"]` stanza into ~/.codex/config.toml.
    """
    ui.step("13", "Codex slash commands")
    if not shutil.which("codex"):
        ui.warn(
            "Codex CLI not found - skipping. "
            "Install Codex, then run: missioncache-install --codex"
        )
        return

    if not _mcp_ready_for("codex", ctx):
        return

    expected = len(CANONICAL_COMMANDS)
    command_count = _build_codex_marketplace(ctx)
    if command_count == 0:
        # Raise rather than warn-and-return: install_components only counts
        # a component as failed when its installer raises, and a silent
        # return here rendered a green checkmark for a component that never
        # installed (observed live 2026-07-16).
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "codex-commands"], 1, "",
            "no Codex command sources found - nothing written",
        )

    if not _register_codex_marketplace():
        # Do NOT activate the plugin or record state - it would point at a
        # marketplace Codex doesn't know about and `--update` / `--uninstall`
        # would operate on a fiction. Raising makes the component land in
        # the failed list so the summary stays honest.
        raise subprocess_utils.CommandFailed(
            ["codex", "plugin", "marketplace", "add", str(CODEX_MARKETPLACE_DIR)],
            1, "",
            "marketplace registration failed (details warned above); "
            "re-run with --update once resolved",
        )

    _install_codex_plugin()
    state.record_component(
        "codex_commands",
        {
            "marketplace_dir": str(CODEX_MARKETPLACE_DIR),
            "command_count": command_count,
        },
    )

    if command_count < expected:
        ui.warn(
            f"Installed Codex MissionCache plugin ({command_count}/{expected} commands). "
            "Restart Codex; some sources were missing - re-run --update after "
            "fixing them."
        )
        return
    listed = ", ".join(f"$missioncache:{name}" for name in CANONICAL_COMMANDS)
    ui.success(
        f"Installed Codex MissionCache plugin ({command_count} skills). "
        f"Restart Codex to load {listed}."
    )


def _build_codex_marketplace(ctx: "InstallContext") -> int:
    """Generate the on-disk Codex local marketplace + MissionCache plugin tree.

    Layout:
      <root>/.agents/plugins/marketplace.json   - registry pointing at MissionCache
      <root>/plugins/missioncache/.codex-plugin/plugin.json   - plugin manifest
      <root>/plugins/missioncache/skills/<name>/SKILL.md  - native skills

    Commands ship as NATIVE SKILLS, not commands/*.md. Codex has no plugin
    slash commands (hardcoded enum); it migrates plugin commands/*.md into
    skills at install time, but only files under MAX_MIGRATED_COMMAND_SKILL_BYTES
    = 4,000 bytes (codex-rs/plugin-materialization/src/command_migration/plugin.rs
    in 0.179.0), which covered exactly 1 of our commands (done). Native skills
    under skills/ have no content cap (name capped at 64 chars). Codex puts
    the plugin name in front of a plugin skill's name, so skill `load` is
    `$missioncache:load`, the same name as `/missioncache:load` in Claude Code.
    A typed `$name` selects a skill only on that full name. No commands/ dir
    is written - it would make Codex migrate `done` into a SECOND, duplicate
    skill.

    Returns the count of skills written.
    """
    plugin_dir = CODEX_MARKETPLACE_DIR / "plugins" / "missioncache"
    skills_dir = plugin_dir / "skills"
    codex_plugin_dir = plugin_dir / ".codex-plugin"
    registry_path = CODEX_MARKETPLACE_DIR / ".agents" / "plugins" / "marketplace.json"

    # Drop the pre-1.3.0 commands/ tree: stale copies would be re-migrated by
    # Codex into a duplicate `done` skill alongside the native one.
    shutil.rmtree(plugin_dir / "commands", ignore_errors=True)

    skills_dir.mkdir(parents=True, exist_ok=True)
    codex_plugin_dir.mkdir(parents=True, exist_ok=True)
    registry_path.parent.mkdir(parents=True, exist_ok=True)

    plugin_manifest = {
        "name": "missioncache",
        "version": CODEX_PLUGIN_VERSION,
        "description": "MissionCache project management slash commands for Codex",
        "author": {"name": "Tomer Brami"},
        "homepage": "https://github.com/missioncache/missioncache",
        "license": "MIT",
        "keywords": ["missioncache", "project-management", "task-tracking", "productivity"],
        "interface": {
            "displayName": "MissionCache",
            "shortDescription": "Project management with time tracking",
            "longDescription": (
                "MissionCache's project workflows inside Codex, as skills. Provides "
                + ", ".join(f"$missioncache:{name}" for name in CANONICAL_COMMANDS)
                + " for managing MissionCache projects. Requires the MissionCache MCP server "
                "to be registered separately via `codex mcp add missioncache -- mcp-missioncache`."
            ),
            "developerName": "Tomer Brami",
            "category": "Productivity",
            "capabilities": ["Read", "Write"],
        },
    }
    (codex_plugin_dir / "plugin.json").write_text(
        json.dumps(plugin_manifest, indent=2) + "\n"
    , encoding="utf-8")

    marketplace = {
        "name": "missioncache",
        "interface": {"displayName": "MissionCache"},
        "plugins": [
            {
                "name": "missioncache",
                "source": {"source": "local", "path": "./plugins/missioncache"},
                # No "authentication" key: codex 0.144.1 rejects the manifest
                # outright on the old "OFF" value (unknown variant, expected
                # ON_INSTALL or ON_USE) and omitting it means no auth, which
                # is what we want. Verified live 2026-07-16.
                "policy": {"installation": "AVAILABLE"},
                "category": "Productivity",
            }
        ],
    }
    registry_path.write_text(json.dumps(marketplace, indent=2) + "\n", encoding="utf-8")

    written_names: set[str] = set()
    for name, content in _read_canonical_commands(ctx).items():
        skill_dir = skills_dir / name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            _render_codex_skill(name, content), encoding="utf-8"
        )
        written_names.add(name)
    _remove_stale_codex_skills(skills_dir, written_names)
    ui.detail(f"Built Codex marketplace at {CODEX_MARKETPLACE_DIR} ({len(written_names)} skills)")
    return len(written_names)


def _remove_stale_codex_skills(skills_dir: Path, written: set[str]) -> None:
    """Drop the skills an earlier run of this installer left behind.

    That is a folder under the old `missioncache-<name>` name, once its
    `<name>` replacement was written in this run, and a folder rendered for a
    command no longer in CANONICAL_COMMANDS (its SKILL.md carries the
    generated-by line). Only the SKILL.md goes: a file a user added keeps
    the folder. A folder this installer did not make, and anything reached
    through a symlink, stays.
    """
    if skills_dir.is_symlink():
        return
    for folder in skills_dir.iterdir():
        if not folder.is_dir() or folder.is_symlink() or folder.name in CANONICAL_COMMANDS:
            continue
        if folder.name.startswith("missioncache-"):
            replacement = folder.name.removeprefix("missioncache-")
            stale = replacement not in CANONICAL_COMMANDS or replacement in written
        else:
            stale = _has_install_marker(folder)
        if stale and _remove_skill_dir(folder):
            ui.detail(f"Removed the old Codex skill {folder.name}")


# Frontmatter description extractor for skill generation. The canonical
# command files carry `description: "..."` in their YAML frontmatter.
_COMMAND_DESCRIPTION_RE = re.compile(
    r'^description:\s*"?([^"\n]+?)"?\s*$', re.MULTILINE
)
# Leading YAML frontmatter block (--- ... ---) of a command source.
_FRONTMATTER_RE = re.compile(r"\A---\n.*?\n---\n", re.DOTALL)


def _skill_description_and_body(name: str, content: str) -> tuple[str, str]:
    """The command's one-line description, and its non-Claude render with the
    source frontmatter stripped, for a skill to wrap in its own frontmatter."""
    match = _COMMAND_DESCRIPTION_RE.search(content)
    description = match.group(1).strip() if match else f"MissionCache {name} workflow"
    body = _FRONTMATTER_RE.sub("", _render_for_non_claude(content), count=1)
    return description, body


def _render_codex_skill(name: str, content: str) -> str:
    """Render one canonical command as a Codex native skill document.

    The skill is named `<name>`, which Codex shows as `$missioncache:<name>`,
    and its description keeps the command's one-liner as the trigger text.
    References to other commands take that form too.
    """
    description, body = _skill_description_and_body(name, content)
    frontmatter = (
        "---\n"
        f"name: {name}\n"
        f"description: >-\n  {description}.\n"
        f"  Use when the user invokes $missioncache:{name} or asks for this "
        "MissionCache workflow by name.\n"
        "metadata:\n"
        f"{_GENERATED_SKILL_MARKER}\n"
        "---\n\n"
    )
    return frontmatter + _CODEX_COMMAND_REF_RE.sub(r"$missioncache:\1", body)


# A rendered reference to a command (`/missioncache-save`), as Codex names the skill.
_CODEX_COMMAND_REF_RE = re.compile(
    r"/missioncache-(" + "|".join(sorted(CANONICAL_COMMANDS, key=len, reverse=True)) + r")\b(?!-)"
)


def _render_grok_build_skill(name: str, content: str) -> str:
    """Render one canonical command as a Grok Build skill.

    `disable-model-invocation` keeps it a slash command (/missioncache-<name>)
    that runs only when the user types it, like the command it comes from.
    Tool names lose the `mcp__` prefix: Grok Build names MCP tools
    `<server>__<tool>`.
    """
    description, body = _skill_description_and_body(name, content)
    frontmatter = (
        "---\n"
        f"name: missioncache-{name}\n"
        f"description: >-\n  {description}.\n"
        "disable-model-invocation: true\n"
        "metadata:\n"
        f"{_GENERATED_SKILL_MARKER}\n"
        "---\n\n"
    )
    return frontmatter + _GROK_BUILD_TOOL_PREFIX_RE.sub("missioncache__", body)


_GROK_BUILD_TOOL_PREFIX_RE = re.compile(r"\bmcp__missioncache__")


def _register_codex_marketplace() -> bool:
    """Run `codex plugin marketplace add <path>` for the MissionCache local marketplace.

    Returns True when the marketplace is registered (or was already
    registered), False on any other failure. The caller MUST gate downstream
    config writes and state recording on this return value: a marketplace
    that is not known to Codex cannot serve commands, so emitting an
    `[plugins."missioncache@missioncache"]` stanza pointing at it produces a broken setup.

    Idempotency uses an anchored phrase regex (see `_CODEX_ALREADY_REGISTERED_RE`)
    rather than the bare substrings "already" / "exists" - those swallow real
    failures like "marketplace exists at this path with different content"
    or "already in use by another marketplace".
    """
    try:
        subprocess_utils.run(
            ["codex", "plugin", "marketplace", "add", str(CODEX_MARKETPLACE_DIR)]
        )
        ui.detail("Registered marketplace via codex plugin marketplace add")
        return True
    except subprocess_utils.CommandFailed as e:
        combined = (e.stderr or "") + (e.stdout or "")
        if _CODEX_ALREADY_REGISTERED_RE.search(combined) and not _CODEX_OTHER_SOURCE_RE.search(combined):
            ui.detail("Codex marketplace already registered")
            return True
        ui.warn(
            f"codex plugin marketplace add failed: "
            f"{e.stderr.strip() or e.stdout.strip() or 'unknown error'}"
        )
        if _CODEX_OTHER_SOURCE_RE.search(combined):
            ui.warn(
                "Codex already has a marketplace named `missioncache` from another place. "
                "`codex plugin marketplace remove missioncache` removes that one. "
                "Then run the install again."
            )
        return False


def _install_codex_plugin() -> None:
    """Activate the plugin via `codex plugin add missioncache@missioncache`.

    This is the canonical activation flow: it copies the plugin into Codex's
    cache (~/.codex/plugins/cache/) and writes the config stanza with
    `enabled = true` itself. The previous approach - hand-appending a bare
    `[plugins."missioncache@missioncache"]` header to config.toml - never
    populated the plugin cache, so Codex listed the plugin "not installed"
    and the commands never loaded (verified live on codex 0.144.1,
    2026-07-16).

    Codex 0.179.0 replaces the cached copy in place on a re-add and exits 0,
    so the remove + re-add below only runs on older versions that refuse.

    Raises CommandFailed on real failure so the component lands in the
    installer's failed list. An already-installed plugin is REFRESHED
    (remove + re-add): Codex caches the plugin by version under
    ~/.codex/plugins/cache/, so treating "already installed" as done would
    leave stale command content active after an --update while the installer
    reports success.
    """
    try:
        subprocess_utils.run(
            ["codex", "plugin", "add", "missioncache@missioncache"]
        )
        ui.detail("Installed plugin via codex plugin add missioncache@missioncache")
    except subprocess_utils.CommandFailed as e:
        combined = (e.stderr or "") + (e.stdout or "")
        if not _CODEX_PLUGIN_ALREADY_RE.search(combined):
            raise
        subprocess_utils.run(
            ["codex", "plugin", "remove", "missioncache@missioncache"]
        )
        subprocess_utils.run(
            ["codex", "plugin", "add", "missioncache@missioncache"]
        )
        ui.detail("Refreshed installed plugin (remove + re-add) so the cached commands match this build")


def uninstall_codex_commands(ctx: "InstallContext") -> bool:
    """Reverse install: plugin remove, marketplace remove, legacy stanza strip, tree delete.
    False when Codex could not remove them, and then nothing else is removed."""
    if shutil.which("codex"):
        # New-style installs: codex plugin add wrote the config stanza and
        # the plugin cache copy; codex plugin remove reverses both.
        removed = [
            _codex_remove(["codex", "plugin", "remove", "missioncache@missioncache"], "plugin"),
            _codex_remove(["codex", "plugin", "marketplace", "remove", "missioncache"], "marketplace"),
        ]
        if not all(removed):
            # Deleting the tree now would leave Codex pointing at a folder
            # that is gone, and dropping the state would stop a later run
            # from trying again.
            ui.warn(
                "The Codex commands were not uninstalled, and nothing else of them was "
                "removed. Fix the error above and run the uninstall again, or first run "
                "`codex plugin remove missioncache@missioncache` and "
                "`codex plugin marketplace remove missioncache` yourself."
            )
            return False

    if CODEX_CONFIG_TOML.exists():
        text = CODEX_CONFIG_TOML.read_text(encoding="utf-8")
        new_text = _strip_codex_plugin_stanza(text)
        if new_text != text:
            fs_utils.write_config_text(CODEX_CONFIG_TOML, new_text)
            ui.detail('Removed [plugins."missioncache@missioncache"] from config.toml')

    if CODEX_MARKETPLACE_DIR.exists():
        shutil.rmtree(CODEX_MARKETPLACE_DIR)
        ui.detail(f"Deleted {CODEX_MARKETPLACE_DIR}")

    state.remove_component("codex_commands")
    return True


def _codex_remove(cmd: list[str], what: str) -> bool:
    """Run one `codex ... remove`. True when the plugin or marketplace is
    gone afterwards, which includes one that was not there."""
    try:
        subprocess_utils.run(cmd)
    except subprocess_utils.CommandFailed as e:
        combined = (e.stderr or "") + (e.stdout or "")
        # -1 is a codex binary that could not be run. Its "No such file or
        # directory" says nothing about the plugin.
        if e.returncode != -1 and _CODEX_ABSENT_RE.search(combined):
            ui.detail(f"Codex {what} already absent")
            return True
        ui.warn(
            f"{' '.join(cmd[:-1])} failed: "
            f"{e.stderr.strip() or e.stdout.strip() or 'unknown error'}"
        )
        return False
    ui.detail(f"Removed missioncache {what} from Codex")
    return True


def _strip_codex_plugin_stanza(text: str) -> str:
    """Remove the `[plugins."missioncache@missioncache"]` section (and its subsections) from TOML.

    A TOML section runs from its `[header]` line up to the next `[section]`
    line or end-of-file. The naive "any header ends the skip" rule is wrong
    because subsections of MissionCache (e.g. `[plugins."missioncache@missioncache".overrides]`)
    look like fresh sections to a substring-only check and would leak past
    the strip. We treat subsections of `plugins."missioncache@missioncache"` as part of
    MissionCache's own stanza tree and only end skip mode on a header that does
    NOT belong to MissionCache.

    Limitations (acceptable since MissionCache only writes the bare header today):
    - The stripper is line-based, not TOML-aware. A `[header]` literal that
      appears inside a multi-line string value would prematurely end skip.
    - Array-of-tables form `[[plugins."missioncache@missioncache"]]` is not recognized.
      MissionCache never emits that form; if a user hand-edits to it, the stanza
      will not be stripped on uninstall and they'll need to delete it
      manually. Documented rather than handled because adding tomllib here
      to cover a hypothetical hand-edit is over-engineering today.

    Only MissionCache's own stanza lines are dropped; the rest of the file is
    left byte-for-byte intact. Since install adds exactly one blank line before
    the stanza, removing it leaves no runaway blank-line growth across
    install/uninstall cycles - so no global blank-line collapse is applied
    (that would corrupt blank lines inside unrelated multi-line string values).
    """
    target = '[plugins."missioncache@missioncache"]'
    subsection_prefix = '[plugins."missioncache@missioncache".'
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    skip = False
    for line in lines:
        stripped = line.strip()
        if not skip and stripped == target:
            skip = True
            continue
        if skip:
            if stripped.startswith("[") and stripped.endswith("]"):
                if stripped.startswith(subsection_prefix):
                    # Subsection of MissionCache. Stay in skip mode and drop it
                    # along with the rest of MissionCache's stanza tree.
                    continue
                # Sibling section - end skip and keep this line.
                skip = False
                out.append(line)
                continue
            continue
        out.append(line)
    return "".join(out)


# ---------------------------------------------------------------------------
# Grok Build: skills in ~/.cursor/skills
# ---------------------------------------------------------------------------

def install_grok_build_commands(ctx: "InstallContext") -> None:
    """Install MissionCache's commands as /missioncache-<name> skills in Grok Build."""
    ui.step("15", "Grok Build slash commands")
    if not mcp_clients._grok_build_detected():
        ui.warn(
            "Grok Build not found - skipping. "
            "Install Grok Build, then run: missioncache-install --grok-build"
        )
        return
    if not _mcp_ready_for("grok_build", ctx):
        return
    skills = {
        name: _render_grok_build_skill(name, content)
        for name, content in _read_canonical_commands(ctx).items()
    }
    if not skills:
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "grok-build-commands"], 1, "",
            "No MissionCache command sources were found, so no skill was written.",
        )
    previous = _recorded_grok_build_skills()
    written: list[str] = []
    try:
        for name, text in skills.items():
            skill_dir = GROK_BUILD_SKILLS_DIR / f"missioncache-{name}"
            if not _is_our_skill_dir(skill_dir, previous):
                ui.warn(
                    f"{skill_dir} was not made by MissionCache, so it was left alone. "
                    "Move it away, then run: missioncache-install --update"
                )
                continue
            skill_dir.mkdir(parents=True, exist_ok=True)
            # Recorded before the write, so a failed write is still ours to clean up.
            written.append(str(skill_dir))
            fs_utils.atomic_write_text(skill_dir / "SKILL.md", text)
    except OSError as e:
        _record_grok_build_skills(previous, written)
        raise subprocess_utils.CommandFailed(
            ["missioncache-install", "grok-build-commands"], 1, "",
            f"Could not write the Grok Build skills in {GROK_BUILD_SKILLS_DIR}: {e}",
        ) from e
    _prune_stale_command_files(
        "grok_build_commands", (GROK_BUILD_SKILLS_DIR,), "",
        key="skills", remove=_remove_skill_dir,
    )
    _record_grok_build_skills(previous, written)
    _emit_command_install_outcome(
        tool="Grok Build",
        invocation_prefix="/missioncache-",
        written=[Path(p).name for p in written],
    )


def _recorded_grok_build_skills() -> list[str]:
    """The skill folders state says we wrote, keeping only paths that are
    ours by location and name, so a hand-edited state file cannot point a
    write or a delete anywhere else."""
    info = state.load().get("components", {}).get("grok_build_commands", {})
    recorded = info.get("skills", []) if isinstance(info, dict) else []
    if not isinstance(recorded, list):
        return []
    return [
        entry for entry in recorded
        if isinstance(entry, str)
        and Path(entry).parent == GROK_BUILD_SKILLS_DIR
        and Path(entry).name.startswith("missioncache-")
    ]


def _record_grok_build_skills(previous: list[str], written: list[str]) -> None:
    """Record this run's skills plus every earlier one still on disk: one
    whose source failed to read or whose removal failed stays ours."""
    kept = {p for p in previous if Path(p).is_dir()}
    state.record_component("grok_build_commands", {"skills": sorted(kept | set(written))})


def _is_our_skill_dir(skill_dir: Path, recorded: list[str]) -> bool:
    """True when the folder is free, or one this installer wrote. A symlink
    never is: writing through it would change a file somewhere else."""
    if skill_dir.is_symlink():
        return False
    return not skill_dir.exists() or str(skill_dir) in recorded or _has_install_marker(skill_dir)


def _has_install_marker(skill_dir: Path) -> bool:
    """True when the folder's SKILL.md carries the line this installer writes."""
    try:
        return _GENERATED_SKILL_MARKER in (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False


def _remove_skill_dir(path: Path) -> bool:
    """Delete our SKILL.md and its folder. A folder the user added files to
    keeps them. True when the skill is gone."""
    if path.is_symlink():
        ui.warn(f"{path} is a link, not a MissionCache skill, so it was left alone")
        return False
    try:
        (path / "SKILL.md").unlink(missing_ok=True)
    except OSError as e:
        ui.warn(f"Could not remove {path}: {e}")
        return False
    return _rmdir_if_empty(path)


def _rmdir_if_empty(path: Path) -> bool:
    """Remove a folder we created. One the user added files to stays, and
    says so. False only on a real failure (permissions, a busy folder)."""
    try:
        path.rmdir()
    except FileNotFoundError:
        pass
    except OSError as e:
        # Only "directory not empty" is acceptable here. Other errnos
        # (EACCES, EBUSY, EPERM) are real failures the user needs to see.
        if e.errno == errno.ENOTEMPTY:
            ui.detail(f"{path} not removed (still contains user files)")
        else:
            ui.warn(f"Could not remove {path}: {e}")
            return False
    return True


def uninstall_grok_build_commands(ctx: "InstallContext") -> None:
    """Remove only the skills this installer wrote. Other skills are left alone.

    A skill that could not be removed stays recorded, so the next uninstall
    tries it again instead of refusing a component it thinks is gone.
    """
    recorded = _recorded_grok_build_skills()
    left = [p for p in recorded if Path(p).exists() and not _remove_skill_dir(Path(p))]
    if left:
        state.record_component("grok_build_commands", {"skills": left})
        ui.warn(
            f"Removed {len(recorded) - len(left)} of {len(recorded)} Grok Build skills. "
            f"{len(left)} could not be removed, see above, then run the uninstall again."
        )
        return
    ui.detail(f"Removed {len(recorded)} Grok Build skill(s)")
    state.remove_component("grok_build_commands")
