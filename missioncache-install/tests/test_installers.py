"""Tests for missioncache_install.installers - consent flow and filesystem behavior.

These tests focus on the pure-logic pieces of the installers (consent prompts,
symlink/copy helpers, uninstall preservation rules). The subprocess-heavy pieces
(pipx install, claude plugins install) are not exercised here - they require
real CLI tools and are covered by the end-to-end clean-VM verification in M10.6.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from missioncache_install import installers, settings, state
from missioncache_install import subprocess_utils


def _make_ctx(
    mode: str = "pypi",
    *,
    repo_root: Path | None = None,
    assume_yes: bool = False,
) -> installers.InstallContext:
    return installers.InstallContext(
        mode=mode,  # type: ignore[arg-type]
        repo_root=repo_root,
        skip_service=True,
        port=8787,
        assume_yes=assume_yes,
    )


# ---------------------------------------------------------------------------
# _symlink_md_dir
# ---------------------------------------------------------------------------

def _same_link_target(link: Path, expected: Path) -> bool:
    """Whether a symlink points at expected, ignoring path spelling.

    Windows readlink() returns the extended-length form (\\\\?\\C:\\...) while the
    expected path is a plain C:\\... path, so a raw == is always False there.
    Compares normalized real paths, matching installers._links_to.
    """
    return link.exists() and os.path.samefile(link, expected)


def test_symlink_md_dir_creates_links_for_md_files(tmp_path: Path) -> None:
    """Every *.md in src gets a symlink in dst; non-md files are skipped."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.md").write_text("# a")
    (src / "b.md").write_text("# b")
    (src / "ignore.txt").write_text("not a rule")

    dst = tmp_path / "dst"
    dst.mkdir()

    installers._symlink_md_dir(src, dst)

    assert (dst / "a.md").is_symlink(), "a.md should be symlinked"
    assert _same_link_target(dst / "a.md", src / "a.md")
    assert (dst / "b.md").is_symlink(), "b.md should be symlinked"
    assert not (dst / "ignore.txt").exists(), \
        "Non-md files in src must not be touched in dst"


def test_symlink_md_dir_backs_up_existing_regular_file(tmp_path: Path) -> None:
    """An existing regular file at the destination is preserved as .bak."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "rule.md").write_text("new content")

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").write_text("user's original content")

    installers._symlink_md_dir(src, dst)

    assert (dst / "rule.md").is_symlink(), \
        "Destination should be replaced with a symlink"
    assert (dst / "rule.md.bak").read_text() == "user's original content", \
        "Original content must be preserved at .bak"


def test_symlink_md_dir_idempotent_when_already_linked(tmp_path: Path) -> None:
    """Re-running with correct symlinks in place is a no-op."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "rule.md").write_text("# rule")

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").symlink_to(src / "rule.md")

    installers._symlink_md_dir(src, dst)  # should not raise

    assert (dst / "rule.md").is_symlink()
    assert _same_link_target(dst / "rule.md", src / "rule.md")
    assert not (dst / "rule.md.bak").exists(), \
        "Idempotent re-run should not create a redundant .bak"


