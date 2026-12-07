import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from platform_support import posix_only_skip
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from failure_check import failure_body_problem  # noqa: E402

from sshler import (  # noqa: E402
    agy_sessions,
    artifacts,
    claude_sessions,
    codex_sessions,
    config_cache,
    rate_limit,
    snapshot,
    ssh_pool,
)
from sshler.api import dependencies as api_dependencies  # noqa: E402
from sshler.session import reset_session_store  # noqa: E402
from sshler.settings import reset_settings  # noqa: E402
from sshler.state import reset_state  # noqa: E402

# POSIX PTY and tmux teardown tests import `pty`/`termios`, which Windows lacks.
collect_ignore = ["test_terminal_teardown.py"] if sys.platform == "win32" else []

E2E_DIR = Path(__file__).resolve().parent / "e2e"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "posix_only(mechanism): skipped on Windows; the test drives the named POSIX-only "
        "mechanism (see tests/platform_support.py)",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Mark everything under tests/e2e so `-m "not e2e"` selects the unit suite, and
    skip ``posix_only`` tests on Windows with a reason naming the mechanism."""
    for item in items:
        if E2E_DIR in Path(str(item.path)).parents:
            item.add_marker(pytest.mark.e2e)
        skip = posix_only_skip(item.get_closest_marker("posix_only"), sys.platform)
        if skip is not None:
            item.add_marker(skip)


@pytest.fixture(scope="session")
def tmux_tmpdir() -> Iterator[Path]:
    """A private ``TMUX_TMPDIR`` for the whole run, so no test reaches the user's tmux.

    Kept short because tmux socket paths must fit in ``sun_path`` (~104 bytes).
    Every tmux server left in it is killed at the end of the session.
    """
    # Windows has no /tmp and no tmux; the default temp dir is enough there.
    path = Path(
        tempfile.mkdtemp(prefix="sshler-tmux-", dir=None if sys.platform == "win32" else "/tmp")
    )
    yield path
    if sys.platform == "win32":
        shutil.rmtree(path, ignore_errors=True)
        return
    socket_dir = path / f"tmux-{os.getuid()}"
    if socket_dir.is_dir() and shutil.which("tmux"):
        for socket in socket_dir.iterdir():
            subprocess.run(
                ["tmux", "-S", str(socket), "kill-server"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
    shutil.rmtree(path, ignore_errors=True)


def _reset_process_globals() -> None:
    reset_state()
    reset_session_store()
    reset_settings()
    rate_limit._rate_limiters.clear()
    config_cache._global_cache = None
    artifacts.clear_page_cache()
    claude_sessions._CACHE.clear()
    claude_sessions._GIT_ROOT_CACHE.clear()
    codex_sessions._HEAD_CACHE.clear()
    codex_sessions._INDEX_CACHE.clear()
    agy_sessions._CACHE.clear()
    snapshot._recovery_sessions.clear()
    api_dependencies._CONNECT_FAIL_CACHE.clear()
    ssh_pool._global_pool = None


@pytest.fixture(autouse=True)
def _hermetic_env(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    tmux_tmpdir: Path,
) -> Iterator[None]:
    """Isolate every test from the developer's machine and from other tests.

    Config and Claude dirs point at the test's tmp dir, ``$TMUX`` is unset (so a
    developer running pytest inside tmux sees the same behaviour as CI), tmux
    sockets live in a private dir, and process-global caches start empty.
    Unit tests also get a throwaway ``HOME`` so a spawned tmux never loads the
    user's ``~/.tmux.conf`` and nothing can write into the real home. E2E tests
    keep the real ``HOME`` because Playwright finds its browsers there; their
    server subprocess is isolated in ``tests/e2e/conftest.py``.
    """
    monkeypatch.setenv("SSHLER_CONFIG_DIR", str(tmp_path / "sshler-config"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    monkeypatch.setenv("TMUX_TMPDIR", str(tmux_tmpdir))
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    if request.node.get_closest_marker("e2e") is None:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        if sys.platform == "win32":
            # Path.home() and expanduser() read USERPROFILE on Windows, not HOME;
            # without this the developer's ~/.ssh/config hosts leak into load_config().
            monkeypatch.setenv("USERPROFILE", str(home))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    _reset_process_globals()
    yield
    _reset_process_globals()


@pytest.fixture(autouse=True)
def _every_failure_answers_by_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every failure answer the suite's test client receives from the app is checked by
    ``failure_body_problem``; a wrong one fails the test that received it."""
    original = TestClient.request

    def request(self, method, url, *args, **kwargs):
        response = original(self, method, url, *args, **kwargs)
        problem = failure_body_problem(self.app, method, response)
        if problem is not None:
            raise AssertionError(f"{method} {url}: {problem}")
        return response

    monkeypatch.setattr(TestClient, "request", request)


