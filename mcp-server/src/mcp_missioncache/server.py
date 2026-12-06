"""
MissionCache MCP Server - Fast task management for Claude Code.

Slim entry point. Tool implementations live in split modules
(tools_tasks, tools_docs, tools_tracking, tools_active, tools_pm).
Importing them registers their tools with the shared mcp instance from app.py.
"""

import asyncio
import contextvars
import functools
import logging
from concurrent.futures import ThreadPoolExecutor

import pydantic_core

# Import shared mcp instance
from .app import mcp  # noqa: F401

# Import tool modules to trigger @mcp.tool() registration
from . import tools_tasks  # noqa: F401
from . import tools_docs  # noqa: F401
from . import tools_tracking  # noqa: F401
from . import tools_active  # noqa: F401
from . import tools_pm  # noqa: F401


def _forbid_unknown_arguments():
    """Make every tool reject an argument it does not declare.

    The SDK's argument models ignore extra keys, so a misspelled name
    (``recent_change`` for ``recent_changes``) was dropped and the tool
    still reported success. Rejecting it hands the caller an error that
    names the stray key, and the declared names are in the schema.
    """
    for tool in mcp._tool_manager.list_tools():
        model = tool.fn_metadata.arg_model
        model.model_config["extra"] = "forbid"
        model.model_rebuild(force=True)
        tool.parameters = model.model_json_schema(by_alias=True)


_forbid_unknown_arguments()


def _compact(fn, is_async: bool):
    """Wrap a tool body so a dict result goes out as compact JSON.

    The SDK turns a returned dict into text with ``indent=2``, which was
    a sixth of all MissionCache tool output, measured 2026-12-03. A
    string result is sent as it is, with no output schema and no second,
    structured copy. Every client already parses the text as JSON. A list
    is left to the SDK, which sends one content block per item. A sync
    tool gets a sync wrapper, so the SDK still runs it on a worker thread.
    """

    def compact(result):
        if isinstance(result, dict):
            return pydantic_core.to_json(result, fallback=str).decode()
        return result

    if is_async:

        @functools.wraps(fn)
        async def async_wrapper(**kwargs):
            return compact(await fn(**kwargs))

        return async_wrapper

    @functools.wraps(fn)
    def sync_wrapper(**kwargs):
        return compact(fn(**kwargs))

    return sync_wrapper


def _compact_tool_output(app=mcp):
    """Send every tool's result as compact JSON text.

    Done here, on the registered tools, so the functions themselves still
    return dicts to the code and tests that call them directly. Tools with an
    output schema are left alone: their structured result is validated
    against it.
    """
    for tool in app._tool_manager.list_tools():
        if tool.fn_metadata.output_schema is not None:
            continue
        # is_async is what the SDK found at registration, so the wrapper is
        # awaited exactly when the tool body is.
        tool.fn = _compact(tool.fn, tool.is_async)


_compact_tool_output()

# One long-lived thread for every tool body. The tools do blocking SQLite and
# file work, so they must not run on the event loop, where they stalled every
# other request on the connection, pings and cancels included. They run one
# at a time on this thread, not on the SDK's worker pool: TaskDB caches one
# SQLite connection, and sqlite3 refuses a connection used from a second
# thread.
_TOOL_THREAD = ThreadPoolExecutor(max_workers=1, thread_name_prefix="missioncache-tool")


def _on_tool_thread(fn):
    """Wrap a sync tool body so it runs on the tool thread and is awaited."""

    @functools.wraps(fn)
    async def run_on_tool_thread(**kwargs):
        call = functools.partial(contextvars.copy_context().run, fn, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(_TOOL_THREAD, call)

    return run_on_tool_thread


def _run_tools_on_one_thread(app=mcp):
    """Move every registered tool onto the tool thread.

    A tool registered as ``async def`` would run on the loop again, so it is
    refused here, at import, where any test that imports the server sees it.
    """
    for tool in app._tool_manager.list_tools():
        if tool.is_async:
            raise TypeError(f"MCP tool {tool.name} must be a plain def: tools run on the tool thread")
        tool.fn = _on_tool_thread(tool.fn)
        tool.is_async = True


_run_tools_on_one_thread()

# Configure logging
logging.basicConfig(level=logging.INFO)


def main():
    """Run the MCP server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
