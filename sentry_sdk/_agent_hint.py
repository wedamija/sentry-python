import ast
import atexit
import os
import re
import select
import stat
import subprocess
import sys
import threading
import time
import types
from typing import TYPE_CHECKING

from sentry_sdk.utils import (
    _is_external_source,
    capture_internal_exceptions,
    env_to_bool,
)

if TYPE_CHECKING:
    from types import FrameType
    from typing import Dict, List, Optional, TextIO, Tuple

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

# Where apps usually call init(). These files are looked at first when init() didn't run.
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
TEST_FILE_NAME = r"^(test_.*|.*_test|conftest)\.py$"
DIFF_HUNK = r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@"

MAX_SETUP_FILES_TO_STAT = 200
MAX_SETUP_FILES_WITH_INIT = 5
MAX_SETUP_FILE_BYTES = 200_000
SETUP_FILE_SEARCH_SECONDS = 0.05
# All git calls for an init() that didn't run share this much time.
INIT_DID_NOT_RUN_GIT_SECONDS = 1

LOGS_INTEGRATIONS = ("LoggingIntegration", "LoguruIntegration")

_exit_hook_registered = False
_exit_hook_pid: "Optional[int]" = None
_init_called = False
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


def _git(cwd: str, *args: str, deadline: "Optional[float]" = None) -> str:
    timeout: float = GIT_TIMEOUT_SECONDS
    if deadline is not None:
        timeout = min(timeout, deadline - time.time())
        if timeout <= 0:
            return ""
    try:
        return subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *args],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            timeout=timeout,
        ).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _setup_in_progress(
    init_file: str,
    deadline: "Optional[float]" = None,
    call_lines: "Optional[Tuple[int, int]]" = None,
) -> bool:
    """True when this user changed the file in the last hour. With call_lines, the change
    also has to touch those lines."""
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
    status = _git(
        cwd, "status", "--porcelain", "--branch", "--", init_file, deadline=deadline
    )
    if not status:
        return changed >= now - SETUP_IN_PROGRESS_SECONDS_WITHOUT_GIT
    uncommitted = status.split("\n")[1][:2] if "\n" in status else ""
    if uncommitted and (call_lines is None or "?" in uncommitted or "A" in uncommitted):
        return True

    # A checkout also gives a clean file a new mtime, so only count commits
    # that were made here.
    commits = _git(
        cwd,
        "log",
        f"--since={int(cutoff)}",
        "--format=%ce %P",
        "--",
        init_file,
        deadline=deadline,
    ).split("\n")
    email = _git(cwd, "config", "user.email", deadline=deadline) if commits[0] else ""
    # The newest commits to the file, as long as they're this user's.
    own: "List[str]" = []
    for commit in commits:
        committer, _, parents = commit.partition(" ")
        if not email or committer != email:
            break
        own.append(parents)
    if call_lines is None:
        return bool(own)
    if not own and not uncommitted:
        return False

    # What the file looked like before this user's changes of the last hour.
    before = own[-1].split(" ")[0] if own else "HEAD"
    if not before:
        # The first commit of the repo added the file.
        return True
    diff = _git(
        cwd,
        "diff",
        "--no-ext-diff",
        "--no-color",
        "-U0",
        before,
        "--",
        init_file,
        deadline=deadline,
    )
    first, last = call_lines
    for hunk in re.finditer(DIFF_HUNK, diff, re.MULTILINE):
        start, count = int(hunk[1]), int(hunk[2] or 1)
        if hunk[2] == "0":
            # Lines were removed after `start`.
            if first <= start < last:
                return True
        elif start <= last and start + count > first:
            return True
    return False


def _logs_on(client: "BaseClient") -> bool:
    integrations = client.integrations
    return (
        getattr(integrations.get("logging"), "_logs_handler", None) is not None
        or getattr(integrations.get("loguru"), "level", None) is not None
    )


