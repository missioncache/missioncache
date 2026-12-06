"""The Cache cell on the Session row.

Spec: the statusline docs, "Prompt cache fields" (Claude Code 2.1.251+,
miss causes 2.1.260+), and the cell design the maintainer approved on
2026-12-03: warm shows the hit ratio and the
clock time the cache expires, cold shows what the next turn re-caches, a miss
adds its count and last cause, and nothing shows before caching is observed.
"""

import json
import os
import subprocess
import sys
import time
from datetime import datetime

import missioncache_dashboard.statusline as mod

# 09:00 today, so the expiry half an hour later is drawn as a bare clock time.
NOW = datetime.now().replace(hour=9, minute=0, second=0, microsecond=0).timestamp()


def _pc(**kw):
    base = {"warm": True, "caching_observed": True, "ttl": "1h", "expires_at": NOW + 1800,
            "requests": 14, "misses": 0, "hit_ratio": 0.987,
            "last_miss_cause": None, "recache_tokens_if_cold": 312_000}
    base.update(kw)
    return base


def _clock(ts):
    return datetime.fromtimestamp(ts).strftime("%H:%M")


class TestFormatPromptCache:
    def test_absent_or_not_observed_shows_nothing(self):
        assert mod.format_prompt_cache(None, NOW) is None
        assert mod.format_prompt_cache({}, NOW) is None
        assert mod.format_prompt_cache(_pc(caching_observed=False), NOW) is None

    def test_warm_shows_hit_ratio_and_expiry_clock_time(self):
        text, warns = mod.format_prompt_cache(_pc(), NOW)
        assert text == f"98% until {_clock(NOW + 1800)}"
        assert warns is False

    def test_cold_shows_what_the_next_turn_recaches(self):
        text, warns = mod.format_prompt_cache(_pc(warm=False, expires_at=None), NOW)
        assert text == "cold, next turn re-caches 312K"
        assert warns is True

    def test_cold_after_compaction_has_no_size(self):
        # recache_tokens_if_cold is null right after a compaction.
        text, warns = mod.format_prompt_cache(
            _pc(warm=False, expires_at=None, recache_tokens_if_cold=None), NOW)
        assert text == "cold"
        assert warns is True

    def test_warm_flag_past_its_expiry_reads_cold(self):
        # Data from the last render can outlive expires_at; the clock decides.
        text, warns = mod.format_prompt_cache(_pc(expires_at=NOW - 5), NOW)
        assert text.startswith("cold")
        assert warns is True

    def test_miss_adds_count_and_last_cause(self):
        text, _ = mod.format_prompt_cache(
            _pc(misses=1, last_miss_cause={"causes": ["tools_changed"], "tools_added": 2}), NOW)
        assert text.endswith(", 1 miss (last: tools changed)")
        text, _ = mod.format_prompt_cache(
            _pc(misses=3, last_miss_cause={"causes": ["system_prompt_changed"]}), NOW)
        assert text.endswith(", 3 misses (last: system prompt changed)")

    def test_miss_without_a_known_cause_shows_the_count_only(self):
        text, _ = mod.format_prompt_cache(_pc(misses=2, last_miss_cause=None), NOW)
        assert text.endswith(", 2 misses")


_STDIN = {
    "session_id": "t", "model": {"display_name": "Opus"},
    "workspace": {"current_dir": os.getcwd()},
    "cost": {"total_duration_ms": 1000},
    "context": {"used_percentage": 10},
}


class TestCacheCellOnTheSessionRow:
    STDIN = _STDIN

    def _render(self, tmp_path, payload, statusline_cfg=None, columns=200):
        home = tmp_path / "home"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        cfg = {"statusline": statusline_cfg} if statusline_cfg is not None else {}
        (home / ".claude" / "missioncache-dashboard-config.json").write_text(json.dumps(cfg))
        env = dict(os.environ, HOME=str(home), USERPROFILE=str(home), NO_COLOR="1",
                   COLUMNS=str(columns))
        # No network in a test: every URL fails at once, as if offline.
        code = (
            "import urllib.request as u\n"
            "def _offline(*a, **k):\n    raise OSError('offline')\n"
            "u.urlopen = _offline\n"
            "import missioncache_dashboard.statusline as s\ns.main()\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", code],
            input=json.dumps(payload), capture_output=True, text=True, env=env, check=False)
        # A crash still exits 0 with a fallback line, which has no Context
        # cell. Without this, the "no Cache cell" tests pass on a crash.
        assert "Context:" in r.stdout, r.stdout + r.stderr
        return r.stdout

    def test_cell_comes_before_context_on_the_elapsed_row(self, tmp_path):
        payload = dict(self.STDIN, prompt_cache=_pc(expires_at=time.time() + 600))
        out = self._render(tmp_path, payload)
        row = next(line for line in out.splitlines() if "Elapsed:" in line)
        assert "Cache: 98% until" in row
        assert row.index("Cache:") < row.index("Context:")

    def test_a_narrow_terminal_puts_context_back_first(self, tmp_path):
        payload = dict(self.STDIN, prompt_cache=_pc(expires_at=time.time() + 600))
        out = self._render(tmp_path, payload, columns=70)
        row = next(line for line in out.splitlines() if "Elapsed:" in line)
        assert "Context: 0% (Estimated)" in row
        assert row.index("Context:") < row.index("Cach")

    def test_toggle_off_hides_the_cell(self, tmp_path):
        payload = dict(self.STDIN, prompt_cache=_pc(expires_at=time.time() + 600))
        out = self._render(tmp_path, payload, {"prompt_cache": False})
        assert "Cache:" not in out

    def test_no_object_no_cell(self, tmp_path):
        assert "Cache:" not in self._render(tmp_path, self.STDIN)


class TestUntrustedValues:
    """The object comes from stdin and reaches the terminal."""

    def test_unknown_cause_loses_control_characters_and_is_capped(self):
        pc = _pc(misses=1, last_miss_cause={"causes": ["\x1b]0;PWNED\x07\x1b[2J" + "x" * 200]})
        text, _ = mod.format_prompt_cache(pc, NOW)
        assert "\x1b" not in text and "\x07" not in text
        assert len(text.split("(last: ")[1]) <= 31

    def test_non_finite_numbers_do_not_break_the_cell(self):
        text, _ = mod.format_prompt_cache(_pc(hit_ratio=float("inf"), expires_at=1e400), NOW)
        assert text == "warm"
