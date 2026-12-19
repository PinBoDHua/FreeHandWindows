"""Plan limits: the Codex app server is a scripted stand-in; nothing here reaches a real service."""
import json
import os
import stat
import sys
import time

import pytest

import test_workbench
from freehand import limits
from freehand.runtime import auth, host

client = test_workbench.client          # the fixture, under its own name here
get = test_workbench.get


@pytest.mark.parametrize("child,exit_first", [(False, False), (True, False), (True, True)])
def test_rpc_deadline_covers_descendants_holding_stdout(tmp_path, child, exit_first):
    path = tmp_path / "child.pid"
    program = "import sys, subprocess, time, pathlib\n"
    if child:
        program += ("p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(2)'])\n"
                    "pathlib.Path(sys.argv[1]).write_text(str(p.pid))\n")
    if not exit_first:
        program += "time.sleep(2)\n"
    start = time.monotonic()
    with pytest.raises(OSError):
        limits._rpc([sys.executable, "-c", program, str(path)], [], timeout=.45)
    assert time.monotonic() - start < 1.5
    if child and os.name == "nt":
        pid = int(path.read_text())
        until = time.monotonic() + 1
        while host.pid_alive(pid) and time.monotonic() < until:
            time.sleep(.02)
        assert not host.pid_alive(pid)


FAKE = '''#!{python}
import json, sys
reply = json.loads({reply!r})
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "account/rateLimits/read":
        print(json.dumps({{"id": msg["id"], **reply}}), flush=True)
    else:
        print(json.dumps({{"method": "noise"}}), flush=True)      # notifications arrive between replies
        print(json.dumps({{"id": msg["id"], "result": {{}}}}), flush=True)
'''
SNAPSHOT = {"limitId": "codex", "planType": "plus",
            "primary": {"usedPercent": 4, "windowDurationMins": 300, "resetsAt": 1796487151},
            "secondary": {"usedPercent": 41.5, "windowDurationMins": 10080, "resetsAt": 1797074431}}


def test_rpc_accepts_complete_replies_without_waiting_for_eof():
    program = FAKE.format(python=sys.executable, reply=json.dumps({"result": SNAPSHOT}))
    call = ("account/rateLimits/read", None)
    rows = limits._rpc([sys.executable, "-c", program], [call], timeout=3)
    assert rows == [{"id": 1, "result": SNAPSHOT}]


