"""Integration tests for TaskDB heartbeat and time-tracking system.

Tests use a real SQLite database in tmp_path.
"""

import sqlite3
import threading
from datetime import datetime, timedelta

import pytest

from missioncache_db import TaskDB


@pytest.fixture
def db(tmp_path):
    """TaskDB backed by a temporary SQLite database."""
    db_path = tmp_path / "test.db"
    db = TaskDB(db_path=db_path)
    db.initialize()
    yield db
    db.close()


@pytest.fixture
def task_with_id(db):
    """Create a coding task and return (db, task)."""
    task = db.create_task("heartbeat-task")
    return db, task


# ── record_heartbeat ─────────────────────────────────────────────────────


class TestRecordHeartbeat:
    def test_record_heartbeat(self, task_with_id):
        """record_heartbeat inserts a row and returns a positive ID."""
        db, task = task_with_id
        hb_id = db.record_heartbeat(task.id, session_id="sess-1")
        assert hb_id > 0

        # Verify row exists
        with db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM heartbeats WHERE id = ?", (hb_id,)
            ).fetchone()
            assert row is not None
            assert row["task_id"] == task.id
            assert row["session_id"] == "sess-1"


# ── process_heartbeats ───────────────────────────────────────────────────


class TestProcessHeartbeats:
    def test_single_session(self, task_with_id):
        """Two heartbeats close together produce one session."""
        db, task = task_with_id
        now = datetime.now()

        # Insert two heartbeats 60 seconds apart (well within idle_timeout)
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, now.isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (now + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()

        processed = db.process_heartbeats()
        assert processed == 2

        # Should have exactly one session
        with db.connection() as conn:
            sessions = conn.execute(
                "SELECT * FROM sessions WHERE task_id = ?", (task.id,)
            ).fetchall()
            assert len(sessions) == 1
            assert sessions[0]["duration_seconds"] > 0

    def test_gap_creates_new_session(self, task_with_id):
        """A gap exceeding idle_timeout creates a second session."""
        db, task = task_with_id
        idle_timeout = db.idle_timeout_seconds
        now = datetime.now()

        # Insert two heartbeats with a gap larger than idle_timeout
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, now.isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (now + timedelta(seconds=idle_timeout + 60)).isoformat()),
            )
            conn.commit()

        db.process_heartbeats()

        with db.connection() as conn:
            sessions = conn.execute(
                "SELECT * FROM sessions WHERE task_id = ?", (task.id,)
            ).fetchall()
            assert len(sessions) == 2

    def test_trailing_session_no_tail_when_still_active(self, task_with_id):
        """A trailing session whose last heartbeat is recent gets no
        assumed_work tail - work is likely ongoing and a later call
        aggregates its own batch, so padding every call would inflate time."""
        db, task = task_with_id
        now = datetime.now()

        # Two recent heartbeats 60s apart; the last one is ~now.
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (now - timedelta(seconds=60)).isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, now.isoformat()),
            )
            conn.commit()

        db.process_heartbeats()

        with db.connection() as conn:
            sessions = conn.execute(
                "SELECT * FROM sessions WHERE task_id = ?", (task.id,)
            ).fetchall()
        assert len(sessions) == 1
        # Only the 60s inter-heartbeat gap, no phantom assumed_work tail.
        assert sessions[0]["duration_seconds"] == 60

    def test_trailing_session_gets_tail_when_idle(self, task_with_id):
        """A trailing session whose last heartbeat is older than idle_timeout
        IS genuinely idle-terminated and gets the assumed_work tail."""
        db, task = task_with_id
        idle_timeout = db.idle_timeout_seconds
        assumed_work = db.assumed_work_seconds
        # Both heartbeats far in the past (older than idle_timeout from now),
        # but 60s apart so they form one session.
        base = datetime.now() - timedelta(seconds=idle_timeout + 700)

        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, base.isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (base + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()

        db.process_heartbeats()

        with db.connection() as conn:
            sessions = conn.execute(
                "SELECT * FROM sessions WHERE task_id = ?", (task.id,)
            ).fetchall()
        assert len(sessions) == 1
        assert sessions[0]["duration_seconds"] == 60 + assumed_work

    def test_reprocessing_does_not_duplicate_sessions(self, task_with_id):
        """Sequential idempotent reprocessing: a second process_heartbeats
        call finds the heartbeats already marked processed, so it does no
        work and creates no duplicate session rows. This verifies the
        idempotent replay path, not concurrent access (see the concurrency
        test below for the BEGIN IMMEDIATE claim under contention)."""
        db, task = task_with_id
        now = datetime.now()

        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, now.isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (now + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()

        assert db.process_heartbeats() == 2
        assert db.process_heartbeats() == 0

        with db.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE task_id = ?", (task.id,)
            ).fetchone()[0]
        assert count == 1

    def test_no_heartbeats_leaves_no_open_transaction(self, task_with_id):
        """The empty-heartbeat path commits its BEGIN IMMEDIATE claim instead
        of leaving a write transaction open on the reused connection. This
        verifies the empty path cleans up its own transaction; the blocking
        behaviour under contention is covered by the concurrency test."""
        db, task = task_with_id
        assert db.process_heartbeats() == 0
        with db.connection() as conn:
            assert conn.in_transaction is False

    def test_exception_in_aggregation_rolls_back_transaction(self, task_with_id):
        """A failure inside the aggregation loop must not leave the
        BEGIN IMMEDIATE write transaction open on the cached, reused
        connection. connection() rolls it back before re-raising, so
        in_transaction returns to False and the next call still works - a
        leaked transaction would make the next BEGIN IMMEDIATE fail with
        'cannot start a transaction within a transaction'."""
        db, task = task_with_id

        # A heartbeat with a bound task_id (so it passes the tasks JOIN and
        # enters the loop) but an unparseable timestamp. datetime.fromisoformat
        # raises inside the loop, after BEGIN IMMEDIATE has already been run.
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, "not-a-timestamp"),
            )
            conn.commit()

        with pytest.raises(ValueError):
            db.process_heartbeats()

        # The write transaction was rolled back, not left dangling open.
        assert db._connection.in_transaction is False

        # Drop the poison row, then a subsequent call must succeed - proving
        # the connection can BEGIN IMMEDIATE again (a leaked transaction would
        # raise here instead of aggregating cleanly).
        now = datetime.now()
        with db.connection() as conn:
            conn.execute("DELETE FROM heartbeats")
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, now.isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (now + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()

        assert db.process_heartbeats() == 2
        with db.connection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE task_id = ?", (task.id,)
            ).fetchone()[0]
        assert count == 1

    def test_begin_immediate_blocks_concurrent_runner(self, tmp_path):
        """Real concurrency check for the BEGIN IMMEDIATE claim: while a
        separate connection holds the write lock, a threaded
        process_heartbeats blocks on its own BEGIN IMMEDIATE until the lock is
        released, and afterwards exactly one session row exists (no
        double-aggregation). Deterministic via events + a bounded
        busy_timeout; no sleep-based synchronization."""
        db_path = tmp_path / "concurrency.db"

        # Seed the schema and two heartbeats (one session's worth) up front,
        # then close so this connection holds no locks during the test.
        seed = TaskDB(db_path=db_path)
        seed.initialize()
        task = seed.create_task("concurrency-task")
        now = datetime.now()
        with seed.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, now.isoformat()),
            )
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed) VALUES (?, ?, 0)",
                (task.id, (now + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()
        seed.close()

        worker_ready = threading.Event()
        lock_held = threading.Event()
        result = {}

        def worker():
            worker_db = TaskDB(db_path=db_path)
            # Open + fully prime the connection now, BEFORE the lock is taken,
            # so the ONLY place this thread can block is process_heartbeats'
            # BEGIN IMMEDIATE. Shorten busy_timeout so a blocked claim waits a
            # bounded time rather than the 5s default.
            with worker_db.connection() as conn:
                conn.execute("PRAGMA busy_timeout = 3000")
            worker_ready.set()
            lock_held.wait(timeout=5)
            try:
                result["processed"] = worker_db.process_heartbeats()
            except Exception as exc:  # pragma: no cover - surfaced via result
                result["error"] = exc
            finally:
                worker_db.close()

        # Connection A holds the write lock while we probe for blocking.
        conn_a = sqlite3.connect(str(db_path))
        t = threading.Thread(target=worker, daemon=True)
        try:
            t.start()
            assert worker_ready.wait(timeout=5)

            conn_a.execute("BEGIN IMMEDIATE")
            lock_held.set()

            # While A holds the lock the worker cannot proceed: it is parked on
            # BEGIN IMMEDIATE. A short join that leaves it alive proves the block.
            t.join(timeout=0.5)
            assert t.is_alive()
            assert "processed" not in result

            # Release the lock; the worker's claim now succeeds.
            conn_a.rollback()
            t.join(timeout=5)
            assert not t.is_alive()
        finally:
            conn_a.close()

        assert result.get("error") is None
        assert result["processed"] == 2

        # The heartbeats aggregated into exactly one session - no duplicate.
        check = TaskDB(db_path=db_path)
        try:
            with check.connection() as conn:
                count = conn.execute(
                    "SELECT COUNT(*) FROM sessions WHERE task_id = ?", (task.id,)
                ).fetchone()[0]
        finally:
            check.close()
        assert count == 1


# ── get_task_time ────────────────────────────────────────────────────────


class TestGetTaskTime:
    def test_get_task_time_all(self, task_with_id):
        """get_task_time with period='all' sums all session durations."""
        db, task = task_with_id

        # Insert a session directly
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, datetime.now().isoformat(), 3600),
            )
            conn.commit()

        total = db.get_task_time(task.id, period="all")
        assert total == 3600

    def test_get_task_time_today(self, task_with_id):
        """get_task_time with period='today' only counts today's sessions."""
        db, task = task_with_id
        now = datetime.now()
        yesterday = now - timedelta(days=1)

        with db.connection() as conn:
            # Today's session
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, now.isoformat(), 1800),
            )
            # Yesterday's session
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, yesterday.isoformat(), 3600),
            )
            conn.commit()

        today_total = db.get_task_time(task.id, period="today")
        all_total = db.get_task_time(task.id, period="all")

        assert today_total == 1800
        assert all_total == 5400

    def test_get_task_time_week_excludes_iso_t_boundary(self, task_with_id):
        """period='week' excludes a session just OUTSIDE the 7-day window even
        though its start_time uses the ISO 'T' separator. The query wraps
        start_time in datetime() to normalize 'T' to a space before comparing
        with datetime('now',...,'-7 days'); if that wrapping is reverted, the
        raw-string compare sorts 'T' (0x54) after the space (0x20) and a
        same-date-but-earlier timestamp wrongly counts as inside the window."""
        db, task = task_with_id
        now = datetime.now()
        threshold = now - timedelta(days=7)

        with db.connection() as conn:
            # Clearly inside the window (3 days ago): must be counted.
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, (now - timedelta(days=3)).isoformat(), 300),
            )
            # 1s past the 7-day threshold (genuinely older than a week), on the
            # threshold's own calendar date so only the 'T' vs ' ' separator
            # decides the compare: must be EXCLUDED.
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, (threshold - timedelta(seconds=1)).isoformat(), 500),
            )
            conn.commit()

        assert db.get_task_time(task.id, period="week") == 300