def test_symlink_md_dir_replaces_stale_symlink(tmp_path: Path) -> None:
    """A symlink pointing at a different target gets updated to the new source."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "rule.md").write_text("# rule")
    stale_target = tmp_path / "old-location" / "rule.md"
    stale_target.parent.mkdir()
    stale_target.write_text("# old")

    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").symlink_to(stale_target)

    installers._symlink_md_dir(src, dst)

    assert _same_link_target(dst / "rule.md", src / "rule.md"), \
        "Stale symlink should be updated to the new source"


# ---------------------------------------------------------------------------
# _copy_bundled_dir - mocked resources.files
# ---------------------------------------------------------------------------

# Captured at import time - the conftest autouse fixture rebinds the module
# attribute to a no-op, but this reference still points at the real function.
_REAL_WARM = installers._warm_hook_interpreter
_REAL_STATUSLINE_KNOWS = installers._statusline_knows


class TestServiceKind:
    """_service_kind labels the dashboard service mechanism into install state,
    which the uninstall path reads back."""

    def test_skip_is_none(self):
        assert installers._service_kind(True) == "none"

    def test_win32_is_schtasks(self, monkeypatch):
        monkeypatch.setattr(installers.sys, "platform", "win32")
        assert installers._service_kind(False) == "schtasks"

    def test_darwin_is_launchd(self, monkeypatch):
        monkeypatch.setattr(installers.sys, "platform", "darwin")
        assert installers._service_kind(False) == "launchd"

    def test_linux_is_systemd(self, monkeypatch):
        monkeypatch.setattr(installers.sys, "platform", "linux")
        assert installers._service_kind(False) == "systemd"


class TestHooksJsonShape:
    """The plugin's hooks.json is the whole native-Windows story, and the
    Windows CI job runs pytest, not Claude Code hooks - so a typo'd script name
    or a launcher that drifts from the warm would ship silently. Pin the shape
    here (the install suite is the only one with the repo tree in reach)."""

    def _hooks_json(self):
        import json

        # tests/ -> missioncache-install/ -> repo root -> hooks/hooks.json
        repo_root = Path(__file__).resolve().parents[2]
        return json.loads((repo_root / "hooks" / "hooks.json").read_text(encoding="utf-8"))

    def _command_entries(self):
        data = self._hooks_json()
        for event_groups in data["hooks"].values():
            for group in event_groups:
                for entry in group["hooks"]:
                    yield entry

    def test_every_hook_is_exec_form_uv(self):
        entries = list(self._command_entries())
        assert entries, "no hook entries found"
        for entry in entries:
            assert entry["type"] == "command"
            assert entry["command"] == "uv"
            assert isinstance(entry["args"], list)

    def test_launcher_args_match_the_warm_prefix(self):
        """Each hook's args start with the same uv prefix _warm_hook_interpreter
        uses, so raising the >=3.11 floor cannot silently desync the two."""
        for entry in self._command_entries():
            assert entry["args"][: len(installers.HOOK_UV_ARGS)] == installers.HOOK_UV_ARGS

    def test_every_hook_script_exists(self):
        repo_root = Path(__file__).resolve().parents[2]
        for entry in self._command_entries():
            script = entry["args"][-1].replace("${CLAUDE_PLUGIN_ROOT}", str(repo_root))
            assert Path(script).is_file(), f"hook script missing: {entry['args'][-1]}"


class TestWarmHookInterpreter:
    """The pre-warm that keeps a first-run uv Python download from racing the
    5s UserPromptSubmit timeout. conftest stubs it autouse; these drive the real."""

    def test_missing_uv_warns_and_returns(self, monkeypatch):
        monkeypatch.setattr(installers.shutil, "which", lambda _n: None)
        warns = []
        monkeypatch.setattr(installers.ui, "warn", lambda m, **k: warns.append(m))
        ran = []
        monkeypatch.setattr(installers.subprocess_utils, "run_streaming",
                            lambda *a, **k: ran.append(a))
        # False is what tells install_plugin the plugin cannot run yet.
        assert _REAL_WARM() is False
        assert not ran  # never spawns when uv is absent
        assert any("uv not found" in w for w in warns)

    def test_success_streams_and_reports(self, monkeypatch):
        monkeypatch.setattr(installers.shutil, "which", lambda _n: "/usr/bin/uv")
        cmds = []
        monkeypatch.setattr(installers.subprocess_utils, "run_streaming",
                            lambda cmd, **k: cmds.append(cmd) or 0)
        monkeypatch.setattr(installers.ui, "detail", lambda *a, **k: None)
        assert _REAL_WARM() is True
        assert cmds == [["uv", "run", "--no-project", "--python", ">=3.11", "python", "-V"]]

    def test_failed_warm_does_not_raise(self, monkeypatch):
        """A warm failure must never fail the plugin install."""
        monkeypatch.setattr(installers.shutil, "which", lambda _n: "/usr/bin/uv")

        def boom(cmd, **k):
            raise installers.subprocess_utils.CommandFailed(cmd, 1, "", "boom")

        monkeypatch.setattr(installers.subprocess_utils, "run_streaming", boom)
        monkeypatch.setattr(installers.ui, "warn", lambda *a, **k: None)
        monkeypatch.setattr(installers.ui, "detail", lambda *a, **k: None)
        _REAL_WARM()  # no raise


class TestIsOurStatusline:
    def test_bare_name(self):
        assert installers._is_our_statusline("missioncache-statusline")

    def test_windows_absolute_path(self):
        assert installers._is_our_statusline("C:/Users/jane/Scripts/missioncache-statusline.exe")

    def test_quoted_spaced_path(self):
        assert installers._is_our_statusline('"C:/Users/Jane Doe/Scripts/missioncache-statusline.exe"')

    def test_user_wrapper_mentioning_the_name_is_not_ours(self):
        """The substring form would wrongly claim this and overwrite it."""
        assert not installers._is_our_statusline("my-status --fallback missioncache-statusline")

    def test_non_string_is_not_ours(self):
        assert not installers._is_our_statusline({"cmd": "x"})
        assert not installers._is_our_statusline(None)


def _raise_winerror_1314(self, target):
    """A symlink_to stand-in that raises the no-Developer-Mode OSError."""
    err = OSError("privilege not held")
    err.winerror = 1314  # type: ignore[attr-defined]
    raise err


class TestSymlinkOrCopyFallback:
    """The WinError 1314 (no Developer Mode) symlink->copy fallback. Reachable
    on POSIX by making symlink_to raise a 1314 OSError."""

    def test_symlink_success_returns_true(self, tmp_path):
        src = tmp_path / "src.md"
        src.write_text("x", encoding="utf-8")
        assert installers._symlink_or_copy(tmp_path / "dst.md", src) is True

    def test_file_fallback_copies_and_returns_false(self, tmp_path, monkeypatch):
        src = tmp_path / "src.md"
        src.write_text("content", encoding="utf-8")
        dst = tmp_path / "dst.md"
        monkeypatch.setattr(Path, "symlink_to", _raise_winerror_1314)
        monkeypatch.setattr(installers.ui, "warn", lambda *a, **k: None)
        assert installers._symlink_or_copy(dst, src) is False
        assert dst.read_text(encoding="utf-8") == "content"

    def test_dir_fallback_copies_with_ignore_patterns(self, tmp_path, monkeypatch):
        src = tmp_path / "src"
        src.mkdir()
        (src / "keep.md").write_text("k", encoding="utf-8")
        (src / ".env").write_text("SECRET=1", encoding="utf-8")
        (src / "local.db").write_text("db", encoding="utf-8")
        dst = tmp_path / "dst"

        def raise_1314(self, target):
            err = OSError("privilege not held")
            err.winerror = 1314  # type: ignore[attr-defined]
            raise err

        monkeypatch.setattr(Path, "symlink_to", raise_1314)
        monkeypatch.setattr(installers.ui, "warn", lambda *a, **k: None)
        assert installers._symlink_or_copy(dst, src) is False
        assert (dst / "keep.md").exists()
        assert not (dst / ".env").exists()  # secret excluded
        assert not (dst / "local.db").exists()  # local DB excluded

    def test_non_1314_oserror_reraises(self, tmp_path, monkeypatch):
        src = tmp_path / "src.md"
        src.write_text("x", encoding="utf-8")

        def raise_other(self, target):
            err = OSError("something else")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err

        monkeypatch.setattr(Path, "symlink_to", raise_other)
        with pytest.raises(OSError):
            installers._symlink_or_copy(tmp_path / "dst.md", src)


class TestStatuslineCommand:
    """The statusLine command written to settings.json on win32."""

    def test_posix_uses_bare_entry_point(self, monkeypatch):
        monkeypatch.setattr(installers.sys, "platform", "darwin")
        assert installers._statusline_command() == "missioncache-statusline"

    def test_win32_writes_forward_slash_path(self, monkeypatch):
        monkeypatch.setattr(installers.sys, "platform", "win32")
        monkeypatch.setattr(
            installers.shutil, "which",
            lambda _n: r"C:\Users\jane\Scripts\missioncache-statusline.exe",
        )
        assert installers._statusline_command() == "C:/Users/jane/Scripts/missioncache-statusline.exe"

    def test_win32_quotes_a_spaced_path(self, monkeypatch):
        """An unquoted space splits the command in every shell the statusline
        can run under - the quoted form at least works under Git Bash."""
        monkeypatch.setattr(installers.sys, "platform", "win32")
        monkeypatch.setattr(
            installers.shutil, "which",
            lambda _n: r"C:\Users\Jane Doe\Scripts\missioncache-statusline.exe",
        )
        assert installers._statusline_command() == '"C:/Users/Jane Doe/Scripts/missioncache-statusline.exe"'

    def test_win32_falls_back_to_bare_name_when_unresolvable(self, monkeypatch):
        monkeypatch.setattr(installers.sys, "platform", "win32")
        monkeypatch.setattr(installers.shutil, "which", lambda _n: None)
        assert installers._statusline_command() == "missioncache-statusline"


class _FakeTraversable:
    """Minimal stand-in for importlib.resources Traversable, backed by Path."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self.name = path.name

    def iterdir(self) -> list[_FakeTraversable]:
        return [_FakeTraversable(p) for p in self._path.iterdir()]

    def read_text(self, encoding: str | None = None) -> str:
        return self._path.read_text(encoding=encoding)


def test_copy_bundled_dir_copies_md_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """_copy_bundled_dir copies every *.md out of the bundled package."""
    bundled = tmp_path / "bundled"
    bundled.mkdir()
    (bundled / "one.md").write_text("# one")
    (bundled / "two.md").write_text("# two")
    (bundled / "skip.txt").write_text("not md")

    monkeypatch.setattr(
        installers.resources, "files", lambda _pkg: _FakeTraversable(bundled)
    )

    dst = tmp_path / "dst"
    dst.mkdir()

    installers._copy_bundled_dir(
        "missioncache_install.bundled.rules", dst, ownership="marker"
    )

    assert (dst / "one.md").read_text() == "# one"
    assert (dst / "two.md").read_text() == "# two"
    assert not (dst / "skip.txt").exists(), \
        "Only *.md files should be copied"


MARKED = f"<!-- {installers.MANAGED_MARKER} -->\n# rule body v1"
MARKED_V2 = f"<!-- {installers.MANAGED_MARKER} -->\n# rule body v2"


def test_install_md_file_marker_refreshes_managed_file(tmp_path: Path) -> None:
    """A file carrying the managed marker on line 1 is MissionCache's and is
    refreshed in place - no .bak churn for our own file."""
    dst = tmp_path
    (dst / "rule.md").write_text(MARKED)

    installers._install_md_file("rule.md", MARKED_V2, dst, ownership="marker")

    assert (dst / "rule.md").read_text() == MARKED_V2
    assert not (dst / "rule.md.bak").exists(), \
        "Refreshing a managed file must not create a backup"


def test_install_md_file_marker_never_touches_unmarked_file(tmp_path: Path) -> None:
    """A file WITHOUT the marker is user-owned (the marker text says removing
    it means taking ownership): the installer must not overwrite or move it."""
    dst = tmp_path
    (dst / "rule.md").write_text("# my own rule, marker removed")

    installers._install_md_file("rule.md", MARKED_V2, dst, ownership="marker")

    assert (dst / "rule.md").read_text() == "# my own rule, marker removed", \
        "User-owned file must be left byte-identical"
    assert not (dst / "rule.md.bak").exists(), \
        "User-owned file must not be renamed to .bak"


