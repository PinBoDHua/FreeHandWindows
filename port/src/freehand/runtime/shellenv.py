"""The environment bash commands get (`shell_environment_policy`). Standard library only.

Filtering environment variables keeps credential values out of command output by default. Host filesystem
permissions stay those of the process running the command.
"""
from __future__ import annotations

import fnmatch
from typing import Any

CORE_ENV = {"HOME", "LANG", "LC_ALL", "LC_CTYPE", "LOGNAME", "PATH", "SHELL", "TERM", "TMPDIR", "USER", "TZ",
            "FREEHAND_HOME", "FREEHAND_SESSION",
            # Windows: without these a `core` command environment loses its drive, temp folder, profile and Program
            # Files; Path.home() and tempfile then fail inside the command's shell.
            "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
            "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "SYSTEMDRIVE", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE"}
DEFAULT_ENV_EXCLUDES = ("*KEY*", "*SECRET*", "*TOKEN*", "*PASSWORD*", "*CREDENTIAL*")


def filter_env(env: dict[str, str], env_policy: dict[str, Any] | None = None) -> dict[str, str]:
    """Subprocess environment filtering according to `shell_environment_policy`.

    Inherit the normal development environment, filtering credential names unless explicitly opted out.
    """
    if not isinstance(env_policy, dict):
        env_policy = {}
    inherit = str(env_policy.get("inherit") or "all").lower()
    if inherit == "none":
        out: dict[str, str] = {}
    elif inherit == "core":
        out = {k: v for k, v in env.items() if k.upper() in CORE_ENV}      # Windows spells Path/SystemRoot as it likes
    else:
        out = dict(env)
    ignore_defaults = env_policy.get("ignore_default_excludes", False)
    excludes = list(DEFAULT_ENV_EXCLUDES) if ignore_defaults is False else []
    excludes += [str(p) for p in (env_policy.get("exclude") or []) if isinstance(p, str)]
    if excludes:
        pats = [p.upper() for p in excludes]
        out = {k: v for k, v in out.items() if not any(fnmatch.fnmatchcase(k.upper(), p) for p in pats)}
    only = [str(p).upper() for p in (env_policy.get("include_only") or []) if isinstance(p, str)]
    if only:
        out = {k: v for k, v in out.items() if any(fnmatch.fnmatchcase(k.upper(), p) for p in only)}
    for k, v in (env_policy.get("set") or {}).items():
        if isinstance(k, str) and v is not None:
            out[k] = str(v)
    return out
