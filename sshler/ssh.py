from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from asyncio.subprocess import Process
from collections.abc import AsyncIterator
from pathlib import Path

import asyncssh

from .tmux import remote_tmux_command


class SSHError(Exception):
    """Raised when an SSH connection or command fails.

    English:
        Wrapper exception used throughout sshler so callers can handle errors
        without depending directly on ``asyncssh`` internals.

    日本語:
        ``asyncssh`` の詳細に依存せずに呼び出し側が例外処理できるようにするための
        ラッパー例外です。
    """


async def connect(
    host: str,
    user: str,
    port: int = 22,
    keyfile: str | None = None,
    known_hosts: str | None = None,
    ssh_config_path: str | None = None,
    ssh_alias: str | None = None,
    allow_alias: bool = True,
) -> asyncssh.SSHClientConnection:
    """Establish an SSH connection using asyncssh.

    English:
        Opens a connection to ``host`` with sensible defaults and optional
        alias expansion. Errors are normalised to :class:`SSHError`.

    日本語:
        ``host`` への SSH 接続を確立します。必要に応じてエイリアス解決を行い、
        失敗した場合は :class:`SSHError` として補足します。

    Args:
        host: Target host to reach.
        user: Username used for the SSH session.
        port: SSH port exposed by the host.
        keyfile: Optional explicit private-key path.
        known_hosts: Known-hosts override or ``"ignore"`` to disable checks.
        ssh_config_path: Optional SSH config location.
        ssh_alias: Alias name to expand via ``ssh -G`` when DNS fails.
        allow_alias: Whether alias expansion is permitted.

    Returns:
        asyncssh.SSHClientConnection: Live SSH connection instance.

    Raises:
        SSHError: Propagates connection issues through a project-specific type.
    """

    if known_hosts and isinstance(known_hosts, str) and known_hosts.lower() == "ignore":
        known_hosts_path = None
    else:
        known_hosts_path = known_hosts

    connect_host = host
    connect_user = user
    connect_port = port
    connect_keyfile = keyfile

    if allow_alias and ssh_alias and not _is_resolvable(connect_host):
        alias_data = await _expand_alias(ssh_alias)
        resolved_host = alias_data.get("hostname")
        if resolved_host:
            connect_host = resolved_host
            alias_user = alias_data.get("user")
            if alias_user and not connect_user:
                connect_user = alias_user
            try:
                connect_port = int(alias_data.get("port") or connect_port)
            except (TypeError, ValueError):
                pass
            alias_keyfile = alias_data.get("identityfile")
            if not connect_keyfile and alias_keyfile:
                connect_keyfile = alias_keyfile
            LOGGER.info(
                "Resolved SSH alias %s -> host=%s port=%s user=%s",
                ssh_alias,
                connect_host,
                connect_port,
                connect_user,
            )
        else:
            LOGGER.warning("Failed to resolve SSH alias %s; falling back to %s", ssh_alias, host)

    connect_kwargs: dict = dict(
        host=connect_host,
        port=connect_port,
        username=connect_user,
        known_hosts=known_hosts_path,
        # asyncssh fails on a config file it cannot open; a machine without one has no config.
        config=[ssh_config_path] if ssh_config_path and os.path.isfile(ssh_config_path) else None,
        login_timeout=10,  # Fail fast if host is unreachable (default is OS TCP timeout ~30s)
        keepalive_interval=30,  # Send keepalive every 30 seconds
        keepalive_count_max=3,  # Give up after 3 failed keepalives (90s total)
    )
    # Only pass client_keys when an explicit keyfile is provided.
    # Omitting it lets asyncssh auto-discover ~/.ssh/id_* keys (like OpenSSH).
    if connect_keyfile:
        connect_kwargs["client_keys"] = [connect_keyfile]

    try:
        connection = await asyncio.wait_for(
            asyncssh.connect(**connect_kwargs),
            timeout=10,  # Hard cap: TCP + SSH handshake combined
        )
    except TimeoutError as exc:
        raise SSHError(f"Connection to {connect_host}:{connect_port} timed out after 10s") from exc
    except (OSError, asyncssh.Error, ValueError) as exc:
        # asyncssh raises ValueError for a config it cannot load: ConfigParseError, a file
        # that is not text, a bad ProxyJump port. None of them is an asyncssh.Error.
        raise SSHError(str(exc)) from exc
    return connection


