import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
import time
import types
import warnings

import pytest

import sentry_sdk
import sentry_sdk._agent_hint
from sentry_sdk._agent_hint import CODING_AGENT_ENV_VARS, SETUP_CHECKLIST_PATH

AGENT_HINT_DSN = "https://public@sentry.example.com/1"


@pytest.fixture
def run_app(tmp_path, monkeypatch, capsys):
    for name in ("CI", "SENTRY_AGENT_HINTS", "AI_AGENT", *CODING_AGENT_ENV_VARS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sentry_sdk._agent_hint, "_hints_at_exit", [])
    monkeypatch.setattr(sentry_sdk._agent_hint, "_exit_hook_registered", False)
    at_exit = []
    monkeypatch.setattr(sentry_sdk._agent_hint.atexit, "register", at_exit.append)
    app = tmp_path / "app.py"

    def run(env, init_args="", before_run=None, inits=1, dsn=AGENT_HINT_DSN):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        init = f"sentry_sdk.init(dsn={dsn!r}, {init_args})\n"
        imports = (
            "import sentry_sdk\n"
            "from sentry_sdk.integrations.logging import LoggingIntegration\n"
        )
        app.write_text(imports + init * inits)
        if before_run:
            before_run(app)

        try:
            exec(compile(app.read_text(), str(app), "exec"), {})
            for hook in at_exit:
                hook()
        finally:
            sentry_sdk.get_client().close()
        return capsys.readouterr().err

    return run


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.parametrize(
    "env, init_args, hint",
    [
        (
            {"CLAUDECODE": "1"},
            "",
            "Sentry will get errors from this app but not the request trace around them, and none of its logs. The checklist shows what to change. If you're setting up Sentry, it is strongly recommended",
        ),
        (
            {"AI_AGENT": "claude-code"},
            "traces_sample_rate=0",
            "Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {"AI_AGENT": "claude-code", "CI": "false"},
            "traces_sample_rate=0",
            "Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {"CLAUDECODE": "1"},
            "integrations=[LoggingIntegration()]",
            "Sentry will get errors from this app but not the request trace around them. The checklist shows what to change.",
        ),
        (
            {"CLAUDECODE": "1"},
            "traces_sample_rate=0.1",
            "Sentry will get errors from this app but none of its logs. The checklist shows what to change.",
        ),
        (
            {"CLAUDECODE": "1"},
            "traces_sample_rate=0.1, integrations=[LoggingIntegration(level=None)]",
            "Sentry will get errors from this app but none of its logs.",
        ),
        (
            {"ANTIGRAVITY_AGENT": "1"},
            "traces_sample_rate=0.1",
            "Sentry will get errors from this app but none of its logs.",
        ),
        (
            {"CODEX_THREAD_ID": "1"},
            "",
            "Tracing and logs are off, so Sentry only gets errors. If you leave them off, tell the user they're off and that you can turn them on if they want.",
        ),
        (
            {"CODEX_THREAD_ID": "abc"},
            "traces_sample_rate=0.0",
            "Tracing and logs are off, so Sentry only gets errors.",
        ),
        (
            {"AI_AGENT": "codex"},
            "integrations=[LoggingIntegration()]",
            "Tracing is off, so Sentry gets errors and logs but no traces. If you leave it off, tell the user it's off and that you can turn it on if they want.",
        ),
        (
            {"AI_AGENT": "codex"},
            "traces_sample_rate=0.1",
            "Logs are off, so Sentry gets errors and traces but no logs. If you leave them off, tell the user they're off",
        ),
        (
            {"CODEX_SANDBOX": "seatbelt"},
            "traces_sample_rate=0.1",
            "Logs are off, so Sentry gets errors and traces but no logs.",
        ),
    ],
)
def test_coding_agent_hint(run_app, env, init_args, hint):
    printed = run_app(env, init_args)

    assert f"[sentry] {hint}" in printed
    assert SETUP_CHECKLIST_PATH in printed


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
def test_coding_agent_hint_shown_once(run_app):
    printed = run_app({"AI_AGENT": "claude-code"}, "traces_sample_rate=0", inits=2)

    assert printed.count(SETUP_CHECKLIST_PATH) == 1


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.parametrize(
    "env, hint",
    [
        (
            {"CLAUDECODE": "1"},
            "No DSN is set, so this run sends nothing to Sentry. When one is set: Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {"CODEX_THREAD_ID": "1"},
            "No DSN is set, so this run sends nothing to Sentry. When one is set: Tracing and logs are off, so Sentry only gets errors.",
        ),
    ],
)
def test_coding_agent_hint_without_a_dsn(run_app, monkeypatch, env, hint):
    monkeypatch.delenv("SENTRY_DSN", raising=False)

    printed = run_app(env, dsn=None)

    assert f"[sentry] {hint}" in printed
    assert SETUP_CHECKLIST_PATH in printed


