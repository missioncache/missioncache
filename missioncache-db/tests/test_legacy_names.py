"""Names older dashboard and MCP server releases import at startup.

Spec: decision of 2026-12-03. missioncache-dashboard 1.0.34 and
mcp-missioncache 1.0.50 require missioncache-db>=1.0.41 with no upper bound
and import these names from the package top, so the db that removes
missioncache-auto keeps them for one release.
"""


def test_names_the_previous_dashboard_imports_still_resolve() -> None:
    from missioncache_db import AutoExecution, AutoExecutionLog, AutoRunActiveError  # noqa: F401


def test_the_previous_mcp_server_can_still_catch_the_rename_error() -> None:
    from missioncache_db import AutoRunActiveError, RenameError

    assert issubclass(AutoRunActiveError, RenameError)