def test_install_md_file_equal_content_is_noop(tmp_path: Path) -> None:
    """Identical content means nothing to do - no rewrite, no backup."""
    dst = tmp_path
    (dst / "cmd.md").write_text("same content")

    installers._install_md_file("cmd.md", "same content", dst, ownership="filename")

    assert (dst / "cmd.md").read_text() == "same content"
    assert not (dst / "cmd.md.bak").exists(), \
        "Equal content must not produce a backup"


def test_install_md_file_filename_backs_up_existing_once(tmp_path: Path) -> None:
    """filename ownership: a different existing file is backed up to .bak."""
    dst = tmp_path
    (dst / "cmd.md").write_text("user's version")

    installers._install_md_file("cmd.md", "bundled v1", dst, ownership="filename")

    assert (dst / "cmd.md").read_text() == "bundled v1"
    assert (dst / "cmd.md.bak").read_text() == "user's version"


def test_install_md_file_second_run_preserves_first_backup(tmp_path: Path) -> None:
    """The first .bak is the user's original; a later run (an update shipping
    new content) must never overwrite it with MissionCache's own previous
    version."""
    dst = tmp_path
    (dst / "cmd.md").write_text("user's original")

    installers._install_md_file("cmd.md", "bundled v1", dst, ownership="filename")
    installers._install_md_file("cmd.md", "bundled v2", dst, ownership="filename")

    assert (dst / "cmd.md").read_text() == "bundled v2"
    assert (dst / "cmd.md.bak").read_text() == "user's original", \
        "Run two must not replace the user's backup with bundled v1"


def test_install_md_file_marker_replaces_symlink_to_managed_content(
    tmp_path: Path,
) -> None:
    """A symlink whose target carries the managed marker (a local-mode
    leftover) is replaced by a real file; the target file survives."""
    target = tmp_path / "repo" / "rule.md"
    target.parent.mkdir()
    target.write_text(MARKED)
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").symlink_to(target)

    installers._install_md_file("rule.md", MARKED_V2, dst, ownership="marker")

    assert not (dst / "rule.md").is_symlink()
    assert (dst / "rule.md").read_text() == MARKED_V2
    assert target.read_text() == MARKED, \
        "Replacing the link must not modify the linked target"


def test_install_md_file_marker_preserves_user_owned_symlink(
    tmp_path: Path,
) -> None:
    """A symlink whose target lacks the marker is user config (e.g. a link
    into a dotfiles repo) - the link must survive, same as an unmarked
    regular file."""
    target = tmp_path / "dotfiles" / "rule.md"
    target.parent.mkdir()
    target.write_text("# my own rule wired via dotfiles")
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").symlink_to(target)

    installers._install_md_file("rule.md", MARKED_V2, dst, ownership="marker")

    assert (dst / "rule.md").is_symlink(), \
        "User-owned symlink wiring must survive the install"
    assert target.read_text() == "# my own rule wired via dotfiles"


def test_install_md_file_marker_leaves_equal_content_symlink_in_place(
    tmp_path: Path,
) -> None:
    """A symlink whose target already equals the new content stays a symlink
    (the maintainer local-mode case where the clone is current)."""
    target = tmp_path / "repo" / "rule.md"
    target.parent.mkdir()
    target.write_text(MARKED_V2)
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").symlink_to(target)

    installers._install_md_file("rule.md", MARKED_V2, dst, ownership="marker")

    assert (dst / "rule.md").is_symlink()


def test_install_md_file_marker_replaces_dangling_symlink(tmp_path: Path) -> None:
    """A dangling symlink is not functioning config - it gets replaced."""
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "rule.md").symlink_to(tmp_path / "gone" / "rule.md")

    installers._install_md_file("rule.md", MARKED_V2, dst, ownership="marker")

    assert not (dst / "rule.md").is_symlink()
    assert (dst / "rule.md").read_text() == MARKED_V2


def test_install_md_file_filename_replaces_symlink(tmp_path: Path) -> None:
    """filename ownership owns the name outright: any symlink is replaced by
    a real file; the target survives."""
    target = tmp_path / "elsewhere" / "cmd.md"
    target.parent.mkdir()
    target.write_text("linked content")
    dst = tmp_path / "dst"
    dst.mkdir()
    (dst / "cmd.md").symlink_to(target)

    installers._install_md_file("cmd.md", "bundled v1", dst, ownership="filename")

    assert not (dst / "cmd.md").is_symlink()
    assert (dst / "cmd.md").read_text() == "bundled v1"
    assert target.read_text() == "linked content", \
        "Replacing the link must not modify the linked target"


# ---------------------------------------------------------------------------
# install_statusline - consent flow
# ---------------------------------------------------------------------------

def _write_existing_statusline(command: str) -> None:
    settings.SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    settings.SETTINGS_FILE.write_text(json.dumps({
        "statusLine": {"type": "command", "command": command}
    }))


def test_install_statusline_declines_overwrite_preserves_existing(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the user declines, the existing non-orbit statusLine is untouched."""
    _write_existing_statusline("my-custom-statusline")
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: False)

    result = installers.install_statusline(_make_ctx())

    assert result is False, "Declining should return False"
    preserved = json.loads(settings.SETTINGS_FILE.read_text())["statusLine"]["command"]
    assert preserved == "my-custom-statusline", \
        "User's original statusline must be preserved when they decline"
    assert "statusline" not in state.load().get("components", {}), \
        "Declined install must not be recorded in state"


def test_install_statusline_accepts_overwrite_creates_backup(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Accepting the overwrite writes missioncache-statusline and backs up the original."""
    _write_existing_statusline("my-custom-statusline")
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: True)

    result = installers.install_statusline(_make_ctx())

    assert result is True
    assert json.loads(settings.SETTINGS_FILE.read_text())["statusLine"]["command"] \
        == "missioncache-statusline"
    bak = settings.SETTINGS_FILE.with_suffix(".json.bak")
    assert bak.exists(), "Backup file must be written"


def test_install_statusline_no_existing_skips_prompt(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no existing statusLine there is nothing to overwrite, so the
    installer does not ask about replacing one."""
    prompts: list[Any] = []

    def track(*a: Any, **k: Any) -> bool:
        prompts.append(a)
        return True

    monkeypatch.setattr("missioncache_install.ui.ask_yn", track)

    result = installers.install_statusline(_make_ctx())

    assert result is True
    assert not any("Replace" in str(p) for p in prompts), \
        "Fresh install should not ask about an overwrite - nothing to overwrite"


def test_install_statusline_assume_yes_skips_prompt_even_with_conflict(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--yes bypasses the overwrite confirmation (for CI and scripted installs)."""
    _write_existing_statusline("my-other")
    prompts: list[Any] = []
    monkeypatch.setattr(
        "missioncache_install.ui.ask_yn",
        lambda *a, **k: prompts.append(a) or False,
    )

    result = installers.install_statusline(_make_ctx(assume_yes=True))

    assert result is True, "assume_yes should allow the overwrite to proceed"
    assert prompts == [], "No prompt must fire when assume_yes=True"


# ---------------------------------------------------------------------------
# Uninstall preservation rules
# ---------------------------------------------------------------------------

def test_uninstall_user_commands_only_removes_known_files(
    isolated_home: Path,
) -> None:
    """Only whats-new.md and optimize-prompt.md are removed; user files stay."""
    cmds = isolated_home / ".claude" / "commands"
    cmds.mkdir(parents=True)
    (cmds / "whats-new.md").write_text("orbit")
    (cmds / "optimize-prompt.md").write_text("orbit")
    (cmds / "my-custom.md").write_text("user")

    installers.uninstall_user_commands(_make_ctx())

    assert not (cmds / "whats-new.md").exists(), "whats-new.md should be removed"
    assert not (cmds / "optimize-prompt.md").exists(), "optimize-prompt.md should be removed"
    assert (cmds / "my-custom.md").read_text() == "user", \
        "User-owned slash commands must never be touched"


def test_uninstall_rules_preserves_files_without_marker(
    isolated_home: Path,
) -> None:
    """Rules without the `missioncache-plugin:managed` marker are user-owned."""
    rules_dir = isolated_home / ".claude" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "managed.md").write_text(
        "<!-- missioncache-plugin:managed -->\n# orbit content\n"
    )
    (rules_dir / "user-rule.md").write_text("# my own rule, no marker\n")

    installers.uninstall_rules(_make_ctx())

    assert not (rules_dir / "managed.md").exists(), \
        "Files with the orbit-managed marker should be removed"
    assert (rules_dir / "user-rule.md").exists(), \
        "User-owned rule files (no marker) must be preserved"


