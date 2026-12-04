"""The background sync logs only what is news.

Spec: the maintainer's 2026-12-03 decision. The sync line
printed every minute because tasks_synced counts every task on every tick.
New sessions, failures and errors still print.
"""

from missioncache_dashboard.server import _sync_worth_logging


def test_a_quiet_tick_is_not_logged():
    assert not _sync_worth_logging(
        {"source": "sqlite", "repos_synced": 9, "tasks_synced": 68, "sessions_synced": 0})


def test_new_sessions_are_logged():
    assert _sync_worth_logging({"tasks_synced": 68, "sessions_synced": 2})


def test_failures_and_errors_are_logged():
    assert _sync_worth_logging({"tasks_synced": 60, "tasks_sync_failed": 8, "sessions_synced": 0})
    assert _sync_worth_logging({"error": "SQLite database not found"})


def test_a_failed_session_update_is_logged():
    assert _sync_worth_logging({"sessions_synced": 0, "session_updates_sync_failed": 1})


def test_error_answers_still_print_a_line(capsys):
    """The access log is off, so a refused or failed request prints its own line."""
    import asyncio

    from missioncache_dashboard.server import _LogErrorResponses

    def app_answering(status):
        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": status, "headers": []})
            await send({"type": "http.response.body", "body": b""})
        return app

    async def send(message):
        pass

    scope = {"type": "http", "method": "POST", "path": "/api/hooks/heartbeat"}
    asyncio.run(_LogErrorResponses(app_answering(422))(scope, None, send))
    asyncio.run(_LogErrorResponses(app_answering(200))(scope, None, send))
    assert capsys.readouterr().out == "[HTTP 422] POST /api/hooks/heartbeat\n"
