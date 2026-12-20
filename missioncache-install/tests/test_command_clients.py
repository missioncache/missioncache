"""Tests for missioncache_install.command_clients - per-tool slash command installers.

Coverage:
- Render transformations (filename prefix, frontmatter strip, MCP rewrite)
- OpenCode/VSCode/Codex install + uninstall round-trips
- Idempotency (re-installing doesn't double-write or change unrelated state)
- Tool-not-detected -> warn-and-skip
- chat.promptFilesLocations merge preserves user keys + indent style
- Codex marketplace.json + plugin.json + config.toml stanza writes correctly
- Uninstall removes only what install wrote (other commands/keys preserved)

Bundled package access via `resources.files("missioncache_install.bundled.commands")`
is mocked with a `_FakeTraversable` because the bundled/ tree exists only in
built wheels, not the editable dev install.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from missioncache_install import command_clients, installers, mcp_clients, state


# ---------------------------------------------------------------------------
# Test scaffolding
# ---------------------------------------------------------------------------

def _make_ctx(
    *, mcp_ready: tuple[str, ...] = ("codex", "opencode", "vscode")
) -> installers.InstallContext:
    """Minimal ctx for installers that read only `mode` (PyPI path).

    Defaults to the first three MCP tools marked as ready in this run, since most
    tests exercise the post-MCP-success path. Tests that exercise the gate
    (parent failed / parent did not run) should pass `mcp_ready=()` or a
    narrower tuple.
    """
    return installers.InstallContext(
        mode="pypi",
        repo_root=None,
        skip_service=True,
        port=8787,
        assume_yes=True,
        mcp_success={tool: True for tool in mcp_ready},
    )


def _proc(stdout: str = "", stderr: str = "", returncode: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        args=["fake"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


class _FakeTraversable:
    """Minimal stand-in for importlib.resources.files traversable.

    Supports `/ name` to descend, `.read_text()` to read a file, and
    `.is_file()` for sanity. Backed by a real filesystem path under tmp.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    def __truediv__(self, other: str) -> "_FakeTraversable":
        return _FakeTraversable(self._path / other)

    def read_text(self, encoding: str | None = None) -> str:
        return self._path.read_text(encoding=encoding)

    def is_file(self) -> bool:
        return self._path.is_file()


