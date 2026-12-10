"""``sshler stop``: it ends the server its pid file names, on POSIX and on Windows; and a
second ``sshler serve`` that cannot take the port leaves the running server's pid file and
token alone.

The real-process tests start a stand-in server (a Python child that sleeps) and stop it
through a pid file in a temp folder; they run on both systems. The Windows tests emulate
what this box cannot run: ``os.kill`` raising a plain ``OSError`` (as Windows does for a
pid that is gone, and for signal 0, which is ``CTRL_C_EVENT`` there), no
``signal.SIGKILL``, and psutil's Windows answers, where ending a process is
``TerminateProcess`` and nothing can ignore it. The search by ``pgrep`` is stubbed in
every test so a stop here never reaches a process the test did not start.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import psutil
import pytest

from sshler.cli import runtime_token, server

# A stand-in server: says it is ready once its SIGTERM handling is set, then sleeps.
_STAND_IN = """
import signal, sys, time
if sys.argv[1] == "ignore":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
print("ready", flush=True)
time.sleep(120)
"""


@pytest.fixture
def pid_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "sshler.pid"
    monkeypatch.setattr(server, "_PID_FILE", path)
    monkeypatch.setattr(server, "_get_sshler_pids", lambda: [])
    monkeypatch.setattr(server, "_GRACE_SECONDS", 0.5)
    return path


@pytest.fixture
def stand_in(pid_file: Path) -> Iterator[Callable[[str], subprocess.Popen[str]]]:
    """Starts a stand-in server and writes its pid to the pid file; any it leaves alive
    is killed by its own process object at the end."""
    started: list[subprocess.Popen[str]] = []

    def start(on_sigterm: str) -> subprocess.Popen[str]:
        child = subprocess.Popen(
            [sys.executable, "-c", _STAND_IN, on_sigterm], stdout=subprocess.PIPE, text=True
        )
        started.append(child)
        assert child.stdout is not None
        assert child.stdout.readline() == "ready\n"
        pid_file.write_text(str(child.pid))
        return child

    yield start
    for child in started:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)
        if child.stdout is not None:
            child.stdout.close()


def _ended(child: subprocess.Popen[str]) -> bool:
    try:
        child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        return False
    return True


def test_stop_ends_the_server_its_pid_file_names(stand_in, pid_file, capsys):
    child = stand_in("default")
    assert server.stop() == 0
    assert _ended(child) is True
    assert capsys.readouterr().out == f"Stopping sshler (PID: {child.pid})...\nsshler stopped\n"
    assert pid_file.exists() is False


@pytest.mark.posix_only(
    "a stand-in that ignores SIGTERM; on Windows the first request is TerminateProcess, "
    "which no process can ignore"
)
def test_stop_ends_a_server_that_ignores_the_first_request(stand_in, pid_file, capsys):
    child = stand_in("ignore")
    assert server.stop() == 0
    assert _ended(child) is True
    assert capsys.readouterr().out == (
        f"Stopping sshler (PID: {child.pid})...\nForce killing PID {child.pid}\nsshler stopped\n"
    )
    assert pid_file.exists() is False


def test_stop_leaves_a_process_that_started_after_the_pid_file_was_written(
    stand_in, pid_file, capsys
):
    """A pid file a crash or a reboot left behind can name a pid another program has
    since been given: that program started after the file was written, so it is not the
    server the file names."""
    child = stand_in("default")
    written = psutil.Process(child.pid).create_time() - 60
    os.utime(pid_file, (written, written))

    assert server.stop() == 1

    assert child.poll() is None
    assert capsys.readouterr().out == "sshler is not running\n"


def _no_longer_listed(pid: int, seconds: float = 10.0) -> bool:
    """True once the system no longer lists ``pid``. On Windows a process that has just
    exited can still be listed for an instant while its ``Popen`` object is held, and
    psutil then answers for it as for a running one."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            psutil.Process(pid)
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.02)
    return False


def test_stop_when_the_pid_file_names_a_gone_pid_says_so(pid_file, capsys):
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait(timeout=30)
    assert _no_longer_listed(gone.pid) is True
    pid_file.write_text(str(gone.pid))
    assert server.stop() == 1
    assert capsys.readouterr().out == "sshler is not running\n"


# --- Windows, emulated -----------------------------------------------------------------


class _WindowsProcesses:
    """psutil on Windows over a table of live pids: a gone pid is ``NoSuchProcess``,
    and ``terminate`` and ``kill`` are both ``TerminateProcess``."""

    def __init__(self, live: set[int]) -> None:
        self.live = live
        self.ended: list[tuple[int, str]] = []

    def pid_exists(self, pid: int) -> bool:
        return pid in self.live

    def process(self, pid: int) -> _WindowsProcess:
        if pid not in self.live:
            raise psutil.NoSuchProcess(pid)
        return _WindowsProcess(self, pid)


