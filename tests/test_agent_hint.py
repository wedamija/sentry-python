import importlib
import importlib.util
import os
import shutil
import subprocess
import sys
import time
import types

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


def _commit(app, date=None):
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
    for args in (
        ["init", "-q"],
        ["config", "user.email", "dev@example.com"],
        ["add", app.name],
        ["commit", "-q", "-m", "Set up Sentry"],
    ):
        subprocess.run(
            ["git", *args],
            cwd=str(app.parent),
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
    for name in ("CI", "SENTRY_AGENT_HINTS", "AI_AGENT", "SENTRY_DSN"):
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
        pytest.param({"file": "helpers.py"}, id="not a usual setup file name"),
        pytest.param({"file": "myapp/__init__.py"}, id="common name, other folder"),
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
def test_coding_agent_hint_reads_only_files_that_mention_the_sdk(
    run_setup_behind_dsn_check,
):
    printed = run_setup_behind_dsn_check(
        imports="import sentry_sdk\nimport config, logging_config, settings, telemetry, observability",
        other_files={
            name: "DEBUG = True\n"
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


def test_git_gets_no_time_after_the_deadline(tmp_path):
    assert sentry_sdk._agent_hint._git(str(tmp_path), "version") != ""
    assert (
        sentry_sdk._agent_hint._git(str(tmp_path), "version", deadline=time.time() - 1)
        == ""
    )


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
    env = {
        name: value
        for name, value in os.environ.items()
        if name
        not in ("CI", "SENTRY_AGENT_HINTS", "SENTRY_DSN", *CODING_AGENT_ENV_VARS)
    }
    env["AI_AGENT"] = "test-agent"
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(sentry_sdk.__file__))

    result = subprocess.run(
        [sys.executable, "bot.py"],
        cwd=str(tmp_path),
        env=env,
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