def test_uninstall_rules_removes_symlinks_pointing_at_repo(
    isolated_home: Path, tmp_path: Path
) -> None:
    """Symlinks that point at a repo rules/ dir are missioncache-installed and removable."""
    repo_rules = tmp_path / "repo" / "rules"
    repo_rules.mkdir(parents=True)
    src = repo_rules / "managed.md"
    src.write_text("# rule")

    rules_dir = isolated_home / ".claude" / "rules"
    rules_dir.mkdir(parents=True)
    (rules_dir / "managed.md").symlink_to(src)

    installers.uninstall_rules(_make_ctx())

    assert not (rules_dir / "managed.md").exists(), \
        "Symlink to repo rules should be removed"


def test_uninstall_preserves_user_data_directory(isolated_home: Path) -> None:
    """Uninstalling components must never touch ~/.missioncache/ (project data)."""
    orbit_data = isolated_home / ".missioncache" / "active" / "sample"
    orbit_data.mkdir(parents=True)
    (orbit_data / "sample-context.md").write_text("project state")

    ctx = _make_ctx()
    installers.uninstall_rules(ctx)
    installers.uninstall_user_commands(ctx)
    installers.uninstall_statusline(ctx)

    assert (orbit_data / "sample-context.md").read_text() == "project state", \
        "User project data in ~/.missioncache/ must survive an uninstall"


# ---------------------------------------------------------------------------
# _pipx_install command construction
# ---------------------------------------------------------------------------


def test_uv_install_refreshes_the_index(monkeypatch: pytest.MonkeyPatch) -> None:
    """The uv fallback must pass --refresh alongside --force.

    --force reinstalls but resolves from uv's cached index metadata, so an
    --update run shortly after a release reinstalls the version the user
    already had and reports success. Measured on 2026-08-19 minutes after
    publishing: --force alone kept missioncache-dashboard at 1.0.17 and
    missioncache-auto at 1.0.4, --force --refresh took 1.0.18 and 1.0.5 in
    the same minute.
    """
    captured: list[list[str]] = []
    monkeypatch.setattr(installers.shutil, "which", lambda name: None if name == "pipx" else "/usr/bin/uv")
    monkeypatch.setattr(installers, "_has_pipx_module", lambda: False)
    monkeypatch.setattr(
        installers.subprocess_utils, "run_streaming", lambda cmd, **kw: captured.append(cmd)
    )

    installers._pipx_install("missioncache-dashboard")

    assert captured, "no command was run"
    cmd = captured[0]
    assert cmd[:4] == ["uv", "tool", "install", "missioncache-dashboard"]
    assert "--force" in cmd
    assert "--refresh" in cmd, (
        "without --refresh an update run right after a release silently "
        f"reinstalls the old version; got {cmd}"
    )


# ---------------------------------------------------------------------------
# pipx dist-name literals - rename tripwires
# ---------------------------------------------------------------------------
#
# install_dashboard / install_missioncache_db call
# _pipx_install(<dist-name>) in pypi mode. The dist-name literal is the
# string that goes to PyPI; a botched mechanical rename here (e.g.
# "missioncache-dashboard" silently rewritten to "missioncache-dashboard" before
# the PyPI package is republished) would survive every other gate. These
# tests pin the EXACT literal each installer passes.

def _windows_tool_install(monkeypatch: pytest.MonkeyPatch, running):
    """`_pipx_install` on Windows, where the process check reports ``running``
    (a list, or None when the check itself failed)."""
    monkeypatch.setattr(installers.sys, "platform", "win32")
    monkeypatch.setattr(installers.shutil, "which", lambda name: None if name == "pipx" else "uv.exe")
    monkeypatch.setattr(installers, "_has_pipx_module", lambda: False)
    probed: list = []

    def probe(*, roots=None, quiet=False):
        probed.append(roots)
        return running

    monkeypatch.setattr(installers, "_windows_tool_processes", probe)
    ran: list[list[str]] = []
    monkeypatch.setattr(installers.subprocess_utils, "run_streaming", lambda cmd, **kw: ran.append(cmd))
    return probed, ran


@pytest.mark.parametrize("package", ["mcp-missioncache", "missioncache-dashboard", "missioncache-db"])
def test_a_tool_a_program_is_running_is_left_alone_on_windows(
    monkeypatch: pytest.MonkeyPatch, package: str
) -> None:
    """Windows, 2026-12-02: `uv tool install --force` under a running
    mcp-missioncache deleted its site-packages and failed on Scripts with
    "Access is denied", leaving no working tool. A program running from the
    tool's own folder stops the install before uv touches it, and the error
    names the program and what to do."""
    probed, ran = _windows_tool_install(monkeypatch, [(50388, "python.exe")])

    with pytest.raises(installers.ToolBusy) as info:
        installers._pipx_install(package)

    assert ran == []
    assert isinstance(info.value, installers.subprocess_utils.CommandFailed)
    assert "python.exe (pid 50388)" in info.value.stderr
    assert "missioncache-install --update" in info.value.stderr
    assert probed and all(package in root for root in probed[0])
    assert not any(other in root for root in probed[0] for other in ("missioncache-dashboard",) if other != package)


def test_a_tool_nobody_runs_is_installed_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    _, ran = _windows_tool_install(monkeypatch, [])
    installers._pipx_install("missioncache-db")
    assert ran and ran[0][:4] == ["uv", "tool", "install", "missioncache-db"]


def test_a_failed_process_check_does_not_stop_the_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """"Could not check" is no proof that something runs, so the install goes
    ahead as it did before the check existed."""
    _, ran = _windows_tool_install(monkeypatch, None)
    installers._pipx_install("missioncache-db")
    assert ran and ran[0][:4] == ["uv", "tool", "install", "missioncache-db"]


def test_the_process_check_runs_only_on_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    probed, ran = _windows_tool_install(monkeypatch, [(1, "python.exe")])
    monkeypatch.setattr(installers.sys, "platform", "darwin")
    installers._pipx_install("missioncache-db")
    assert probed == []
    assert ran


@pytest.mark.parametrize(
    "installer_name, expected_dist",
    [
        ("install_dashboard", "missioncache-dashboard"),
        ("install_missioncache_db", "missioncache-db"),
    ],
)
def test_pypi_installer_passes_exact_dist_name(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    installer_name: str,
    expected_dist: str,
) -> None:
    """In pypi mode, each installer must pass its exact PyPI dist-name literal.

    Rename tripwire: if the source rename sweep changes the literal at the
    call-site without updating these tests, the parametrize id reveals the
    exact installer that drifted.
    """
    captured: list[str] = []

    def fake_pipx_install(package: str) -> None:
        captured.append(package)

    monkeypatch.setattr(installers, "_pipx_install", fake_pipx_install)
    # Neutralize the side-effects that follow _pipx_install in install_dashboard
    # so the test exercises the install path without trying to actually find
    # the entry-point binary on PATH.
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)

    installer = getattr(installers, installer_name)
    installer(_make_ctx(mode="pypi"))

    assert captured == [expected_dist], (
        f"{installer_name} must call _pipx_install exactly once with "
        f"the literal {expected_dist!r}, got {captured!r}"
    )


