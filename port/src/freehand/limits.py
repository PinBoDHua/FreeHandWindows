"""How much of a plan is left, for the services that can say.

One reader per service, keyed by the row ID of `Hub.credentials()`; a reader returns the same shape whatever is behind
it, so the page draws every service the same way and a new one is added here only:

    {"state": "ok", "plan": "plus", "source": "Codex CLI", "service": "ChatGPT plan",
     "windows": [{"id": "primary", "minutes": 300, "used_percent": 4.0, "resets_at": 1796487151}]}

or, for a service that bills an API account instead of a plan:

    {"state": "ok", "source": "DeepSeek API", "service": "DeepSeek API",
     "manage": "https://platform.deepseek.com/top_up", "available": true,
     "balances": [{"currency": "CNY", "total": "5.95", "granted": "0.00", "topped_up": "5.95"}]}

or a state that says why there is nothing: "missing" (the program that knows is not installed), "signed_out" or
"error", each with a `detail` the page can show. Nothing is estimated: a service without a reader has no row.

ChatGPT: FreeHand's own ChatGPT sign-in cannot read the plan's limits (api.openai.com reports none, checked
2026-12-05; the ChatGPT web backend rejects it with 401, checked 2026-12-15). Codex's OAuth sign-in can: codex.usage()
reads chatgpt.com/backend-api/wham/usage with FreeHand's Codex quota sign-in or ~/.codex/auth.json (like Magpie), and
the Codex CLI's app server is kept as a fallback for a login stored in a keychain FreeHand cannot read.

DeepSeek: the API key's account balance comes from the official, read-only `GET /user/balance` endpoint. The address is
fixed here (never taken from a connection's api_base), so the saved key cannot be sent to a server of someone else's
choosing.
"""
from __future__ import annotations

import contextlib
from decimal import Decimal, InvalidOperation
import http.client
import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, TimeoutError
from pathlib import Path
from typing import Any, Callable

from freehand import __version__, codex
from freehand.runtime import auth, host, providers

CODEX_TIMEOUT_S = 15
INSTALL_TIMEOUT_S = 300
HTTP_TIMEOUT_S = 8
MAX_BALANCE_BYTES = 64 * 1024
CACHE_S = 60                    # the page may be opened often; the service is asked at most this often
CODEX_INSTALL = "npm install -g @openai/codex"
CODEX_LOGIN = "codex login"
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
DEEPSEEK_TOP_UP = "https://platform.deepseek.com/top_up"

_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_lock = threading.Lock()


