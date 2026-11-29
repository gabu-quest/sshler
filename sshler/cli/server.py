from __future__ import annotations

import json
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path

import psutil
import uvicorn
from uvicorn.config import STARTUP_FAILURE
from uvicorn.supervisors import ChangeReload

from ..webapp import ServerSettings, make_app
from . import runtime_token

_RELOAD_ENV_KEY = "SSHLER_RELOAD_SETTINGS"

# The server's event loop is the stdlib one, by name. uvicorn's default, "auto", picks uvloop
# where it is installed, and uvloop starts a subprocess with fork() and runs Python in the
# child before exec (PyOS_AfterFork_Child), which ends every other thread's state there. A
# thread-end hook that needs a lock some thread held at the fork (a SQLite connection in the
# middle of a statement) then blocks the child for good, and uvloop waits for the child's
# exec while holding the GIL: every request stops. The stdlib loop runs no Python in the
# child. sshler starts a command (tmux, git, grep) on most requests while worker threads
# read and write the state database.
_EVENT_LOOP = "asyncio"
_PID_FILE = (
    Path(os.environ.get("TEMP", "/tmp")) / "sshler.pid"
    if sys.platform == "win32"
    else Path("/tmp/sshler.pid")
)


def _write_pid() -> None:
    """Write current PID to file."""
    _PID_FILE.write_text(str(os.getpid()))


def _read_pid() -> int | None:
    """The pid the pid file names when that process runs, else None.

    psutil asks the system on both kinds: ``os.kill(pid, 0)`` is no probe on Windows,
    where 0 is ``CTRL_C_EVENT`` and a pid that is gone raises a plain ``OSError``.

    A file a crash or a reboot left behind (``%TEMP%`` outlives a reboot) can name a pid
    the system has since given to another program. The server writes the file after it
    starts, so a process that started after the file was written is not the one it names
    (a second of slack for the clocks the two times come from)."""
    try:
        pid = int(_PID_FILE.read_text().strip())
        written = _PID_FILE.stat().st_mtime
        started = psutil.Process(pid).create_time()
    except (OSError, ValueError, psutil.Error):
        return None
    return pid if started <= written + 1.0 else None


class _ClaimingServer(uvicorn.Server):
    """A uvicorn server that calls ``on_started`` once it holds its port. uvicorn's start-up
    exits the process (``STARTUP_FAILURE``) when the port is taken, so ``on_started`` never
    runs for a server that did not start."""

    def __init__(self, config: uvicorn.Config, on_started: Callable[[], None]) -> None:
        super().__init__(config)
        self._on_started = on_started

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        self._on_started()


def _run(config: uvicorn.Config, claim: Callable[[], None]) -> None:
    """Serve ``config`` until it stops, calling ``claim`` once the port is held; a port
    that cannot be taken exits with uvicorn's ``STARTUP_FAILURE`` before ``claim``."""
    server = _ClaimingServer(config, claim)
    try:
        if config.reload:
            # The reloader binds the port here (it exits with a start-up failure when the
            # port is taken) and hands the socket to each server child it starts.
            sock = config.bind_socket()
            claim()
            ChangeReload(config, target=uvicorn.Server(config).run, sockets=[sock]).run()
            return
        server.run()
    except KeyboardInterrupt:
        # uvicorn shuts down on Ctrl+C, then raises SIGINT again for its caller; a stop
        # asked for is not an error (as in ``uvicorn.run``).
        return
    if not server.started:
        sys.exit(STARTUP_FAILURE)


def _remove_pid() -> None:
    """Remove PID file."""
    try:
        _PID_FILE.unlink(missing_ok=True)
    except Exception:
        pass


def _get_sshler_pids() -> list[int]:
    """Find sshler processes by checking for uvicorn serving sshler."""
    pids = []
    try:
        result = subprocess.run(["pgrep", "-f", "uvicorn.*sshler"], capture_output=True, text=True)
        if result.returncode == 0:
            for line in result.stdout.strip().split("\n"):
                if line.strip():
                    pids.append(int(line.strip()))
    except Exception:
        pass
    return pids


def status() -> int:
    """Check if sshler is running.

    Returns:
        0 if running, 1 if not running
    """
    # First check PID file
    pid = _read_pid()
    if pid:
        print(f"sshler is running (PID: {pid})")
        return 0

    # Also check for any uvicorn processes serving sshler
    pids = _get_sshler_pids()
    if pids:
        print(f"sshler is running (PIDs: {', '.join(map(str, pids))})")
        return 0

    print("sshler is not running")
    return 1