class _WindowsProcess:
    def __init__(self, table: _WindowsProcesses, pid: int) -> None:
        self.table = table
        self.pid = pid

    def create_time(self) -> float:
        return 0.0  # started before any pid file was written

    def _end(self, how: str) -> None:
        self.table.ended.append((self.pid, how))
        self.table.live.discard(self.pid)

    def terminate(self) -> None:
        self._end("terminate")

    def kill(self) -> None:
        self._end("kill")

    def wait(self, timeout: float | None = None) -> None:
        if self.pid in self.table.live:
            raise psutil.TimeoutExpired(timeout or 0, self.pid)


@pytest.fixture
def windows(pid_file: Path, monkeypatch: pytest.MonkeyPatch) -> _WindowsProcesses:
    """A Windows stop: no SIGKILL, every ``os.kill`` a plain ``OSError`` (WinError 87),
    and psutil's Windows answers over a table holding pid 4242."""

    def windows_kill(pid: int, sig: int) -> None:
        raise OSError(22, "The parameter is incorrect")

    table = _WindowsProcesses({4242})
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.delattr(signal, "SIGKILL", raising=False)  # absent already on Windows
    monkeypatch.setattr(os, "kill", windows_kill)
    monkeypatch.setattr(psutil, "pid_exists", table.pid_exists)
    monkeypatch.setattr(psutil, "Process", table.process)
    return table


def test_stop_on_windows_ends_the_server_and_says_so(windows, pid_file, capsys):
    pid_file.write_text("4242")
    assert server.stop() == 0
    assert windows.ended == [(4242, "terminate")]
    assert capsys.readouterr().out == "Stopping sshler (PID: 4242)...\nsshler stopped\n"
    assert pid_file.exists() is False


def test_stop_on_windows_when_the_pid_file_names_a_gone_pid_says_so(windows, pid_file, capsys):
    pid_file.write_text("5151")
    assert server.stop() == 1
    assert windows.ended == []
    assert capsys.readouterr().out == "sshler is not running\n"


def test_stop_on_windows_ends_a_server_found_without_a_pid_file(
    windows, pid_file, monkeypatch, capsys
):
    monkeypatch.setattr(server, "_get_sshler_pids", lambda: sorted(windows.live))
    assert server.stop() == 0
    assert windows.ended == [(4242, "terminate")]
    assert capsys.readouterr().out == "Stopping sshler (PIDs: 4242)...\nsshler stopped\n"


def test_a_second_serve_that_cannot_take_the_port_leaves_the_running_servers_files(pid_file):
    """The running server owns the port, its pid file and its token; the second serve exits
    with uvicorn's start-up failure and touches neither file."""
    with socket.socket() as running:
        running.bind(("127.0.0.1", 0))
        running.listen()
        port = running.getsockname()[1]
        pid_file.write_text("4242")
        runtime_token._write_runtime_token("token-of-the-running-server")

        with pytest.raises(SystemExit) as exit_info:
            server.serve(port=port, open_browser=False, serve_artifacts=False, log_level="critical")

    assert exit_info.value.code == 3
    assert pid_file.read_text() == "4242"
    assert runtime_token._read_runtime_token() == "token-of-the-running-server"


def test_a_serve_that_takes_the_port_writes_its_pid_and_token_and_removes_the_pid_at_exit(
    pid_file, monkeypatch
):
    started: list[server._ClaimingServer] = []

    class Recording(server._ClaimingServer):
        def __init__(self, *args) -> None:
            super().__init__(*args)
            started.append(self)

    monkeypatch.setattr(server, "_ClaimingServer", Recording)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    serving = threading.Thread(
        target=server.serve,
        kwargs={
            "port": port,
            "open_browser": False,
            "serve_artifacts": False,
            "log_level": "critical",
            "token": "token-of-this-server",
        },
        daemon=True,  # a failed assertion must not leave a server holding the test run open
    )
    serving.start()
    try:
        # The claim writes the pid file, then the token: wait for the last of the two.
        deadline = time.monotonic() + 20
        while (
            runtime_token._read_runtime_token() != "token-of-this-server"
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)

        assert pid_file.read_text() == str(os.getpid())
        assert runtime_token._read_runtime_token() == "token-of-this-server"
    finally:
        if started:
            started[0].should_exit = True
        serving.join(20)
    assert not serving.is_alive()
    assert not pid_file.exists()


def test_ctrl_c_stops_a_running_serve_quietly_and_removes_its_pid_file(pid_file):
    """Ctrl+C ends ``serve`` with no traceback, as ``uvicorn.run`` did: uvicorn shuts the
    server down, then raises SIGINT again for the caller."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    def press_ctrl_c_once_serving() -> None:
        deadline = time.monotonic() + 20
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        signal.raise_signal(signal.SIGINT)

    presser = threading.Thread(target=press_ctrl_c_once_serving)
    presser.start()
    try:
        result = server.serve(
            port=port, open_browser=False, serve_artifacts=False, log_level="critical"
        )
    finally:
        presser.join(20)

    assert result is None
    assert not pid_file.exists()