@pytest.fixture
def fake_bundled_commands(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """Stand up a fake bundled/commands/ tree with one minimal command per name.

    Tests that need real command content can write into the returned path
    before invoking install_*. Default content is a minimal valid command
    file with frontmatter + an mcp__plugin_missioncache_pm__* reference so the
    transformations have something to chew on.
    """
    bundle_root = tmp_path / "bundle"
    bundle_root.mkdir()
    for name in command_clients.CANONICAL_COMMANDS:
        (bundle_root / f"{name}.md").write_text(
            f"---\n"
            f'description: "test command {name}"\n'
            f'argument-hint: "[arg]"\n'
            f"---\n"
            f"\n"
            f"# /{name}\n"
            f"\n"
            f"Body for {name}. Calls `mcp__plugin_missioncache_pm__list_active_tasks`.\n"
        )
    monkeypatch.setattr(
        command_clients.resources, "files",
        lambda pkg: _FakeTraversable(bundle_root) if pkg == "missioncache_install.bundled.commands" else _FakeTraversable(tmp_path / "_no_such_pkg"),
    )
    return bundle_root


def _set_opencode_detected(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    monkeypatch.setattr(mcp_clients, "_opencode_detected", lambda: present)


def _set_vscode_detected(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    monkeypatch.setattr(mcp_clients, "_vscode_detected", lambda: present)


def _set_codex_present(monkeypatch: pytest.MonkeyPatch, present: bool) -> None:
    monkeypatch.setattr(
        command_clients.shutil, "which",
        lambda binary: "/usr/local/bin/codex" if (present and binary == "codex") else None,
    )


# ---------------------------------------------------------------------------
# _render_for_non_claude: transformations
# ---------------------------------------------------------------------------

def test_render_strips_argument_hint_from_frontmatter() -> None:
    src = (
        "---\n"
        'description: "x"\n'
        'argument-hint: "[name]"\n'
        "---\n"
        "\n"
        "Body.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "argument-hint:" not in rendered
    assert 'description: "x"' in rendered
    assert "Body." in rendered


def test_render_substitutes_mcp_prefix_everywhere() -> None:
    src = (
        "---\n"
        'description: "x"\n'
        "---\n"
        "Call `mcp__plugin_missioncache_pm__list_active_tasks(repo_path='.')`.\n"
        "Also `mcp__plugin_missioncache_pm__get_task` and a stray reference.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "mcp__plugin_missioncache_pm__" not in rendered
    assert rendered.count("mcp__missioncache__list_active_tasks") == 1
    assert rendered.count("mcp__missioncache__get_task") == 1


def test_render_handles_file_without_frontmatter() -> None:
    src = "Plain markdown.\n`mcp__plugin_missioncache_pm__foo`\n"
    rendered = command_clients._render_for_non_claude(src)
    assert "Plain markdown.\n`mcp__missioncache__foo`\n" in rendered
    assert rendered.index("Runtime note") < rendered.index("Plain markdown"), (
        "notice must precede the body when there is no frontmatter"
    )


def test_render_preserves_other_frontmatter_keys() -> None:
    """description, agent, model, etc. must survive the transformation."""
    src = (
        "---\n"
        'description: "x"\n'
        'agent: build\n'
        'model: anthropic/claude-3-5-sonnet-20241022\n'
        'argument-hint: "[name]"\n'
        "---\n"
        "Body.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert 'description: "x"' in rendered
    assert "agent: build" in rendered
    assert "model: anthropic/claude-3-5-sonnet-20241022" in rendered
    assert "argument-hint:" not in rendered


def test_render_strips_claude_only_regions() -> None:
    """Marked regions (session-id resolution, statusline binding) must be
    dropped whole. Left in place, their transcript-mtime fallback resolves a
    LIVE Claude session and writes its binding - a Codex run hijacked a real
    session's project binding this way (2026-07-16)."""
    src = (
        "---\n"
        'description: "x"\n'
        "---\n"
        "Keep this intro.\n"
        "\n"
        "<!-- claude-code-only -->\n"
        "```bash\n"
        'SESSION_ID="$CLAUDE_CODE_SESSION_ID"\n'
        "```\n"
        "Capture the printed SESSION_ID.\n"
        "<!-- /claude-code-only -->\n"
        "\n"
        "Keep this tail.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "CLAUDE_CODE_SESSION_ID" not in rendered.replace(
        command_clients._NON_CLAUDE_NOTICE, ""
    ), "executable resolver bash must not survive the render"
    assert "Capture the printed SESSION_ID" not in rendered
    assert "claude-code-only" not in rendered, "markers themselves must be stripped"
    assert "Keep this intro." in rendered
    assert "Keep this tail." in rendered


REPO_COMMANDS_DIR = Path(__file__).resolve().parents[2] / "commands"

# Session machinery that must never reach a non-Claude tool. The runtime notice
# names all of these on purpose (it tells the model to skip them), so it is
# removed before the scan or every command would look like it leaks.
_CLAUDE_MACHINERY = (
    "CLAUDE_CODE_SESSION_ID",
    "hooks-state.db",
    "shared-seen",
    ".claude/projects",
)


@pytest.mark.skipif(
    not REPO_COMMANDS_DIR.is_dir(), reason="repo command sources not available"
)
@pytest.mark.parametrize("name", ["fork", "rename", "brief", "load", "save"])
def test_real_command_source_renders_without_claude_machinery(name: str) -> None:
    """Renders the REAL command file, not a fixture.

    fork and rename were absent from CANONICAL_COMMANDS until 2026-08-19, so
    neither carried a single marker. Adding the names alone would have shipped
    commands telling Codex to resolve a Claude session id and write
    ~/.claude/hooks/state/. This is the guard that fails when a command joins
    the tuple without being marked up.
    """
    src = (REPO_COMMANDS_DIR / f"{name}.md").read_text(encoding="utf-8")
    body = command_clients._render_for_non_claude(src).replace(
        command_clients._NON_CLAUDE_NOTICE, ""
    )
    leaked = [token for token in _CLAUDE_MACHINERY if token in body]
    assert not leaked, f"{name}.md leaks {leaked} into the non-Claude render"


@pytest.mark.skipif(
    not REPO_COMMANDS_DIR.is_dir(), reason="repo command sources not available"
)
def test_every_command_is_either_shipped_or_claude_only() -> None:
    """Each file in commands/ is a decision: it ships to the other tools, or it
    is Claude Code only, like the lead commands, which need session titles,
    messaging and a loop. A new command that is neither fails here until someone
    decides, and so does a file left behind by a rename."""
    claude_only = set(command_clients.CLAUDE_ONLY_COMMANDS)
    on_disk = {p.stem for p in REPO_COMMANDS_DIR.glob("*.md")}
    assert on_disk == set(command_clients.CANONICAL_COMMANDS) | claude_only
    assert not claude_only & set(command_clients.CANONICAL_COMMANDS)


@pytest.mark.skipif(
    not REPO_COMMANDS_DIR.is_dir(), reason="repo command sources not available"
)
def test_real_rename_render_keeps_a_working_resolution_path() -> None:
    """Stripping rename's Claude path must not leave it unable to identify the
    project. The other tools have no session binding, so the render has to ask
    the user instead - and rename by name needs project_name, not task_id."""
    src = (REPO_COMMANDS_DIR / "rename.md").read_text(encoding="utf-8")
    rendered = command_clients._render_for_non_claude(src)
    assert "list_active_tasks" in rendered, "no way to offer the user a choice"
    assert "project_name=" in rendered, "rename by name needs project_name"


def test_render_reveals_non_claude_only_block() -> None:
    """The body of a non-claude-only block sits INSIDE the HTML comment, because
    Claude ships these command files unrendered: a marker PAIR would leave the
    body visible there. Only this render uncomments it."""
    src = (
        "Shared intro.\n"
        "\n"
        "<!-- non-claude-only\n"
        "Ask the user which project to rename.\n"
        "Never guess.\n"
        "-->\n"
        "\n"
        "Shared tail.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "Ask the user which project to rename." in rendered
    assert "Never guess." in rendered
    assert "non-claude-only" not in rendered, "marker itself must not survive"
    assert "-->" not in rendered
    assert "Shared intro." in rendered and "Shared tail." in rendered


def test_render_rewrites_inside_revealed_non_claude_block() -> None:
    """The reveal runs BEFORE the prefix and cross-reference rewrites, so a
    revealed block gets the same treatment as the rest of the file. Reversed,
    the block would ship pointing at Claude-only tool and command names."""
    src = (
        "<!-- non-claude-only\n"
        "Call `mcp__plugin_missioncache_pm__list_active_tasks`, then run /missioncache:load.\n"
        "-->\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "mcp__missioncache__list_active_tasks" in rendered
    assert "/missioncache-load" in rendered
    assert "mcp__plugin_missioncache_pm__" not in rendered


def test_render_rejects_unbalanced_non_claude_only_marker() -> None:
    """Fails LOUD, mirroring the claude-code-only guard with the damage
    reversed: an unclosed marker leaves the block commented out, so the tool
    silently ships a command missing the only path that works there."""
    src = "<!-- non-claude-only\nbody with no terminator\n"
    with pytest.raises(ValueError, match="non-claude-only"):
        command_clients._render_for_non_claude(src)


def test_claude_only_and_non_claude_only_are_complementary() -> None:
    """The two markers must not see each other's regions: the claude-only
    pattern must not match the non-claude opener, or a rename would ship with
    neither resolution path."""
    src = (
        "<!-- claude-code-only -->\nclaude path\n<!-- /claude-code-only -->\n"
        "<!-- non-claude-only\nother path\n-->\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "claude path" not in rendered
    assert "other path" in rendered


def test_render_strips_multiple_claude_only_regions_independently() -> None:
    src = (
        "A.\n"
        "<!-- claude-code-only -->one<!-- /claude-code-only -->\n"
        "B.\n"
        "<!-- claude-code-only -->two<!-- /claude-code-only -->\n"
        "C.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "one" not in rendered and "two" not in rendered
    assert "A." in rendered and "B." in rendered and "C." in rendered, (
        "a greedy match across regions would swallow B"
    )


def test_render_inserts_runtime_notice_after_frontmatter() -> None:
    src = (
        "---\n"
        'description: "x"\n'
        "---\n"
        "\n"
        "Body.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "Runtime note" in rendered
    fm_end = rendered.index("---\n", 4)
    assert rendered.index("Runtime note") > fm_end, "notice goes after frontmatter"
    assert rendered.index("Runtime note") < rendered.index("Body."), (
        "notice must precede the command body"
    )


def test_render_raises_on_unbalanced_markers() -> None:
    """An unpaired opener fails OPEN in the regex (non-greedy = no match), so
    the session bash would leak silently. The render must fail loudly."""
    src = (
        "Body.\n"
        "<!-- claude-code-only -->\n"
        'SESSION_ID="$CLAUDE_CODE_SESSION_ID"\n'
        "no closing marker\n"
    )
    with pytest.raises(ValueError, match="unbalanced"):
        command_clients._render_for_non_claude(src)


def test_render_notice_is_separated_from_body() -> None:
    """The notice blockquote needs a trailing blank line or CommonMark
    lazy-continuation absorbs the first body paragraph into the quote."""
    src = "---\ndescription: \"x\"\n---\nBody paragraph.\n"
    rendered = command_clients._render_for_non_claude(src)
    notice_end = rendered.index(command_clients._NON_CLAUDE_NOTICE) + len(
        command_clients._NON_CLAUDE_NOTICE
    )
    assert rendered[notice_end - 2 : notice_end] == "\n\n", (
        "notice must end with a blank line"
    )


def test_all_real_commands_render_without_claude_state_access() -> None:
    """The sweep the whole marker mechanism exists for: rendering every REAL
    canonical command source must produce output with NO executable
    Claude-state access. A single unwrapped block (save.md's fork restamp
    was missed exactly this way) reintroduces the live-session hijack."""
    repo_commands = Path(__file__).parent.parent.parent / "commands"
    forbidden = (
        'SESSION_ID="$CLAUDE_CODE_SESSION_ID"',   # executable resolver
        "SESSION_ID=\"${CLAUDE_CODE_SESSION_ID}\"",
        'ls -t "$HOME/.claude/projects',          # transcript-mtime walk
        "hooks/state/shared-seen",                # marker writes
        "hooks/state/projects/",                  # binding writes/removals
        "hooks-state.db",                         # project_state SQL
        "hooks/state/cwd-session",                # pointer reads
    )
    for name in command_clients.CANONICAL_COMMANDS:
        src = (repo_commands / f"{name}.md").read_text()
        rendered = command_clients._render_for_non_claude(src)
        body = rendered.replace(command_clients._NON_CLAUDE_NOTICE, "")
        for needle in forbidden:
            assert needle not in body, (
                f"{name}.md render leaks Claude-state access: {needle!r}"
            )
        assert "claude-code-only" not in rendered


# ---------------------------------------------------------------------------
# OpenCode install/uninstall
# ---------------------------------------------------------------------------

def test_install_opencode_commands_writes_all_files(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)

    command_clients.install_opencode_commands(_make_ctx())

    files = sorted(p.name for p in command_clients.OPENCODE_COMMANDS_DIR.glob("*.md"))
    assert files == sorted(
        f"missioncache-{name}.md" for name in command_clients.CANONICAL_COMMANDS
    )
    info = state.load()["components"]["opencode_commands"]
    assert len(info["files"]) == len(command_clients.CANONICAL_COMMANDS)


def test_install_opencode_commands_renders_transformations(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)

    command_clients.install_opencode_commands(_make_ctx())

    content = (command_clients.OPENCODE_COMMANDS_DIR / "missioncache-load.md").read_text()
    assert "argument-hint:" not in content
    assert "mcp__plugin_missioncache_pm__" not in content
    assert "mcp__missioncache__list_active_tasks" in content


def test_install_opencode_commands_skips_when_tool_missing(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_opencode_detected(monkeypatch, False)

    command_clients.install_opencode_commands(_make_ctx())

    assert not command_clients.OPENCODE_COMMANDS_DIR.exists()
    assert "opencode_commands" not in state.load().get("components", {})


def test_uninstall_opencode_commands_removes_only_missioncache_files(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)
    command_clients.install_opencode_commands(_make_ctx())

    # User has their own command living alongside ours - must survive uninstall.
    user_cmd = command_clients.OPENCODE_COMMANDS_DIR / "my-custom.md"
    user_cmd.write_text("# my command")

    command_clients.uninstall_opencode_commands(_make_ctx())

    remaining = sorted(p.name for p in command_clients.OPENCODE_COMMANDS_DIR.glob("*.md"))
    assert remaining == ["my-custom.md"]
    assert "opencode_commands" not in state.load().get("components", {})


# --- OpenCode rules: OpenCode never reads ~/.claude/rules/, so the rules are
# rendered for it and listed in opencode.json's `instructions`.

_REPO_RULES = Path(__file__).resolve().parents[2] / "rules" / "missioncache.md"


@pytest.fixture
def fake_bundled_rules(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_bundled_commands: Path
) -> Path:
    rules_root = tmp_path / "bundle_rules"
    rules_root.mkdir()
    (rules_root / "missioncache.md").write_text(_REPO_RULES.read_text(encoding="utf-8"))
    commands_root = fake_bundled_commands
    monkeypatch.setattr(
        command_clients.resources, "files",
        lambda pkg: _FakeTraversable(
            commands_root if pkg == "missioncache_install.bundled.commands"
            else rules_root if pkg == "missioncache_install.bundled.rules"
            else tmp_path / "_no_such_pkg"
        ),
    )
    return rules_root


def _opencode_config() -> dict:
    return json.loads(mcp_clients.OPENCODE_CONFIG_PATH.read_text())


def test_rules_render_drops_the_claude_only_parts() -> None:
    rendered = command_clients._render_rules_for_non_claude(_REPO_RULES.read_text())
    assert "missioncache-plugin:managed" not in rendered
    assert "claude-code-only" not in rendered
    assert "SendMessage" not in rendered and "ListAgents" not in rendered
    assert "/missioncache:" not in rendered
    assert "## The context file" in rendered
    assert "is data" in rendered


def test_opencode_install_lists_the_rules_and_keeps_other_instructions(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, fake_bundled_rules: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)
    mcp_clients.OPENCODE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    mcp_clients.OPENCODE_CONFIG_PATH.write_text(
        json.dumps({"$schema": "x", "instructions": ["CONTRIBUTING.md"]})
    )

    command_clients.install_opencode_commands(_make_ctx())
    command_clients.install_opencode_commands(_make_ctx())

    entry = str(command_clients.OPENCODE_RULES_PATH)
    config = _opencode_config()
    assert config["instructions"] == ["CONTRIBUTING.md", entry]
    assert config["$schema"] == "x"
    assert "## The context file" in command_clients.OPENCODE_RULES_PATH.read_text()
    assert state.load()["components"]["opencode_commands"]["rules"] == entry


def test_opencode_uninstall_removes_only_the_rules_entry(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, fake_bundled_rules: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)
    mcp_clients.OPENCODE_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    mcp_clients.OPENCODE_CONFIG_PATH.write_text(json.dumps({"instructions": ["mine.md"]}))
    command_clients.install_opencode_commands(_make_ctx())

    command_clients.uninstall_opencode_commands(_make_ctx())

    assert _opencode_config()["instructions"] == ["mine.md"]
    assert not command_clients.OPENCODE_RULES_PATH.exists()


def test_opencode_uninstall_drops_an_instructions_list_it_emptied(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, fake_bundled_rules: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)
    command_clients.install_opencode_commands(_make_ctx())
    command_clients.uninstall_opencode_commands(_make_ctx())
    assert "instructions" not in _opencode_config()


def test_opencode_rules_leave_a_commented_config_alone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, fake_bundled_rules: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)
    path = mcp_clients.OPENCODE_CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    original = '{\n  // mine\n  "instructions": ["a.md"],\n}\n'
    path.write_text(original)

    command_clients.install_opencode_commands(_make_ctx())

    assert path.read_text() == original
    assert "rules" not in state.load()["components"]["opencode_commands"]


def test_install_opencode_commands_idempotent_state(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_opencode_detected(monkeypatch, True)

    command_clients.install_opencode_commands(_make_ctx())
    state_after_first = state.load()
    command_clients.install_opencode_commands(_make_ctx())
    state_after_second = state.load()

    assert (
        state_after_first["components"]["opencode_commands"]["files"]
        == state_after_second["components"]["opencode_commands"]["files"]
    )


# ---------------------------------------------------------------------------
# VSCode install/uninstall
# ---------------------------------------------------------------------------

def test_install_vscode_commands_writes_prompt_md_and_registers_location(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    command_clients.install_vscode_commands(_make_ctx())

    files = sorted(p.name for p in command_clients.VSCODE_PROMPTS_DIR.glob("*.prompt.md"))
    assert files == sorted(
        f"missioncache-{name}.prompt.md" for name in command_clients.CANONICAL_COMMANDS
    )
    settings_data = json.loads(command_clients.VSCODE_USER_SETTINGS_PATH.read_text())
    assert settings_data["chat.promptFilesLocations"][
        str(command_clients.VSCODE_PROMPTS_DIR)
    ] is True


def test_install_vscode_commands_preserves_other_settings_keys(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    command_clients.VSCODE_USER_SETTINGS_PATH.parent.mkdir(parents=True)
    command_clients.VSCODE_USER_SETTINGS_PATH.write_text(json.dumps({
        "github.copilot.chat.localeOverride": "en",
        "chat.instructionsFilesLocations": {".github/instructions": True},
        "editor.fontSize": 14,
    }, indent=2))

    command_clients.install_vscode_commands(_make_ctx())

    out = json.loads(command_clients.VSCODE_USER_SETTINGS_PATH.read_text())
    assert out["github.copilot.chat.localeOverride"] == "en"
    assert out["chat.instructionsFilesLocations"] == {".github/instructions": True}
    assert out["editor.fontSize"] == 14
    assert out["chat.promptFilesLocations"][
        str(command_clients.VSCODE_PROMPTS_DIR)
    ] is True


def test_install_vscode_commands_preserves_existing_promptFilesLocations(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    command_clients.VSCODE_USER_SETTINGS_PATH.parent.mkdir(parents=True)
    command_clients.VSCODE_USER_SETTINGS_PATH.write_text(json.dumps({
        "chat.promptFilesLocations": {
            "/some/other/path": True,
            "/yet/another": False,
        }
    }, indent=2))

    command_clients.install_vscode_commands(_make_ctx())

    locations = json.loads(command_clients.VSCODE_USER_SETTINGS_PATH.read_text())[
        "chat.promptFilesLocations"
    ]
    assert locations["/some/other/path"] is True
    assert locations["/yet/another"] is False
    assert locations[str(command_clients.VSCODE_PROMPTS_DIR)] is True


def test_install_vscode_commands_preserves_tab_indent(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    command_clients.VSCODE_USER_SETTINGS_PATH.parent.mkdir(parents=True)
    command_clients.VSCODE_USER_SETTINGS_PATH.write_text(
        '{\n\t"github.copilot.chat.localeOverride": "en"\n}'
    )

    command_clients.install_vscode_commands(_make_ctx())

    raw = command_clients.VSCODE_USER_SETTINGS_PATH.read_text()
    assert "\n\t" in raw, "Tab indent must survive the merge"


def test_install_vscode_commands_skips_on_non_macos(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "linux")

    command_clients.install_vscode_commands(_make_ctx())

    assert not command_clients.VSCODE_PROMPTS_DIR.exists()
    assert "vscode_commands" not in state.load().get("components", {})


def test_install_vscode_commands_skips_when_app_missing(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, False)

    command_clients.install_vscode_commands(_make_ctx())

    assert not command_clients.VSCODE_PROMPTS_DIR.exists()
    assert "vscode_commands" not in state.load().get("components", {})


def test_uninstall_vscode_commands_round_trips_cleanly(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    command_clients.VSCODE_USER_SETTINGS_PATH.parent.mkdir(parents=True)
    command_clients.VSCODE_USER_SETTINGS_PATH.write_text(json.dumps({
        "chat.instructionsFilesLocations": {".github/instructions": True},
    }, indent=2))

    command_clients.install_vscode_commands(_make_ctx())
    command_clients.uninstall_vscode_commands(_make_ctx())

    out = json.loads(command_clients.VSCODE_USER_SETTINGS_PATH.read_text())
    assert out["chat.instructionsFilesLocations"] == {".github/instructions": True}
    locations = out.get("chat.promptFilesLocations", {})
    assert str(command_clients.VSCODE_PROMPTS_DIR) not in locations
    assert not command_clients.VSCODE_PROMPTS_DIR.exists()
    assert "vscode_commands" not in state.load().get("components", {})


# ---------------------------------------------------------------------------
# Codex install/uninstall
# ---------------------------------------------------------------------------

def test_install_codex_commands_builds_full_marketplace_tree(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_codex_present(monkeypatch, True)
    monkeypatch.setattr(
        command_clients.subprocess_utils, "run", lambda cmd, **kw: _proc()
    )

    command_clients.install_codex_commands(_make_ctx())

    plugin_dir = command_clients.CODEX_MARKETPLACE_DIR / "plugins" / "missioncache"
    assert (plugin_dir / ".codex-plugin" / "plugin.json").exists()
    assert (
        command_clients.CODEX_MARKETPLACE_DIR / ".agents" / "plugins" / "marketplace.json"
    ).exists()
    skills = sorted(p.parent.name for p in (plugin_dir / "skills").glob("*/SKILL.md"))
    assert skills == sorted(
        command_clients.CANONICAL_COMMANDS
    )
    # No commands/ dir: Codex would migrate any sub-4,000-byte command into a
    # duplicate skill next to the native one.
    assert not (plugin_dir / "commands").exists()

    load_skill = (plugin_dir / "skills" / "load" / "SKILL.md").read_text()
    assert load_skill.startswith("---\nname: load\n")
    assert "description: >-" in load_skill
    # Source frontmatter is stripped from the body, not carried through.
    assert "argument-hint" not in load_skill

    manifest = json.loads(
        (plugin_dir / ".codex-plugin" / "plugin.json").read_text()
    )
    assert manifest["name"] == "missioncache"
    assert manifest["version"] == command_clients.CODEX_PLUGIN_VERSION

    marketplace = json.loads(
        (command_clients.CODEX_MARKETPLACE_DIR / ".agents" / "plugins" / "marketplace.json").read_text()
    )
    assert marketplace["name"] == "missioncache"
    assert marketplace["plugins"][0]["source"] == {
        "source": "local", "path": "./plugins/missioncache"
    }
    # codex 0.144.1 rejects the whole manifest on the legacy
    # "authentication": "OFF" value (unknown variant, expected ON_INSTALL or
    # ON_USE); omitting the key means no auth. Pin the full intended shape.
    assert marketplace["plugins"][0]["policy"] == {"installation": "AVAILABLE"}


def test_install_codex_commands_activates_via_plugin_add(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Activation goes through `codex plugin add` - the canonical flow that
    populates Codex's plugin cache and writes the config stanza itself. The
    old hand-written bare stanza never populated the cache, so Codex listed
    the plugin "not installed" and commands never loaded (live, 0.144.1)."""
    _set_codex_present(monkeypatch, True)
    calls: list[list[str]] = []

    def _record(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _proc()

    monkeypatch.setattr(command_clients.subprocess_utils, "run", _record)

    command_clients.install_codex_commands(_make_ctx())

    assert ["codex", "plugin", "add", "missioncache@missioncache"] in calls


def test_install_codex_commands_preserves_existing_config_stanzas(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_codex_present(monkeypatch, True)
    monkeypatch.setattr(
        command_clients.subprocess_utils, "run", lambda cmd, **kw: _proc()
    )

    command_clients.CODEX_CONFIG_TOML.parent.mkdir(parents=True)
    command_clients.CODEX_CONFIG_TOML.write_text(
        '[mcp_servers.missioncache]\ncommand = "mcp-missioncache"\n\n'
        '[plugins."github@openai-curated"]\n'
    )

    before = command_clients.CODEX_CONFIG_TOML.read_text()
    command_clients.install_codex_commands(_make_ctx())

    # codex plugin add owns all config writes now; the installer itself must
    # leave the user's config byte-for-byte intact.
    assert command_clients.CODEX_CONFIG_TOML.read_text() == before


def test_install_codex_plugin_already_installed_is_success(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Re-running install when the plugin is already installed must REFRESH
    (remove + re-add): Codex caches the plugin by version, so treating
    "already installed" as done would leave stale cached commands active
    while the installer reports success."""
    _set_codex_present(monkeypatch, True)
    calls: list[list[str]] = []
    add_count = 0

    def _fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal add_count
        calls.append(cmd)
        if cmd[:3] == ["codex", "plugin", "add"]:
            add_count += 1
            if add_count == 1:
                raise command_clients.subprocess_utils.CommandFailed(
                    cmd=cmd, returncode=1, stdout="", stderr="plugin already installed"
                )
        return _proc()

    monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake)

    command_clients.install_codex_commands(_make_ctx())

    assert ["codex", "plugin", "remove", "missioncache@missioncache"] in calls, (
        "already-installed must trigger a refresh remove"
    )
    assert add_count == 2, "refresh must re-add after the remove"

    assert "codex_commands" in state.load()["components"]


def test_install_codex_commands_skips_when_codex_missing(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_codex_present(monkeypatch, False)

    command_clients.install_codex_commands(_make_ctx())

    assert not command_clients.CODEX_MARKETPLACE_DIR.exists()
    assert "codex_commands" not in state.load().get("components", {})


def test_install_codex_commands_calls_marketplace_add(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_codex_present(monkeypatch, True)
    calls: list[list[str]] = []

    def _record(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return _proc()

    monkeypatch.setattr(command_clients.subprocess_utils, "run", _record)

    command_clients.install_codex_commands(_make_ctx())

    assert ["codex", "plugin", "marketplace", "add", str(command_clients.CODEX_MARKETPLACE_DIR)] in calls


def test_install_codex_commands_treats_already_added_as_success(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_codex_present(monkeypatch, True)

    def _fake_run(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:4] == ["codex", "plugin", "marketplace", "add"]:
            raise command_clients.subprocess_utils.CommandFailed(
                cmd=cmd, returncode=1, stdout="", stderr="marketplace already exists"
            )
        return _proc()

    monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake_run)

    command_clients.install_codex_commands(_make_ctx())

    assert "codex_commands" in state.load()["components"]


def test_uninstall_codex_commands_round_trips(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    _set_codex_present(monkeypatch, True)
    monkeypatch.setattr(
        command_clients.subprocess_utils, "run", lambda cmd, **kw: _proc()
    )
    command_clients.CODEX_CONFIG_TOML.parent.mkdir(parents=True)
    command_clients.CODEX_CONFIG_TOML.write_text(
        '[mcp_servers.missioncache]\ncommand = "mcp-missioncache"\n'
    )

    command_clients.install_codex_commands(_make_ctx())
    command_clients.uninstall_codex_commands(_make_ctx())

    text = command_clients.CODEX_CONFIG_TOML.read_text()
    assert "[mcp_servers.missioncache]" in text
    assert '[plugins."missioncache@missioncache"]' not in text
    assert not command_clients.CODEX_MARKETPLACE_DIR.exists()
    assert "codex_commands" not in state.load().get("components", {})


def test_strip_codex_plugin_stanza_removes_only_missioncache() -> None:
    """Stripping missioncache's stanza must not touch other [plugins.*] sections."""
    text = (
        '[mcp_servers.missioncache]\n'
        'command = "mcp-missioncache"\n'
        '\n'
        '[plugins."github@openai-curated"]\n'
        '\n'
        '[plugins."missioncache@missioncache"]\n'
        '\n'
        '[some.other.section]\n'
        'key = "value"\n'
    )
    out = command_clients._strip_codex_plugin_stanza(text)
    assert '[plugins."missioncache@missioncache"]' not in out
    assert '[plugins."github@openai-curated"]' in out
    assert '[some.other.section]' in out
    assert 'key = "value"' in out


def test_strip_codex_plugin_stanza_handles_body_lines() -> None:
    """If the missioncache stanza has body content (overrides), strip those too."""
    text = (
        '[plugins."missioncache@missioncache"]\n'
        'enabled = true\n'
        'foo = "bar"\n'
        '\n'
        '[other]\n'
        'k = "v"\n'
    )
    out = command_clients._strip_codex_plugin_stanza(text)
    assert '[plugins."missioncache@missioncache"]' not in out
    assert 'enabled = true' not in out
    assert 'foo = "bar"' not in out
    assert '[other]\nk = "v"\n' in out


# ---------------------------------------------------------------------------
# Bug fixes from team review (subsection leak, fragile substring matches,
# misleading success messages, cross-reference rewrites, errno filtering)
# ---------------------------------------------------------------------------

def test_strip_codex_plugin_stanza_strips_missioncache_subsections() -> None:
    """A user-added subsection of missioncache must be stripped, not leaked.

    Bug: substring `[plugins."missioncache@missioncache".overrides]` starts with `[` and
    ends with `]`, so a naive "any header ends skip" parser would treat it
    as a sibling section and leak the subsection plus everything after it.
    """
    text = (
        '[plugins."missioncache@missioncache"]\n'
        'enabled = true\n'
        '\n'
        '[plugins."missioncache@missioncache".overrides]\n'
        'x = 1\n'
        '\n'
        '[plugins."missioncache@missioncache".env]\n'
        'KEY = "value"\n'
        '\n'
        '[other.section]\n'
        'k = "v"\n'
    )
    out = command_clients._strip_codex_plugin_stanza(text)
    assert '[plugins."missioncache@missioncache"' not in out
    assert 'enabled = true' not in out
    assert 'x = 1' not in out
    assert 'KEY = "value"' not in out
    assert '[other.section]\nk = "v"\n' in out


def test_strip_codex_plugin_stanza_preserves_unrelated_blank_lines() -> None:
    """Blank lines outside missioncache's stanza (e.g. inside a multi-line string
    value) must be left byte-for-byte intact.

    Bug: a global `re.sub(r"\\n{3,}", "\\n\\n", ...)` over the whole file collapsed
    any run of 3+ newlines anywhere, corrupting user content like a prompt/
    template value with internal blank lines.
    """
    text = (
        'instructions = """\n'
        'Paragraph one.\n'
        '\n'
        '\n'
        'Paragraph two.\n'
        '"""\n'
        '\n'
        '[plugins."missioncache@missioncache"]\n'
    )
    out = command_clients._strip_codex_plugin_stanza(text)
    assert '[plugins."missioncache@missioncache"]' not in out, "missioncache stanza must be removed"
    assert 'Paragraph one.\n\n\nParagraph two.' in out, (
        "Blank lines inside a user string value must NOT be collapsed"
    )


def test_codex_already_registered_re_matches_only_intended_phrases() -> None:
    """Anchored regex must match canonical idempotency wordings - no broader.

    Critical bug if this regex is too loose: a real conflict like "marketplace
    exists at this path with different content" would be treated as benign
    success, and the install would proceed to enable a plugin pointing at the
    wrong marketplace.
    """
    matches = [
        "marketplace already registered",
        "Already registered.",
        "Already added at the requested path",
        "Already exists",
        "Already installed",
    ]
    non_matches = [
        "marketplace exists at this path with different content",
        "already in use by another marketplace",
        "the marketplace cache directory does not exist",
        "marketplace exists at /tmp/orbit",
    ]
    for m in matches:
        assert command_clients._CODEX_ALREADY_REGISTERED_RE.search(m), (
            f"expected match for {m!r}"
        )
    for m in non_matches:
        assert not command_clients._CODEX_ALREADY_REGISTERED_RE.search(m), (
            f"did not expect match for {m!r}"
        )


def test_register_codex_marketplace_returns_true_on_clean_success(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        command_clients.subprocess_utils, "run", lambda cmd, **kw: _proc()
    )
    assert command_clients._register_codex_marketplace() is True


def test_register_codex_marketplace_returns_true_on_already_registered(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise command_clients.subprocess_utils.CommandFailed(
            cmd=cmd, returncode=1, stdout="", stderr="marketplace already registered"
        )
    monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake)
    assert command_clients._register_codex_marketplace() is True


def test_register_codex_marketplace_returns_false_on_unknown_failure(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        raise command_clients.subprocess_utils.CommandFailed(
            cmd=cmd, returncode=1, stdout="", stderr="permission denied",
        )
    monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake)
    assert command_clients._register_codex_marketplace() is False


def test_install_codex_commands_skips_state_record_on_marketplace_failure(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Marketplace failure raises (honest summary) - no activation, no state."""
    _set_codex_present(monkeypatch, True)

    def _fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:4] == ["codex", "plugin", "marketplace", "add"]:
            raise command_clients.subprocess_utils.CommandFailed(
                cmd=cmd, returncode=1, stdout="", stderr="permission denied",
            )
        return _proc()

    monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake)

    with pytest.raises(command_clients.subprocess_utils.CommandFailed):
        command_clients.install_codex_commands(_make_ctx())

    assert "codex_commands" not in state.load().get("components", {}), (
        "state must NOT record success when marketplace registration fails"
    )
    if command_clients.CODEX_CONFIG_TOML.exists():
        assert '[plugins."missioncache@missioncache"]' not in command_clients.CODEX_CONFIG_TOML.read_text(), (
            "stanza must NOT be written when marketplace registration failed"
        )


def test_render_rewrites_orbit_slash_cross_references() -> None:
    """Body cross-refs like /missioncache:brief must rewrite to /missioncache-brief."""
    src = (
        "---\n"
        'description: "x"\n'
        "---\n"
        "After this finishes, run `/missioncache:brief` for the day's plan.\n"
        "See also `/missioncache:save` and `/missioncache:done`.\n"
    )
    rendered = command_clients._render_for_non_claude(src)
    assert "/missioncache:brief" not in rendered
    assert "/missioncache-brief" in rendered
    assert "/missioncache-save" in rendered
    assert "/missioncache-done" in rendered


def test_render_does_not_rewrite_unrelated_colons() -> None:
    """The /missioncache: rewrite must not match URLs, timestamps, or namespaces."""
    src = "Body with https://example.com and 12:30:00 timestamp.\n"
    rendered = command_clients._render_for_non_claude(src)
    assert src in rendered, "no /missioncache: literal -> body byte-identical"


def test_install_opencode_commands_warns_on_partial(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Missing source files emit ui.warn rather than misleading ui.success.

    The ui.success path used to hardcode the command names regardless of how
    many actually wrote. Now success only fires when every CANONICAL_COMMANDS
    entry was written.
    """
    _set_opencode_detected(monkeypatch, True)
    # Drop one source file so the install is partial.
    (fake_bundled_commands / "save.md").unlink()

    success_calls: list[str] = []
    warn_calls: list[str] = []
    monkeypatch.setattr(command_clients.ui, "success", lambda msg: success_calls.append(msg))
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.install_opencode_commands(_make_ctx())

    total = len(command_clients.CANONICAL_COMMANDS)
    assert success_calls == [], "no success on partial install"
    assert any(f"{total - 1}/{total}" in m or "incomplete" in m.lower() for m in warn_calls), (
        f"expected partial-install warn; got {warn_calls!r}"
    )


def test_install_vscode_commands_warns_when_settings_unparsable(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """A truly malformed settings.json must not emit a misleading success.

    JSONC (comments + trailing commas) is now parsed successfully by the
    json5 fallback in `_load_json_object`. This test exercises the path
    where neither strict JSON nor json5 can recover - genuinely corrupt
    input that the user has to fix by hand.
    """
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    command_clients.VSCODE_USER_SETTINGS_PATH.parent.mkdir(parents=True)
    # Truly malformed: unclosed brace, no recovery path even for JSONC.
    command_clients.VSCODE_USER_SETTINGS_PATH.write_text('{"theme": "dark"')

    success_calls: list[str] = []
    warn_calls: list[str] = []
    monkeypatch.setattr(command_clients.ui, "success", lambda msg: success_calls.append(msg))
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.install_vscode_commands(_make_ctx())

    assert success_calls == [], "registration was skipped; no success allowed"
    assert any("incomplete" in m.lower() or "skipped" in m.lower() for m in warn_calls), (
        f"expected incomplete-install warn; got {warn_calls!r}"
    )


def test_install_codex_plugin_raises_on_real_failure(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """A real `codex plugin add` failure must propagate so the component
    lands in the installer's failed list instead of a green checkmark."""
    _set_codex_present(monkeypatch, True)

    def _fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:3] == ["codex", "plugin", "add"]:
            raise command_clients.subprocess_utils.CommandFailed(
                cmd=cmd, returncode=1, stdout="", stderr="cache directory not writable"
            )
        return _proc()

    monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake)

    with pytest.raises(command_clients.subprocess_utils.CommandFailed):
        command_clients.install_codex_commands(_make_ctx())

    assert "codex_commands" not in state.load().get("components", {})


def test_uninstall_vscode_commands_warns_on_unexpected_oserror(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Permission/access errors on rmdir must surface, not be swallowed."""
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)
    command_clients.install_vscode_commands(_make_ctx())

    # Make rmdir raise EACCES instead of ENOTEMPTY.
    real_rmdir = Path.rmdir

    def _failing_rmdir(self: Path) -> None:
        if self == command_clients.VSCODE_PROMPTS_DIR:
            raise OSError(13, "Permission denied")
        real_rmdir(self)

    monkeypatch.setattr(Path, "rmdir", _failing_rmdir)
    warn_calls: list[str] = []
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.uninstall_vscode_commands(_make_ctx())

    assert any("Permission denied" in m or "Could not remove" in m for m in warn_calls), (
        f"expected EACCES warning; got {warn_calls!r}"
    )


# ---------------------------------------------------------------------------
# Per-run MCP success gating (_mcp_ready_for)
# ---------------------------------------------------------------------------

def test_install_codex_commands_skips_when_codex_mcp_not_run_this_session(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """User runs `--codex-commands --no-codex`: parent never ran -> child skips.

    The pre-fix behavior was to warn and proceed, leaving registered commands
    that call mcp__missioncache__* tools that aren't registered with Codex.
    """
    _set_codex_present(monkeypatch, True)

    warn_calls: list[str] = []
    success_calls: list[str] = []
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))
    monkeypatch.setattr(command_clients.ui, "success", lambda msg: success_calls.append(msg))

    # mcp_ready=() leaves ctx.mcp_success empty (parent didn't run this session).
    command_clients.install_codex_commands(_make_ctx(mcp_ready=()))

    # Gate must short-circuit BEFORE state.record_component or marketplace build.
    assert "codex_commands" not in state.load().get("components", {})
    assert success_calls == [], "no success message when parent MCP did not run"
    assert any("missioncache-install --codex" in m for m in warn_calls), (
        f"expected pointer to `missioncache-install --codex`; got {warn_calls!r}"
    )


def test_install_codex_commands_skips_when_codex_mcp_failed_this_session(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Parent MCP install ran and FAILED -> child must raise so it lands in
    the failed list, not warn into a green checkmark for commands whose MCP
    server never registered."""
    _set_codex_present(monkeypatch, True)

    ctx = _make_ctx(mcp_ready=())
    ctx.mcp_success["codex"] = False
    with pytest.raises(command_clients.subprocess_utils.CommandFailed) as exc:
        command_clients.install_codex_commands(ctx)

    assert "codex_commands" not in state.load().get("components", {})
    assert "failed earlier in this run" in exc.value.stderr


def test_install_opencode_commands_skips_when_opencode_mcp_not_ready(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """OpenCode commands gate has the same shape as Codex's."""
    _set_opencode_detected(monkeypatch, True)

    warn_calls: list[str] = []
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.install_opencode_commands(_make_ctx(mcp_ready=()))

    assert "opencode_commands" not in state.load().get("components", {})
    assert any("missioncache-install --opencode" in m for m in warn_calls), (
        f"expected pointer to `missioncache-install --opencode`; got {warn_calls!r}"
    )


def test_install_vscode_commands_skips_when_vscode_mcp_not_ready(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """VSCode commands gate has the same shape as Codex's."""
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)

    warn_calls: list[str] = []
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.install_vscode_commands(_make_ctx(mcp_ready=()))

    assert "vscode_commands" not in state.load().get("components", {})
    assert any("missioncache-install --vscode" in m for m in warn_calls), (
        f"expected pointer to `missioncache-install --vscode`; got {warn_calls!r}"
    )


def test_codex_install_and_uninstall_use_same_marketplace_name(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Install registers the Codex marketplace under marketplace.json's `name`;
    uninstall must `codex plugin marketplace remove` that exact name. A mismatch
    (the half-applied rename: register `missioncache`, remove `orbit`) leaves a
    phantom marketplace registered forever. The argv is the contract - assert it,
    because stubbing subprocess.run hides a wrong literal.
    """
    _set_codex_present(monkeypatch, True)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        command_clients.subprocess_utils,
        "run",
        lambda cmd, **kw: (calls.append(list(cmd)), _proc())[1],
    )
    command_clients.CODEX_CONFIG_TOML.parent.mkdir(parents=True)
    command_clients.CODEX_CONFIG_TOML.write_text("")

    command_clients.install_codex_commands(_make_ctx())
    registered_name = json.loads(
        (
            command_clients.CODEX_MARKETPLACE_DIR
            / ".agents" / "plugins" / "marketplace.json"
        ).read_text()
    )["name"]

    command_clients.uninstall_codex_commands(_make_ctx())

    removes = [c for c in calls if c[:4] == ["codex", "plugin", "marketplace", "remove"]]
    assert removes, "uninstall never called `codex plugin marketplace remove`"
    assert removes[-1][4] == registered_name, (
        f"uninstall removes {removes[-1][4]!r} but install registered "
        f"{registered_name!r} - install/uninstall marketplace names diverged"
    )


# ---------------------------------------------------------------------------
# Commands dropped from CANONICAL_COMMANDS do not outlive an update
# ---------------------------------------------------------------------------

def test_opencode_update_removes_a_command_the_last_install_wrote(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """A user who installed when /missioncache-prompts existed keeps a dead
    command unless the next install removes it. The current commands the same
    record lists stay, and so does a file the installer never recorded, even
    one named like ours."""
    _set_opencode_detected(monkeypatch, True)
    commands = command_clients.OPENCODE_COMMANDS_DIR
    commands.mkdir(parents=True)
    stale = commands / "missioncache-prompts.md"
    stale.write_text("old")
    current = commands / "missioncache-load.md"
    current.write_text("old load")
    own = commands / "missioncache-notes.md"
    own.write_text("mine")
    state.record_component("opencode_commands", {"files": [str(stale), str(current)]})

    command_clients.install_opencode_commands(_make_ctx())

    assert not stale.exists()
    assert current.exists()
    assert own.exists()


def test_prune_touches_only_our_files_inside_the_commands_dir(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
    tmp_path: Path,
) -> None:
    """A hand-edited or stale state file cannot point the delete elsewhere."""
    _set_opencode_detected(monkeypatch, True)
    commands = command_clients.OPENCODE_COMMANDS_DIR
    commands.mkdir(parents=True)
    outside = tmp_path / "missioncache-prompts.md"
    outside.write_text("not in the commands dir")
    foreign = commands / "notes.md"
    foreign.write_text("not our name")
    state.record_component("opencode_commands", {"files": [str(outside), str(foreign)]})

    command_clients.install_opencode_commands(_make_ctx())

    assert outside.exists()
    assert foreign.exists()


def test_prune_keeps_a_command_whose_source_failed_to_read(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """A missing bundled source is a partial install, not a dropped command."""
    _set_opencode_detected(monkeypatch, True)
    commands = command_clients.OPENCODE_COMMANDS_DIR
    commands.mkdir(parents=True)
    installed = commands / "missioncache-load.md"
    installed.write_text("working copy")
    state.record_component("opencode_commands", {"files": [str(installed)]})
    (fake_bundled_commands / "load.md").unlink()

    command_clients.install_opencode_commands(_make_ctx())

    assert installed.read_text() == "working copy"


def test_vscode_update_removes_a_command_the_last_install_wrote(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    monkeypatch.setattr(sys, "platform", "darwin")
    _set_vscode_detected(monkeypatch, True)
    command_clients.VSCODE_PROMPTS_DIR.mkdir(parents=True)
    stale = command_clients.VSCODE_PROMPTS_DIR / "missioncache-mode.prompt.md"
    stale.write_text("old")
    state.record_component("vscode_commands", {"files": [str(stale)]})

    command_clients.install_vscode_commands(_make_ctx())

    assert not stale.exists()


def _codex_skills_dir() -> Path:
    return command_clients.CODEX_MARKETPLACE_DIR / "plugins" / "missioncache" / "skills"


def _install_codex_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_codex_present(monkeypatch, True)
    monkeypatch.setattr(command_clients.subprocess_utils, "run", lambda cmd, **kw: _proc())
    command_clients.install_codex_commands(_make_ctx())


def test_codex_update_replaces_the_old_skills_and_keeps_what_it_did_not_make(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """Spec: an update from the `missioncache-<name>` skills leaves one skill
    set, `<name>`, and drops a skill for a command that is gone. A file or
    folder this installer did not write stays where it is."""
    skills = _codex_skills_dir()
    for old in ("missioncache-prompts", "missioncache-load", "missioncache-save"):
        (skills / old).mkdir(parents=True)
        (skills / old / "SKILL.md").write_text("old")
    (skills / "missioncache-save" / "notes.md").write_text("mine")
    (skills / "mode").mkdir()
    (skills / "mode" / "SKILL.md").write_text(
        command_clients._render_codex_skill("mode", '---\ndescription: "Pick a mode"\n---\nbody\n'))
    (skills / "other-skill").mkdir()
    (skills / "other-skill" / "SKILL.md").write_text(
        "---\nname: other-skill\n---\nUse when the user invokes $missioncache:load\n")

    _install_codex_offline(monkeypatch)

    assert sorted(p.parent.name for p in skills.glob("*/SKILL.md")) == sorted(
        [*command_clients.CANONICAL_COMMANDS, "other-skill"])
    assert not (skills / "missioncache-prompts").exists()
    assert not (skills / "missioncache-load").exists()
    assert not (skills / "mode").exists()
    assert (skills / "missioncache-save" / "notes.md").read_text() == "mine"
    assert not (skills / "missioncache-save" / "SKILL.md").exists()


def test_codex_update_keeps_an_old_skill_whose_source_is_missing(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
) -> None:
    """A command source that cannot be read leaves its old skill in place, so
    an incomplete update never takes away a command that worked."""
    (fake_bundled_commands / "load.md").unlink()
    skills = _codex_skills_dir()
    (skills / "missioncache-load").mkdir(parents=True)
    (skills / "missioncache-load" / "SKILL.md").write_text("old")
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: None)

    _install_codex_offline(monkeypatch)

    assert (skills / "missioncache-load" / "SKILL.md").read_text() == "old"
    assert not (skills / "load").exists()


def test_codex_cleanup_never_follows_a_symlink(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_bundled_commands: Path,
    tmp_path: Path,
) -> None:
    """Folders reached through a symlink, a linked skill or a linked skills
    folder, belong somewhere else and are never removed."""
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "missioncache-old").mkdir(parents=True)
    (elsewhere / "missioncache-old" / "SKILL.md").write_text("theirs")
    skills = _codex_skills_dir()
    skills.mkdir(parents=True)
    (skills / "missioncache-linked").symlink_to(elsewhere / "missioncache-old")

    _install_codex_offline(monkeypatch)
    assert (elsewhere / "missioncache-old" / "SKILL.md").read_text() == "theirs"

    linked_skills = tmp_path / "linked-skills"
    linked_skills.symlink_to(elsewhere)
    command_clients._remove_stale_codex_skills(linked_skills, set())
    assert (elsewhere / "missioncache-old" / "SKILL.md").read_text() == "theirs"


def test_register_codex_marketplace_refuses_another_source(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Spec: a marketplace named `missioncache` added from another place is a
    failure, whatever the order of the words in Codex's message."""
    for stderr in (
        # Verbatim from codex 0.179.0.
        "Error: marketplace 'missioncache' is already added from a different source; remove it before adding this source",
        "a different source is already registered for marketplace 'missioncache'",
        "already added from another location",
    ):
        def _fake(cmd: list[str], _err: str = stderr, **kw: Any) -> subprocess.CompletedProcess[str]:
            raise command_clients.subprocess_utils.CommandFailed(cmd=cmd, returncode=1, stdout="", stderr=_err)
        warn_calls: list[str] = []
        monkeypatch.setattr(command_clients.subprocess_utils, "run", _fake)
        monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))
        assert command_clients._register_codex_marketplace() is False, stderr
        # The way out is named, since Codex's own message is the only other hint.
        assert any("codex plugin marketplace remove missioncache" in m for m in warn_calls), warn_calls


def _failing_codex_remove(stderr: str, returncode: int = 1):
    def _fake(cmd: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
        if cmd[:4] == ["codex", "plugin", "marketplace", "remove"]:
            raise command_clients.subprocess_utils.CommandFailed(
                cmd=cmd, returncode=returncode, stdout="", stderr=stderr)
        return _proc()
    return _fake


@pytest.mark.parametrize(
    ("stderr", "returncode"),
    [
        ("Error: failed to write config.toml: permission denied", 1),
        # The codex binary could not be run. This says nothing about the plugin.
        ("[Errno 2] No such file or directory: 'codex'", -1),
    ],
)
def test_codex_uninstall_keeps_everything_when_a_remove_fails(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr: str,
    returncode: int,
) -> None:
    """Spec: when Codex could not remove the marketplace, the uninstall stops
    there. The marketplace folder and the install state stay, so Codex is
    not left pointing at a folder that is gone and a later run tries again."""
    _set_codex_present(monkeypatch, True)
    command_clients.CODEX_MARKETPLACE_DIR.mkdir(parents=True)
    command_clients.state.record_component("codex_commands", {"mode": "pypi"})
    warn_calls: list[str] = []
    monkeypatch.setattr(command_clients.subprocess_utils, "run", _failing_codex_remove(stderr, returncode))
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.uninstall_codex_commands(_make_ctx())

    assert command_clients.CODEX_MARKETPLACE_DIR.exists()
    assert "codex_commands" in command_clients.state.installed_components()
    assert any("not uninstalled" in m for m in warn_calls), warn_calls


def test_codex_uninstall_finishes_quietly_when_the_marketplace_is_already_gone(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """codex 0.179.0 answers a remove of a missing marketplace with "is not
    configured or installed". That is the state uninstall wants: no warning,
    and the folder and the install state go."""
    _set_codex_present(monkeypatch, True)
    command_clients.CODEX_MARKETPLACE_DIR.mkdir(parents=True)
    command_clients.state.record_component("codex_commands", {"mode": "pypi"})
    warn_calls: list[str] = []
    monkeypatch.setattr(
        command_clients.subprocess_utils, "run",
        _failing_codex_remove("Error: marketplace `missioncache` is not configured or installed"),
    )
    monkeypatch.setattr(command_clients.ui, "warn", lambda msg: warn_calls.append(msg))

    command_clients.uninstall_codex_commands(_make_ctx())

    assert warn_calls == [], warn_calls
    assert not command_clients.CODEX_MARKETPLACE_DIR.exists()
    assert "codex_commands" not in command_clients.state.installed_components()


# ---------------------------------------------------------------------------
# Grok Build: skills in ~/.cursor/skills
# ---------------------------------------------------------------------------

def _grok_ctx() -> installers.InstallContext:
    return _make_ctx(mcp_ready=("grok_build",))


def _grok_skill(name: str) -> Path:
    return command_clients.GROK_BUILD_SKILLS_DIR / f"missioncache-{name}"


def test_grok_build_skill_render_is_exact() -> None:
    text = command_clients._render_grok_build_skill(
        "load",
        '---\ndescription: "Resume a project"\nargument-hint: "[x]"\n---\n\n'
        "Call mcp__plugin_missioncache_pm__get_task.\n",
    )
    assert text == (
        "---\n"
        "name: missioncache-load\n"
        "description: >-\n  Resume a project.\n"
        "disable-model-invocation: true\n"
        "metadata:\n  generated-by: missioncache-install\n"
        "---\n\n"
        "\n" + command_clients._NON_CLAUDE_NOTICE
        + "Call missioncache__get_task.\n"
    ), "Grok Build names MCP tools <server>__<tool>, and the frontmatter must be one valid block"


def test_grok_build_install_writes_one_skill_per_command(
    isolated_home: Path, fake_bundled_commands: Path,
) -> None:
    (isolated_home / ".cursor").mkdir()

    command_clients.install_grok_build_commands(_grok_ctx())

    root = command_clients.GROK_BUILD_SKILLS_DIR
    expected = {f"missioncache-{n}" for n in command_clients.CANONICAL_COMMANDS}
    assert {p.name for p in root.iterdir()} == expected
    assert "name: missioncache-load" in (_grok_skill("load") / "SKILL.md").read_text()
    assert set(state.load()["components"]["grok_build_commands"]["skills"]) == {
        str(root / n) for n in expected
    }
    assert not (isolated_home / ".grok").exists(), "Only ~/.cursor/skills is written"


def test_grok_build_install_writes_utf8(
    isolated_home: Path, fake_bundled_commands: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Command sources carry Hebrew and arrows. A locale-encoded write fails on Windows."""
    (isolated_home / ".cursor").mkdir()
    (fake_bundled_commands / "fork.md").write_text(
        '---\ndescription: "fork"\n---\n\nשלום ⤵\n', encoding="utf-8"
    )
    real_fdopen = command_clients.fs_utils.os.fdopen
    seen: list[str | None] = []

    def spy(fd: int, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("encoding"))
        return real_fdopen(fd, mode, *args, **kwargs)

    monkeypatch.setattr(command_clients.fs_utils.os, "fdopen", spy)

    command_clients.install_grok_build_commands(_grok_ctx())

    assert seen and set(seen) == {"utf-8"}
    assert "שלום ⤵" in (_grok_skill("fork") / "SKILL.md").read_text(encoding="utf-8")


def test_grok_build_install_skips_without_mcp(
    isolated_home: Path, fake_bundled_commands: Path,
) -> None:
    (isolated_home / ".cursor").mkdir()

    command_clients.install_grok_build_commands(_make_ctx(mcp_ready=()))

    assert not command_clients.GROK_BUILD_SKILLS_DIR.exists()


def test_grok_build_install_leaves_a_users_own_skill_alone(
    isolated_home: Path, fake_bundled_commands: Path,
) -> None:
    mine = _grok_skill("load")
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("my own load skill")
    linked_target = isolated_home / "elsewhere"
    linked_target.mkdir()
    # Even a target that looks like one of ours is never written through a link.
    linked_text = "metadata:\n  generated-by: missioncache-install\nnot ours"
    (linked_target / "SKILL.md").write_text(linked_text)
    _grok_skill("save").symlink_to(linked_target, target_is_directory=True)

    command_clients.install_grok_build_commands(_grok_ctx())

    assert (mine / "SKILL.md").read_text() == "my own load skill"
    assert (linked_target / "SKILL.md").read_text() == linked_text
    recorded = state.load()["components"]["grok_build_commands"]["skills"]
    assert str(mine) not in recorded and str(_grok_skill("save")) not in recorded
    assert str(_grok_skill("new")) in recorded


def test_grok_build_reinstall_recognises_its_own_skill_without_state(
    isolated_home: Path, fake_bundled_commands: Path,
) -> None:
    """A lost state file must not turn our own skills into foreign ones."""
    (isolated_home / ".cursor").mkdir()
    command_clients.install_grok_build_commands(_grok_ctx())
    state.remove_component("grok_build_commands")
    (fake_bundled_commands / "load.md").write_text('---\ndescription: "v2"\n---\n\nv2\n')

    command_clients.install_grok_build_commands(_grok_ctx())

    assert "v2" in (_grok_skill("load") / "SKILL.md").read_text()


def test_grok_build_write_failure_is_a_recorded_component_failure(
    isolated_home: Path, fake_bundled_commands: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_home / ".cursor").mkdir()
    calls = 0
    real_write = command_clients.fs_utils.atomic_write_text

    def fail_third(path: Path, text: str) -> None:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise PermissionError("denied")
        real_write(path, text)

    monkeypatch.setattr(command_clients.fs_utils, "atomic_write_text", fail_third)

    with pytest.raises(command_clients.subprocess_utils.CommandFailed):
        command_clients.install_grok_build_commands(_grok_ctx())

    recorded = state.load()["components"]["grok_build_commands"]["skills"]
    assert len(recorded) == 3, "Every folder touched before the failure stays ours to clean up"


def test_grok_build_update_prunes_only_recorded_stale_skills(
    isolated_home: Path, fake_bundled_commands: Path,
) -> None:
    (isolated_home / ".cursor").mkdir()
    stale = _grok_skill("mode")
    stale.mkdir(parents=True)
    (stale / "SKILL.md").write_text("old")
    upper = command_clients.GROK_BUILD_SKILLS_DIR / "MissionCache-Prompts"
    upper.mkdir()
    (upper / "SKILL.md").write_text("old")
    unrecorded = _grok_skill("notes")
    unrecorded.mkdir()
    (unrecorded / "SKILL.md").write_text("mine")
    state.record_component(
        "grok_build_commands",
        {"skills": [str(stale), str(command_clients.GROK_BUILD_SKILLS_DIR / "missioncache-prompts")]},
    )
    # The recorded name differs in case from the folder on disk, as macOS and
    # Windows allow. Only meaningful on a case-blind file system.
    case_blind = (command_clients.GROK_BUILD_SKILLS_DIR / "missioncache-prompts").exists()

    command_clients.install_grok_build_commands(_grok_ctx())

    assert not stale.exists()
    assert (unrecorded / "SKILL.md").read_text() == "mine"
    assert _grok_skill("load").is_dir()
    if case_blind:
        assert not upper.exists()


def test_grok_build_uninstall_leaves_other_skills_and_user_files(
    isolated_home: Path, fake_bundled_commands: Path,
) -> None:
    (isolated_home / ".cursor").mkdir()
    root = command_clients.GROK_BUILD_SKILLS_DIR
    mine = root / "my-skill"
    mine.mkdir(parents=True)
    (mine / "SKILL.md").write_text("mine")
    command_clients.install_grok_build_commands(_grok_ctx())
    (_grok_skill("load") / "notes.md").write_text("user notes")

    command_clients.uninstall_grok_build_commands(_grok_ctx())

    assert (mine / "SKILL.md").read_text() == "mine"
    assert sorted(p.name for p in root.iterdir()) == ["missioncache-load", "my-skill"]
    assert [p.name for p in _grok_skill("load").iterdir()] == ["notes.md"]
    assert "grok_build_commands" not in state.load().get("components", {})


def test_grok_build_uninstall_keeps_what_it_could_not_remove(
    isolated_home: Path, fake_bundled_commands: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    (isolated_home / ".cursor").mkdir()
    command_clients.install_grok_build_commands(_grok_ctx())
    stuck = str(_grok_skill("load"))
    real_remove = command_clients._remove_skill_dir
    monkeypatch.setattr(
        command_clients, "_remove_skill_dir",
        lambda p: False if str(p) == stuck else real_remove(p),
    )

    command_clients.uninstall_grok_build_commands(_grok_ctx())

    assert state.load()["components"]["grok_build_commands"]["skills"] == [stuck]


def test_grok_build_uninstall_ignores_paths_outside_its_folder(
    isolated_home: Path,
) -> None:
    other = isolated_home / "other-tool" / "missioncache-load"
    other.mkdir(parents=True)
    (other / "SKILL.md").write_text("not ours")
    (isolated_home / "SKILL.md").write_text("not ours either")
    state.record_component("grok_build_commands", {"skills": [str(other), "."]})

    command_clients.uninstall_grok_build_commands(_grok_ctx())

    assert (other / "SKILL.md").read_text() == "not ours"
    assert (isolated_home / "SKILL.md").read_text() == "not ours either"


def test_skip_hint_names_a_flag_the_parser_accepts(
    isolated_home: Path, fake_bundled_commands: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    from missioncache_install.__main__ import build_parser

    (isolated_home / ".cursor").mkdir()
    command_clients.install_grok_build_commands(_make_ctx(mcp_ready=()))

    out = capsys.readouterr()
    text = " ".join((out.out + out.err).split())
    assert "missioncache-install --grok-build`" in text
    assert build_parser().parse_args(["--grok-build"]).grok_build is True


def test_codex_skill_names_other_commands_as_codex_does() -> None:
    """Spec: a Codex user calls a command as $missioncache:<name>, so a skill
    that points at another command names it that way, never /missioncache-<name>."""
    source = (
        '---\ndescription: "Resume a project"\n---\n\n'
        "Run /missioncache:save first, then /missioncache:new.\n"
        "Then /missioncache-loader and /missioncache-save-point stay.\n"
    )
    out = command_clients._render_codex_skill("load", source)
    assert out.startswith("---\nname: load\n")
    assert "$missioncache:load or asks" in out
    assert "Run $missioncache:save first, then $missioncache:new." in out
    assert "/missioncache-save first" not in out
    assert "/missioncache-loader and /missioncache-save-point stay." in out
