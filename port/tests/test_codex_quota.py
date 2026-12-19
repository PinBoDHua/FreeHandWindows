"""ChatGPT plan limits through Codex's OAuth sign-in: local HTTP stand-ins; nothing here reaches OpenAI."""
from __future__ import annotations

import base64
import json
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from freehand import codex, limits
from freehand.runtime import auth


def _b64(value: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b"=").decode("ascii")


def token_with_exp(exp: float, marker: str = "access") -> str:
    return f"{_b64({'alg': 'none'})}.{_b64({'exp': exp, 'marker': marker})}.sig"


def codex_id_token(account: str = "acct-1", plan: str = "plus", email: str = "user@example.com") -> str:
    claims = {"email": email, "https://api.openai.com/auth": {
        "chatgpt_account_id": account, "chatgpt_plan_type": plan}}
    return f"{_b64({'alg': 'none'})}.{_b64(claims)}.sig"


def wham_payload(plan: str = "plus", primary: float = 4, secondary: float = 41, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    return {"plan_type": plan, "rate_limit": {"allowed": True, "limit_reached": False,
        "primary_window": {"used_percent": primary, "limit_window_seconds": 18000, "reset_at": int(now) + 1000},
        "secondary_window": {"used_percent": secondary, "limit_window_seconds": 604800,
                             "reset_at": int(now) + 500000}}}


class Api:
    """A local HTTP stand-in for auth.openai.com and chatgpt.com."""

    def __init__(self, routes):
        self.routes, self.seen, api = routes, [], self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self, method):
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                headers = {key.lower(): value for key, value in self.headers.items()}
                api.seen.append((method, self.path, headers, raw))
                result = api.routes(method, self.path, headers, raw)
                status, payload = result[:2]
                extra_headers = result[2] if len(result) > 2 else {}
                body = payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for name, value in extra_headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": .01}, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(autouse=True)
def clean_limits_cache():
    limits._cache.clear()
    yield
    limits._cache.clear()


def test_own_codex_signin_reads_five_hour_and_weekly_windows(monkeypatch):
    now = time.time()
    api = Api(lambda method, path, headers, raw: (200, wham_payload(now=now))
              if path == "/backend-api/wham/usage" else (404, {}))
    try:
        monkeypatch.setattr(codex, "WHAM_URL", api.base + "/backend-api/wham/usage")
        auth.Store().set_codex_oauth({"auth_mode": "chatgpt", "tokens": {
            "access_token": "access-1", "refresh_token": "refresh-1", "id_token": "", "account_id": "acct-1"}})
        found = limits.read("chatgpt", fresh=True)
        assert found["state"] == "ok" and found["plan"] == "plus" and found["source"] == "ChatGPT"
        assert found["service"] == "ChatGPT plan" and found["signout"] == "codex"
        assert [(w["id"], w["used_percent"], w["minutes"]) for w in found["windows"]] == [
            ("primary", 4.0, 300), ("secondary", 41.0, 10080)]
        assert found["windows"][0]["resets_at"] == pytest.approx(now + 1000, abs=5)
        assert found["windows"][1]["resets_at"] == pytest.approx(now + 500000, abs=5)
        _, _, headers, _ = api.seen[0]
        assert headers["authorization"] == "Bearer access-1"
        assert headers["chatgpt-account-id"] == "acct-1"
        assert headers["originator"] == "codex_cli_rs"
        assert headers["user-agent"].startswith("codex_cli_rs/")
    finally:
        api.close()


