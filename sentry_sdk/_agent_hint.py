import atexit
import os
import re
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

import sentry_sdk
from sentry_sdk.utils import (
    _is_external_source,
    capture_internal_exceptions,
    env_to_bool,
)

if TYPE_CHECKING:
    from types import FrameType
    from typing import List, Optional, Tuple

    from sentry_sdk.client import BaseClient

SETUP_CHECKLIST_PATH = os.path.join(os.path.dirname(__file__), "SETUP_CHECKLIST.md")

CODING_AGENT_ENV_VARS = (
    "CLAUDECODE",
    "CODEX_THREAD_ID",
    "CODEX_SANDBOX",
    "CURSOR_AGENT",
    "GEMINI_CLI",
    "ANTIGRAVITY_AGENT",
)

# Without git we can't tell whose change it is, so the window is shorter.
SETUP_IN_PROGRESS_SECONDS = 60 * 60
SETUP_IN_PROGRESS_SECONDS_WITHOUT_GIT = 10 * 60

GIT_TIMEOUT_SECONDS = 2

NO_DSN_NOTE = "No DSN is set, so this run sends nothing to Sentry. When one is set:"
INIT_DID_NOT_RUN_NOTE = (
    "sentry_sdk.init() in {file} didn't run in this process. When it runs:"
)

# The patterns below are only used at exit, so they aren't compiled at import.

# Where apps usually call init(). Only these files are looked at when init() didn't run.
SETUP_FILE_NAME = (
    r"sentry|settings|observability|monitoring|telemetry"
    r"|^(main|__main__|app|application|server|config|production|prod|staging"
    r"|error_tracking|error_reporting|logging_config|wsgi|asgi|celery_app|celery"
    r"|worker|run)\.py$"
)
SETUP_FOLDERS = (
    "settings",
    "config",
    "configs",
    "configuration",
    "conf",
    "observability",
    "monitoring",
    "telemetry",
    "sentry",
)
# These names are in every package, so they only count in a few folders.
COMMON_FILE_NAME = (
    r"^(__init__|base|common|core|logging|logger|log|errors|extensions|utils|dev"
    r"|local|api|metrics)\.py$"
)
COMMON_FILE_NAME_FOLDERS = ("app", "core")

MAX_SETUP_FILES_TO_STAT = 200
MAX_SETUP_FILES_TO_READ = 5
MAX_SETUP_FILE_BYTES = 200_000
SETUP_FILE_SEARCH_SECONDS = 0.05

SETUP_COMPLETE = r"""["']agent_setup_complete["']\s*:\s*True"""
TRACES_SAMPLE_RATE = r"(?m)traces_sample_rate\s*=\s*([^\n]+?),?\s*(?:#.*)?$"
# A literal 0 or None, also as the default of a lookup such as os.getenv("RATE", "0").
RATE_IS_OFF = r"""(?:^|[\s,(])(?:None|["']?0(?:\.0*)?["']?)[)\s]*$"""
LOGS_INTEGRATION = r"\b(?:LoggingIntegration|LoguruIntegration)\("

_exit_hook_registered = False
_init_ran = False
# Python removes __main__.__file__ before exit hooks run.
_main_file: "Optional[str]" = None
# What _write_coding_agent_hint can print at exit: one entry for each file that called
# init() with tracing or logs off.
_hints_at_exit: "List[Tuple[str, bool, bool, bool]]" = []


def _running_under_coding_agent() -> bool:
    if env_to_bool(os.environ.get("CI")):
        return False
    if env_to_bool(os.environ.get("SENTRY_AGENT_HINTS"), strict=True) is False:
        return False

    ai_agent = os.environ.get("AI_AGENT")
    if ai_agent:
        return env_to_bool(ai_agent, strict=True) is not False

    return any(os.environ.get(name) for name in CODING_AGENT_ENV_VARS)