# How long a server asked to stop gets before the last resort, and how long that gets.
_GRACE_SECONDS = 5.0
_LAST_RESORT_SECONDS = 5.0


def _end(pids: list[int]) -> list[int]:
    """Ask each process to stop, then end any still running after ``_GRACE_SECONDS``;
    the pids that outlived both. The one place the stop handles processes: psutil sends
    SIGTERM, then SIGKILL, on POSIX, and ends a process with ``TerminateProcess`` on
    Windows, which has no SIGKILL. A process that is already gone is skipped; one this
    user may not signal raises ``psutil.AccessDenied``."""
    left: list[int] = []
    for pid in pids:
        try:
            process = psutil.Process(pid)
            process.terminate()
            try:
                process.wait(_GRACE_SECONDS)
                continue
            except psutil.TimeoutExpired:
                pass
            print(f"Force killing PID {pid}")
            process.kill()
            process.wait(_LAST_RESORT_SECONDS)
        except psutil.NoSuchProcess:
            continue
        except psutil.TimeoutExpired:
            left.append(pid)
    return left


def stop() -> int:
    """Stop sshler if running.

    Returns:
        0 if stopped successfully, 1 if not running, 2 if error
    """
    # First try PID file
    pid = _read_pid()
    if pid:
        print(f"Stopping sshler (PID: {pid})...")
        try:
            left = _end([pid])
        except psutil.AccessDenied:
            print(f"Permission denied stopping PID {pid}")
            return 2
        if left:
            print(f"Could not stop sshler (PID: {pid})")
            return 2
        _remove_pid()
        print("sshler stopped")
        return 0

    # Try finding and stopping uvicorn processes
    pids = _get_sshler_pids()
    if not pids:
        print("sshler is not running")
        return 1

    print(f"Stopping sshler (PIDs: {', '.join(map(str, pids))})...")
    left = []
    for found in pids:
        try:
            left += _end([found])
        except psutil.AccessDenied:
            left.append(found)
    if left:
        print(f"Could not stop sshler (PIDs: {', '.join(map(str, left))})")
        return 2
    _remove_pid()
    print("sshler stopped")
    return 0


def restart() -> None:
    """Restart sshler - stop if running, then start."""
    print("Restarting sshler...")
    stop()
    time.sleep(1)

    # Re-exec with serve command
    # This replaces the current process
    os.execvp("sshler", ["sshler", "serve", "--no-browser"])


def _reload_app():
    """Factory used by uvicorn --reload to rebuild the app with stored settings."""
    raw = os.environ.get(_RELOAD_ENV_KEY)
    if not raw:
        raise RuntimeError("Reload settings not initialised")
    payload = json.loads(raw)
    settings = ServerSettings(
        allow_origins=payload.get("allow_origins") or [],
        csrf_token=payload.get("csrf_token"),
        max_upload_bytes=payload.get("max_upload_bytes", 50 * 1024 * 1024),
        allow_ssh_alias=payload.get("allow_ssh_alias", True),
        basic_auth=tuple(payload["basic_auth"]) if payload.get("basic_auth") else None,
        serve_artifacts=payload.get("serve_artifacts", True),
        artifact_port=payload.get("artifact_port", 0),
    )
    return make_app(settings)


# open the user's browser after uvicorn starts listening
def _open_browser_later(application_url: str, delay: float = 0.8) -> None:
    def open_browser() -> None:
        try:
            webbrowser.open(application_url)
        except Exception:
            pass

    timer = threading.Timer(delay, open_browser)
    timer.daemon = True
    timer.start()


def _start_vite_dev_server(frontend_dir: Path) -> subprocess.Popen:
    """Start the Vite development server for the frontend."""
    if not frontend_dir.exists():
        raise RuntimeError(f"Frontend directory not found: {frontend_dir}")

    package_json = frontend_dir / "package.json"
    if not package_json.exists():
        raise RuntimeError(f"package.json not found in {frontend_dir}")

    # Resolve the package manager to an absolute executable path. On Windows the
    # runnable is a shim (`pnpm.cmd` / `npm.cmd`), and subprocess.Popen without
    # shell=True won't resolve a bare `npm`/`pnpm` name to a `.cmd` file — it
    # fails with WinError 2. shutil.which() resolves the real path + extension
    # using PATHEXT, so the spawned command is something Popen can launch
    # directly on every platform.
    pnpm = shutil.which("pnpm")
    if pnpm is not None:
        try:
            subprocess.run([pnpm, "--version"], capture_output=True, check=True)
            cmd = [pnpm, "dev"]
        except (subprocess.CalledProcessError, OSError):
            pnpm = None
    if pnpm is None:
        npm = shutil.which("npm")
        if npm is None:
            raise RuntimeError(
                "Could not find 'pnpm' or 'npm' on PATH. Install Node.js / a package "
                "manager, or run the Vite dev server manually in the frontend directory."
            )
        cmd = [npm, "run", "dev"]

    print(f"[sshler] Starting Vite dev server: {' '.join(cmd)}")

    # Start Vite dev server
    process = subprocess.Popen(
        cmd,
        cwd=frontend_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        universal_newlines=True,
        bufsize=1,
    )

    return process