def test_own_codex_signin_refuses_redirects_without_forwarding_tokens(monkeypatch):
    target_seen = []
    target = Api(lambda method, path, headers, raw: (
        target_seen.append((method, path, headers.get("authorization"), headers.get("chatgpt-account-id"))) or
        (200, wham_payload())))
    redirect = Api(lambda method, path, headers, raw: (
        302, b"", {"Location": target.base + "/backend-api/wham/usage"}))
    try:
        monkeypatch.setattr(codex, "WHAM_URL", redirect.base + "/backend-api/wham/usage")
        auth.Store().set_codex_oauth({"auth_mode": "chatgpt", "tokens": {
            "access_token": "redirect-access", "refresh_token": "redirect-refresh", "id_token": "",
            "account_id": "acct-redirect"}})
        found = limits.read("chatgpt", fresh=True)
        assert found["state"] == "error" and "HTTP 302" in found["detail"]
        assert target_seen == []
        _, _, headers, _ = redirect.seen[0]
        assert headers["authorization"] == "Bearer redirect-access"
        assert headers["chatgpt-account-id"] == "acct-redirect"
        assert "redirect-access" not in json.dumps(found)
    finally:
        redirect.close()
        target.close()


def test_codex_cli_auth_file_refreshes_and_writes_tokens_back(monkeypatch, tmp_path):
    now = time.time()
    old_refresh, new_refresh = "old-refresh", "new-refresh"
    expired, fresh_access = token_with_exp(now - 60), token_with_exp(now + 3600, "fresh")
    id_token = codex_id_token("acct-cli", "pro")

    def routes(method, path, headers, raw):
        if path == "/oauth/token":
            assert json.loads(raw) == {"client_id": codex.CODEX_CLIENT_ID, "grant_type": "refresh_token",
                                       "refresh_token": old_refresh, "refresh_reason": "proactive_expiry"}
            return 200, {"access_token": fresh_access, "refresh_token": new_refresh, "id_token": id_token}
        if path == "/backend-api/wham/usage":
            assert headers["authorization"] == f"Bearer {fresh_access}"
            assert headers["chatgpt-account-id"] == "acct-cli"
            return 200, wham_payload(plan="pro", primary=12, secondary=63, now=now)
        return 404, {}

    api = Api(routes)
    try:
        monkeypatch.setattr(codex, "WHAM_URL", api.base + "/backend-api/wham/usage")
        monkeypatch.setenv("FREEHAND_AUTH_BASE", api.base)
        codex_home = tmp_path / "codex"
        codex_home.mkdir()
        monkeypatch.setenv("CODEX_HOME", str(codex_home))
        path = codex_home / "auth.json"
        path.write_text(json.dumps({"OPENAI_API_KEY": None, "auth_mode": "chatgpt", "keep": "yes",
            "tokens": {"id_token": id_token, "access_token": expired, "refresh_token": old_refresh,
                       "account_id": "acct-cli"}}), encoding="utf-8")
        found = limits.read("chatgpt", fresh=True)
        assert found["state"] == "ok" and found["plan"] == "pro" and found["source"] == "ChatGPT"
        assert [w["minutes"] for w in found["windows"]] == [300, 10080]
        saved = json.loads(path.read_text(encoding="utf-8"))
        assert saved["keep"] == "yes" and saved["OPENAI_API_KEY"] is None
        assert saved["tokens"]["access_token"] == fresh_access
        assert saved["tokens"]["refresh_token"] == new_refresh
        assert saved["tokens"]["id_token"] == id_token and "last_refresh" in saved
        assert auth.Store().codex_oauth() is None            # FreeHand's own store was not touched
    finally:
        api.close()