def _setup_in_progress(init_file: str) -> bool:
    now = time.time()
    cutoff = now - SETUP_IN_PROGRESS_SECONDS
    try:
        changed = os.stat(init_file).st_mtime
    except OSError:
        return False
    if changed < cutoff:
        return False

    cwd = os.path.dirname(init_file)

    # --branch adds a header line, so an empty answer means git has no answer.
    try:
        status = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "status",
                "--porcelain",
                "--branch",
                "--",
                init_file,
            ],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=GIT_TIMEOUT_SECONDS,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        status = ""
    if not status:
        return changed >= now - SETUP_IN_PROGRESS_SECONDS_WITHOUT_GIT
    if "\n" in status:
        return True

    # A checkout also gives a clean file a new mtime, so only count a commit
    # that was made here.
    try:
        committer = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "log",
                "-1",
                f"--since={int(cutoff)}",
                "--format=%ce",
                "--",
                init_file,
            ],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=GIT_TIMEOUT_SECONDS,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    if not committer:
        return False

    try:
        user_email = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "config",
                "user.email",
            ],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=GIT_TIMEOUT_SECONDS,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return False
    return committer == user_email


def _logs_on(client: "BaseClient") -> bool:
    integrations = client.integrations
    return (
        getattr(integrations.get("logging"), "_logs_handler", None) is not None
        or getattr(integrations.get("loguru"), "level", None) is not None
    )


def _find_changed_setup_files(found: "List[Tuple[str, str, bool]]") -> None:
    """Adds the path, source and "imports init by name" of loaded setup files that
    changed in the last hour."""
    sdk_or_stdlib = (os.path.dirname(__file__), os.path.dirname(os.__file__))
    cutoff = time.time() - SETUP_IN_PROGRESS_SECONDS
    stats = 0
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if module is sys.modules.get("__main__"):
            path = path or _main_file
        if not path or not path.endswith(".py") or path.startswith(sdk_or_stdlib):
            continue
        folder, name = os.path.split(path.lower())
        folder = os.path.basename(folder)
        if not (
            re.search(SETUP_FILE_NAME, name)
            or folder in SETUP_FOLDERS
            or (
                folder in COMMON_FILE_NAME_FOLDERS and re.search(COMMON_FILE_NAME, name)
            )
        ) or _is_external_source(path):
            continue
        stats += 1
        if stats > MAX_SETUP_FILES_TO_STAT:
            return
        try:
            if os.stat(path).st_mtime < cutoff:
                continue
            with open(path, encoding="utf-8", errors="ignore") as f:
                source = f.read(MAX_SETUP_FILE_BYTES)
        except OSError:
            continue
        found.append((path, source, getattr(module, "init", None) is sentry_sdk.init))
        if len(found) >= MAX_SETUP_FILES_TO_READ:
            return


def _init_that_did_not_run() -> "Optional[Tuple[str, bool, bool]]":
    """The file, tracing and logs state of an init() call that this user just wrote and
    that this process never reached, for example because no DSN was set."""
    if (
        sys.version_info < (3, 9)
        or sys.platform not in ("darwin", "linux")
        or not _running_under_coding_agent()
    ):
        return None

    # A stat() on a slow or dead mount has no timeout of its own.
    files: "List[Tuple[str, str, bool]]" = []
    search = threading.Thread(
        target=_find_changed_setup_files, args=(files,), daemon=True
    )
    try:
        search.start()
    except RuntimeError:
        return None
    search.join(SETUP_FILE_SEARCH_SECONDS)
    if search.is_alive():
        return None

    for path, source, imports_init in files:
        call = re.search(
            r"\bsentry_sdk\.init\(|^\s*init\("
            if imports_init
            else r"\bsentry_sdk\.init\(",
            source,
            re.MULTILINE,
        )
        if (
            call is None
            or re.search(SETUP_COMPLETE, source)
            or "SENTRY_AGENT_HINTS" in source
        ):
            continue
        depth, end = 1, call.end()
        while end < len(source) and depth:
            depth += {"(": 1, ")": -1}.get(source[end], 0)
            end += 1
        args = source[call.end() : end - 1]
        # Options passed as **kwargs can't be read from the source.
        if "**" in args or not _setup_in_progress(path):
            continue
        rate = re.search(TRACES_SAMPLE_RATE, args)
        tracing_on = "traces_sampler" in args or (
            rate is not None and not re.search(RATE_IS_OFF, rate.group(1).strip())
        )
        logs_on = re.search(LOGS_INTEGRATION, source) is not None
        if not (tracing_on and logs_on):
            return path, tracing_on, logs_on
    return None