def _commit(app, date=None, author_date=None, repo=None):
    repo = repo or app.parent
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_AUTHOR_NAME": "Dev",
        "GIT_AUTHOR_EMAIL": "dev@example.com",
        "GIT_COMMITTER_NAME": "Dev",
        "GIT_COMMITTER_EMAIL": "dev@example.com",
    }
    if date:
        env["GIT_AUTHOR_DATE"] = env["GIT_COMMITTER_DATE"] = date
    if author_date:
        env["GIT_AUTHOR_DATE"] = author_date
    for args in (
        ["init", "-q"],
        ["config", "user.email", "dev@example.com"],
        ["add", os.path.relpath(str(app), str(repo))],
        ["commit", "-q", "-m", "Set up Sentry"],
    ):
        subprocess.run(
            ["git", *args],
            cwd=str(repo),
            env=env,
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )


def _committed_and_edited(app, minutes_ago=0):
    _commit(app, date="2020-01-01T00:00:00")
    app.write_text(app.read_text() + "\n")
    changed = time.time() - minutes_ago * 60
    os.utime(app, (changed, changed))


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    "before_run",
    [
        pytest.param(None, id="new file, no git repo"),
        pytest.param(_committed_and_edited, id="uncommitted change"),
        pytest.param(
            lambda app: _committed_and_edited(app, minutes_ago=20),
            id="uncommitted change, 20 minutes ago",
        ),
        pytest.param(_commit, id="committed here a moment ago"),
    ],
)
def test_coding_agent_hint_during_setup(run_app, before_run):
    printed = run_app({"AI_AGENT": "claude-code"}, before_run=before_run)

    assert SETUP_CHECKLIST_PATH in printed


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
def test_coding_agent_hint_when_git_does_not_answer_in_time(run_app, monkeypatch):
    real_communicate = subprocess.Popen.communicate

    def communicate(self, *args, timeout=None, **kwargs):
        if timeout is not None:
            raise subprocess.TimeoutExpired("git", timeout)
        return real_communicate(self, *args, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "communicate", communicate)

    # The file counts as changed without git: it was written a moment ago.
    assert SETUP_CHECKLIST_PATH in run_app({"CLAUDECODE": "1"})


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
def test_coding_agent_hint_for_a_later_init_from_a_changed_file(run_app, tmp_path):
    # Changed in the last hour, but not in the last 10 minutes, and there is no git
    # here to say whose change it is.
    old_file = tmp_path / "settings.py"
    old_file.write_text("")
    half_an_hour_ago = time.time() - 30 * 60
    os.utime(old_file, (half_an_hour_ago, half_an_hour_ago))

    def init_from_the_old_file_first(app):
        *imports, init = app.read_text().splitlines(keepends=True)
        first = f"exec(compile({init!r}, {str(old_file)!r}, 'exec'))\n"
        app.write_text("".join(imports) + first + init)

    printed = run_app({"CLAUDECODE": "1"}, before_run=init_from_the_old_file_first)

    assert SETUP_CHECKLIST_PATH in printed