@pytest.fixture()
def codex(tmp_path, monkeypatch):
    def install(reply):
        path = tmp_path / "bin" / "codex"
        path.parent.mkdir(exist_ok=True)
        path.write_text(FAKE.format(python=sys.executable, reply=json.dumps(reply)), encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        monkeypatch.setenv("PATH", str(path.parent) + os.pathsep + os.environ["PATH"])
    limits._cache.clear()
    yield install
    limits._cache.clear()


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script with a shebang line")
def test_chatgpt_limits_come_from_the_codex_app_server(codex):
    codex({"result": {"rateLimits": {}, "rateLimitsByLimitId": {"codex": SNAPSHOT}}})
    found = limits.read("chatgpt")
    assert found["state"] == "ok" and found["plan"] == "plus" and found["source"] == "Codex CLI"
    assert found["service"] == "ChatGPT plan"           # the name a session on this plan has: how the page pairs them
    assert found["windows"] == [
        {"id": "primary", "used_percent": 4.0, "minutes": 300, "resets_at": 1796487151.0},
        {"id": "secondary", "used_percent": 41.5, "minutes": 10080, "resets_at": 1797074431.0}]
    codex({"error": {"code": -32603, "message": "should not be asked again within the cache time"}})
    assert limits.read("chatgpt") is found
    assert limits.read("chatgpt", fresh=True)["state"] == "error"


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script with a shebang line")
def test_an_expired_codex_sign_in_asks_for_a_login(codex):
    codex({"error": {"code": -32603, "message": "failed to fetch codex rate limits: 401 Unauthorized; body=..."}})
    found = limits.read("chatgpt")
    assert found["state"] == "signed_out" and found["login"] == "codex login" and "windows" not in found


def test_without_codex_the_row_says_how_to_get_it(monkeypatch):
    limits._cache.clear()
    monkeypatch.setattr(limits, "find_codex", lambda: None)
    found = limits.read("chatgpt", fresh=True)
    assert found["state"] == "missing" and found["install"] == "npm install -g @openai/codex"
    assert found["manage"] == "https://chatgpt.com/settings/usage" and found["signin"] == "codex"
    assert limits.read("anthropic") is None             # nothing reports it, so nothing is shown


def test_limits_lists_only_services_in_use_that_can_report(client, monkeypatch):
    limits._cache.clear()
    monkeypatch.setattr(limits, "find_codex", lambda: None)
    rows = [{"id": "chatgpt", "name": "ChatGPT", "present": False}, {"id": "anthropic", "name": "Anthropic",
                                                                   "present": True}]
    monkeypatch.setattr(client.hub, "credentials", lambda: rows)
    items = get(client, "limits")[1]["items"]
    assert [(r["id"], r["name"], r["state"], r.get("signin")) for r in items] == [
        ("chatgpt", "ChatGPT", "missing", "codex")]
    rows[0]["present"] = True
    items = get(client, "limits")[1]["items"]
    assert [(r["id"], r["name"], r["state"]) for r in items] == [("chatgpt", "ChatGPT", "missing")]


@pytest.mark.skipif(os.name == "nt", reason="the stand-in is a script with a shebang line")
def test_install_runs_the_fixed_npm_command_only_when_confirmed(client, tmp_path, monkeypatch):
    bin_dir, log = tmp_path / "bin", tmp_path / "npm.log"
    bin_dir.mkdir()
    npm = bin_dir / "npm"                   # "installs" by writing a codex next to itself, and records its arguments
    npm.write_text(f"#!{sys.executable}\nimport sys, pathlib\npathlib.Path({str(log)!r}).write_text(' '.join("
                   f"sys.argv[1:]))\nc = pathlib.Path({str(bin_dir / 'codex')!r})\nc.write_text('#!/bin/sh\\n')\n"
                   "c.chmod(0o755)\n", encoding="utf-8")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setattr(limits.Path, "home", lambda: tmp_path)
    limits._cache.clear()
    assert limits.read("chatgpt")["can_install"] is True
    post = test_workbench.post
    assert post(client, "limits-install", service="chatgpt")[0] == 400 and not log.exists()
    assert post(client, "limits-install", service="chatgpt; rm -rf ~", confirm=True)[1]["ok"] is False
    assert not log.exists()
    assert post(client, "limits-install", service="chatgpt", confirm=True)[1]["ok"] is True
    assert log.read_text() == "install -g @openai/codex"
    assert limits.find_codex() == str(bin_dir / "codex") and "chatgpt" not in limits._cache


def test_the_sidebar_names_the_service_in_use(monkeypatch, tmp_path):
    from freehand import ui
    monkeypatch.setenv("FREEHAND_HOME", str(tmp_path))
    assert ui.service_text({"provider": "anthropic"}) == "Anthropic API"
    for cfg in ({"provider": "anthropic", "api_base": "http://127.0.0.1:4000"},     # one gateway, three APIs
                {"provider": "openai-responses", "api_base": "http://127.0.0.1:4000/v1"},
                {"provider": "openai-chat", "api_base": "http://127.0.0.1:4000/v1"}):
        assert ui.service_text(cfg) == "127.0.0.1:4000"
    assert ui.service_text({"provider": "copilot"}) == "GitHub Copilot"
    assert ui.service_text({"provider": "openai-responses", "auth": "api_key"}) == "OpenAI API"
    assert ui.service_text({"provider": "openai-responses", "auth": "auto"}, "chatgpt") == "ChatGPT plan"
    assert ui.service_text({"provider": "openai-chat", "api_base": "https://llm.example/v1"}) == "llm.example"
    assert ui.service_text({"provider": "openai-chat"}) == "No service set"


def test_usage_rows_say_which_service_and_whether_a_plan_paid(client):
    from freehand import ui
    from test_no_project import record
    sid = test_workbench.create(client, True)
    c = client.hub.controller(sid)
    record(c.dir, "A task", 1)

    def row():
        return next(r for r in get(client, "usage")[1]["items"] if r["id"] == sid)
    config = json.loads((c.dir / "config.json").read_text(encoding="utf-8"))
    assert row()["service"] == ui.service_text(config) and row()["plan"] is (row()["service"] in ui.PLAN_SERVICES)
    c.agent.meta["auth"] = "chatgpt"                    # as after a call signed with the ChatGPT sign-in
    c.agent.save_meta()
    config.update(provider="openai-responses", api_base="https://api.openai.com/v1")
    (c.dir / "config.json").write_text(json.dumps(config), encoding="utf-8")
    assert (row()["service"], row()["plan"]) == ("ChatGPT plan", True)


# ---- DeepSeek account balance: a saved API key against a scripted answer; nothing here reaches api.deepseek.com ----
import io
import threading
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_REAL_GET_JSON = limits._get_json


@pytest.fixture()
def deepseek_ok(monkeypatch):
    def answer(url, key, timeout=limits.HTTP_TIMEOUT_S):
        answer.calls.append((url, key, timeout))
        return {"is_available": True, "balance_infos": [
            {"currency": "CNY", "total_balance": "5.95", "granted_balance": "0.00", "topped_up_balance": "5.95"}]}
    answer.calls = []
    monkeypatch.setattr(limits.providers, "api_key", lambda name: "test-deepseek-key" if name == "DEEPSEEK_API_KEY" else None)
    monkeypatch.setattr(limits, "_get_json", answer)
    limits._cache.clear()
    yield answer
    limits._cache.clear()


def test_deepseek_balance_comes_from_the_fixed_official_endpoint(client, deepseek_ok, monkeypatch):
    rows = [{"id": "deepseek", "name": "DeepSeek", "present": True}]
    monkeypatch.setattr(client.hub, "credentials", lambda: rows)
    items = get(client, "limits")[1]["items"]
    assert [(r["id"], r["name"], r["state"], r["service"]) for r in items] == [
        ("deepseek", "DeepSeek", "ok", "DeepSeek API")]
    item = items[0]
    assert item["source"] == "DeepSeek API" and item["manage"] == "https://platform.deepseek.com/top_up"
    assert item["available"] is True
    assert item["balances"] == [{"currency": "CNY", "total": "5.95", "granted": "0.00", "topped_up": "5.95"}]
    assert item["checked"] > 0
    # the endpoint is fixed, never the connection's api_base, so the key goes to DeepSeek only
    assert deepseek_ok.calls == [(limits.DEEPSEEK_BALANCE_URL, "test-deepseek-key", limits.HTTP_TIMEOUT_S)]
    assert limits.DEEPSEEK_BALANCE_URL == "https://api.deepseek.com/user/balance"
    assert get(client, "limits")[1]["items"][0]["checked"] == item["checked"]      # cached for a minute
    assert len(deepseek_ok.calls) == 1
    get(client, "limits", fresh=1)
    assert len(deepseek_ok.calls) == 2
    rows[0]["present"] = False
    assert get(client, "limits", fresh=1)[1]["items"] == []                          # no key, no invented row


def test_deepseek_balance_keeps_currencies_and_refuses_odd_answers(deepseek_ok, monkeypatch):
    payload = {"is_available": False, "balance_infos": [
        {"currency": "usd", "total_balance": 3, "granted_balance": "1.25", "topped_up_balance": 1.75},
        {"currency": "CNY", "total_balance": "NaN", "topped_up_balance": "1"},
        {"currency": "", "total_balance": "2"},
        {"currency": "CNY", "total_balance": True},
        "not an object"]}
    monkeypatch.setattr(limits, "_get_json", lambda *a, **k: payload)
    found = limits.read("deepseek")
    assert found["state"] == "ok" and found["available"] is False
    assert found["balances"] == [{"currency": "USD", "total": "3", "granted": "1.25", "topped_up": "1.75"}]
    for bad in ({}, {"balance_infos": []}, {"balance_infos": "nope"}):
        monkeypatch.setattr(limits, "_get_json", lambda *a, **k: bad)
        assert limits.read("deepseek", fresh=True)["state"] == "error"


def test_deepseek_balance_explains_auth_network_and_shape_failures(deepseek_ok, monkeypatch):
    def fail(exc):
        def call(*a, **k):
            raise exc
        monkeypatch.setattr(limits, "_get_json", call)

    fail(urllib.error.HTTPError(limits.DEEPSEEK_BALANCE_URL, 401, "Unauthorized", {},
                                io.BytesIO(b'{"error":{"message":"Authentication Fails"}}')))
    found = limits.read("deepseek", fresh=True)
    assert found["state"] == "error" and "rejected the API key (HTTP 401)" in found["detail"]
    assert "test-deepseek-key" not in found["detail"]
    fail(urllib.error.HTTPError(limits.DEEPSEEK_BALANCE_URL, 429, "Too Many Requests", {}, io.BytesIO(b"")))
    assert "rate-limited" in limits.read("deepseek", fresh=True)["detail"]
    fail(urllib.error.HTTPError(limits.DEEPSEEK_BALANCE_URL, 500, "Server Error", {}, io.BytesIO(b"")))
    assert limits.read("deepseek", fresh=True)["detail"] == "DeepSeek could not report the balance (HTTP 500)."
    fail(urllib.error.HTTPError(limits.DEEPSEEK_BALANCE_URL, 503, "Unavailable", {},
                                io.BytesIO(b'{"error":{"message":"maintenance"}}')))
    assert limits.read("deepseek", fresh=True)["detail"] == (
        "DeepSeek could not report the balance (HTTP 503: maintenance).")
    fail(urllib.error.URLError("offline"))
    assert "Could not reach DeepSeek" in limits.read("deepseek", fresh=True)["detail"]
    fail(ValueError("not JSON; Authorization: Bearer test-deepseek-key"))
    found = limits.read("deepseek", fresh=True)
    assert found["detail"] == "DeepSeek returned an unreadable balance."
    assert "test-deepseek-key" not in found["detail"]
    monkeypatch.setattr(limits.providers, "api_key", lambda name: None)
    assert "No DeepSeek API key is saved" in limits.read("deepseek", fresh=True)["detail"]


@pytest.mark.parametrize("raw, expected", [
    ("bad\nkey", "DEEPSEEK_API_KEY contains invalid characters. Update or unset it in the environment."),
    ("   \t ", "DEEPSEEK_API_KEY is blank. Set a valid DeepSeek API key or unset it to use the saved key "
               "in Settings → Models."),
])
def test_deepseek_balance_rejects_a_malformed_environment_key_without_echoing_it(monkeypatch, raw, expected):
    calls = []
    monkeypatch.setenv("DEEPSEEK_API_KEY", raw)
    auth.Store().set_api_key("DEEPSEEK_API_KEY", "test-saved-key")      # the environment takes precedence
    monkeypatch.setattr(limits, "_get_json", lambda *a, **k: calls.append(a))
    limits._cache.clear()
    try:
        found = limits.read("deepseek", fresh=True)
    finally:
        limits._cache.clear()
    assert found["state"] == "error" and found["detail"] == expected
    assert "test-saved-key" not in json.dumps(found) and "bad" not in found["detail"].lower()
    assert not calls


@pytest.mark.parametrize("raw, expected", [
    ("bad\nkey", "The saved DeepSeek API key contains invalid characters. Replace it in Settings → Models."),
    ("   \t ", "The saved DeepSeek API key is blank. Replace it in Settings → Models."),
])
def test_deepseek_balance_rejects_a_malformed_saved_key_without_echoing_it(monkeypatch, raw, expected):
    calls = []
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    auth.Store().set_api_key("DEEPSEEK_API_KEY", raw)
    monkeypatch.setattr(limits, "_get_json", lambda *a, **k: calls.append(a))
    limits._cache.clear()
    try:
        found = limits.read("deepseek", fresh=True)
    finally:
        limits._cache.clear()
    assert found["state"] == "error" and found["detail"] == expected
    assert "bad" not in found["detail"].lower()
    assert not calls


def test_deepseek_http_request_sends_the_bearer_key_and_stays_bounded(deepseek_ok, monkeypatch):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Accept")))
            if self.path == "/large":
                body = b"x" * (limits.MAX_BALANCE_BYTES + 1)
            else:
                body = json.dumps({"is_available": True, "balance_infos": [
                    {"currency": "CNY", "total_balance": "5.95"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        monkeypatch.setattr(limits, "DEEPSEEK_BALANCE_URL", base + "/user/balance")
        monkeypatch.setattr(limits, "_get_json", _REAL_GET_JSON)       # exercise the real HTTP helper, not the double
        found = limits.deepseek()
        assert found["state"] == "ok" and found["balances"][0]["total"] == "5.95"
        assert seen[-1] == ("/user/balance", "Bearer test-deepseek-key", "application/json")
        assert limits._get_json(base + "/user/balance", "test-deepseek-key") == {
            "is_available": True, "balance_infos": [{"currency": "CNY", "total_balance": "5.95"}]}
        with pytest.raises(ValueError, match="too large"):
            limits._get_json(base + "/large", "test-deepseek-key")
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_deepseek_http_refuses_redirects_without_forwarding_the_bearer_key(deepseek_ok, monkeypatch):
    delivered = []

    class Target(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            delivered.append((self.path, self.headers.get("Authorization")))
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
    threading.Thread(target=target.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()

    class Redirect(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{target.server_address[1]}/balance")
            self.send_header("Content-Length", "0")
            self.end_headers()

    redirect = ThreadingHTTPServer(("127.0.0.1", 0), Redirect)
    threading.Thread(target=redirect.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{redirect.server_address[1]}"
        monkeypatch.setattr(limits, "_get_json", _REAL_GET_JSON)
        with pytest.raises(urllib.error.HTTPError) as caught:
            limits._get_json(base + "/user/balance", "test-deepseek-key")
        assert caught.value.code == 302 and delivered == []
        monkeypatch.setattr(limits, "DEEPSEEK_BALANCE_URL", base + "/user/balance")
        found = limits.deepseek()
        assert found["state"] == "error" and "HTTP 302" in found["detail"]
        assert "test-deepseek-key" not in json.dumps(found) and delivered == []
    finally:
        for httpd in (redirect, target):
            httpd.shutdown()
            httpd.server_close()