async def open_tmux(
    connection: asyncssh.SSHClientConnection,
    working_directory: str,
    session: str,
    terminal_type: str = "xterm-256color",
    columns: int = 120,
    rows: int = 32,
    environment: dict[str, str] | None = None,
) -> asyncssh.SSHClientProcess:
    """Launch or attach to a tmux session on the remote host.

    English:
        Spawns ``tmux -L ts-<session> new -As`` ensuring the session name is
        safe and returning the running process object.

    日本語:
        ``tmux new -As`` コマンドを発行し、セッション名を安全な形式に整えてプロセス
        オブジェクトを返します。

    Args:
        connection: Active SSH connection.
        working_directory: Working directory for the tmux session.
        session: Desired session name.
        terminal_type: Terminal type to request from tmux.
        columns: Width to request for the pseudo-terminal.
        rows: Height to request for the pseudo-terminal.
        environment: Environment variables forwarded to the remote session.

    Returns:
        asyncssh.SSHClientProcess: Process representing the tmux attachment.
    """

    # sanitize session name minimally
    safe_session = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in session) or "sshler"
    command = remote_tmux_command(
        safe_session,
        ["new", "-As", safe_session, "-c", working_directory],
    )
    return await open_pty_process(
        connection,
        command,
        terminal_type=terminal_type,
        columns=columns,
        rows=rows,
        environment=environment,
    )


async def open_pty_process(
    connection: asyncssh.SSHClientConnection,
    command: str,
    *,
    terminal_type: str = "xterm-256color",
    columns: int = 120,
    rows: int = 32,
    environment: dict[str, str] | None = None,
) -> asyncssh.SSHClientProcess:
    """Run the command line ``command`` on a remote PTY of the given size, in bytes.

    The box's login shell reads ``command``; build it from words
    (``api.remote.command``), never by joining strings.
    """
    return await connection.create_process(
        command=command,
        term_type=terminal_type,
        term_size=(columns, rows),
        encoding=None,  # bytes
        env=environment,
    )


@contextlib.asynccontextmanager
async def sftp_session(
    connection: asyncssh.SSHClientConnection,
) -> AsyncIterator[asyncssh.SFTPClient]:
    """An SFTP session on ``connection`` for the length of an ``async with`` block.

    The one place a session is opened: it is closed once on every way out of the
    block (return, exception, cancellation). A close that fails, as on a connection
    that dropped, is not raised over the block's own outcome. The connection itself
    stays open: its lifetime is the pool's (``ssh_pool``).
    """
    sftp_client = await connection.start_sftp_client()
    try:
        yield sftp_client
    finally:
        with contextlib.suppress(Exception):
            sftp_client.exit()


async def sftp_list_directory(
    connection: asyncssh.SSHClientConnection, path: str
) -> list[dict[str, object]]:
    """Return directory entries for ``path`` via SFTP.

    English:
        Lists children of ``path`` and records whether each entry is a
        directory before sorting directories first.

    日本語:
        指定された ``path`` の子要素を列挙し、ディレクトリかどうかの情報とともに
        取得してディレクトリを先頭に並べ替えます。

    Args:
        connection: Active SSH connection used to start SFTP.
        path: Remote directory to enumerate.

    Returns:
        list[dict[str, object]]: Metadata entries sorted with directories first.
    """

    entries: list[dict[str, object]] = []
    async with sftp_session(connection) as sftp_client:
        for filename in await sftp_client.listdir(path):
            # An SFTP server lists the folder itself and its parent among the names.
            if filename in (".", ".."):
                continue
            try:
                stats = await sftp_client.stat(f"{path.rstrip('/')}/{filename}")
                permissions = stats.permissions or 0
                entry = {
                    "name": filename,
                    "is_directory": (permissions & 0o40000) == 0o40000,
                    "size": stats.size,
                    "mode": permissions & 0o7777,
                }
                modified = getattr(stats, "mtime", None)
                if modified is not None:
                    entry["modified"] = modified
                entries.append(entry)
            except Exception:
                pass
    entries.sort(key=lambda entry: (not entry["is_directory"], str(entry["name"]).lower()))
    return entries