@pytest.fixture
def run_setup_behind_dsn_check(tmp_path, monkeypatch, capsys):
    for name in (
        "CI",
        "SENTRY_AGENT_HINTS",
        "AI_AGENT",
        "SENTRY_DSN",
        "PYTEST_XDIST_WORKER",
        "GIT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    for name in CODING_AGENT_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sentry_sdk._agent_hint, "_hints_at_exit", [])
    monkeypatch.setattr(sentry_sdk._agent_hint, "_exit_hook_registered", False)
    monkeypatch.setattr(sentry_sdk._agent_hint, "_init_called", False)
    at_exit = []
    monkeypatch.setattr(sentry_sdk._agent_hint.atexit, "register", at_exit.append)
    monkeypatch.syspath_prepend(str(tmp_path))

    def run(
        init_args="",
        file="monitoring.py",
        imports="import sentry_sdk",
        init="sentry_sdk.init",
        env={"CLAUDECODE": "1"},
        minutes_ago=0,
        source=None,
        other_files={},
        before_exit=None,
    ):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        setup = tmp_path / file
        setup.parent.mkdir(parents=True, exist_ok=True)
        setup.write_text(
            source
            or f"import os\n{imports}\n\n"
            'dsn = os.environ.get("SENTRY_DSN")\n'
            "if dsn:\n"
            f"    {init}(\n        dsn=dsn,\n        {init_args}\n    )\n"
        )
        changed = time.time() - minutes_ago * 60
        os.utime(setup, (changed, changed))
        for name, text in other_files.items():
            (tmp_path / name).write_text(text)

        importlib.invalidate_caches()
        module = file[: -len(".py")].replace("/", ".")
        modules = [module.split(".")[0]] + [n[: -len(".py")] for n in other_files]
        try:
            # What `import sentry_sdk` does in a new process.
            sentry_sdk._agent_hint.register_coding_agent_hint_exit_hook()
            for name in modules[1:] + [module]:
                importlib.import_module(name)
            if before_exit:
                before_exit()
            for hook in at_exit:
                hook()
        finally:
            for name in [m for m in sys.modules if m.split(".")[0] in modules]:
                del sys.modules[name]
        return capsys.readouterr().err

    return run


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.parametrize(
    "kwargs, hint",
    [
        (
            {},
            "sentry_sdk.init() in monitoring.py didn't run in this process. When it runs: Sentry will get errors from this app but not the request trace around them, and none of its logs. The checklist shows what to change.",
        ),
        (
            {"init_args": "traces_sample_rate=0.0,"},
            "When it runs: Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {
                "init_args": 'traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE", "0")),  # off by default'
            },
            "When it runs: Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {"init_args": "traces_sample_rate=0.1,"},
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {
                "imports": "import sentry_sdk\nfrom sentry_sdk.integrations.logging import LoggingIntegration",
                "init_args": "integrations=[LoggingIntegration()],",
            },
            "When it runs: Sentry will get errors from this app but not the request trace around them. The checklist",
        ),
        (
            {"imports": "from sentry_sdk import init", "init": "init"},
            "sentry_sdk.init() in monitoring.py didn't run in this process.",
        ),
        (
            {"imports": "import sentry_sdk as sentry", "init": "sentry.init"},
            "sentry_sdk.init() in monitoring.py didn't run in this process.",
        ),
        (
            {
                "source": "import sentry_sdk\n\nRATE = 0\n\n\ndef setup(dsn):\n"
                "    sentry_sdk.init(dsn=dsn, traces_sample_rate=RATE, environment='dev')\n"
            },
            "When it runs: Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {"init_args": "# traces_sample_rate=1.0,"},
            "When it runs: Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {
                "init_args": "traces_sample_rate=1.0,\n        shutdown_timeout=max(2, 0),"
            },
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {
                "imports": "import sentry_sdk\nfrom sentry_sdk.integrations.logging import LoggingIntegration",
                "init_args": "traces_sample_rate=1.0,\n        integrations=[LoggingIntegration(level=None)],",
            },
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {"file": "myapp/settings/base.py"},
            "sentry_sdk.init() in base.py didn't run in this process.",
        ),
        (
            {"file": "app/__init__.py"},
            "sentry_sdk.init() in __init__.py didn't run in this process.",
        ),
        (
            {"file": "myapp/extensions.py"},
            "sentry_sdk.init() in extensions.py didn't run in this process.",
        ),
        (
            {"imports": "import sentry_sdk.integrations.logging"},
            "sentry_sdk.init() in monitoring.py didn't run in this process.",
        ),
        (
            {
                "source": "\ufeffimport sentry_sdk\n\n\ndef setup(dsn):\n"
                "    sentry_sdk.init(dsn=dsn)\n"
            },
            "sentry_sdk.init() in monitoring.py didn't run in this process.",
        ),
        (
            {"init_args": 'traces_sample_rate=float(os.getenv("RATE") or 0),'},
            "When it runs: Sentry will get errors from this app but not the request trace around them, and none of its logs.",
        ),
        (
            {
                "init_args": 'traces_sample_rate=float(os.getenv("RATE", "0")),',
                "env": {"CLAUDECODE": "1", "RATE": "0.5"},
            },
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {"init_args": 'traces_sample_rate=RATES.get("prod", 0),'},
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {
                "source": "import sentry_sdk\n\nrate = 0\n\n\ndef setup(dsn, rate):\n"
                "    sentry_sdk.init(dsn=dsn, traces_sample_rate=rate)\n"
            },
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {"init_args": "traces_sampler=lambda context: 1.0,"},
            "When it runs: Sentry will get errors from this app but none of its logs.",
        ),
        (
            {"env": {"CODEX_THREAD_ID": "1"}},
            "sentry_sdk.init() in monitoring.py didn't run in this process. When it runs: Tracing and logs are off, so Sentry only gets errors.",
        ),
    ],
)
def test_coding_agent_hint_for_an_init_that_did_not_run(
    run_setup_behind_dsn_check, kwargs, hint
):
    printed = run_setup_behind_dsn_check(**kwargs)

    assert printed.startswith("[sentry] sentry_sdk.init() in ")
    assert hint in printed
    assert SETUP_CHECKLIST_PATH in printed