def test_device_code_signin_saves_credential_and_reads_limits(monkeypatch):
    monkeypatch.setattr(codex, "DEVICE_POLL_MIN_S", 0.01)
    calls = {"poll": 0}
    new_access = token_with_exp(time.time() + 3600, "device")
    id_token = codex_id_token("acct-device", "plus", "dev@example.com")

    def routes(method, path, headers, raw):
        if path == "/api/accounts/deviceauth/usercode":
            assert json.loads(raw) == {"client_id": codex.CODEX_CLIENT_ID}
            return 200, {"device_auth_id": "dev-1", "user_code": "ABCD-1234", "interval": "0.01"}
        if path == "/api/accounts/deviceauth/token":
            calls["poll"] += 1
            return (403, {"error": "pending"}) if calls["poll"] == 1 else (
                200, {"authorization_code": "auth-code", "code_verifier": "verifier-1"})
        if path == "/oauth/token":
            form = dict(urllib.parse.parse_qsl(raw.decode("utf-8")))
            assert form == {"grant_type": "authorization_code", "code": "auth-code",
                            "redirect_uri": api.base + "/deviceauth/callback", "client_id": codex.CODEX_CLIENT_ID,
                            "code_verifier": "verifier-1"}
            return 200, {"access_token": new_access, "refresh_token": "device-refresh", "id_token": id_token}
        if path == "/backend-api/wham/usage":
            assert headers["authorization"] == f"Bearer {new_access}"
            assert headers["chatgpt-account-id"] == "acct-device"
            return 200, wham_payload()
        return 404, {}

    api = Api(routes)
    try:
        monkeypatch.setenv("FREEHAND_AUTH_BASE", api.base)
        monkeypatch.setattr(codex, "WHAM_URL", api.base + "/backend-api/wham/usage")
        seen = []
        codex.login(notify=seen.append, timeout=5)
        assert seen and seen[0]["code"] == "ABCD-1234" and seen[0]["url"] == api.base + "/codex/device"
        record = auth.Store().codex_oauth()
        assert record["tokens"]["access_token"] == new_access
        assert record["tokens"]["account_id"] == "acct-device" and record["plan"] == "plus"
        found = limits.read("chatgpt", fresh=True)
        assert found["state"] == "ok" and found["signout"] == "codex"
    finally:
        api.close()


def test_unauthorized_usage_asks_for_a_recovery_refresh(monkeypatch):
    now = time.time()
    fresh_access = token_with_exp(now + 3600, "recovered")
    calls = {"wham": 0}

    def routes(method, path, headers, raw):
        if path == "/backend-api/wham/usage":
            calls["wham"] += 1
            if calls["wham"] == 1:
                return 401, {"error": {"message": "token expired"}}
            assert headers["authorization"] == f"Bearer {fresh_access}"
            return 200, wham_payload(now=now)
        if path == "/oauth/token":
            body = json.loads(raw)
            assert body["grant_type"] == "refresh_token" and body["refresh_reason"] == "unauthorized_recovery"
            return 200, {"access_token": fresh_access, "refresh_token": "refresh-2",
                         "id_token": codex_id_token("acct-1", "plus")}
        return 404, {}

    api = Api(routes)
    try:
        monkeypatch.setenv("FREEHAND_AUTH_BASE", api.base)
        monkeypatch.setattr(codex, "WHAM_URL", api.base + "/backend-api/wham/usage")
        auth.Store().set_codex_oauth({"auth_mode": "chatgpt", "tokens": {
            "access_token": token_with_exp(now + 3600, "old"), "refresh_token": "refresh-1",
            "id_token": codex_id_token("acct-1", "plus"), "account_id": "acct-1"}})
        found = limits.read("chatgpt", fresh=True)
        assert found["state"] == "ok" and found["signout"] == "codex" and calls["wham"] == 2
        assert auth.Store().codex_oauth()["tokens"]["refresh_token"] == "refresh-2"
    finally:
        api.close()


def test_refused_refresh_clears_own_signin_and_asks_to_sign_in_again(monkeypatch):
    api = Api(lambda method, path, headers, raw: (400, {"error": "refresh_token_reused"})
              if path == "/oauth/token" else (404, {}))
    try:
        monkeypatch.setenv("FREEHAND_AUTH_BASE", api.base)
        monkeypatch.setattr(limits, "find_codex", lambda: None)
        store = auth.Store()
        store.set_codex_oauth({"auth_mode": "chatgpt", "tokens": {
            "access_token": token_with_exp(time.time() - 60), "refresh_token": "dead",
            "id_token": "", "account_id": "acct-1"}})
        found = limits.read("chatgpt", fresh=True)
        assert found["state"] == "signed_out" and found["signin"] == "codex"
        assert "revoked" in found["detail"]
        assert store.codex_oauth() is None
    finally:
        api.close()