def test_install_dashboard_records_state_with_pypi_dist_path(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """install_dashboard records the dashboard component in state after pipx install."""
    captured: list[str] = []
    monkeypatch.setattr(
        installers, "_pipx_install", lambda pkg: captured.append(pkg)
    )
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)

    installers.install_dashboard(_make_ctx(mode="pypi"))

    assert captured == ["missioncache-dashboard"]
    components = state.load().get("components", {})
    assert "dashboard" in components, \
        "install_dashboard must record the dashboard component in state"
    assert components["dashboard"]["mode"] == "pypi"


def test_install_missioncache_db_records_state_under_missioncache_db_key(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """install_missioncache_db records under the `missioncache_db` state key (rename tripwire)."""
    captured: list[str] = []
    monkeypatch.setattr(
        installers, "_pipx_install", lambda pkg: captured.append(pkg)
    )
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)

    installers.install_missioncache_db(_make_ctx(mode="pypi"))

    assert captured == ["missioncache-db"]
    components = state.load().get("components", {})
    assert "missioncache_db" in components, \
        "install_missioncache_db must record state under the literal key 'missioncache_db'"


@pytest.mark.parametrize(
    "installer_name, expected_dist",
    [
        ("uninstall_dashboard", "missioncache-dashboard"),
        ("uninstall_missioncache_db", "missioncache-db"),
    ],
)
def test_pypi_uninstaller_passes_exact_dist_name(
    isolated_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    installer_name: str,
    expected_dist: str,
) -> None:
    """In pypi mode, each uninstaller must pass the same exact dist-name literal.

    The PyPI dist-name on install MUST equal the dist-name on uninstall - any
    drift between the two strands the user with an orphaned pipx package.
    """
    captured: list[str] = []
    monkeypatch.setattr(
        installers, "_pipx_uninstall", lambda pkg: captured.append(pkg)
    )
    # Avoid spawning `missioncache-dashboard uninstall-service` for the dashboard
    # uninstall path.
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)

    uninstaller = getattr(installers, installer_name)
    uninstaller(_make_ctx(mode="pypi"))

    assert captured == [expected_dist], (
        f"{installer_name} must call _pipx_uninstall exactly once with "
        f"the literal {expected_dist!r}, got {captured!r}"
    )


def test_write_local_marketplace_json_idempotent(tmp_path: Path) -> None:
    """Re-running the local installer must not duplicate the plugin entry. The
    dedupe check keys on the entry `name`; if it looks for a different name than
    the one written, every re-run appends a duplicate and marketplace.json grows
    unbounded.
    """
    mp = tmp_path / ".claude-plugin" / "marketplace.json"
    mp.parent.mkdir(parents=True)

    installers._write_local_marketplace_json(mp)
    installers._write_local_marketplace_json(mp)

    names = [p["name"] for p in json.loads(mp.read_text())["plugins"]]
    assert names.count("missioncache") == 1, f"duplicate plugin entries: {names}"