@pytest.mark.parametrize(
    "kwargs",
    [
        pytest.param({"env": {}}, id="no coding agent"),
        pytest.param({"env": {"CLAUDECODE": "1", "CI": "true"}}, id="CI"),
        pytest.param(
            {"env": {"CLAUDECODE": "1", "SENTRY_AGENT_HINTS": "0"}}, id="turned off"
        ),
        pytest.param(
            {"init_args": '_experiments={"agent_setup_complete": True},'},
            id="setup complete",
        ),
        pytest.param(
            {
                "imports": "import sentry_sdk\nfrom sentry_sdk.integrations.logging import LoggingIntegration",
                "init_args": "traces_sample_rate=0.1,\n        integrations=[LoggingIntegration()],",
            },
            id="tracing and logs on",
        ),
        pytest.param(
            {"init_args": "_experiments=dict(agent_setup_complete=True),"},
            id="setup complete, dict()",
        ),
        pytest.param(
            {
                "imports": '"""sentry_sdk.init() only runs when SENTRY_DSN is set."""\n'
                "import sentry_sdk\nfrom sentry_sdk.integrations.logging import LoggingIntegration as Logs",
                "init_args": "traces_sample_rate=1.0,\n        integrations=[Logs()],",
            },
            id="tracing and logs on, init() named in a docstring",
        ),
        pytest.param(
            {"source": "import sentry_sdk\n\n# sentry_sdk.init(dsn=None)\n"},
            id="init() call in a comment",
        ),
        pytest.param({"init_args": "**options,"}, id="options not in the source"),
        pytest.param(
            {
                "source": "import sentry_sdk\n\ntry:\n"
                "    sentry_sdk.init(no_such_option=True)\nexcept TypeError:\n    pass\n"
            },
            id="init() raised",
        ),
        pytest.param(
            {
                "imports": "import sentry_sdk\nos.environ['SENTRY_AGENT_HINTS'] = '0'",
            },
            id="turned off after the import",
        ),
        pytest.param(
            {
                "before_exit": lambda: setattr(
                    sentry_sdk._agent_hint, "_exit_hook_pid", -1
                )
            },
            id="forked child",
        ),
        pytest.param({"file": "test_monitoring.py"}, id="test file"),
        pytest.param(
            {
                "init_args": "traces_sample_rate=1.0,\n        integrations=INTEGRATIONS,"
            },
            id="integrations not in the source",
        ),
        pytest.param(
            {
                "imports": "import sentry_sdk\nimport sentry_sdk.integrations.logging",
                "init_args": "traces_sample_rate=1.0,\n        integrations=[sentry_sdk.integrations.logging.LoggingIntegration()],",
            },
            id="tracing and logs on, integration by its full name",
        ),
        pytest.param(
            {"init_args": "_experiments={**EXPERIMENTS},"},
            id="experiments not in the source",
        ),
        pytest.param(
            {"env": {"CLAUDECODE": "1", "PYTEST_XDIST_WORKER": "gw1"}},
            id="second pytest-xdist worker",
        ),
        pytest.param({"minutes_ago": 120}, id="changed two hours ago"),
        pytest.param(
            {"init": "sentry_sdk.capture_message"}, id="no init() call in the file"
        ),
    ],
)
def test_no_coding_agent_hint_for_an_init_that_did_not_run(
    run_setup_behind_dsn_check, kwargs
):
    assert run_setup_behind_dsn_check(**kwargs) == ""


