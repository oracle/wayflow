# Copyright © 2026 Oracle and/or its affiliates.
#
# This software is under the Apache License 2.0
# (LICENSE-APACHE or http://www.apache.org/licenses/LICENSE-2.0) or Universal Permissive License
# (UPL) 1.0 (LICENSE-UPL or https://oss.oracle.com/licenses/upl), at your option.

import sys

import pytest

from wayflowcore.events.event import Event, ToolExecutionStreamingChunkReceivedEvent
from wayflowcore.events.eventlistener import GenericEventListener, register_event_listeners
from wayflowcore.flowhelpers import run_step_and_return_outputs
from wayflowcore.mcp import MCPTool, MCPToolBox, StdioTransport, StreamableHTTPTransport
from wayflowcore.mcp._session_persistence import get_mcp_async_runtime, shutdown_mcp_async_runtime
from wayflowcore.steps import ToolExecutionStep

from ..utils import _terminate_process_tree, get_available_port
from .conftest import _START_ALT_SERVER_FILE_PATH, _start_mcp_server


@pytest.fixture
def versioned_mcp_server(implementation, protocol_version, session_tmp_path):
    process, url, tee = _start_mcp_server(
        host="localhost",
        port=get_available_port(session_tmp_path),
        mode="streamable-http",
        ssl_cert_reqs=0,
        start_server_file_path=_START_ALT_SERVER_FILE_PATH,
        extra_args=("--implementation", implementation, "--protocol-version", protocol_version),
    )
    try:
        yield f"{url}/mcp"
    finally:
        shutdown_mcp_async_runtime()
        _terminate_process_tree(process, timeout=5.0)
        tee.stop()


@pytest.mark.parametrize("implementation", ["official", "fastmcp"])
@pytest.mark.parametrize("protocol_version", ["2026-07-28", "2025-11-25"])
def test_mcp_protocol_interoperability(versioned_mcp_server, protocol_version, with_mcp_enabled):
    transport = StreamableHTTPTransport(url=versioned_mcp_server)
    toolbox = MCPToolBox(client_transport=transport, tool_filter=["alt_add_tool"])

    client = get_mcp_async_runtime().get_or_create_session(transport)
    assert client.protocol_version == protocol_version
    tools = toolbox.get_tools()
    assert [tool.name for tool in tools] == ["alt_add_tool"]
    assert tools[0].run(a=3, b=4) == "7"

    stream_tool = MCPTool(name="alt_stream_tool", client_transport=transport)
    chunks: list[str] = []

    def collect_chunk(event: Event) -> None:
        assert isinstance(event, ToolExecutionStreamingChunkReceivedEvent)
        chunks.append(event.content)

    listener = GenericEventListener([ToolExecutionStreamingChunkReceivedEvent], collect_chunk)
    with register_event_listeners([listener]):
        outputs = run_step_and_return_outputs(ToolExecutionStep(tool=stream_tool))

    assert chunks == ["first chunk", "second chunk"]
    assert outputs == {ToolExecutionStep.TOOL_OUTPUT: "final result"}


@pytest.mark.parametrize("implementation", ["official"])
@pytest.mark.parametrize("protocol_version", ["2025-06-18", "2025-03-26", "2024-11-05"])
def test_negotiates_earlier_mcp_protocols(versioned_mcp_server, protocol_version, with_mcp_enabled):
    transport = StreamableHTTPTransport(url=versioned_mcp_server)
    client = get_mcp_async_runtime().get_or_create_session(transport)
    assert client.protocol_version == protocol_version


@pytest.mark.parametrize("implementation", ["official", "fastmcp"])
def test_mcp_stdio_negotiates_modern_protocol(implementation, with_mcp_enabled):
    transport = StdioTransport(
        command=sys.executable,
        args=[_START_ALT_SERVER_FILE_PATH, "--mode", "stdio", "--implementation", implementation],
    )
    try:
        toolbox = MCPToolBox(client_transport=transport, tool_filter=["alt_mul_tool"])
        client = get_mcp_async_runtime().get_or_create_session(transport)
        assert client.protocol_version == "2026-07-28"
        assert toolbox.get_tools()[0].run(a=3, b=4) == "12"
    finally:
        shutdown_mcp_async_runtime()
