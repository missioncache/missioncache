"""Tests for the FastMCP application instance (app.py)."""

import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_missioncache import server
from mcp_missioncache.app import INSTRUCTIONS, mcp


def test_server_instructions_are_wired_to_the_server():
    assert mcp.instructions == INSTRUCTIONS


def test_server_instructions_carry_cli_signpost():
    """The server instructions are the only place all MCP clients
    (Claude Code, Codex, OpenCode, VSCode) learn the deliberately-CLI-only
    surface exists."""
    for marker in ("CLI-only", "export/import", "missioncache-db", "docs/cli.md"):
        assert marker in INSTRUCTIONS


def test_server_instructions_carry_the_write_through_the_tools_rule():
    """The one correctness invariant in here, and the reason this string grew.

    Only the MCP write path takes the per-file lock. A tool with shell access
    can edit a context file directly and drop a parallel session's write, and
    outside Claude Code nothing else tells it not to: the behavioural guidance
    in rules/missioncache.md reaches only Claude Code and, through its
    `instructions` list, OpenCode. Phrase-level rather than an equality check, because an
    equality check passes on any content and would let a future trim drop this
    silently.
    """
    lowered = INSTRUCTIONS.lower()
    assert "update_context_file" in INSTRUCTIONS
    assert "update_tasks_file" in INSTRUCTIONS
    assert "lock" in lowered, "the reason direct edits are unsafe must be stated"
    assert "never by editing them" in lowered or "never edit" in lowered


def test_server_instructions_name_the_save_command_for_both_namespaces():
    """Claude Code uses /missioncache:save, the other tools use the flat form.

    The string is read by all four, so naming only one leaves three clients
    pointed at a command that does not exist there.
    """
    assert "/missioncache:save" in INSTRUCTIONS
    assert "/missioncache-save" in INSTRUCTIONS


def test_server_instructions_carry_the_context_file_contract():
    """Section names are load-bearing and Recent Changes is prepend-only."""
    lowered = INSTRUCTIONS.lower()
    assert "recent changes" in lowered
    assert "prepend-only" in lowered
    assert "managed by missioncache" in lowered


def test_every_tool_rejects_an_argument_it_does_not_declare():
    """The schema tells the client, and the server refuses the call itself."""
    for tool in server.mcp._tool_manager.list_tools():
        assert tool.parameters.get("additionalProperties") is False, tool.name


def test_a_misspelled_argument_fails_instead_of_being_dropped(tmp_path):
    """``recent_change`` for ``recent_changes`` returned success:true and wrote
    nothing, and the session took the missing entry for a concurrent write."""
    ctx = tmp_path / "demo-context.md"
    ctx.write_text("# demo - Context\n")
    with pytest.raises(ToolError, match="recent_change"):
        asyncio.run(
            server.mcp.call_tool(
                "update_context_file",
                {"context_file": str(ctx), "recent_change": "lost entry"},
            )
        )
    assert ctx.read_text() == "# demo - Context\n"


def test_tool_results_go_out_as_compact_json(tmp_path):
    """Spec: the maintainer's 2026-12-03 decision. Indented JSON was a sixth
    of all tool output. The wire text is compact JSON, with no
    output schema and no second structured copy, and it parses to the same
    dict the function returns."""
    import json

    # A path outside the data root: the tool answers with its error dict,
    # which is a dict result like any other.
    ctx = tmp_path / "demo-context.md"
    ctx.write_text("# demo - Context\n")
    result = asyncio.run(
        server.mcp.call_tool("update_context_file", {"context_file": str(ctx), "next_steps_add": ["two"]})
    )
    text = result.content[0].text
    payload = json.loads(text)
    assert isinstance(payload, dict) and payload
    assert text == json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    assert result.structured_content is None


def test_a_sync_tool_still_runs_on_a_worker_thread():
    """Spec: the SDK runs a sync tool on a worker thread (MCPServer
    call_fn), so a slow one does not stall the connection. The compact
    wrapper keeps that."""
    import threading

    from mcp.server.mcpserver import MCPServer

    app = MCPServer("t")
    seen = {}

    @app.tool()
    def sync_tool(n: int):
        seen["thread"] = threading.current_thread()
        return {"n": n}

    server._compact_tool_output(app)
    result = asyncio.run(app.call_tool("sync_tool", {"n": 1}))
    assert result.content[0].text == '{"n":1}'
    assert seen["thread"] is not threading.main_thread()


def test_a_list_result_stays_one_block_per_item():
    """Spec: the SDK sends a list as one content block per item. Only dicts
    are turned into compact text."""
    from mcp.server.mcpserver import MCPServer

    app = MCPServer("t")

    @app.tool()
    async def list_tool():
        return ["a", "b"]

    server._compact_tool_output(app)
    listed = asyncio.run(app.call_tool("list_tool", {}))
    assert [c.text for c in listed.content] == ["a", "b"]


def test_no_tool_publishes_an_output_schema():
    tools = server.mcp._tool_manager.list_tools()
    assert tools
    for tool in tools:
        assert tool.fn_metadata.output_schema is None, tool.name


def test_tool_functions_still_return_dicts_when_called_directly(tmp_path):
    """Tests and in-process callers use the functions, not the wire, and
    the compact text is applied only on the wire."""
    from mcp_missioncache import tools_docs

    result = tools_docs.update_context_file(
        context_file=str(tmp_path / "demo-context.md"), next_steps_add=["x"]
    )
    assert isinstance(result, dict) and result


def _threaded_app():
    from mcp.server.mcpserver import MCPServer

    app = MCPServer("t")
    seen = []

    @app.tool()
    def slow_tool():
        import threading
        import time

        seen.append(threading.current_thread())
        time.sleep(0.3)
        return {"ok": True}

    @app.tool()
    def quick_tool():
        import threading

        seen.append(threading.current_thread())
        return {"ok": True}

    server._compact_tool_output(app)
    server._run_tools_on_one_thread(app)
    return app, seen


def test_a_slow_tool_leaves_the_event_loop_free():
    """Spec: the 2026-12-03 audit (E9). A tool body that blocks stalled every
    other request on the connection. While a tool runs, the loop keeps
    serving other work."""
    app, _seen = _threaded_app()
    ticks = []

    async def main():
        async def ticker():
            for _ in range(5):
                ticks.append(1)
                await asyncio.sleep(0.02)

        await asyncio.gather(app.call_tool("slow_tool", {}), ticker())

    asyncio.run(main())
    assert len(ticks) == 5


def test_every_tool_runs_on_the_same_dedicated_thread():
    """Spec: TaskDB caches one SQLite connection, which sqlite3 refuses from a
    second thread, so all tools share one thread that is not the loop's."""
    import threading

    app, seen = _threaded_app()

    async def main():
        await asyncio.gather(app.call_tool("slow_tool", {}), app.call_tool("quick_tool", {}))

    asyncio.run(main())
    assert len(seen) == 2 and seen[0] is seen[1]
    assert seen[0] is not threading.main_thread()


def test_the_server_refuses_an_async_tool():
    """An ``async def`` tool would run on the loop again, so it fails at import."""
    from mcp.server.mcpserver import MCPServer

    app = MCPServer("t")

    @app.tool()
    async def async_tool():
        return {}

    with pytest.raises(TypeError, match="async_tool"):
        server._run_tools_on_one_thread(app)


def test_every_server_tool_runs_on_the_tool_thread():
    for tool in server.mcp._tool_manager.list_tools():
        assert tool.fn.__code__.co_name == "run_on_tool_thread", tool.name