SETUP_BEHIND_DSN_CHECK = (
    "import os\nimport sentry_sdk\n\n"
    'dsn = os.environ.get("SENTRY_DSN")\n'
    "if dsn:\n    sentry_sdk.init(dsn=dsn)\n"
)


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
def test_coding_agent_hint_looks_at_usual_setup_files_first(
    run_setup_behind_dsn_check,
):
    printed = run_setup_behind_dsn_check(
        file="settings.py", other_files={"helpers.py": SETUP_BEHIND_DSN_CHECK}
    )

    assert "sentry_sdk.init() in settings.py didn't run" in printed


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=str(repo), check=True)


def _old_setup_then(change):
    def before_exit(setup):
        _commit(setup, date="2020-01-01T00:00:00")
        change(setup)

    return before_exit


def _edit(old, new, commit=False):
    def change(setup):
        setup.write_text(setup.read_text().replace(old, new))
        if commit:
            _commit(setup)

    return change


def _add_the_call_in_a_second_commit(setup):
    source = setup.read_text()
    setup.write_text("import os\n")
    _commit(setup, date="2020-01-01T00:00:00")
    setup.write_text(source)
    _commit(setup)
    setup.write_text(source + "\nDEBUG = True\n")
    _commit(setup)


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    "before_exit, hint",
    [
        pytest.param(
            lambda setup: _git(setup.parent, "init", "-q"), True, id="new file"
        ),
        pytest.param(_commit, True, id="file committed here a moment ago"),
        pytest.param(
            _old_setup_then(_edit("dsn=dsn,", "dsn=dsn,\n        environment='dev',")),
            True,
            id="old call, option added",
        ),
        pytest.param(
            _old_setup_then(_edit("        traces_sample_rate=0.0,\n", "")),
            True,
            id="old call, option removed",
        ),
        pytest.param(
            _old_setup_then(
                _edit("dsn=dsn,", "dsn=dsn, environment='dev',", commit=True)
            ),
            True,
            id="old call, changed in a commit made here",
        ),
        pytest.param(
            _add_the_call_in_a_second_commit,
            True,
            id="call committed here, then another commit",
        ),
        pytest.param(
            _old_setup_then(_edit("import os\n", "import os\nimport json\n")),
            False,
            id="old call, change above it",
        ),
        pytest.param(
            _old_setup_then(
                lambda setup: setup.write_text(setup.read_text() + "X = 1\n")
            ),
            False,
            id="old call, change below it",
        ),
        pytest.param(
            _old_setup_then(
                _edit("import os\n", "import os\nimport json\n", commit=True)
            ),
            False,
            id="old call, other lines changed in a commit made here",
        ),
        pytest.param(
            lambda setup: (
                _commit(setup),
                _git(setup.parent, "config", "user.email", "someone@example.com"),
            ),
            False,
            id="call committed by someone else",
        ),
        pytest.param(
            lambda setup: _commit(setup, author_date="2020-01-01T00:00:00"),
            False,
            id="old commit, rebased here",
        ),
    ],
)
def test_coding_agent_hint_for_an_init_that_did_not_run_needs_a_new_call(
    run_setup_behind_dsn_check, tmp_path, before_exit, hint
):
    printed = run_setup_behind_dsn_check(
        init_args="traces_sample_rate=0.0,",
        before_exit=lambda: before_exit(tmp_path / "monitoring.py"),
    )

    assert ("sentry_sdk.init() in monitoring.py didn't run" in printed) is hint
    assert printed.count("\n") == int(hint)