# ── get_batch_task_times ─────────────────────────────────────────────────


class TestGetBatchTaskTimes:
    def test_get_batch_task_times_week_excludes_iso_t_boundary(self, db):
        """get_batch_task_times applies the same datetime()-normalized 7-day
        window as get_task_time: a just-outside ISO 'T' session is excluded,
        guarding against the same separator-compare regression."""
        task = db.create_task("batch-week-task")
        now = datetime.now()
        threshold = now - timedelta(days=7)

        with db.connection() as conn:
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, (now - timedelta(days=3)).isoformat(), 300),
            )
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, duration_seconds) VALUES (?, ?, ?)",
                (task.id, (threshold - timedelta(seconds=1)).isoformat(), 500),
            )
            conn.commit()

        result = db.get_batch_task_times([task.id], period="week")
        assert result[task.id] == 300


# ── batch boundaries ─────────────────────────────────────────────────────


def _now_past_midnight():
    """Now, or 00:10 today in the first ten minutes of the day, so a test's
    heartbeats a few minutes apart never straddle midnight."""
    now = datetime.now()
    return max(now, now.replace(hour=0, minute=10, second=0, microsecond=0))


class TestBatchBoundary:
    """Spec: the maintainer's 2026-12-03 decision. Time must
    not depend on when process_heartbeats happens to run: two heartbeats
    within the idle timeout count the gap between them whether they are
    aggregated in one batch or in two."""

    def _insert(self, db, task_id, when, claude_session=None):
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO heartbeats (task_id, timestamp, processed, session_id) "
                "VALUES (?, ?, 0, ?)",
                (task_id, when.isoformat(), claude_session),
            )
            conn.commit()

    def test_a_session_is_not_carried_past_midnight(self, task_with_id):
        """Daily totals count a session on its start date, so 00:01 starts
        the new day's own session."""
        db, task = task_with_id
        midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
        self._insert(db, task.id, midnight - timedelta(seconds=60))
        db.process_heartbeats()
        self._insert(db, task.id, midnight + timedelta(seconds=60))
        db.process_heartbeats()

        sessions = self._sessions(db, task.id)
        assert len(sessions) == 2
        assert sessions[1]["start_time"].startswith(midnight.date().isoformat())

    def test_another_claude_session_starts_its_own_row(self, task_with_id):
        """The dashboard leaves a transcript out of the untracked timeline by
        the Claude session id on its row, so a restarted Claude session must
        not extend the old one's row."""
        db, task = task_with_id
        now = _now_past_midnight()
        self._insert(db, task.id, now - timedelta(seconds=120), "claude-a")
        db.process_heartbeats()
        self._insert(db, task.id, now, "claude-b")
        db.process_heartbeats()

        assert [r["session_id"] for r in self._sessions(db, task.id)] == ["claude-a", "claude-b"]

    def test_a_row_that_ended_before_the_last_heartbeat_is_not_reopened(self, task_with_id):
        """After the clock moved back, the latest row by id can end before
        the task's last heartbeat. It is not that heartbeat's row, so it is
        not stretched to the next one."""
        db, task = task_with_id
        now = _now_past_midnight()
        self._insert(db, task.id, now - timedelta(seconds=120))
        db.process_heartbeats()
        with db.connection() as conn:
            conn.execute(
                "INSERT INTO sessions (task_id, start_time, end_time, duration_seconds, heartbeat_count) "
                "VALUES (?, ?, ?, 60, 1)",
                (task.id, (now - timedelta(hours=2)).isoformat(),
                 (now - timedelta(hours=2) + timedelta(seconds=60)).isoformat()),
            )
            conn.commit()
        self._insert(db, task.id, now)
        db.process_heartbeats()

        assert [r["duration_seconds"] for r in self._sessions(db, task.id)][1] == 60

    def test_the_same_claude_session_continues(self, task_with_id):
        db, task = task_with_id
        now = _now_past_midnight()
        self._insert(db, task.id, now - timedelta(seconds=120), "claude-a")
        db.process_heartbeats()
        self._insert(db, task.id, now, "claude-a")
        db.process_heartbeats()

        sessions = self._sessions(db, task.id)
        assert len(sessions) == 1 and sessions[0]["duration_seconds"] == 120

    def _sessions(self, db, task_id):
        with db.connection() as conn:
            return conn.execute(
                "SELECT * FROM sessions WHERE task_id = ? ORDER BY id", (task_id,)
            ).fetchall()

    def test_gap_across_batches_counts_like_one_batch(self, task_with_id):
        db, task = task_with_id
        now = _now_past_midnight()
        self._insert(db, task.id, now - timedelta(seconds=120))
        db.process_heartbeats()
        self._insert(db, task.id, now)
        db.process_heartbeats()

        sessions = self._sessions(db, task.id)
        assert len(sessions) == 1
        assert sessions[0]["duration_seconds"] == 120
        assert sessions[0]["heartbeat_count"] == 2

    def test_gap_past_idle_timeout_still_starts_a_new_session(self, task_with_id):
        db, task = task_with_id
        idle = db.idle_timeout_seconds
        now = _now_past_midnight()
        self._insert(db, task.id, now - timedelta(seconds=idle + 60))
        db.process_heartbeats()
        self._insert(db, task.id, now)
        db.process_heartbeats()

        assert len(self._sessions(db, task.id)) == 2

    def _run(self, tmp_path, name, events, split_after):
        """Insert (task_name, seconds_ago) events in order, processing after
        the indexes in split_after and once at the end. Returns totals."""
        db = TaskDB(db_path=tmp_path / f"{name}.db")
        db.initialize()
        tasks = {}
        now = _now_past_midnight()
        for i, (task_name, ago) in enumerate(events):
            if task_name not in tasks:
                tasks[task_name] = db.create_task(task_name)
            self._insert(db, tasks[task_name].id, now - timedelta(seconds=ago))
            if i in split_after:
                db.process_heartbeats()
        db.process_heartbeats()
        totals = {n: db.get_task_time(t.id) for n, t in tasks.items()}
        counts = {n: len(self._sessions(db, t.id)) for n, t in tasks.items()}
        db.close()
        return totals, counts

    def test_other_project_in_between_still_continues(self, tmp_path):
        """Inside one batch a task's gap is credited even when another
        project's heartbeat sits between (parallel sessions), so the
        boundary credits it too: one session, the 90 s gap, and no tail
        while the session is still warm. (One batch would also add a tail
        here, because it closes a warm session on a task switch. That tail
        depends on which task ids share the batch, so it is not the
        reference: a session carries at most one tail.)"""
        # 90 s, not 120: the tail is 120 s, so a 120 s gap would also be the
        # total of a new session closed with its tail.
        events = [("task-a", 90), ("task-b", 60), ("task-a", 0)]
        totals, counts = self._run(tmp_path, "two", events, split_after={1})
        assert counts["task-a"] == 1
        assert totals["task-a"] == 90

    def test_task_switch_tail_is_not_counted_twice(self, tmp_path):
        """A session closed by a task switch gets a tail. Continued in the
        next batch and closed by a switch again, it must still carry one."""
        events = [("task-a", 200), ("task-b", 190), ("task-a", 100), ("task-b", 90)]
        one = self._run(tmp_path, "one", events, split_after=set())
        two = self._run(tmp_path, "two", events, split_after={1})
        assert one == two

    def test_same_total_however_it_is_batched(self, tmp_path):
        """Four heartbeats a minute apart are three minutes of work, whether
        they are processed after each one, all at once, or in two batches."""
        events = [("t", 240), ("t", 180), ("t", 120), ("t", 60)]
        for name, split_after in (("each", {0, 1, 2}), ("once", set()), ("two", {1})):
            totals, counts = self._run(tmp_path, name, events, split_after)
            assert (totals["t"], counts["t"]) == (180, 1), name