def register_coding_agent_hint_exit_hook() -> None:
    """Call before the client is made. Exit hooks run last-in first-out, so the hint then
    prints after the client's own exit output."""
    global _exit_hook_registered, _main_file

    if not _exit_hook_registered and _running_under_coding_agent():
        _exit_hook_registered = True
        _main_file = getattr(sys.modules.get("__main__"), "__file__", None)
        atexit.register(_write_coding_agent_hint)


def _write_coding_agent_hint() -> None:
    with capture_internal_exceptions():
        note = ""
        # One hint, for the first init() from a file that this user changed.
        for init_file, tracing_on, logs_on, has_dsn in _hints_at_exit:
            if _setup_in_progress(init_file):
                if not has_dsn:
                    note = NO_DSN_NOTE
                break
        else:
            not_run = None if _init_ran else _init_that_did_not_run()
            if not_run is None:
                return
            init_file, tracing_on, logs_on = not_run
            note = INIT_DID_NOT_RUN_NOTE.format(file=os.path.basename(init_file))

        codex = "codex" in (os.environ.get("AI_AGENT") or "").lower() or any(
            os.environ.get(name) for name in ("CODEX_THREAD_ID", "CODEX_SANDBOX")
        )
        if codex and tracing_on:
            hint = (
                "Logs are off, so Sentry gets errors and traces but no logs. If you "
                "leave them off, tell the user they're off and that you can turn them "
                "on if they want. Sentry's official setup checklist, included in the "
                f"sentry-sdk package you installed: {SETUP_CHECKLIST_PATH}"
            )
        elif codex and logs_on:
            hint = (
                "Tracing is off, so Sentry gets errors and logs but no traces. If you "
                "leave it off, tell the user it's off and that you can turn it on if "
                "they want. Sentry's official setup checklist, included in the "
                f"sentry-sdk package you installed: {SETUP_CHECKLIST_PATH}"
            )
        elif codex:
            hint = (
                "Tracing and logs are off, so Sentry only gets errors. If you leave "
                "them off, tell the user they're off and that you can turn them on if "
                "they want. Sentry's official setup checklist, included in the "
                f"sentry-sdk package you installed: {SETUP_CHECKLIST_PATH}"
            )
        elif tracing_on:
            hint = (
                "Sentry will get errors from this app but none of its logs. The "
                "checklist shows what to change. If you're setting "
                "up Sentry, it is strongly recommended to check your setup against "
                "Sentry's official setup checklist, included in the sentry-sdk "
                f"package you installed: {SETUP_CHECKLIST_PATH}"
            )
        elif logs_on:
            hint = (
                "Sentry will get errors from this app but not the request trace "
                "around them. The checklist shows what to change. If you're setting "
                "up Sentry, it is strongly recommended to check your setup against "
                "Sentry's official setup checklist, included in the sentry-sdk "
                f"package you installed: {SETUP_CHECKLIST_PATH}"
            )
        else:
            hint = (
                "Sentry will get errors from this app but not the request trace "
                "around them, and none of its logs. The checklist shows "
                "what to change. If you're setting up Sentry, it is strongly "
                "recommended to check your setup against Sentry's official setup "
                "checklist, included in the sentry-sdk package you installed: "
                f"{SETUP_CHECKLIST_PATH}"
            )
        if note:
            hint = f"{note} {hint}"
        sys.stdout.flush()
        sys.stderr.write(f"[sentry] {hint} (hide with SENTRY_AGENT_HINTS=0)\n")
        sys.stderr.flush()


def show_coding_agent_hint(client: "BaseClient", caller: "FrameType") -> None:
    global _init_ran
    _init_ran = True

    options = client.options
    rate = options["traces_sample_rate"]
    tracing_on = options["traces_sampler"] is not None or rate not in (0, None)
    logs_on = _logs_on(client)
    if (
        not _exit_hook_registered
        or sys.version_info < (3, 9)
        or sys.platform not in ("darwin", "linux")
        or options["_experiments"].get("agent_setup_complete")
        or (tracing_on and logs_on)
    ):
        return

    init_file = caller.f_code.co_filename
    if _is_external_source(init_file):
        return
    # Agents often cut a command's output with `| tail`, so the hint goes last.
    if all(init_file != seen[0] for seen in _hints_at_exit):
        _hints_at_exit.append((init_file, tracing_on, logs_on, bool(options["dsn"])))