SETUP_WITH_LINES_AROUND_THE_CALL = (
    "import os\nimport sentry_sdk\n\n"
    'dsn = os.environ.get("SENTRY_DSN")\n'
    "if dsn:\n"
    '    print("before")\n'
    "    sentry_sdk.init(\n        dsn=dsn,\n    )\n"
    '    print("after")\n'
)


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize(
    "old, new, hint",
    [
        ("sentry_sdk.init(\n", "sentry_sdk.init(  # errors only\n", True),
        ("    )\n", "    )  # errors only\n", True),
        ('    print("before")\n', '    print("Sentry is on")\n', False),
        ('    print("before")\n', "", False),
        ('    print("after")\n', '    print("Sentry is on")\n', False),
        ('    print("after")\n', "", False),
        ("    sentry_sdk.init(", "    if True:\n        sentry_sdk.init(", False),
    ],
    ids=[
        "first line of the call",
        "last line of the call",
        "line above the call",
        "line above the call removed",
        "line below the call",
        "line below the call removed",
        "only the indent of the call",
    ],
)
def test_coding_agent_hint_for_an_init_that_did_not_run_only_counts_the_lines_of_the_call(
    run_setup_behind_dsn_check, tmp_path, old, new, hint
):
    change = _old_setup_then(_edit(old, new))
    printed = run_setup_behind_dsn_check(
        source=SETUP_WITH_LINES_AROUND_THE_CALL,
        before_exit=lambda: change(tmp_path / "monitoring.py"),
    )

    assert ("sentry_sdk.init() in monitoring.py didn't run" in printed) is hint


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_coding_agent_hint_for_an_init_that_did_not_run_in_a_git_hook(
    run_setup_behind_dsn_check, tmp_path, monkeypatch
):
    def edit_an_old_setup_as_a_hook_sees_it():
        setup = tmp_path / "myapp" / "monitoring.py"
        _commit(setup, date="2020-01-01T00:00:00", repo=tmp_path)
        setup.write_text(setup.read_text() + "X = 1\n")
        monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))

    printed = run_setup_behind_dsn_check(
        file="myapp/monitoring.py", before_exit=edit_an_old_setup_as_a_hook_sees_it
    )

    assert printed == ""


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
@pytest.mark.parametrize("in_a_repo, hint", [(True, False), (False, True)])
def test_coding_agent_hint_for_an_init_that_did_not_run_when_git_does_not_answer(
    run_setup_behind_dsn_check, tmp_path, monkeypatch, in_a_repo, hint
):
    def git_runs_out_of_time():
        if in_a_repo:
            _git(tmp_path, "init", "-q")
        monkeypatch.setattr(sentry_sdk._agent_hint, "_git", lambda *a, **k: "")

    printed = run_setup_behind_dsn_check(before_exit=git_runs_out_of_time)

    assert ("sentry_sdk.init() in monitoring.py didn't run" in printed) is hint


def test_no_coding_agent_hint_when_the_file_search_takes_too_long(
    run_setup_behind_dsn_check, monkeypatch
):
    monkeypatch.setattr(
        sentry_sdk._agent_hint,
        "_find_changed_setup_files",
        lambda found: time.sleep(0.5),
    )

    assert run_setup_behind_dsn_check() == ""


def test_reading_the_init_call_shows_no_syntax_warnings():
    source = 'import sentry_sdk\n\nDIGITS = "\\d+"\nsentry_sdk.init()\n'

    with warnings.catch_warnings(record=True) as shown:
        warnings.simplefilter("always")
        assert sentry_sdk._agent_hint._read_init_call(source) is not None
    assert shown == []


def test_coding_agent_hint_for_an_init_that_ran_and_was_turned_off_later(
    run_setup_behind_dsn_check,
):
    printed = run_setup_behind_dsn_check(
        source="import os\nimport sentry_sdk\n\nsentry_sdk.init()\n"
        "os.environ['SENTRY_AGENT_HINTS'] = '0'\n"
    )

    assert printed == ""


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
def test_coding_agent_hint_only_counts_files_that_can_have_an_init_call(
    run_setup_behind_dsn_check,
):
    printed = run_setup_behind_dsn_check(
        imports="import sentry_sdk\nimport config, logging_config, settings, telemetry, observability",
        other_files={
            name: "import sentry_sdk\n\nsentry_sdk.set_tag('a', 'b')\n"
            for name in (
                "config.py",
                "logging_config.py",
                "settings.py",
                "telemetry.py",
                "observability.py",
            )
        },
    )

    assert "sentry_sdk.init() in monitoring.py didn't run" in printed