def _find_changed_setup_files(found: "List[Tuple[str, str]]") -> None:
    """Adds the path and source of loaded project files that changed in the last hour and
    mention sentry_sdk. The files where apps usually call init() come first."""
    with capture_internal_exceptions():
        sdk_or_stdlib = (os.path.dirname(__file__), os.path.dirname(os.__file__))
        cutoff = time.time() - SETUP_IN_PROGRESS_SECONDS
        main = sys.modules.get("__main__")
        usual: "List[str]" = []
        other: "List[str]" = []
        for module in list(sys.modules.values()):
            # Reading an attribute of a lazy module runs the module.
            if type(module) is not types.ModuleType:
                continue
            path = module.__dict__.get("__file__")
            if module is main:
                path = path or _main_file
            if (
                not isinstance(path, str)
                or not path.endswith(".py")
                or path.startswith(sdk_or_stdlib)
                or _is_external_source(path)
            ):
                continue
            folder, name = os.path.split(path.lower())
            folder = os.path.basename(folder)
            if module is main:
                usual.insert(0, path)
            elif re.search(TEST_FILE_NAME, name):
                continue
            elif (
                re.search(SETUP_FILE_NAME, name)
                or folder in SETUP_FOLDERS
                or (
                    folder in COMMON_FILE_NAME_FOLDERS
                    and re.search(COMMON_FILE_NAME, name)
                )
            ):
                usual.append(path)
            else:
                other.append(path)

        for path in (usual + other)[:MAX_SETUP_FILES_TO_STAT]:
            try:
                if os.stat(path).st_mtime < cutoff:
                    continue
                with open(path, encoding="utf-8", errors="ignore") as f:
                    source = f.read(MAX_SETUP_FILE_BYTES)
            except OSError:
                continue
            if "sentry_sdk" not in source:
                continue
            found.append((path, source))
            if len(found) >= MAX_SETUP_FILES_WITH_INIT:
                return


def _name(node: "ast.expr") -> "Optional[str]":
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _rate_is_off(
    node: "ast.expr", assigned: "Dict[str, ast.expr]", depth: int = 0
) -> bool:
    """True when the expression is 0 or None with no environment variable set. An
    expression that can't be read from the source counts as on."""
    if depth > 5:
        return False
    if isinstance(node, ast.Constant):
        if node.value is None:
            return True
        if not isinstance(node.value, (int, float, str)):
            return False
        try:
            return float(node.value) == 0
        except ValueError:
            return False
    if isinstance(node, ast.Name):
        value = assigned.get(node.id)
        return value is not None and _rate_is_off(value, assigned, depth + 1)
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return _rate_is_off(node.values[-1], assigned, depth + 1)
    if isinstance(node, ast.IfExp):
        return _rate_is_off(node.body, assigned, depth + 1) and _rate_is_off(
            node.orelse, assigned, depth + 1
        )
    if isinstance(node, ast.Call) and not node.keywords:
        # float(...) around a lookup, and the default of os.getenv("RATE", "0").
        if _name(node.func) in ("float", "int") and len(node.args) == 1:
            return _rate_is_off(node.args[0], assigned, depth + 1)
        if _name(node.func) in ("getenv", "get") and len(node.args) == 2:
            return _rate_is_off(node.args[1], assigned, depth + 1)
    return False