async def sftp_is_directory(connection: asyncssh.SSHClientConnection, path: str) -> bool:
    """Return whether ``path`` resolves to a directory via SFTP.

    English:
        Performs an ``sftp.stat`` call and inspects the directory bit.

    日本語:
        ``sftp.stat`` を実行してディレクトリかどうかを判定します。

    Args:
        connection: Active SSH connection used to start SFTP.
        path: Remote path to probe.

    Returns:
        bool: ``True`` when ``path`` is a directory, otherwise ``False``.
    """

    async with sftp_session(connection) as sftp_client:
        stats = await sftp_client.stat(path)
        permissions = stats.permissions or 0
        return (permissions & 0o40000) == 0o40000


async def sftp_chmod(connection: asyncssh.SSHClientConnection, path: str, mode: int) -> None:
    """Change file permissions via SFTP."""
    async with sftp_session(connection) as sftp_client:
        await sftp_client.chmod(path, mode)


async def sftp_read_file(
    connection: asyncssh.SSHClientConnection,
    path: str,
    max_bytes: int = 65536,
) -> str:
    """Read a text file over SFTP, truncated to ``max_bytes``.

    English:
        Opens the remote file, reads up to ``max_bytes`` bytes, and returns a
        UTF-8 string with replacement for undecodable bytes.

    日本語:
        リモートファイルを開いて最大 ``max_bytes`` バイトまで読み込み、UTF-8 文字列
        として返します（復号できないバイトは置換します）。
    """

    async with sftp_session(connection) as sftp_client:
        async with await sftp_client.open(
            path, "r", encoding="utf-8", errors="replace"
        ) as remote_file:
            text = await remote_file.read(max_bytes)
        return text


async def _expand_alias(alias: str) -> dict[str, str | None]:
    process: Process | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            _ssh_command(),
            "-G",
            alias,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception:
        return {}

    stdout, _ = await process.communicate()
    if process.returncode != 0:
        return {}

    data: dict[str, str] = {}
    for line in stdout.decode().splitlines():
        key, _, value = line.partition(" ")
        if key and value:
            data[key.strip().lower()] = value.strip()

    return {
        "hostname": data.get("hostname"),
        "user": data.get("user"),
        "port": data.get("port"),
        "identityfile": data.get("identityfile"),
    }


def _is_resolvable(name: str) -> bool:
    """Return whether ``name`` resolves via DNS/system hosts.

    English:
        Lightweight guard to decide if ``ssh -G`` alias expansion is needed.

    日本語:
        DNS や hosts ファイルで名前解決できるかを確認し、エイリアス解決が必要かどうかを
        判定します。
    """

    try:
        socket.getaddrinfo(name, None)
        return True
    except OSError:
        return False


def _ssh_command() -> str:
    """Return the preferred ``ssh`` executable path for the current OS.

    English:
        On Windows the system OpenSSH path is used to avoid PATH hijacking;
        otherwise ``ssh`` from the user's PATH is returned.

    日本語:
        Windows では PATH 乗っ取りを避けるためにシステムの OpenSSH を優先し、
        それ以外ではユーザーの PATH にある ``ssh`` を利用します。
    """

    if os.name == "nt":
        system_root = os.environ.get("SystemRoot", "C:\\Windows")
        candidate = Path(system_root) / "System32" / "OpenSSH" / "ssh.exe"
        if candidate.exists():
            return str(candidate)
    return "ssh"


LOGGER = logging.getLogger(__name__)
