import pytest

from freehand import acp, acp_mcp, session
from freehand.runtime.agent import Agent


@pytest.mark.parametrize("failure", ["busy", "replay", "marker", "metadata"])
def test_rejected_reload_preserves_live_mcp_binding(tmp_path, monkeypatch, failure):
    server = acp.Server(lambda event: None)
    params = {"cwd": str(tmp_path), "mcpServers": [{"name": "initial", "command": "first", "args": [], "env": []}]}
    sid = server.open(params, load=False)["sessionId"]
    old = server.sessions[sid]
    directory = old.ctl.dir
    marker = directory / acp_mcp.MARKER
    previous = marker.read_bytes()
    info = (directory / "session.json").read_bytes()
    params["sessionId"] = sid
    params["mcpServers"][0]["name"] = "unexpected"
    try:
        if failure == "busy":
            with Agent(directory)._session_lock(), pytest.raises(acp.RpcError) as problem:
                server.open(params, load=True)
            assert problem.value.code == -32000
        else:
            original = session._atomic_write_json

            def write(path, data):
                if path == (marker if failure == "marker" else directory / "session.json"):
                    raise OSError("cannot publish")
                return original(path, data)

            def replay(self):
                raise BrokenPipeError()

            if failure == "replay":
                monkeypatch.setattr(acp.Conversation, "replay", replay)
            else:
                monkeypatch.setattr(session, "_atomic_write_json", write)
            with pytest.raises(OSError):
                server.open(params, load=True)
        assert (directory / "session.json").read_bytes() == info
        assert marker.read_bytes() == previous
        assert server.sessions[sid] is old and not old.broker.closed.is_set()
        assert set(acp_mcp.servers({}, directory)) == {"initial"}
    finally:
        server.close()