def test_install_plugin_local_symlink_matches_marketplace_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plugin symlink directory name must equal the marketplace entry's
    `source` basename. If they diverge, Claude resolves the entry's source to a
    path with no symlink and the install is broken. This couples the two sides
    that a half-applied rename pulled apart (symlink at plugins/X, source
    ./plugins/Y).
    """
    mkt = tmp_path / "local-marketplace"
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(installers, "MARKETPLACE_DIR", mkt)
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)
    monkeypatch.setattr(installers.settings, "enable_plugin", lambda *_a, **_k: None)

    # No Claude CLI on this machine: the marketplace is laid out, then the
    # registration is skipped.
    with pytest.raises(installers.Skipped):
        installers._install_plugin_local(_make_ctx(mode="local", repo_root=repo))

    entry = json.loads(
        (mkt / ".claude-plugin" / "marketplace.json").read_text()
    )["plugins"][0]
    source_name = Path(entry["source"]).name
    symlink = mkt / "plugins" / source_name
    assert symlink.is_symlink(), (
        f"marketplace source is ./plugins/{source_name} but no symlink exists "
        f"there - install/marketplace plugin names diverged"
    )
    assert _same_link_target(symlink, repo)


def test_install_plugin_local_declares_the_marketplace_before_installing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claude Code refuses the plugin symlink in a marketplace it knows only
    from an older registration, so the local install declares the marketplace
    with `marketplace add` first, and only then installs the plugin."""
    mkt = tmp_path / "local-marketplace"
    repo = tmp_path / "repo"
    repo.mkdir()
    calls: list[list[str]] = []
    monkeypatch.setattr(installers, "MARKETPLACE_DIR", mkt)
    monkeypatch.setattr(installers.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(installers.settings, "enable_plugin", lambda *_a, **_k: None)
    monkeypatch.setattr(installers.subprocess_utils, "run", lambda cmd, *a, **k: calls.append(cmd))

    installers._install_plugin_local(_make_ctx(mode="local", repo_root=repo))

    assert calls == [
        ["claude", "plugins", "marketplace", "add", str(mkt)],
        ["claude", "plugins", "install", installers.PLUGIN_ID_LOCAL],
    ]


# ---------------------------------------------------------------------------
# Uninstall/update honor the RECORDED install mode, not the CWD-derived mode
# ---------------------------------------------------------------------------

def test_uninstall_dashboard_uses_recorded_pypi_mode_over_ctx(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A pypi-installed dashboard is pipx-uninstalled even when uninstall runs
    from a clone (ctx.mode='local'). The recorded per-component mode wins."""
    state.record_component("dashboard", {"mode": "pypi", "service": "none", "port": 8787})
    captured: list[str] = []
    monkeypatch.setattr(installers, "_pipx_uninstall", lambda pkg: captured.append(pkg))
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)

    installers.uninstall_dashboard(_make_ctx(mode="local"))

    assert captured == ["missioncache-dashboard"], (
        "recorded pypi mode must drive the pipx uninstall despite ctx.mode='local'"
    )


def test_uninstall_dashboard_skips_pipx_for_recorded_local_mode(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An editable (local) install is never pipx-uninstalled even when uninstall
    runs from outside the clone (ctx.mode='pypi')."""
    state.record_component("dashboard", {"mode": "local", "service": "none", "port": 8787})
    captured: list[str] = []
    monkeypatch.setattr(installers, "_pipx_uninstall", lambda pkg: captured.append(pkg))
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)

    installers.uninstall_dashboard(_make_ctx(mode="pypi"))

    assert captured == [], (
        "recorded local (editable) mode must not attempt a pipx uninstall "
        "despite ctx.mode='pypi'"
    )


def test_update_all_reinstalls_in_recorded_mode(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """update run from a clone (ctx.mode='local') reinstalls a pypi install in
    pypi mode - the recorded install mode is authoritative, not the CWD."""
    state.set_mode("pypi")
    state.record_component("dashboard", {"mode": "pypi"})
    captured_modes: list[str] = []
    monkeypatch.setattr(
        installers,
        "install_components",
        lambda comps, ctx: captured_modes.append(ctx.mode) or [],
    )

    installers.update_all(_make_ctx(mode="local", repo_root=isolated_home))

    assert captured_modes == ["pypi"], (
        "update must reinstall in the recorded mode, not the CWD-derived mode"
    )


# ---------------------------------------------------------------------------
# install_components: per-component error isolation
# ---------------------------------------------------------------------------

def test_install_components_isolates_failure_and_continues(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CommandFailed in one installer is reported; later independent components
    still run. install_components returns the list of failed components."""
    calls: list[str] = []

    def make_ok(name: str):
        def _inst(ctx: installers.InstallContext) -> None:
            calls.append(name)
        return _inst

    def boom(ctx: installers.InstallContext) -> None:
        calls.append("dashboard")
        raise subprocess_utils.CommandFailed(["pipx", "install", "x"], 1, "", "boom")

    monkeypatch.setattr(
        installers,
        "_INSTALLERS",
        {"plugin": make_ok("plugin"), "dashboard": boom, "rules": make_ok("rules")},
    )

    failed = installers.install_components(["plugin", "dashboard", "rules"], _make_ctx())

    assert failed == ["dashboard"]
    assert calls == ["plugin", "dashboard", "rules"], (
        "components after the failed one must still be installed"
    )


def test_install_components_propagates_non_command_errors(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only CommandFailed is isolated; a real bug (any other exception) still
    surfaces so it is not silently swallowed."""
    def boom(ctx: installers.InstallContext) -> None:
        raise RuntimeError("programming bug")

    monkeypatch.setattr(installers, "_INSTALLERS", {"plugin": boom})

    with pytest.raises(RuntimeError):
        installers.install_components(["plugin"], _make_ctx())


# ---------------------------------------------------------------------------
# Plugin: enable/record only after the CLI install actually succeeds
# ---------------------------------------------------------------------------

def test_install_plugin_pypi_enables_only_after_successful_install(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """settings.enable_plugin must run AFTER `claude plugins install` succeeds."""
    events: list[tuple[str, object]] = []
    monkeypatch.setattr(installers.shutil, "which", lambda _name: "/usr/bin/claude")

    def fake_run(cmd, **kwargs):
        events.append(("run", tuple(cmd)))
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    monkeypatch.setattr(installers.subprocess_utils, "run", fake_run)
    monkeypatch.setattr(
        installers.settings, "enable_plugin", lambda pid: events.append(("enable", pid))
    )

    installers._install_plugin_pypi()

    install_idx = next(
        i for i, e in enumerate(events) if e[0] == "run" and "install" in e[1]
    )
    enable_idx = next(i for i, e in enumerate(events) if e[0] == "enable")
    assert enable_idx > install_idx, "enable must not precede the plugins-install command"


def test_install_plugin_pypi_does_not_enable_on_failed_install(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failing `claude plugins install` leaves no phantom enabledPlugins entry."""
    monkeypatch.setattr(installers.shutil, "which", lambda _name: "/usr/bin/claude")
    enabled: list[str] = []

    def fake_run(cmd, **kwargs):
        if "install" in cmd:
            raise subprocess_utils.CommandFailed(list(cmd), 1, "", "no such package")
        return subprocess.CompletedProcess(list(cmd), 0, "", "")

    monkeypatch.setattr(installers.subprocess_utils, "run", fake_run)
    monkeypatch.setattr(installers.settings, "enable_plugin", lambda pid: enabled.append(pid))

    with pytest.raises(subprocess_utils.CommandFailed):
        installers._install_plugin_pypi()

    assert enabled == [], "enable_plugin must not run when the install command fails"


def test_install_plugin_local_failure_skips_enable_and_state(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failing local `claude plugins install` must not enable the plugin, must
    not record it in state, and must not report success (propagates instead)."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(installers, "MARKETPLACE_DIR", tmp_path / "mkt")
    monkeypatch.setattr(installers.shutil, "which", lambda _name: "/usr/bin/claude")
    enabled: list[str] = []
    monkeypatch.setattr(installers.settings, "enable_plugin", lambda pid: enabled.append(pid))

    def fake_run(cmd, **kwargs):
        raise subprocess_utils.CommandFailed(list(cmd), 1, "", "boom")

    monkeypatch.setattr(installers.subprocess_utils, "run", fake_run)

    with pytest.raises(subprocess_utils.CommandFailed):
        installers.install_plugin(_make_ctx(mode="local", repo_root=repo))

    assert enabled == [], "local plugin install failure must not enable the plugin"
    assert "plugin" not in state.load().get("components", {}), (
        "a failed plugin install must not be recorded as installed"
    )


# ---------------------------------------------------------------------------
# A part that was skipped, or that cannot run yet, is never shown as installed
# ---------------------------------------------------------------------------

def test_plugin_without_claude_cli_is_skipped_and_retried_by_update(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Without the Claude CLI nothing registers the plugin, so it is reported
    as skipped, state does not list it as installed, and `--update` picks it
    up again, which is what the skip message tells the user to run."""
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)
    ctx = _make_ctx()

    failed = installers.install_components(["plugin"], ctx)

    assert failed == [], "a skip is not a failure"
    assert "plugin" in ctx.skipped and "Claude Code CLI not found" in ctx.skipped["plugin"]
    assert "plugin" not in state.installed_components()
    assert "plugin" in state.failed_components(), "--update retries only what state remembers"
    out = capsys.readouterr().out
    assert "Core plugin installed" not in out
    assert "--update" in out


def test_plugin_without_uv_is_not_reported_as_working(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The plugin's hooks and MCP server start through uv. Registered without
    uv, it is listed as needing a step, not as installed."""
    monkeypatch.setattr(installers.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(
        installers.subprocess_utils, "run",
        lambda cmd, **k: subprocess.CompletedProcess(list(cmd), 0, "", ""),
    )
    monkeypatch.setattr(installers.settings, "enable_plugin", lambda pid: None)
    monkeypatch.setattr(installers, "_warm_hook_interpreter", lambda: False)
    ctx = _make_ctx()

    installers.install_components(["plugin"], ctx)

    assert "uv" in ctx.needs_action["plugin"]
    assert ctx.skipped == {}
    assert "Core plugin installed" not in capsys.readouterr().out


def test_component_whose_installer_installed_nothing_is_not_counted(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installer that warns and returns (a missing Codex CLI, for one)
    records nothing. The summary must not count it as installed."""
    monkeypatch.setattr(
        installers,
        "_INSTALLERS",
        {
            "rules": lambda ctx: state.record_component("rules", {}),
            "codex": lambda ctx: None,
        },
    )
    ctx = _make_ctx()

    failed = installers.install_components(["rules", "codex"], ctx)

    assert failed == []
    assert ctx.untouched == ["codex"]
    assert ctx.skipped == {}
    assert "codex" not in state.failed_components(), "only a skip that asks for --update is retried"


def test_dashboard_service_registration_reports_whether_it_happened(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dashboard binary missing from PATH means no service was registered."""
    monkeypatch.setattr(installers.shutil, "which", lambda _name: None)
    assert installers._register_dashboard_service(8787) is False

    monkeypatch.setattr(installers.shutil, "which", lambda _name: "/x/missioncache-dashboard")
    monkeypatch.setattr(installers.subprocess_utils, "run_streaming", lambda cmd, **k: None)
    assert installers._register_dashboard_service(8787) is True

    def refuse(cmd, **k):
        raise subprocess_utils.CommandFailed(list(cmd), 1, "", "refused")

    monkeypatch.setattr(installers.subprocess_utils, "run_streaming", refuse)
    assert installers._register_dashboard_service(8787) is False


# ---------------------------------------------------------------------------
# A first statusline install asks before the sign-in token is ever read
# ---------------------------------------------------------------------------

def _stored_usage_api() -> object:
    path = settings._dashboard_config_file()
    if not path.exists():
        return "no config file"
    return json.loads(path.read_text()).get("statusline", {}).get("usage_api", "not stored")


def test_first_statusline_install_leaves_the_token_read_off_by_default(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ask_yn returns its default when there is no terminal, and the default is no."""
    asked: list[tuple[str, bool]] = []

    def default_answer(prompt: str, default: bool = True) -> bool:
        asked.append((prompt, default))
        return default

    monkeypatch.setattr("missioncache_install.ui.ask_yn", default_answer)

    assert installers.install_statusline(_make_ctx()) is True

    assert len(asked) == 1 and asked[0][1] is False, "asked once, with no as the default"
    assert _stored_usage_api() is False


def test_first_statusline_install_turns_it_on_when_the_user_says_yes(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: True)
    assert installers.install_statusline(_make_ctx()) is True
    assert _stored_usage_api() is True


def test_yes_flag_does_not_grant_the_token_read(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--yes` answers the install's own confirmations. It is not consent to
    read a sign-in token."""
    monkeypatch.setattr(
        "missioncache_install.ui.ask_yn",
        lambda *a, **k: pytest.fail("--yes must not prompt"),
    )
    assert installers.install_statusline(_make_ctx(assume_yes=True)) is True
    assert _stored_usage_api() is False


def test_a_new_user_replacing_another_statusline_is_asked_too(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_existing_statusline("my-custom-statusline")
    answers = {"Replace": True}
    monkeypatch.setattr(
        "missioncache_install.ui.ask_yn",
        lambda prompt, default=True: answers.get(prompt.split()[0], default),
    )
    assert installers.install_statusline(_make_ctx()) is True
    assert _stored_usage_api() is False


@pytest.mark.parametrize("updating", [True, False])
@pytest.mark.parametrize("signal", ["its command is wired", "state records it"])
def test_an_install_that_already_has_the_statusline_keeps_what_it_shows(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, updating: bool, signal: str
) -> None:
    """An update, or a re-run of the installer, must not take the model limit
    and extra credits away from someone who already sees them. Either sign of
    an existing statusline is enough on its own."""
    if signal == "its command is wired":
        _write_existing_statusline("missioncache-statusline")
    else:
        state.record_component("statusline", {"command": "missioncache-statusline", "backup": None})
    monkeypatch.setattr(
        "missioncache_install.ui.ask_yn",
        lambda *a, **k: pytest.fail("an existing install must not be asked"),
    )
    ctx = _make_ctx()
    ctx.updating = updating

    assert installers.install_statusline(ctx) is True

    assert _stored_usage_api() == "no config file", "nothing stored, so the default (on) stays"


def test_an_update_that_installs_the_statusline_for_the_first_time_asks_too(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--update` retries a statusline that was skipped earlier. That is still
    its first install, so the answer is still needed, and still defaults to no."""
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda prompt, default=True: default)
    ctx = _make_ctx()
    ctx.updating = True

    assert installers.install_statusline(ctx) is True

    assert _stored_usage_api() is False


def _statusline_is_wired() -> bool:
    return "statusLine" in settings.load() or "statusline" in state.installed_components()


def test_an_answer_that_cannot_be_saved_leaves_the_statusline_unwired(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The statusline uses the sign-in unless a stored "no" says otherwise.
    Wired without that "no" on disk, it would use it against the answer."""
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: False)

    def disk_full(key: str, value: object) -> None:
        raise OSError("No space left on device")

    monkeypatch.setattr(installers.settings, "set_statusline_option", disk_full)

    with pytest.raises(installers.Skipped) as skipped:
        installers.install_statusline(_make_ctx())

    assert "No space left on device" in str(skipped.value)
    assert not _statusline_is_wired()


def test_a_settings_file_that_is_not_json_is_left_alone(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It is the user's file. The installer does not replace it to store one key."""
    path = settings._dashboard_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"jira_urls": {"PROJ-": "https://example.com/"},  oops')
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: False)

    with pytest.raises(installers.Skipped):
        installers.install_statusline(_make_ctx())

    assert path.read_text() == '{"jira_urls": {"PROJ-": "https://example.com/"},  oops'
    assert not _statusline_is_wired()


def test_a_statusline_too_old_to_honor_the_answer_is_not_wired(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A statusline from before the setting ignores it and uses the sign-in
    whatever was answered, so the question would be a false promise."""
    monkeypatch.setattr(installers, "_statusline_knows", lambda option: False)
    monkeypatch.setattr(
        "missioncache_install.ui.ask_yn",
        lambda *a, **k: pytest.fail("asked a question whose answer cannot take effect"),
    )

    with pytest.raises(installers.Skipped) as skipped:
        installers.install_statusline(_make_ctx())

    assert "--update" in str(skipped.value)
    assert not _statusline_is_wired()
    assert _stored_usage_api() == "no config file"


def test_a_statusline_that_cannot_be_asked_is_not_wired(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Not on this shell's PATH: Claude Code's PATH may still find an older
    copy, which would use the sign-in after a "no". The install waits until
    the statusline itself says it knows the setting."""
    monkeypatch.setattr(installers, "_statusline_knows", lambda option: None)
    monkeypatch.setattr(
        "missioncache_install.ui.ask_yn",
        lambda *a, **k: pytest.fail("asked a question whose answer cannot be checked"),
    )

    with pytest.raises(installers.Skipped) as skipped:
        installers.install_statusline(_make_ctx())

    assert "PATH" in str(skipped.value)
    # `--update` never replaces a statusline the person set up themselves, so
    # the way back is the flag that asks again.
    assert "missioncache-install --statusline" in str(skipped.value)
    assert not _statusline_is_wired()


def test_uninstall_leaves_a_statusline_that_is_not_ours(isolated_home: Path) -> None:
    """The person's own command may be there because an install stopped before
    replacing it, or because they set it up after MissionCache's."""
    _write_existing_statusline("my-own-status --short")
    state.record_component("statusline", {"mode": "pypi"})

    installers.uninstall_statusline(_make_ctx())

    assert settings.load()["statusLine"]["command"] == "my-own-status --short"
    assert "statusline" not in state.installed_components()


def test_uninstall_removes_our_statusline(isolated_home: Path) -> None:
    _write_existing_statusline("missioncache-statusline")
    state.record_component("statusline", {"mode": "pypi"})

    installers.uninstall_statusline(_make_ctx())

    assert "statusLine" not in settings.load()


def test_uninstall_after_an_install_that_stopped_leaves_the_persons_statusline(
    isolated_home: Path,
) -> None:
    """They agreed to replace their own command, the install stopped before
    doing it, and they then asked to uninstall. Nothing of ours is there."""
    _write_existing_statusline("my-own-status --short")
    state.update_failures(attempted=["statusline"], failed=["statusline"])

    installers.uninstall_components(["statusline"], _make_ctx())

    assert settings.load()["statusLine"]["command"] == "my-own-status --short"
    assert state.failed_components() == []


def _claude_calls(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []
    monkeypatch.setattr("missioncache_install.installers.shutil.which", lambda name: "/usr/bin/claude")
    monkeypatch.setattr(
        "missioncache_install.installers.subprocess_utils.run", lambda cmd, **k: calls.append(cmd)
    )
    return calls


def test_uninstalling_a_failed_local_plugin_leaves_the_marketplace_plugin(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed install left no record. A maintainer's machine can have the
    marketplace plugin next to the clone, and that one was never ours to remove."""
    state.set_mode("local")
    state.update_failures(attempted=["plugin"], failed=["plugin"])
    calls = _claude_calls(monkeypatch)

    installers.uninstall_plugin(_make_ctx("local", repo_root=isolated_home))

    assert calls == [["claude", "plugins", "uninstall", installers.PLUGIN_ID_LOCAL]]


def test_uninstalling_a_recorded_plugin_follows_its_own_record(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state.set_mode("local")   # the last run was a maintainer one
    state.record_component("plugin", {"mode": "marketplace"})
    calls = _claude_calls(monkeypatch)

    installers.uninstall_plugin(_make_ctx())

    assert calls == [["claude", "plugins", "uninstall", installers.PLUGIN_ID_PYPI]]


def test_a_plugin_that_was_never_registered_gets_no_remove_it_yourself_advice(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The docs send a person without Claude Code here to stop the retry."""
    monkeypatch.setattr("missioncache_install.installers.shutil.which", lambda name: None)
    state.update_failures(attempted=["plugin"], failed=["plugin"])

    installers.uninstall_components(["plugin"], _make_ctx())

    out = capsys.readouterr().out
    assert "remove manually" not in out
    assert "will no longer try: plugin" in out


def test_a_registered_plugin_without_the_cli_still_gets_the_advice(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("missioncache_install.installers.shutil.which", lambda name: None)
    settings.enable_plugin(installers.PLUGIN_ID_PYPI)

    installers.uninstall_plugin(_make_ctx())

    assert "remove manually" in capsys.readouterr().out
    assert installers.PLUGIN_ID_PYPI not in settings.load().get("enabledPlugins", {})


def _legacy_statusline_script() -> Path:
    script = Path.home() / ".claude" / "scripts" / "statusline.py"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text("# the statusline an old setup installed\n")
    return script


def test_an_install_that_stops_leaves_the_old_statusline_script_working(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person's settings may still run that script. It goes only once the
    new command is in its place."""
    script = _legacy_statusline_script()
    monkeypatch.setattr(installers, "_statusline_knows", lambda option: False)

    with pytest.raises(installers.Skipped):
        installers.install_statusline(_make_ctx())

    assert script.read_text() == "# the statusline an old setup installed\n"


def test_a_finished_install_retires_the_old_statusline_script(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    script = _legacy_statusline_script()
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: False)

    assert installers.install_statusline(_make_ctx()) is True

    assert not script.exists()
    assert script.with_suffix(".py.bak").exists(), "kept as a backup, not deleted"


class TestStatuslineKnows:
    """The question the installer puts to the installed statusline."""

    def _answer(self, monkeypatch, stdout="", returncode=0, found="/x/missioncache-statusline"):
        monkeypatch.setattr(installers.shutil, "which", lambda _name: found)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return subprocess.CompletedProcess(cmd, returncode, stdout, "")

        monkeypatch.setattr(installers.subprocess, "run", fake_run)
        return calls

    def test_a_current_statusline_names_the_setting(self, monkeypatch):
        calls = self._answer(monkeypatch, stdout="codex\nusage_api\nclaude_status\n")
        assert _REAL_STATUSLINE_KNOWS("usage_api") is True
        assert calls[0][0] == ["/x/missioncache-statusline", "--options"]
        assert calls[0][1]["stdin"] == subprocess.DEVNULL, "an older one would wait on stdin"

    def test_an_older_statusline_prints_nothing(self, monkeypatch):
        """Measured on release 1.0.32: exit 0 and no output."""
        self._answer(monkeypatch, stdout="")
        assert _REAL_STATUSLINE_KNOWS("usage_api") is False

    def test_a_name_that_only_contains_the_setting_does_not_count(self, monkeypatch):
        self._answer(monkeypatch, stdout="not_usage_api_at_all\n")
        assert _REAL_STATUSLINE_KNOWS("usage_api") is False

    def test_no_statusline_on_path_is_unknown(self, monkeypatch):
        self._answer(monkeypatch, found=None)
        assert _REAL_STATUSLINE_KNOWS("usage_api") is None

    def test_a_statusline_that_fails_to_run_is_unknown(self, monkeypatch):
        self._answer(monkeypatch, stdout="usage_api", returncode=1)
        assert _REAL_STATUSLINE_KNOWS("usage_api") is None


def test_the_answer_is_stored_without_touching_other_settings(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = settings._dashboard_config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"jira_urls": {"PROJ-": "https://example.com/"}, "statusline": {"codex": False}}))
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda *a, **k: False)

    assert installers.install_statusline(_make_ctx()) is True

    stored = json.loads(path.read_text())
    assert stored["jira_urls"] == {"PROJ-": "https://example.com/"}
    assert stored["statusline"] == {"codex": False, "usage_api": False}


def test_a_value_the_dashboard_wrote_on_its_own_is_not_an_answer(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Saving any dashboard setting writes the defaults to the file, and the
    default is on. Nobody was asked, so the first statusline install asks."""
    settings.set_statusline_option("usage_api", True)
    monkeypatch.setattr("missioncache_install.ui.ask_yn", lambda prompt, default=True: default)

    assert installers.install_statusline(_make_ctx()) is True

    assert _stored_usage_api() is False


def test_summary_counts_only_what_was_installed(
    isolated_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One rule for both entry points: a failed, skipped or absent part gets no check mark."""
    ctx = _make_ctx()
    ctx.skipped["plugin"] = "Claude Code CLI not found"
    ctx.untouched.append("codex")

    installers.print_summary(["plugin", "rules", "dashboard", "codex"], ["dashboard"], ctx)

    out = capsys.readouterr().out
    assert out.count("✓") == 1, "only Rules was installed"
    assert "skipped: Claude Code CLI not found" in out
    assert "Codex MCP - left as it was" in out
    assert "Dashboard" not in out, "a failed part is reported by the failure line, not listed here"


def test_a_part_installed_by_an_earlier_run_is_not_counted_as_installed_now(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Codex was set up once, and its CLI is gone today: the installer warns
    and returns. The old record must not earn a check mark for this run."""
    state.record_component("codex", {"command": "mcp-missioncache"})
    monkeypatch.setattr(
        installers,
        "_INSTALLERS",
        {"rules": lambda ctx: state.record_component("rules", {}), "codex": lambda ctx: None},
    )
    ctx = _make_ctx()

    installers.install_components(["rules", "codex"], ctx)

    assert ctx.untouched == ["codex"]
    assert "codex" in state.installed_components(), "the old record itself stays"


def _fake_statusline(folder: Path) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    exe = folder / "missioncache-statusline"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    return exe


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable bits")
def test_two_statusline_copies_on_path_are_named_first_one_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """An old copy earlier on PATH hides the one an update just installed.
    The install says which one Claude Code runs and where the other is."""
    old = _fake_statusline(tmp_path / "old")
    new = _fake_statusline(tmp_path / "new")
    link_dir = tmp_path / "link"
    link_dir.mkdir()
    (link_dir / "missioncache-statusline").symlink_to(new)  # same file as new
    monkeypatch.setenv("PATH", os.pathsep.join([str(old.parent), str(link_dir), str(new.parent)]))
    assert installers._statusline_copies() == [str(old), str(link_dir / "missioncache-statusline")]
    installers._warn_about_other_statusline_copies()
    assert "2 copies of missioncache-statusline" in capsys.readouterr().out


def test_on_windows_the_copy_warning_says_to_rewire_before_removing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Windows settings.json holds the first copy's full path, so removing
    that copy first would leave Claude Code running a missing file."""
    monkeypatch.setattr(installers, "_statusline_copies", lambda: ["C:/old/ms.exe", "C:/new/ms.exe"])
    monkeypatch.setattr(installers.sys, "platform", "win32")
    installers._warn_about_other_statusline_copies()
    out = " ".join(capsys.readouterr().out.split())
    assert "run missioncache-install --statusline again, then remove the old one" in out
    assert "remove it so the statusline stays current" not in out


@pytest.mark.skipif(os.name == "nt", reason="POSIX executable bits")
def test_one_statusline_copy_says_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    only = _fake_statusline(tmp_path / "only")
    monkeypatch.setenv("PATH", str(only.parent))
    installers._warn_about_other_statusline_copies()
    assert capsys.readouterr().out == ""