def find_codex() -> str | None:
    """The Codex CLI: on PATH, or where npm puts global programs, which a server started from the desktop (with the
    short PATH of a graphical session) would not find by PATH alone."""
    if host.IS_WINDOWS:
        appdata = os.environ.get("APPDATA")
        return host.find_program("codex", extra_dirs=[Path(appdata) / "npm"] if appdata else [])
    found = host.find_program("codex")
    if found:
        return found
    places = [Path.home() / ".local" / "bin", Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    node = host.path_executable("node")
    if node:
        places.insert(0, Path(os.path.realpath(node)).parent)
    for place in places:
        if os.access(place / "codex", os.X_OK):
            return str(place / "codex")
    return None


def find_npm() -> str | None:
    found = host.find_program("npm")
    if found or host.IS_WINDOWS:
        return found
    node = host.path_executable("node")
    beside = Path(os.path.realpath(node)).parent / "npm" if node else None
    return str(beside) if beside and os.access(beside, os.X_OK) else None


def install_codex() -> dict[str, Any]:
    """Install the Codex CLI with npm, as the person asked with the page's button. The command is fixed: nothing the
    page sends becomes part of it."""
    npm = find_npm()
    if not npm:
        return {"ok": False, "detail": "npm was not found. Install Node.js first, then try again."}
    job = host.ProcessJob()
    try:
        proc = subprocess.Popen([npm, *CODEX_INSTALL.split()[1:]], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL,
                                **host.group_kwargs())
    except BaseException as exc:
        job.close()
        if isinstance(exc, OSError):
            return {"ok": False, "detail": str(exc)[:300]}
        raise
    job.assign(proc)
    try:
        stdout, stderr = proc.communicate(timeout=INSTALL_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        host.kill_tree(proc)
        job.close()
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.communicate(timeout=5)
        return {"ok": False, "detail": "The installation did not finish in time."}
    except OSError as exc:
        host.kill_tree(proc)
        return {"ok": False, "detail": str(exc)[:300]}
    finally:
        job.close()
    tail = "\n".join((stderr or stdout or "").strip().splitlines()[-6:])[:600]
    return {"ok": proc.returncode == 0 and find_codex() is not None, "detail": tail}


def _rpc(command: list[str], calls: list[tuple[str, dict[str, Any] | None]], timeout: float) -> list[dict[str, Any]]:
    """Run an app server over standard input and output (a JSON object a line) and return the reply to each call."""
    deadline = time.monotonic() + timeout
    job = host.ProcessJob()
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                text=True, encoding="utf-8", **host.group_kwargs())
    except BaseException:
        job.close()
        raise
    assigned = job.assign(proc)
    result: Future[list[dict[str, Any]]] = Future()

    def exchange() -> list[dict[str, Any]]:
        def send(obj: dict[str, Any]) -> None:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(obj) + "\n")
            proc.stdin.flush()

        def reply(want: int) -> dict[str, Any]:
            assert proc.stdout is not None
            for line in proc.stdout:
                try:
                    data = json.loads(line)
                except ValueError:
                    continue
                if isinstance(data, dict) and data.get("id") == want:
                    return data
            raise OSError("the app server closed before it answered")

        send({"id": 0, "method": "initialize", "params": {"clientInfo": {
            "name": "freehand", "title": "Freehand", "version": __version__}}})
        reply(0)
        send({"method": "initialized"})
        out = []
        for n, (method, params) in enumerate(calls, 1):
            send({"id": n, "method": method, **({"params": params} if params is not None else {})})
            out.append(reply(n))
        return out

    def run() -> None:
        # Only the reader closes the pipes. Closing a buffered stream from another thread can wait on its lock.
        try:
            assert proc.stdin is not None and proc.stdout is not None
            with proc.stdin, proc.stdout:
                result.set_result(exchange())
        except Exception as exc:
            if not result.done():
                result.set_exception(exc)

    try:
        threading.Thread(target=run, daemon=True).start()
        return result.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        raise OSError("the app server timed out") from None
    finally:
        job.close()
        if not host.IS_WINDOWS:
            # The group can outlive the launcher and keep its stdout open.
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        elif not assigned:
            threading.Thread(target=host.kill_tree, args=(proc,), daemon=True).start()
        try:
            proc.wait(timeout=max(0, min(.1, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, daemon=True).start()


def _codex_windows(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    windows = []
    for key in ("primary", "secondary"):
        w = snapshot.get(key)
        if not isinstance(w, dict) or not isinstance(w.get("usedPercent"), (int, float)):
            continue
        resets, minutes = w.get("resetsAt"), w.get("windowDurationMins")
        windows.append({"id": key, "used_percent": max(0.0, min(100.0, float(w["usedPercent"]))),
                        "minutes": int(minutes) if isinstance(minutes, (int, float)) and minutes > 0 else None,
                        "resets_at": float(resets) if isinstance(resets, (int, float)) and resets > 0 else None})
    return windows


def _chatgpt_app_server() -> dict[str, Any] | None:
    """The plan limits as the Codex CLI's app server reports them, when that CLI is installed."""
    # "service" is the name ui.service_text gives a session on this plan: how the page pairs the two
    base = {"source": "Codex CLI", "manage": auth.USAGE_URL, "service": "ChatGPT plan", "signin": "codex"}
    codex_cli = find_codex()
    if not codex_cli:
        return None
    try:
        # account/read first: it refreshes a token that has expired since Codex was last used
        _, limits = _rpc([codex_cli, "app-server"], [("account/read", {"refreshToken": True}),
                                                      ("account/rateLimits/read", None)], CODEX_TIMEOUT_S)
    except (OSError, ValueError) as exc:
        return {**base, "state": "error", "detail": str(exc)[:200]}
    if "error" in limits:
        message = str((limits["error"] or {}).get("message") or "")
        signed_out = any(word in message.lower() for word in ("401", "unauthorized", "not logged in", "auth"))
        return {**base, "state": "signed_out" if signed_out else "error", "login": CODEX_LOGIN,
                "detail": message.splitlines()[0][:200] if message else ""}
    result = limits.get("result") or {}
    snapshot = (result.get("rateLimitsByLimitId") or {}).get("codex") or result.get("rateLimits") or {}
    windows = _codex_windows(snapshot)
    if not windows:
        return {**base, "state": "error", "detail": "Codex returned no limits for this account."}
    return {**base, "state": "ok", "plan": str(snapshot.get("planType") or ""), "windows": windows}


def chatgpt() -> dict[str, Any]:
    """The ChatGPT plan's limits: through Codex's OAuth sign-in and wham/usage first, else the Codex CLI app server."""
    # "service" is the name ui.service_text gives a session on this plan: how the page pairs the two
    base = {"source": "Codex CLI", "manage": auth.USAGE_URL, "service": "ChatGPT plan"}
    try:
        direct = codex.usage()
    except Exception as exc:  # noqa: BLE001  a broken credential store must not take the whole limits page down
        direct = {"ok": False, "state": "error", "source": "ChatGPT",
                  "detail": f"Could not read the Codex sign-in ({exc})."[:200]}
    failure = None
    if direct is not None:
        if direct.get("ok"):
            result = {"state": "ok", "source": direct.get("source") or "ChatGPT", "manage": auth.USAGE_URL,
                      "service": "ChatGPT plan", "windows": direct.get("windows") or []}
            if direct.get("plan"):
                result["plan"] = str(direct["plan"])
            if direct.get("own"):
                result["signout"] = "codex"
            return result
        failure = {**base, "state": direct.get("state") or "error", "source": direct.get("source") or "ChatGPT",
                   "detail": direct.get("detail") or "", "signin": "codex"}
    app = _chatgpt_app_server()
    if app is not None:
        return app
    if failure is not None:
        return failure
    return {**base, "state": "missing", "install": CODEX_INSTALL, "login": CODEX_LOGIN,
            "can_install": find_npm() is not None, "signin": "codex"}


def _error_detail(body: bytes) -> str:
    """The service's own explanation of a failed balance request, reduced to one bounded line."""
    text = body.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    message = ""
    if isinstance(data, dict):
        error = data.get("error")
        message = ((error.get("message") if isinstance(error, dict) else error)
                   or data.get("message") or data.get("detail") or "")
    if not isinstance(message, str) or not message.strip():
        message = " ".join(text.split())[:160]
    lines = message.strip().splitlines()
    return lines[0][:160] if lines else ""


def _http_failure(service: str, exc: urllib.error.HTTPError) -> str:
    """A failed HTTP answer from a balance endpoint: what to do about an auth or rate-limit error, else the code."""
    with contextlib.suppress(OSError, http.client.HTTPException):
        detail = _error_detail(exc.read(MAX_BALANCE_BYTES))
    if exc.code in (401, 403):
        return f"{service} rejected the API key (HTTP {exc.code}). Replace it in Settings → Models."
    if exc.code == 429:
        return f"{service} rate-limited the balance check (HTTP 429). Try again shortly."
    ending = f": {detail})." if detail else ")."
    return f"{service} could not report the balance (HTTP {exc.code}{ending}"


def _get_json(url: str, key: str, timeout: float = HTTP_TIMEOUT_S) -> dict[str, Any]:
    """A small JSON object from *url*, authenticated with *key* as a bearer token."""
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {key}", "Accept": "application/json",
        "User-Agent": f"freehand/{__version__}"})
    # A fresh opener reads the system proxy on every call (urllib's global opener caches it from the first request)
    # and refuses redirects so the bearer key never reaches another origin.
    with auth.api_opener().open(request, timeout=timeout) as response:
        raw = response.read(MAX_BALANCE_BYTES + 1)
    if len(raw) > MAX_BALANCE_BYTES:
        raise ValueError("the answer was too large")
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the answer was not a JSON object")
    return data


def _amount(value: Any) -> str | None:
    """A decimal amount exactly as the service wrote it, or None when it is not a finite number."""
    if isinstance(value, bool) or value is None:
        return None
    text = value.strip() if isinstance(value, str) else str(value)
    if not text or len(text) > 40:
        return None
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    return text if number.is_finite() else None


def _deepseek_key_detail() -> str:
    """Why the selected DeepSeek key failed validation, naming its source without echoing the value."""
    env = os.environ.get("DEEPSEEK_API_KEY")
    if env:
        raw, from_env = env, True
    else:
        try:
            raw = auth.Store().api_keys().get("DEEPSEEK_API_KEY") or ""
        except Exception:  # noqa: BLE001  (a task container without a home directory has no saved keys)
            raw = ""
        from_env = False
    blank = not raw.strip()
    if from_env:
        if blank:
            return ("DEEPSEEK_API_KEY is blank. Set a valid DeepSeek API key or unset it to use the saved key "
                    "in Settings → Models.")
        return "DEEPSEEK_API_KEY contains invalid characters. Update or unset it in the environment."
    if blank:
        return "The saved DeepSeek API key is blank. Replace it in Settings → Models."
    return "The saved DeepSeek API key contains invalid characters. Replace it in Settings → Models."


def deepseek() -> dict[str, Any]:
    """The DeepSeek API account's balance for the saved key."""
    base = {"source": "DeepSeek API", "service": "DeepSeek API", "manage": DEEPSEEK_TOP_UP}
    try:
        key = providers.request_key("DEEPSEEK_API_KEY")
    except auth.NeedLogin:
        return {**base, "state": "error", "detail": _deepseek_key_detail()}
    if not key:
        return {**base, "state": "error", "detail": "No DeepSeek API key is saved. Add one in Settings → Models."}
    try:
        data = _get_json(DEEPSEEK_BALANCE_URL, key)
    except urllib.error.HTTPError as exc:
        return {**base, "state": "error", "detail": _http_failure("DeepSeek", exc)}
    except (OSError, http.client.HTTPException) as exc:
        reason = getattr(exc, "reason", exc)
        return {**base, "state": "error",
                "detail": f"Could not reach DeepSeek to read the balance ({str(reason)[:120]})."}
    except ValueError:
        return {**base, "state": "error", "detail": "DeepSeek returned an unreadable balance."}
    balances = []
    infos = data.get("balance_infos")
    for info in infos[:8] if isinstance(infos, list) else []:
        if not isinstance(info, dict):
            continue
        currency = info.get("currency")
        total = _amount(info.get("total_balance"))
        if not isinstance(currency, str) or not currency.strip() or len(currency) > 8 or total is None:
            continue
        item = {"currency": currency.strip().upper(), "total": total}
        for name, field in (("granted", "granted_balance"), ("topped_up", "topped_up_balance")):
            amount = _amount(info.get(field))
            if amount is not None:
                item[name] = amount
        balances.append(item)
    if not balances:
        return {**base, "state": "error", "detail": "DeepSeek returned no balance information."}
    return {**base, "state": "ok", "available": data.get("is_available") is not False, "balances": balances}


READERS: dict[str, Callable[[], dict[str, Any]]] = {"chatgpt": chatgpt, "deepseek": deepseek}


INSTALLERS: dict[str, Callable[[], dict[str, Any]]] = {"chatgpt": install_codex}


def forget(service: str) -> None:
    """Forget a cached reading, after the credential it came from changed."""
    with _lock:
        _cache.pop(service, None)


def install(service: str) -> dict[str, Any]:
    """Install the program that reports *service*'s limits, then forget what was read before it was there."""
    installer = INSTALLERS.get(service)
    if installer is None:
        return {"ok": False, "detail": "Nothing to install for this service."}
    result = installer()
    forget(service)
    return result


def read(service: str, fresh: bool = False) -> dict[str, Any] | None:
    """The limits of one service, or None when nothing can report them. Cached for a minute unless *fresh*."""
    reader = READERS.get(service)
    if reader is None:
        return None
    now = time.time()
    with _lock:
        hit = _cache.get(service)
        if hit and not fresh and now - hit[0] < CACHE_S:
            return hit[1]
    value = {**reader(), "checked": now}
    with _lock:
        _cache[service] = (now, value)
    return value
