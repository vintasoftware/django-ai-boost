#!/usr/bin/env python
"""Regression tests for MCP tool/prompt registration via the FastMCP Client.

These exercise the registration layer through FastMCP's public in-memory
client API rather than calling the underlying Python functions directly.
"""

import django
import pytest
from fastmcp import Client, FastMCP

from django_ai_boost.server_fastmcp import register_tools

EXPECTED_TOOLS = {
    "application_info",
    "get_setting",
    "list_models",
    "list_urls",
    "database_schema",
    "list_migrations",
    "list_management_commands",
    "get_absolute_url",
    "reverse_url",
    "query_model",
    "run_check",
    "read_recent_logs",
}

BACKGROUND_TASK_TOOL_NAMES = {
    "list_task_backends",
    "list_tasks",
    "get_task_result",
}


@pytest.mark.asyncio
async def test_all_tools_are_registered() -> None:
    mcp_server = FastMCP("test-server")
    register_tools(mcp_server)

    async with Client(mcp_server) as client:
        tools = await client.list_tools()

    registered = {tool.name for tool in tools}
    expected = (
        EXPECTED_TOOLS | BACKGROUND_TASK_TOOL_NAMES
        if django.VERSION >= (6, 0)
        else EXPECTED_TOOLS
    )
    assert expected <= registered
    assert len(registered) == len(expected)


@pytest.mark.asyncio
async def test_background_task_tools_version_gated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "django_ai_boost.server_fastmcp.supports_background_tasks", lambda: False
    )
    mcp_off = FastMCP("test-server-off")
    register_tools(mcp_off)
    async with Client(mcp_off) as client:
        off_names = {tool.name for tool in await client.list_tools()}
    assert off_names.isdisjoint(BACKGROUND_TASK_TOOL_NAMES)

    monkeypatch.setattr(
        "django_ai_boost.server_fastmcp.supports_background_tasks", lambda: True
    )
    mcp_on = FastMCP("test-server-on")
    register_tools(mcp_on)
    async with Client(mcp_on) as client:
        on_names = {tool.name for tool in await client.list_tools()}
    assert BACKGROUND_TASK_TOOL_NAMES <= on_names


@pytest.mark.asyncio
async def test_prompts_are_registered() -> None:
    mcp_server = FastMCP("test-server")
    register_tools(mcp_server)

    async with Client(mcp_server) as client:
        prompts = await client.list_prompts()

    assert {prompt.name for prompt in prompts} == {"search_django_docs"}


@pytest.mark.asyncio
async def test_tool_is_callable_through_client() -> None:
    mcp_server = FastMCP("test-server")
    register_tools(mcp_server)

    async with Client(mcp_server) as client:
        result = await client.call_tool("list_management_commands", {})

    assert result.is_error is False
    commands = {item["command"] for item in result.data}
    assert "migrate" in commands
    assert "runserver" in commands


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__]))
