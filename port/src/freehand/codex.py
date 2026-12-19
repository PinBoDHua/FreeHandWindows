"""ChatGPT plan limits through Codex's OAuth sign-in, the way Magpie reads them.

FreeHand's own ChatGPT sign-in is scoped to api.openai.com and cannot read plan limits. Codex's OAuth sign-in can:
Codex CLI and Magpie ask chatgpt.com/backend-api/wham/usage with it for the 5-hour and weekly windows. This module
reads, in order, FreeHand's own Codex quota sign-in (kept in auth.json), the Codex CLI's login (CODEX_HOME/auth.json,
refreshing and writing rotated tokens back safely), and offers Codex CLI's own sign-ins: browser OAuth on
localhost:1455 (default) and device code (when that port is busy).

Standard library only, like limits.py, so the frozen CLI bundles it without extra dependencies.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from freehand.runtime import auth, host

CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"     # Codex CLI's own OAuth client
CODEX_CLIENT_VERSION = "0.169.1"
CODEX_CALLBACK_PORT = 1455
CODEX_CALLBACK_PATH = "/auth/callback"
CODEX_SCOPES = "openid profile email offline_access api.connectors.read api.connectors.invoke"
WHAM_URL = "https://chatgpt.com/backend-api/wham/usage"
HTTP_TIMEOUT_S = 10
REFRESH_TIMEOUT_S = 30
REFRESH_MARGIN_S = 300
DEVICE_TIMEOUT_S = 900
DEVICE_POLL_MIN_S = 1.0
DEVICE_POLL_MISSES = 5
DEFAULT_POLL_S = 5.0
MAX_BYTES = 128 * 1024
REFRESH_GONE_CODES = {"refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated",
                      "invalid_grant"}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _auth_base() -> str:
    return auth.auth_base().rstrip("/")


def _user_agent() -> str:
    system = platform.system() or "Windows"
    if system == "Windows":
        version = ".".join(platform.version().split(".")[:3]) or "10.0"
        osname, terminal = "Windows " + version, "WindowsTerminal"
    elif system == "Darwin":
        osname, terminal = "Mac OS " + (platform.mac_ver()[0] or ""), "Apple_Terminal/455"
    else:
        osname, terminal = "Linux " + platform.release(), "xterm-256color"
    arch = {"AMD64": "x86_64", "ARM64": "arm64"}.get(platform.machine().upper(), platform.machine().lower())
    return f"codex_cli_rs/{CODEX_CLIENT_VERSION} ({osname}; {arch}) {terminal}"


def _headers(token: str | None = None, account_id: str = "", content_type: str = "") -> dict[str, str]:
    headers = {"Accept": "application/json", "originator": "codex_cli_rs", "User-Agent": _user_agent()}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if account_id:
        headers["chatgpt-account-id"] = account_id
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _http_json(method: str, url: str, *, headers: dict[str, str] | None = None, body: bytes | None = None,
               timeout: float = HTTP_TIMEOUT_S, limit: int = MAX_BYTES) -> dict[str, Any]:
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    # A fresh opener reads the system proxy now: urllib's global opener caches proxies from its first request, so a
    # service started before Clash/VPN was turned on would otherwise keep bypassing it until restarted. Refusing
    # redirects keeps OAuth tokens and account headers from traveling to another origin.
    with auth.api_opener().open(request, timeout=timeout) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("the answer was too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the answer was not a JSON object")
    return data


def _error_text(raw: bytes) -> tuple[str, str]:
    """The error code and message of an OAuth or API answer, bounded to one line each."""
    text = raw.decode("utf-8", "replace")
    try:
        data = json.loads(text)
    except ValueError:
        return "", " ".join(text.split())[:160]
    if not isinstance(data, dict):
        return "", " ".join(text.split())[:160]
    error, code, message = data.get("error"), "", ""
    if isinstance(error, str):
        code, message = error, str(data.get("error_description") or data.get("message") or "")
    elif isinstance(error, dict):
        code = str(error.get("code") or error.get("type") or "")
        message = str(error.get("message") or "")
    else:
        code = str(data.get("code") or "")
        message = str(data.get("error_description") or data.get("message") or data.get("detail") or "")
    if not message:
        message = code
    lines = " ".join(message.split()).splitlines()
    return code[:80], (lines[0][:160] if lines else "")


def _error_info(exc: urllib.error.HTTPError) -> tuple[int, str, str, bytes]:
    raw = b""
    with contextlib.suppress(OSError, http.client.HTTPException):
        raw = exc.read(MAX_BYTES)
    code, message = _error_text(raw)
    return exc.code, code, message, raw


def _refresh_gone(status: int, raw: bytes) -> bool:
    code = _error_text(raw)[0].lower()
    if code in REFRESH_GONE_CODES - {"invalid_grant"}:
        return True
    if status == 400 and code == "invalid_grant":
        return True
    return status == 401 and bool(code)


def _claims(tokens: dict[str, Any]) -> dict[str, Any]:
    id_token = tokens.get("id_token")
    if not isinstance(id_token, str) or not id_token:
        return {}
    try:
        return auth.jwt_claims(id_token)
    except (auth.AuthError, ValueError, TypeError):
        return {}


def _openai_auth(tokens: dict[str, Any]) -> dict[str, Any]:
    value = _claims(tokens).get("https://api.openai.com/auth")
    return value if isinstance(value, dict) else {}


def _account_id(tokens: dict[str, Any]) -> str:
    value = tokens.get("account_id")
    if isinstance(value, str) and value:
        return value
    from_claims = _openai_auth(tokens).get("chatgpt_account_id")
    return from_claims if isinstance(from_claims, str) else ""


def _plan(tokens: dict[str, Any]) -> str:
    value = _openai_auth(tokens).get("chatgpt_plan_type")
    return value if isinstance(value, str) else ""


def _email(tokens: dict[str, Any]) -> str:
    value = _claims(tokens).get("email")
    return value if isinstance(value, str) else ""


def _expires_at(token: str) -> float | None:
    try:
        exp = auth.jwt_claims(token).get("exp")
    except (auth.AuthError, ValueError, TypeError):
        return None
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return float(exp)
    return None


def _expiring(token: str) -> bool:
    exp = _expires_at(token)
    return exp is not None and exp - REFRESH_MARGIN_S <= time.time()


def _record(token_response: dict[str, Any]) -> dict[str, Any]:
    access = token_response.get("access_token")
    refresh = token_response.get("refresh_token")
    id_token = token_response.get("id_token")
    if not all(isinstance(value, str) and value for value in (access, refresh, id_token)):
        raise ValueError("ChatGPT sent back no token")
    tokens: dict[str, Any] = {"id_token": id_token, "access_token": access, "refresh_token": refresh}
    tokens["account_id"] = _account_id(tokens) or str(token_response.get("account_id") or "")
    record: dict[str, Any] = {"auth_mode": "chatgpt", "tokens": tokens, "last_refresh": _now_iso()}
    email, plan = _email(tokens), _plan(tokens)
    if email:
        record["email"] = email
    if plan:
        record["plan"] = plan
    return record


def wham_windows(payload: dict[str, Any], now: float | None = None) -> tuple[str, list[dict[str, Any]]]:
    """The plan and its primary (5-hour) and secondary (weekly) windows from /wham/usage."""
    rate = payload.get("rate_limit") if isinstance(payload, dict) else None
    if not isinstance(rate, dict):
        raise ValueError("ChatGPT returned no limits for this account.")
    now = time.time() if now is None else now
    windows = []
    for key in ("primary", "secondary"):
        window = rate.get(f"{key}_window")
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if not isinstance(used, (int, float)) or isinstance(used, bool):
            continue
        seconds = window.get("limit_window_seconds")
        minutes = (int(seconds // 60) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool)
                   and seconds > 0 else None)
        resets = window.get("reset_at")
        resets_at = (float(resets) if isinstance(resets, (int, float)) and not isinstance(resets, bool)
                     and resets > 0 else None)
        if resets_at is None:
            after = window.get("reset_after_seconds")
            if isinstance(after, (int, float)) and not isinstance(after, bool) and after > 0:
                resets_at = now + float(after)
        windows.append({"id": key, "used_percent": max(0.0, min(100.0, float(used))),
                        "minutes": minutes, "resets_at": resets_at})
    if not windows:
        raise ValueError("ChatGPT returned no limits for this account.")
    return str(payload.get("plan_type") or ""), windows


def _ask(token: str, account_id: str) -> tuple[dict[str, Any] | None, str, str]:
    try:
        data = _http_json("GET", WHAM_URL, headers=_headers(token=token, account_id=account_id))
    except urllib.error.HTTPError as exc:
        status, code, message, _ = _error_info(exc)
        if status == 401:
            return None, "unauthorized", ""
        if status == 403:
            tail = f": {message or code}" if message or code else ""
            return None, "signed_out", f"ChatGPT refused this sign-in (HTTP 403{tail}). Sign in again."
        tail = f": {message or code}" if message or code else ""
        return None, "error", f"ChatGPT could not report the limits (HTTP {status}{tail})."
    except (OSError, http.client.HTTPException, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        return None, "error", f"Could not reach ChatGPT to read the limits ({str(reason)[:120]})."
    try:
        plan, windows = wham_windows(data)
    except ValueError as exc:
        return None, "error", str(exc)
    return {"ok": True, "source": "ChatGPT", "plan": plan, "windows": windows}, "", ""


def _refresh(refresh_token: str, reason: str) -> dict[str, Any]:
    payload = {"client_id": CODEX_CLIENT_ID, "grant_type": "refresh_token", "refresh_token": refresh_token,
               "refresh_reason": reason}
    return _http_json("POST", _auth_base() + "/oauth/token",
                      headers=_headers(content_type="application/json"),
                      body=json.dumps(payload).encode("utf-8"), timeout=REFRESH_TIMEOUT_S)


def _refresh_failure(status: int, message: str, code: str) -> str:
    tail = f": {message or code}" if message or code else ""
    return f"ChatGPT could not refresh the sign-in (HTTP {status}{tail})."


def _refresh_network(exc: BaseException) -> str:
    reason = getattr(exc, "reason", exc)
    return f"Could not reach ChatGPT to refresh the sign-in ({str(reason)[:120]})."


def _own_usage(store: auth.Store, record: dict[str, Any]) -> dict[str, Any]:
    tokens = record.get("tokens") if isinstance(record.get("tokens"), dict) else {}
    access, refresh = tokens.get("access_token"), tokens.get("refresh_token")
    if not isinstance(access, str) or not access:
        return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                "detail": "ChatGPT sign-in is incomplete. Sign in again."}
    account_id, reason = _account_id(tokens), "proactive_expiry"
    if not _expiring(access):
        result, kind, detail = _ask(access, account_id)
        if result:
            return {**result, "own": True}
        if kind != "unauthorized":
            return {"ok": False, "state": kind, "source": "ChatGPT", "detail": detail}
        reason = "unauthorized_recovery"
    if not isinstance(refresh, str) or not refresh:
        return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                "detail": "ChatGPT sign-in expired. Sign in again."}
    try:
        fresh = _refresh(refresh, reason)
    except urllib.error.HTTPError as exc:
        status, code, message, raw = _error_info(exc)
        if _refresh_gone(status, raw):
            store.update_codex_oauth(refresh, {}, clear=True)
            return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                    "detail": "ChatGPT sign-in expired or was revoked. Sign in again."}
        return {"ok": False, "state": "error", "source": "ChatGPT",
                "detail": _refresh_failure(status, message, code)}
    except (OSError, http.client.HTTPException, ValueError) as exc:
        return {"ok": False, "state": "error", "source": "ChatGPT", "detail": _refresh_network(exc)}
    new_access = fresh.get("access_token")
    if not isinstance(new_access, str) or not new_access:
        return {"ok": False, "state": "error", "source": "ChatGPT",
                "detail": "ChatGPT refreshed the sign-in without a new access token."}
    store.update_codex_oauth(refresh, fresh)
    updated = dict(tokens)
    for key in ("access_token", "id_token", "refresh_token"):
        if isinstance(fresh.get(key), str) and fresh[key]:
            updated[key] = fresh[key]
    result, kind, detail = _ask(new_access, _account_id(updated) or account_id)
    if result:
        return {**result, "own": True}
    if kind == "unauthorized":
        return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                "detail": "ChatGPT sign-in expired or was revoked. Sign in again."}
    return {"ok": False, "state": kind, "source": "ChatGPT", "detail": detail}


def codex_home() -> Path:
    named = os.environ.get("CODEX_HOME")
    return Path(named).expanduser() if named else Path.home() / ".codex"


def cli_auth_path() -> Path:
    return codex_home() / "auth.json"


def _read_json_file(path: Path) -> tuple[bytes, dict[str, Any]] | None:
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return raw, data if isinstance(data, dict) else None


def _cli_tokens(data: dict[str, Any]) -> dict[str, Any] | None:
    if data.get("auth_mode") == "apikey":
        return None
    tokens = data.get("tokens")
    return tokens if isinstance(tokens, dict) and isinstance(tokens.get("access_token"), str) \
        and tokens["access_token"] else None


def _save_cli_tokens(path: Path, original_refresh: str, fresh: dict[str, Any]) -> bool:
    current = _read_json_file(path)
    if current is None:
        return False
    data = current[1]
    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or tokens.get("refresh_token") != original_refresh:
        return False
    updated = dict(tokens)
    for key in ("access_token", "id_token", "refresh_token"):
        if isinstance(fresh.get(key), str) and fresh[key]:
            updated[key] = fresh[key]
    data["tokens"] = updated
    data["last_refresh"] = _now_iso()
    payload = json.dumps(data, indent=2).encode("utf-8")
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        host.replace_file(tmp, path)
        return True
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink()
        return False


def _cli_usage() -> dict[str, Any] | None:
    path = cli_auth_path()
    if not path.is_file():
        return None
    with host.FileLock(path.with_name("auth.json.freehand.lock"), blocking=True):
        current = _read_json_file(path)
        if current is None:
            return None
        data = current[1]
        tokens = _cli_tokens(data)
        if tokens is None:
            return None
        access, refresh = tokens["access_token"], tokens.get("refresh_token")
        account_id, reason = _account_id(tokens), "proactive_expiry"
        if not _expiring(access):
            result, kind, detail = _ask(access, account_id)
            if result:
                return result
            if kind != "unauthorized":
                return {"ok": False, "state": kind, "source": "ChatGPT", "detail": detail}
            reason = "unauthorized_recovery"
        if not isinstance(refresh, str) or not refresh:
            return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                    "detail": "Codex sign-in expired. Sign in again."}
        try:
            fresh = _refresh(refresh, reason)
        except urllib.error.HTTPError as exc:
            status, code, message, raw = _error_info(exc)
            if _refresh_gone(status, raw):
                return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                        "detail": "Codex sign-in expired or was revoked. Sign in again."}
            return {"ok": False, "state": "error", "source": "ChatGPT",
                    "detail": _refresh_failure(status, message, code)}
        except (OSError, http.client.HTTPException, ValueError) as exc:
            return {"ok": False, "state": "error", "source": "ChatGPT", "detail": _refresh_network(exc)}
        new_access = fresh.get("access_token")
        if not isinstance(new_access, str) or not new_access:
            return {"ok": False, "state": "error", "source": "ChatGPT",
                    "detail": "ChatGPT refreshed the sign-in without a new access token."}
        _save_cli_tokens(path, refresh, fresh)
        updated = dict(tokens)
        for key in ("access_token", "id_token", "refresh_token"):
            if isinstance(fresh.get(key), str) and fresh[key]:
                updated[key] = fresh[key]
        result, kind, detail = _ask(new_access, _account_id(updated) or account_id)
        if result:
            return result
        if kind == "unauthorized":
            return {"ok": False, "state": "signed_out", "source": "ChatGPT",
                    "detail": "Codex sign-in expired or was revoked. Sign in again."}
        return {"ok": False, "state": kind, "source": "ChatGPT", "detail": detail}


def usage(store: auth.Store | None = None) -> dict[str, Any] | None:
    """Read the plan limits with FreeHand's own Codex sign-in or the Codex CLI's auth.json; None when neither exists."""
    store = store or auth.Store()
    failure: dict[str, Any] | None = None
    record = store.codex_oauth()
    if record is not None:
        result = _own_usage(store, record)
        if result.get("ok"):
            return result
        failure = result
    cli = _cli_usage()
    if cli is not None:
        if cli.get("ok"):
            return cli
        failure = failure or cli
    return failure


def logout(store: auth.Store | None = None) -> None:
    """Forget FreeHand's own Codex quota sign-in; the Codex CLI's own auth.json is left alone."""
    (store or auth.Store()).set_codex_oauth(None)


class _SignInError(Exception):
    """A device sign-in ChatGPT refused or could not complete; told to the person as it is."""


def _device_start() -> dict[str, Any]:
    try:
        data = _http_json("POST", _auth_base() + "/api/accounts/deviceauth/usercode",
                          headers=_headers(content_type="application/json"),
                          body=json.dumps({"client_id": CODEX_CLIENT_ID}).encode("utf-8"))
    except urllib.error.HTTPError as exc:
        status, code, message, _ = _error_info(exc)
        if status == 404:
            raise _SignInError("ChatGPT does not offer a device code for this sign-in right now.") from None
        tail = f": {message or code}" if message or code else ""
        hint = " Turn on your proxy or VPN and try again." if status == 403 else ""
        raise _SignInError(f"ChatGPT gave no sign-in code (HTTP {status}{tail}).{hint}") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise _SignInError(f"Could not reach ChatGPT for a sign-in code ({str(reason)[:120]}). "
                           "Check that your proxy or VPN can reach auth.openai.com, then try again.") from None
    device_id, code = data.get("device_auth_id"), data.get("user_code") or data.get("usercode")
    if not isinstance(device_id, str) or not device_id or not isinstance(code, str) or not code:
        raise _SignInError("ChatGPT gave no sign-in code.")
    try:
        seconds = float(data.get("interval"))
    except (TypeError, ValueError):
        seconds = DEFAULT_POLL_S
    return {"device_auth_id": device_id, "user_code": code, "interval": max(DEVICE_POLL_MIN_S, seconds)}


def _device_poll(device_id: str, user_code: str) -> tuple[str, str] | None:
    try:
        data = _http_json("POST", _auth_base() + "/api/accounts/deviceauth/token",
                          headers=_headers(content_type="application/json"),
                          body=json.dumps({"device_auth_id": device_id, "user_code": user_code}).encode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            with contextlib.suppress(OSError, http.client.HTTPException):
                exc.read(MAX_BYTES)
            return None
        status, code, message, _ = _error_info(exc)
        tail = f": {message or code}" if message or code else ""
        raise _SignInError(f"ChatGPT refused the sign-in (HTTP {status}{tail}).") from None
    code, verifier = data.get("authorization_code"), data.get("code_verifier")
    if not isinstance(code, str) or not code or not isinstance(verifier, str) or not verifier:
        raise _SignInError("ChatGPT finished the sign-in but sent no code.")
    return code, verifier


def _device_exchange(code: str, verifier: str) -> dict[str, Any]:
    form = urllib.parse.urlencode({"grant_type": "authorization_code", "code": code,
                                   "redirect_uri": _auth_base() + "/deviceauth/callback",
                                   "client_id": CODEX_CLIENT_ID, "code_verifier": verifier}).encode("utf-8")
    try:
        data = _http_json("POST", _auth_base() + "/oauth/token",
                          headers=_headers(content_type="application/x-www-form-urlencoded"), body=form,
                          timeout=REFRESH_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        status, ecode, message, _ = _error_info(exc)
        tail = f": {message or ecode}" if message or ecode else ""
        raise _SignInError(f"ChatGPT refused the sign-in (HTTP {status}{tail}).") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise _SignInError(f"Could not finish the ChatGPT sign-in ({str(reason)[:120]}).") from None
    try:
        return _record(data)
    except ValueError as exc:
        raise _SignInError(str(exc)) from None


def login(store: auth.Store | None = None, *, notify: Callable[[dict[str, Any]], Any] | None = None,
          stop: threading.Event | None = None, timeout: float = DEVICE_TIMEOUT_S) -> dict[str, Any]:
    """Sign in with ChatGPT by device code (as Codex CLI does) and keep only the Codex quota credential."""
    store = store or auth.Store()
    deadline = time.monotonic() + timeout
    start = _device_start()
    if notify is not None:
        notify({"url": _auth_base() + "/codex/device", "code": start["user_code"]})
    misses = 0
    while True:
        if stop is not None and stop.is_set():
            raise _SignInError("The ChatGPT sign-in was cancelled.")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _SignInError("The ChatGPT sign-in code expired. Try again.")
        time.sleep(min(start["interval"], remaining))
        if stop is not None and stop.is_set():
            raise _SignInError("The ChatGPT sign-in was cancelled.")
        try:
            ok = _device_poll(start["device_auth_id"], start["user_code"])
        except (OSError, http.client.HTTPException, ValueError) as exc:
            misses += 1
            if misses >= DEVICE_POLL_MISSES:
                raise _SignInError(f"Couldn't ask ChatGPT whether the code was entered ({exc}).") from None
            continue
        misses = 0
        if ok is None:
            continue
        record = _device_exchange(ok[0], ok[1])
        store.set_codex_oauth(record)
        return record


class _PortBusy(OSError):
    """The fixed Codex callback port could not be opened, so the device-code sign-in is tried instead."""


class _CallbackServer(ThreadingHTTPServer):
    allow_reuse_address = False
    daemon_threads = True


def browser_login(store: auth.Store | None = None, *, notify: Callable[[dict[str, Any]], Any] | None = None,
                  stop: threading.Event | None = None, timeout: float = DEVICE_TIMEOUT_S) -> dict[str, Any]:
    """Codex CLI's default sign-in: the browser returns to localhost:1455/auth/callback with a one-time code."""
    store = store or auth.Store()
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(32)
    redirect = f"http://localhost:{CODEX_CALLBACK_PORT}{CODEX_CALLBACK_PATH}"
    result: dict[str, str] = {}
    done = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _page(self, status: int, message: str) -> None:
            body = ("<!doctype html><meta charset='utf-8'><title>Freehand</title><body style='font-family:system-ui;"
                    "padding:48px;text-align:center'><h1 style='font-size:20px'>Freehand</h1><p>"
                    + message + "</p></body>").encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urllib.parse.urlsplit(self.path)
            if parsed.path != CODEX_CALLBACK_PATH:
                return self._page(404, "Not found.")
            query = {key: values[0] for key, values in urllib.parse.parse_qs(parsed.query).items()}
            if query.get("state") != state:
                return self._page(400, "This sign-in link does not match the pending Freehand sign-in.")
            if query.get("error"):
                self._page(400, "ChatGPT was not connected. You can close this window.")
            elif not query.get("code"):
                self._page(400, "The callback did not contain an authorization code.")
                query = {"error": "missing_code"}
            else:
                self._page(200, "Signed in. You can close this window and return to Freehand.")
            result.update(query)
            done.set()

    try:
        server = _CallbackServer(("127.0.0.1", CODEX_CALLBACK_PORT), Handler)
    except OSError as exc:
        raise _PortBusy(f"localhost:{CODEX_CALLBACK_PORT} is busy ({exc})") from None
    deadline = time.monotonic() + timeout
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
    thread.start()
    try:
        params = urllib.parse.urlencode({
            "response_type": "code", "client_id": CODEX_CLIENT_ID, "redirect_uri": redirect,
            "scope": CODEX_SCOPES, "code_challenge": challenge, "code_challenge_method": "S256",
            "id_token_add_organizations": "true", "codex_cli_simplified_flow": "true", "state": state,
            "originator": "codex_cli_rs"})
        if notify is not None:
            notify({"url": _auth_base() + "/oauth/authorize?" + params, "code": None})
        while not done.wait(0.1):
            if stop is not None and stop.is_set():
                raise _SignInError("The ChatGPT sign-in was cancelled.")
            if time.monotonic() >= deadline:
                raise _SignInError("The ChatGPT sign-in timed out. Try again.")
    finally:
        server.shutdown()
        server.server_close()
    if result.get("error"):
        raise _SignInError(f"ChatGPT sign-in was not completed ({result['error']}).")
    form = urllib.parse.urlencode({"grant_type": "authorization_code", "code": result["code"],
                                   "redirect_uri": redirect, "client_id": CODEX_CLIENT_ID,
                                   "code_verifier": verifier}).encode("utf-8")
    try:
        data = _http_json("POST", _auth_base() + "/oauth/token",
                          headers=_headers(content_type="application/x-www-form-urlencoded"), body=form,
                          timeout=REFRESH_TIMEOUT_S)
    except urllib.error.HTTPError as exc:
        status, ecode, message, _ = _error_info(exc)
        tail = f": {message or ecode}" if message or ecode else ""
        raise _SignInError(f"ChatGPT refused the sign-in (HTTP {status}{tail}).") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        reason = getattr(exc, "reason", exc)
        raise _SignInError(f"Could not finish the ChatGPT sign-in ({str(reason)[:120]}).") from None
    try:
        record = _record(data)
    except ValueError as exc:
        raise _SignInError(str(exc)) from None
    store.set_codex_oauth(record)
    return record


def sign_in(store: auth.Store | None = None, *, notify: Callable[[dict[str, Any]], Any] | None = None,
            stop: threading.Event | None = None, timeout: float = DEVICE_TIMEOUT_S) -> dict[str, Any]:
    """Codex CLI's browser sign-in, falling back to device code when localhost:1455 cannot be opened."""
    try:
        return browser_login(store=store, notify=notify, stop=stop, timeout=timeout)
    except _PortBusy:
        return login(store=store, notify=notify, stop=stop, timeout=timeout)