def _monitor_vite_process(process: subprocess.Popen) -> None:
    """Monitor Vite process output and print relevant messages."""
    if not process.stdout:
        return

    for line in iter(process.stdout.readline, ""):
        if line.strip():
            # Filter and format Vite output
            if any(keyword in line.lower() for keyword in ["local:", "ready", "hmr", "error"]):
                print(f"[vite] {line.strip()}")


def _cleanup_processes(*processes: subprocess.Popen) -> None:
    """Gracefully terminate processes."""
    for process in processes:
        if process.poll() is None:  # Process is still running
            try:
                process.terminate()
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def serve_dev(
    host: str = "127.0.0.1",
    port: int = 8822,
    allow_origins: list[str] | None = None,
    basic_auth: tuple[str, str] | None = None,
    max_upload_mb: int = 50,
    allow_ssh_alias: bool = True,
    log_level: str = "info",
    open_browser: bool = True,
    token: str | None = None,
    serve_artifacts: bool = True,
    artifact_port: int = 0,
) -> None:
    """Start both FastAPI and Vite dev servers for development.

    English:
        Starts the FastAPI backend with auto-reload and the Vite frontend dev server
        concurrently. Provides hot module replacement for frontend changes and
        automatic restart for backend changes.

    日本語:
        FastAPI バックエンドを自動リロード付きで起動し、同時に Vite フロントエンド
        開発サーバーも起動します。フロントエンドの変更にはホットモジュール置換、
        バックエンドの変更には自動再起動を提供します。
    """

    # Find frontend directory
    current_dir = Path.cwd()
    frontend_dir = current_dir / "frontend"

    if not frontend_dir.exists():
        print("[sshler] Error: frontend/ directory not found")
        print("[sshler] Make sure you're running from the project root")
        sys.exit(1)

    # Start Vite dev server
    try:
        vite_process = _start_vite_dev_server(frontend_dir)
    except RuntimeError as e:
        print(f"[sshler] Error starting Vite: {e}")
        sys.exit(1)

    # Start monitoring Vite output in a separate thread
    vite_monitor_thread = threading.Thread(
        target=_monitor_vite_process, args=(vite_process,), daemon=True
    )
    vite_monitor_thread.start()

    # Add localhost:5173 to allowed origins for Vite dev server
    dev_origins = (allow_origins or []) + ["http://localhost:5173", "http://127.0.0.1:5173"]

    # Setup signal handlers for graceful shutdown
    def signal_handler(signum, frame):
        print("\n[sshler] Shutting down development servers...")
        _cleanup_processes(vite_process)
        sys.exit(0)

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Wait a moment for Vite to start
    time.sleep(2)

    # Open browser to Vite dev server URL
    if open_browser:
        vite_url = "http://localhost:5173/app/"
        print(f"[sshler] Opening browser to {vite_url}")
        _open_browser_later(vite_url, delay=1.0)

    try:
        # Start FastAPI with reload
        serve(
            host=host,
            port=port,
            reload=True,  # Always enable reload in dev mode
            allow_origins=dev_origins,
            basic_auth=basic_auth,
            max_upload_mb=max_upload_mb,
            allow_ssh_alias=allow_ssh_alias,
            log_level=log_level,
            open_browser=False,  # We already opened to Vite
            token=token,
            serve_artifacts=serve_artifacts,
            artifact_port=artifact_port,
        )
    except KeyboardInterrupt:
        pass
    finally:
        _cleanup_processes(vite_process)


