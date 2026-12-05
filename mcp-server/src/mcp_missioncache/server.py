"""
MissionCache MCP Server - Fast task management for Claude Code.

Slim entry point. Tool implementations live in split modules
(tools_tasks, tools_docs, tools_tracking, tools_active, tools_pm).
Importing them registers their tools with the shared mcp instance from app.py.
"""

import functools
import logging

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

# Configure logging
logging.basicConfig(level=logging.INFO)


def main():
    """Run the MCP server."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
