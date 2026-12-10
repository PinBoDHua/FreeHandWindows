"""A live MCP process can close stdout before exiting; report it as a transport error."""
from __future__ import annotations

import os
import sys
import time

import pytest

from freehand import mcp


def test_a_server_that_closes_stdout_without_exiting_reports_an_mcp_error():
    if os.name == "nt":
        pytest.skip("on Windows os.close(1) keeps the pipe handle open until the process exits, so EOF cannot be seen")
    transport = mcp.Stdio({"command": sys.executable, "args": ["-c", "import os,time; os.close(1); time.sleep(15)"]})
    try:
        with pytest.raises(mcp.McpError, match="closed.*output"):
            transport.receive(1)
        assert transport.proc.poll() is None
    finally:
        transport.proc.terminate()
        transport.close()


def test_a_server_that_closes_stdout_fails_subsequent_receives_immediately():
    if os.name == "nt":
        pytest.skip("closing fd 1 leaves the inherited Windows pipe open until the process exits")
    transport = mcp.Stdio({"command": sys.executable, "args": ["-c", "import os,time; os.close(1); time.sleep(15)"]})
    try:
        with pytest.raises(mcp.McpError, match="closed.*output"):
            transport.receive(5)
        started = time.monotonic()
        with pytest.raises(mcp.McpError, match="closed.*output"):
            transport.receive(5)
        assert time.monotonic() - started < 1.0
        transport.proc.terminate()
        transport.proc.wait(3)
        with pytest.raises(mcp.McpError, match="stopped"):
            transport.receive(1)
    finally:
        transport.proc.terminate()
        transport.close()