FAKE_TMUX_SCRIPT = r"""
log="$1"; shift
# Drop the "-L <socket>" prefix that local_tmux_command() adds.
if [ "$1" = "-L" ]; then shift 2; fi
printf '%s\n' "$*" >> "$log"
case "$1" in
  new) echo $$ > "$log.pid"; exec cat ;;
  *) exit 0 ;;
esac
"""


class FakeTmux:
    """Stands in for the tmux binary: ``new`` runs ``cat`` on the PTY, all else exits 0.

    The real PTY spawn, websocket bridge and teardown run unchanged; only the
    program at the end of the PTY differs. Every invocation's arguments are
    appended to ``log`` so tests can assert the exact argv sshler built.
    """

    def __init__(self, log: Path) -> None:
        self.log = log

    def command(self, session: str) -> list[str]:
        return ["sh", "-c", FAKE_TMUX_SCRIPT, "fake-tmux", str(self.log), "-L", f"ts-{session}"]

    def default_command(self) -> list[str]:
        """Stand-in for ``default_tmux_command``: the user's default server, faked."""
        return ["sh", "-c", FAKE_TMUX_SCRIPT, "fake-tmux", str(self.log)]

    def calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()


@pytest.fixture
def fake_tmux(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeTmux:
    fake = FakeTmux(tmp_path / "fake-tmux.log")
    # raising=True (the default): a renamed or removed name fails loudly here.
    # Every module that builds tmux argv must be listed; the tripwire test in
    # tests/test_fake_tmux.py proves the list is complete for the modules below.
    monkeypatch.setattr("sshler.tmux.local_tmux_command", fake.command)
    monkeypatch.setattr("sshler.tmux.default_tmux_command", fake.default_command)
    monkeypatch.setattr("sshler.webapp.local_tmux_command", fake.command)
    monkeypatch.setattr("sshler.snapshot.local_tmux_command", fake.command)
    return fake


@pytest.fixture
def tmux_tripwire(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Put a ``tmux`` first on PATH that only records its argv, so a real tmux can never run."""
    bin_dir = tmp_path / "tripwire-bin"
    bin_dir.mkdir()
    log = tmp_path / "tripwire.log"
    script = bin_dir / "tmux"
    script.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{log}"\nexit 1\n', encoding="utf-8")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    return log


@pytest.fixture
def stalled_program(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[str], Callable[[], None]]:
    """Put a stand-in for a program first on PATH: it records its pid and sleeps.

    ``gone = stalled_program("git")``; once the code under test has given up on
    the child, ``gone()`` asserts that the stand-in is no longer a process
    (a child that was killed but never reaped still is one).
    """

    def install(name: str) -> Callable[[], None]:
        bin_dir = tmp_path / "stalled-bin"
        bin_dir.mkdir(exist_ok=True)
        pid_file = tmp_path / f"{name}.pid"
        script = bin_dir / name
        script.write_text(f'#!/bin/sh\necho $$ > "{pid_file}"\nexec sleep 30\n', encoding="utf-8")
        script.chmod(0o755)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

        def gone() -> None:
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)

        return gone

    return install