@pytest.mark.skipif(
    sys.version_info < (3, 9), reason="Python < 3.9 hits an early return"
)
def test_coding_agent_hint_search_leaves_unusual_modules_alone(
    run_setup_behind_dsn_check, tmp_path, monkeypatch
):
    (tmp_path / "lazy_settings.py").write_text(
        f"open({str(tmp_path / 'ran')!r}, 'w').close()\n"
    )
    spec = importlib.util.find_spec("lazy_settings")
    spec.loader = importlib.util.LazyLoader(spec.loader)
    lazy = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lazy)
    odd = types.ModuleType("odd_settings")
    odd.__file__ = tmp_path / "odd_settings.py"
    monkeypatch.setitem(sys.modules, "lazy_settings", lazy)
    monkeypatch.setitem(sys.modules, "odd_settings", odd)

    printed = run_setup_behind_dsn_check()

    assert printed.startswith("[sentry] sentry_sdk.init() in monitoring.py didn't run")
    assert printed.count("\n") == 1
    assert not (tmp_path / "ran").exists()


def test_no_init_call_is_read_from_a_file_that_does_not_parse():
    # The file can change after Python imported it.
    source = "import sentry_sdk\n\nsentry_sdk.init(\n"

    assert sentry_sdk._agent_hint._read_init_call(source) is None


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_git_gets_no_time_after_the_deadline(tmp_path):
    assert sentry_sdk._agent_hint._git(str(tmp_path), "version") != ""
    assert (
        sentry_sdk._agent_hint._git(str(tmp_path), "version", deadline=time.time() - 1)
        == ""
    )


def _coding_agent_env():
    env = {
        name: value
        for name, value in os.environ.items()
        if name
        not in (
            "CI",
            "SENTRY_AGENT_HINTS",
            "SENTRY_DSN",
            "PYTEST_XDIST_WORKER",
            *CODING_AGENT_ENV_VARS,
        )
    }
    env["AI_AGENT"] = "test-agent"
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(sentry_sdk.__file__))
    return env


@pytest.mark.skipif(
    sys.version_info < (3, 9) or sys.platform not in ("darwin", "linux"),
    reason="the hint hits an early return",
)
@pytest.mark.parametrize(
    "run_workers, lines",
    [
        pytest.param("", 1, id="one process"),
        pytest.param(
            "import multiprocessing\n\n"
            "if __name__ == '__main__':\n"
            "    context = multiprocessing.get_context('spawn')\n"
            "    workers = [context.Process(target=print) for _ in range(2)]\n"
            "    [worker.start() for worker in workers]\n"
            "    [worker.join() for worker in workers]\n",
            1,
            id="worker processes",
        ),
    ],
)
def test_coding_agent_hint_for_an_init_that_did_not_run_in_a_script(
    tmp_path, run_workers, lines
):
    # Not a usual setup file name: the script that Python runs always counts.
    (tmp_path / "bot.py").write_text(
        "import os\nimport sentry_sdk\n\n"
        'dsn = os.environ.get("SENTRY_DSN")\n'
        "if dsn:\n    sentry_sdk.init(dsn=dsn)\n" + run_workers
    )
    result = subprocess.run(
        [sys.executable, "bot.py"],
        cwd=str(tmp_path),
        env=_coding_agent_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        timeout=60,
    )

    printed = [line for line in result.stderr.splitlines() if "[sentry]" in line]
    assert len(printed) == lines, result.stderr
    assert printed[0].startswith(
        "[sentry] sentry_sdk.init() in bot.py didn't run in this process."
    )


@pytest.mark.skipif(
    sys.version_info < (3, 9) or sys.platform not in ("darwin", "linux"),
    reason="the hint hits an early return",
)
@pytest.mark.parametrize(
    "reader_is_gone, exit_code_and_hints",
    [(False, (0, 1)), (True, (0, 0))],
    ids=["stderr is read", "nobody reads stderr"],
)
def test_coding_agent_hint_keeps_the_exit_code(
    tmp_path, reader_is_gone, exit_code_and_hints
):
    # What `python app.py 2>&1 | head -1` leaves behind after the first line.
    (tmp_path / "app.py").write_text("import sentry_sdk\n\nsentry_sdk.init()\n")
    read, write = os.pipe()
    if reader_is_gone:
        os.close(read)
    try:
        result = subprocess.run(
            [sys.executable, "app.py"],
            cwd=str(tmp_path),
            env=_coding_agent_env(),
            stdout=subprocess.DEVNULL,
            stderr=write,
            timeout=60,
        )
        os.close(write)
        printed = b"" if reader_is_gone else os.read(read, 65536)
    finally:
        if not reader_is_gone:
            os.close(read)

    assert (result.returncode, printed.count(b"[sentry]")) == exit_code_and_hints