def serve(
    host: str = "127.0.0.1",
    port: int = 8822,
    reload: bool = False,
    allow_origins: list[str] | None = None,
    basic_auth: tuple[str, str] | None = None,
    max_upload_mb: int = 50,
    allow_ssh_alias: bool = True,
    log_level: str = "info",
    open_browser: bool = True,
    token: str | None = None,
    serve_artifacts: bool = True,
    artifact_port: int = 0,
) -> None:
    """Start the sshler FastAPI application via uvicorn.

    English:
        Bootstraps the FastAPI app with the provided security settings and begins
        serving requests on the chosen host/port.

    日本語:
        指定されたセキュリティ設定で FastAPI アプリケーションを初期化し、
        指定したホストとポートでリクエスト受付を開始します。
    """

    # Auto-add the actual listening address to allowed origins
    # so origin checks pass regardless of custom port
    auto_origins = list(allow_origins or [])
    listen_origins = {
        f"http://{host}:{port}",
        f"http://localhost:{port}",
        f"http://127.0.0.1:{port}",
    }
    for o in listen_origins:
        if o not in auto_origins:
            auto_origins.append(o)

    csrf_token = token or secrets.token_urlsafe(32)
    settings = ServerSettings(
        allow_origins=auto_origins,
        csrf_token=csrf_token,
        max_upload_bytes=max_upload_mb * 1024 * 1024,
        allow_ssh_alias=allow_ssh_alias,
        basic_auth=basic_auth,
        serve_spa=True,
        serve_artifacts=serve_artifacts,
        artifact_port=artifact_port,
    )

    fastapi_application = make_app(settings)
    application_url = f"http://{host}:{port}"
    if open_browser and host in {"127.0.0.1", "localhost"}:
        _open_browser_later(application_url)

    claimed = False

    def claim() -> None:
        """Called once this process holds the port: the pid file (for status and stop) and
        the token cache (for local `sshler progress` calls) now name this server. Before
        that, a second serve that cannot take the port would overwrite the running server's
        files and then remove the pid file on its way out."""
        nonlocal claimed
        _write_pid()
        claimed = True
        runtime_token._write_runtime_token(csrf_token)
        print(f"[sshler] listening on {application_url}")
        print(f"[sshler] X-SSHLER-TOKEN={settings.csrf_token}")
        if basic_auth:
            print(f"[sshler] Basic auth enabled for user '{basic_auth[0]}'")
        if settings.allow_origins:
            print(f"[sshler] Additional allowed origins: {', '.join(settings.allow_origins)}")

    try:
        if reload:
            payload = {
                "allow_origins": settings.allow_origins,
                "csrf_token": settings.csrf_token,
                "max_upload_bytes": settings.max_upload_bytes,
                "allow_ssh_alias": settings.allow_ssh_alias,
                "basic_auth": list(settings.basic_auth) if settings.basic_auth else None,
                "serve_artifacts": settings.serve_artifacts,
                "artifact_port": settings.artifact_port,
            }
            os.environ[_RELOAD_ENV_KEY] = json.dumps(payload)
            config = uvicorn.Config(
                "sshler.cli.server:_reload_app",
                host=host,
                port=port,
                reload=True,
                log_level=log_level,
                factory=True,
                # Watch the installed package, not the cwd sshler happens to start in.
                reload_dirs=[str(Path(__file__).resolve().parent.parent)],
                loop=_EVENT_LOOP,
            )
        else:
            config = uvicorn.Config(
                fastapi_application,
                host=host,
                port=port,
                reload=False,
                log_level=log_level,
                loop=_EVENT_LOOP,
            )
        _run(config, claim)
    finally:
        if claimed:
            _remove_pid()


def fix_frontend():
    """Fix frontend issues by rebuilding and clearing cache."""
    print("Fixing frontend issues...")

    # Build frontend
    if not build_frontend():
        return False

    # Clear any cached files
    dist_dir = Path(__file__).parent.parent / "static" / "dist"

    if dist_dir.exists():
        print("Clearing dist cache...")
        import shutil

        try:
            shutil.rmtree(dist_dir)
        except Exception as e:
            print(f"Warning: Could not clear dist cache: {e}")

    # Rebuild
    if build_frontend():
        print("Frontend fixed! Hard refresh your browser (Ctrl+F5)")
        return True

    return False


def build_frontend():
    """Build the Vue frontend."""
    frontend_dir = Path(__file__).parent.parent.parent / "frontend"
    if not frontend_dir.exists():
        print("Frontend directory not found")
        return False

    print("Building Vue frontend...")
    try:
        subprocess.run(
            ["pnpm", "build"], cwd=frontend_dir, check=True, capture_output=True, text=True
        )
        print("Frontend build completed successfully!")
        return True
    except subprocess.CalledProcessError as e:
        print(f"Frontend build failed: {e}")
        if e.stdout:
            print("STDOUT:", e.stdout)
        if e.stderr:
            print("STDERR:", e.stderr)
        return False
    except FileNotFoundError:
        print("pnpm not found. Please install pnpm first.")
        return False