def _read_init_call(source: str) -> "Optional[Tuple[bool, bool, int, int]]":
    """The tracing and logs state of the first sentry_sdk.init() call in the source, and
    its first and last line. None when there's no call, the setup is marked complete, or
    its options aren't in the call."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None

    sdk_names, init_names, logs_names = set(), set(), set(LOGS_INTEGRATIONS)
    assigned: "Dict[str, ast.expr]" = {}
    calls = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "sentry_sdk":
                    sdk_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if node.module == "sentry_sdk" and alias.name == "init":
                    init_names.add(alias.asname or alias.name)
                elif alias.name in LOGS_INTEGRATIONS:
                    logs_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Call):
            calls.append(node)
    for statement in tree.body:
        if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
            target = statement.targets[0]
            if isinstance(target, ast.Name):
                assigned[target.id] = statement.value

    for call in sorted(calls, key=lambda node: (node.lineno, node.col_offset)):
        func = call.func
        if isinstance(func, ast.Name) and func.id in init_names:
            break
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "init"
            and isinstance(func.value, ast.Name)
            and func.value.id in sdk_names
        ):
            break
    else:
        return None

    # init(dsn, ...) is fine. Options in a dict or in **kwargs can't be read.
    if len(call.args) > 1 or any(
        isinstance(arg, (ast.Dict, ast.Starred)) for arg in call.args
    ):
        return None
    options = {}
    for keyword in call.keywords:
        if keyword.arg is None:
            return None
        options[keyword.arg] = keyword.value

    experiments = options.get("_experiments")
    if experiments is not None:
        if isinstance(experiments, ast.Dict):
            pairs = zip(experiments.keys, experiments.values)
            flags = [
                value
                for key, value in pairs
                if isinstance(key, ast.Constant) and key.value == "agent_setup_complete"
            ]
        elif isinstance(experiments, ast.Call) and _name(experiments.func) == "dict":
            flags = [
                keyword.value
                for keyword in experiments.keywords
                if keyword.arg == "agent_setup_complete"
            ]
            if experiments.args or any(k.arg is None for k in experiments.keywords):
                return None
        else:
            return None
        if any(not isinstance(f, ast.Constant) or f.value for f in flags):
            return None

    sampler = options.get("traces_sampler")
    rate = options.get("traces_sample_rate")
    tracing_on = (
        sampler is not None
        and not (isinstance(sampler, ast.Constant) and sampler.value is None)
    ) or (rate is not None and not _rate_is_off(rate, assigned))

    integrations = options.get("integrations")
    if integrations is None:
        logs_on = False
    elif isinstance(integrations, (ast.List, ast.Tuple)):
        logs_on = False
        for item in integrations.elts:
            if not isinstance(item, ast.Call):
                # An integration made somewhere else could be one for logs.
                logs_on = True
            elif (isinstance(item.func, ast.Name) and item.func.id in logs_names) or (
                isinstance(item.func, ast.Attribute)
                and item.func.attr in LOGS_INTEGRATIONS
            ):
                level = [k.value for k in item.keywords if k.arg == "level"]
                level = level or item.args[:1]
                if not (
                    level
                    and isinstance(level[0], ast.Constant)
                    and level[0].value is None
                ):
                    logs_on = True
    else:
        logs_on = True
    return tracing_on, logs_on, call.lineno, call.end_lineno or call.lineno


def _in_child_process() -> bool:
    if os.getpid() != _exit_hook_pid:
        return True
    multiprocessing = sys.modules.get("multiprocessing")
    return multiprocessing is not None and multiprocessing.parent_process() is not None


def _init_that_did_not_run() -> "Optional[Tuple[str, bool, bool]]":
    """The file, tracing and logs state of an init() call that this user just wrote or
    changed and that this process never reached, for example because no DSN was set."""
    # A worker process often has no reason to call init(), and its parent prints the hint.
    if (
        sys.version_info < (3, 9)
        or sys.platform not in ("darwin", "linux")
        or _in_child_process()
    ):
        return None

    # A stat() on a slow or dead mount has no timeout of its own.
    files: "List[Tuple[str, str]]" = []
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

    deadline = time.time() + INIT_DID_NOT_RUN_GIT_SECONDS
    for path, source in files:
        call = _read_init_call(source)
        if call is None:
            continue
        tracing_on, logs_on, first_line, last_line = call
        if (tracing_on and logs_on) or not _setup_in_progress(
            path, deadline, (first_line, last_line)
        ):
            continue
        return path, tracing_on, logs_on
    return None


def _nobody_reads(stream: "TextIO") -> bool:
    """True for a pipe that lost its reader, such as `| head -1` after its first line. A
    write to it fails, and Python then exits with 120."""
    try:
        fd = stream.fileno()
        if not stat.S_ISFIFO(os.fstat(fd).st_mode):
            return False
        poll = select.poll()
        # macOS only reports a lost reader when asked if the pipe is writable.
        poll.register(fd, select.POLLOUT)
        return any(
            event & (select.POLLERR | select.POLLHUP) for _, event in poll.poll(0)
        )
    except (AttributeError, OSError, ValueError):
        return False


def register_coding_agent_hint_exit_hook(init_called: bool = False) -> None:
    """Call before the client is made. Exit hooks run last-in first-out, so the hint then
    prints after the client's own exit output."""
    global _exit_hook_registered, _exit_hook_pid, _init_called, _main_file

    # Set before the client is made, so an init() that raises doesn't count as not run.
    _init_called = _init_called or init_called
    if not _exit_hook_registered and _running_under_coding_agent():
        _exit_hook_registered = True
        _exit_hook_pid = os.getpid()
        _main_file = getattr(sys.modules.get("__main__"), "__file__", None)
        atexit.register(_write_coding_agent_hint)


def _write_coding_agent_hint() -> None:
    with capture_internal_exceptions():
        # A .env file loaded after the import can turn the hint off.
        if not _running_under_coding_agent():
            return
        note = ""
        # One hint, for the first init() from a file that this user changed.
        for init_file, tracing_on, logs_on, has_dsn in _hints_at_exit:
            if _setup_in_progress(init_file):
                if not has_dsn:
                    note = NO_DSN_NOTE
                break
        else:
            not_run = None if _init_called else _init_that_did_not_run()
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
        if _nobody_reads(sys.stderr):
            return
        sys.stdout.flush()
        sys.stderr.write(f"[sentry] {hint} (hide with SENTRY_AGENT_HINTS=0)\n")
        sys.stderr.flush()


def show_coding_agent_hint(client: "BaseClient", caller: "FrameType") -> None:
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
