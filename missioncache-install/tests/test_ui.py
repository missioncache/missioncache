"""Tests for missioncache_install.ui - colored output and interactive prompts."""

from __future__ import annotations

import sys

import pytest

from missioncache_install import ui


def test_ask_yn_returns_default_when_stdin_not_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    """Non-interactive stdin (CI, pipes) returns the default silently.

    This is what makes `missioncache-install --all` safe in CI pipelines.
    """
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert ui.ask_yn("Proceed?", default=True) is True
    assert ui.ask_yn("Proceed?", default=False) is False


def test_ask_yn_honors_affirmative_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """A TTY user typing 'y' returns True, regardless of default."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    assert ui.ask_yn("?", default=False) is True
    monkeypatch.setattr("builtins.input", lambda _: "Y")
    assert ui.ask_yn("?", default=False) is True


def test_ask_yn_honors_negative_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """A TTY user typing 'n' returns False, regardless of default."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "n")
    assert ui.ask_yn("?", default=True) is False


def test_ask_yn_empty_input_returns_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pressing Enter on an empty prompt selects the default answer."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "")
    assert ui.ask_yn("?", default=True) is True
    assert ui.ask_yn("?", default=False) is False


def test_ask_yn_handles_eof_as_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ctrl-D at the prompt returns the default instead of crashing."""
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def raise_eof(_prompt: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", raise_eof)
    assert ui.ask_yn("?", default=True) is True


def test_fail_exits_with_provided_code(capsys: pytest.CaptureFixture[str]) -> None:
    """ui.fail() exits with the given code and writes to stderr."""
    with pytest.raises(SystemExit) as exc_info:
        ui.fail("something broke", exit_code=3)
    assert exc_info.value.code == 3
    captured = capsys.readouterr()
    assert "something broke" in captured.err


def test_helper_functions_do_not_raise(capsys: pytest.CaptureFixture[str]) -> None:
    """Smoke test: info/success/warn/detail/step all print without raising."""
    ui.banner()
    ui.step(1, "hello")
    ui.info("info line")
    ui.success("success line")
    ui.warn("warn line")
    ui.detail("detail line")
    ui.success_banner()

    captured = capsys.readouterr()
    assert "hello" in captured.out
    assert "info line" in captured.out
    assert "success line" in captured.out
    assert "warn line" in captured.out


def test_summary_marks_skipped_and_not_working_parts(capsys: pytest.CaptureFixture[str]) -> None:
    """Only a part that was installed and works gets a check mark. A skipped
    part and a part that needs a step are listed with the reason, and the
    title no longer says the install is complete."""
    ui.success_banner(
        ["rules", "dashboard"],
        dashboard_port=8787,
        skipped={"plugin": "Claude Code CLI not found"},
        needs_action={"dashboard": "not running"},
    )
    out = capsys.readouterr().out
    assert "Install complete" not in out
    assert "skipped: Claude Code CLI not found" in out
    assert "Dashboard - not running" in out
    assert "http://localhost:8787" not in out, "no link to a dashboard that is not running"
    assert out.count("\u2713") == 1, "only Rules is installed and working"


def test_summary_of_a_clean_install_is_unchanged(capsys: pytest.CaptureFixture[str]) -> None:
    ui.success_banner(["rules", "dashboard"], dashboard_port=9999)
    out = capsys.readouterr().out
    assert "Install complete" in out
    assert "http://localhost:9999" in out
    assert out.count("\u2713") == 2


def test_summary_with_only_skipped_parts_still_prints(capsys: pytest.CaptureFixture[str]) -> None:
    ui.success_banner([], skipped={"plugin": "Claude Code CLI not found"})
    out = capsys.readouterr().out
    assert "Install complete" not in out
    assert "Core plugin" in out and "skipped" in out


def test_a_tool_that_is_not_on_this_machine_does_not_alarm(capsys: pytest.CaptureFixture[str]) -> None:
    """`--all` on a machine without Codex: the row is listed without a check
    mark, and the install still reads as complete."""
    ui.success_banner(["rules"], untouched=["codex"])
    out = capsys.readouterr().out
    assert "Install complete" in out
    assert "Codex MCP - left as it was" in out
    assert out.count("\u2713") == 1


def test_a_part_that_needs_a_step_is_enough_to_change_the_title(capsys: pytest.CaptureFixture[str]) -> None:
    """Nothing was skipped, and the dashboard still is not running."""
    ui.success_banner(["dashboard"], needs_action={"dashboard": "not running"})
    out = capsys.readouterr().out
    assert "Install complete" not in out
    assert "\u2713" not in out