import test_workbench  # noqa: E402

client = test_workbench.client


def test_hub_codex_signin_route_and_logout(client, monkeypatch):
    calls = []

    def fake_login(store, notify=None, stop=None, timeout=None):
        calls.append(1)
        if notify:
            notify({"url": "https://auth.openai.com/codex/device", "code": "WXYZ-1234"})
        record = {"auth_mode": "chatgpt", "tokens": {"access_token": "a", "refresh_token": "r",
                                                     "id_token": "", "account_id": "acct"}}
        store.set_codex_oauth(record)
        return record

    monkeypatch.setattr(codex, "sign_in", fake_login)
    status, body = client.request("/api/login", {"service": "codex"})
    assert status == 200
    assert body["signin"]["service"] == "codex" and body["signin"]["code"] == "WXYZ-1234"
    settings = {}
    for _ in range(100):
        settings = client.request("/api/settings")[1]
        if (settings.get("signin") or {}).get("done"):
            break
        time.sleep(0.02)
    assert settings["signin"]["done"] is True and calls == [1]
    assert auth.Store().codex_oauth()["tokens"]["account_id"] == "acct"
    status, _ = client.request("/api/logout", {"service": "codex"})
    assert status == 200 and auth.Store().codex_oauth() is None


def test_browser_oauth_callback_saves_signin_without_device_auth(monkeypatch):
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setattr(codex, "CODEX_CALLBACK_PORT", port)

    def routes(method, path, headers, raw):
        if path == "/oauth/token":
            form = dict(urllib.parse.parse_qsl(raw.decode("utf-8")))
            assert form["grant_type"] == "authorization_code" and form["code"] == "browser-code"
            assert form["redirect_uri"] == f"http://localhost:{port}/auth/callback"
            assert form["client_id"] == codex.CODEX_CLIENT_ID and form["code_verifier"]
            return 200, {"access_token": "access-browser", "refresh_token": "refresh-browser",
                         "id_token": codex_id_token("acct-browser", "plus")}
        return 404, {}

    api = Api(routes)
    try:
        monkeypatch.setenv("FREEHAND_AUTH_BASE", api.base)
        result = {}
        thread = threading.Thread(target=lambda: result.update(
            {"record": codex.browser_login(notify=lambda info: result.update(info), timeout=5)}), daemon=True)
        thread.start()
        deadline = time.time() + 5
        while "url" not in result and time.time() < deadline:
            time.sleep(0.02)
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(result["url"]).query))
        assert result["url"].startswith(api.base + "/oauth/authorize?")
        assert query["client_id"] == codex.CODEX_CLIENT_ID and query["response_type"] == "code"
        assert query["redirect_uri"] == f"http://localhost:{port}/auth/callback"
        assert query["scope"] == codex.CODEX_SCOPES and query["code_challenge_method"] == "S256"
        assert query["codex_cli_simplified_flow"] == "true" and query["originator"] == "codex_cli_rs"
        callback = (f"http://127.0.0.1:{port}/auth/callback?code=browser-code&state="
                    + urllib.parse.quote(query["state"]))
        with urllib.request.urlopen(callback, timeout=5) as response:
            assert response.status == 200 and "Signed in" in response.read().decode("utf-8")
        thread.join(timeout=5)
        assert not thread.is_alive() and result["record"]["tokens"]["access_token"] == "access-browser"
        assert auth.Store().codex_oauth()["tokens"]["account_id"] == "acct-browser"
    finally:
        api.close()


def test_browser_login_falls_back_to_device_when_callback_port_is_busy(monkeypatch):
    def busy(**_kwargs):
        raise codex._PortBusy("busy")

    monkeypatch.setattr(codex, "browser_login", busy)
    monkeypatch.setattr(codex, "login", lambda **_kwargs: {"ok": "device"})
    assert codex.sign_in() == {"ok": "device"}
