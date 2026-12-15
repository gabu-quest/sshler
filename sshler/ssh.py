from __future__ import annotations

import asyncio
import contextlib
import os
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import asyncssh

from . import known_hosts as host_keys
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


class HostKeyRefusedError(SSHError):
    """The host's key is not one sshler may trust; the text names the host, the file
    and line of the known key, and the fix."""


@dataclass(frozen=True)
class Resolved:
    """What a box's name resolves to: the values ``ssh <name>`` would use."""

    host: str
    port: int
    user: str
    jump: str | None


def connection_args(
    host: str,
    user: str | None = None,
    port: int | None = None,
    keyfile: str | None = None,
    ssh_config_path: str | None = None,
) -> dict[str, Any]:
    """The arguments sshler gives asyncssh for a box, as ``ssh <host>`` with only the
    options boxes.yaml sets: asyncssh matches ``host`` against the ssh config and owns
    every value not passed here."""

    args: dict[str, Any] = {
        "host": host,
        # asyncssh fails on a config file it cannot open; a machine without one has no config.
        "config": [ssh_config_path]
        if ssh_config_path and os.path.isfile(ssh_config_path)
        else None,
    }
    if user:
        args["username"] = user
    if port:
        args["port"] = port
    if keyfile:
        args["client_keys"] = [keyfile]
    return args


def _options(args: dict[str, Any]) -> asyncssh.SSHClientConnectionOptions:
    """asyncssh's options for ``args``, built without loading a key or a known host
    (``known_hosts`` is left unset, so the options only name the config's files).

    Raises:
        ValueError: asyncssh refuses the config (``ConfigParseError`` and others).
        OSError: a config file it cannot read.
    """
    return asyncssh.SSHClientConnectionOptions(**{**args, "client_keys": None})


def _resolved(options: asyncssh.SSHClientConnectionOptions) -> Resolved:
    tunnel = options.tunnel
    return Resolved(
        host=options.host,
        port=options.port,
        user=options.username,
        jump=tunnel if isinstance(tunnel, str) else None,
    )


def _prepared(args: dict[str, Any]) -> tuple[dict[str, Any], Resolved, list[str]]:
    """``args`` ready for ``asyncssh.connect``, what they resolve to, and the
    known-hosts files ``ssh`` would trust for them.

    An ``IdentityFile`` that does not exist is skipped, as OpenSSH skips it (asyncssh
    raises ``FileNotFoundError``): the box connects with the listed keys that exist,
    and with the agent and the default keys when none does. The list is asyncssh's
    own reading of the config."""
    options = _options(args)
    if "client_keys" not in args:
        listed = [str(path) for path in cast(list[str], options.config.get("IdentityFile", ()))]
        present = [path for path in listed if Path(path).expanduser().exists()]
        if len(present) < len(listed):
            # ignore_encrypted is what asyncssh uses for keys it reads from the config.
            args = {**args, "client_keys": present, "ignore_encrypted": True}
    return (
        args,
        _resolved(options),
        host_keys.user_files(cast("list[str] | None", options.known_hosts)),
    )


_RESOLVED: dict[tuple[Any, ...], Resolved | ValueError | OSError] = {}
_RESOLVED_LIMIT = 1024


def _config_signature(ssh_config_path: str | None) -> tuple[int, int] | None:
    try:
        stat = os.stat(ssh_config_path) if ssh_config_path else None
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size) if stat else None


def resolve(
    host: str,
    user: str | None = None,
    port: int | None = None,
    ssh_config_path: str | None = None,
) -> Resolved:
    """What ``host`` resolves to with the arguments :func:`connect` would pass.

    The one reader of a box's values for the box list, the API and the default folder.
    asyncssh's options are built, nothing connects; a ``Match exec`` command runs then,
    so the answer is kept until the ssh config file changes (its mtime and size).

    Raises:
        ValueError: asyncssh refuses the config.
        OSError: a config file that cannot be read.
    """
    key = (host, user, port, ssh_config_path, _config_signature(ssh_config_path))
    answer = _RESOLVED.get(key)
    if answer is None:
        try:
            answer = _resolved(_options(connection_args(host, user, port, None, ssh_config_path)))
        except (ValueError, OSError) as exc:
            answer = exc
        if len(_RESOLVED) >= _RESOLVED_LIMIT:
            _RESOLVED.clear()
        _RESOLVED[key] = answer
    if isinstance(answer, Exception):
        raise answer
    return answer


async def connect(
    host: str,
    user: str | None = None,
    port: int | None = None,
    keyfile: str | None = None,
    known_hosts: str | None = None,
    ssh_config_path: str | None = None,
) -> asyncssh.SSHClientConnection:
    """Connect to ``host`` as ``ssh <host>`` does.

    English:
        asyncssh matches ``host`` against the ssh config and owns every value of the
        connection; ``user``, ``port`` and ``keyfile`` are passed only when set, and
        then win for that value alone. Errors are normalised to :class:`SSHError`.

    日本語:
        ``ssh <host>`` と同じように接続します。値は asyncssh が ssh 設定から決め、
        ``user``・``port``・``keyfile`` は指定されたときだけその値を上書きします。
        失敗した場合は :class:`SSHError` として補足します。

    Args:
        host: The ``Host`` name from the ssh config, or the stored host of a box.
        user: The user boxes.yaml sets, else ``None``.
        port: The port boxes.yaml sets, else ``None``.
        keyfile: The private key boxes.yaml sets; it replaces the config's keys.
        known_hosts: ``None`` checks the host key as ``ssh`` with accept-new does
            (:mod:`sshler.known_hosts`): the files ``ssh`` would trust plus sshler's
            own file, a new host recorded in sshler's file, a changed key refused.
            A path trusts that file only and refuses any host not in it.
            ``"ignore"`` checks nothing.
        ssh_config_path: Optional SSH config location.

    Returns:
        asyncssh.SSHClientConnection: Live SSH connection instance.

    Raises:
        HostKeyRefusedError: The host's key is not one sshler may trust.
        SSHError: Propagates connection issues through a project-specific type.
    """

    ignore = bool(known_hosts) and str(known_hosts).lower() == "ignore"
    args = connection_args(host, user, port, keyfile, ssh_config_path)
    target = host
    checker: host_keys.HostKeys | None = None

    async def open_connection() -> asyncssh.SSHClientConnection:
        nonlocal target, checker
        # Built in a thread, as asyncssh builds its own: a Match exec command runs here.
        prepared, resolved, trusted_files = await asyncio.to_thread(_prepared, args)
        target = f"{resolved.host}:{resolved.port}"
        if ignore:
            return await _open(prepared, known_hosts=None)
        if known_hosts:
            checker = host_keys.HostKeys([str(Path(known_hosts).expanduser())], None)
        else:
            checker = host_keys.HostKeys(trusted_files, host_keys.own_file())
        return await _open(
            prepared, known_hosts=checker, client_factory=host_keys.client_factory(checker)
        )

    try:
        connection = await asyncio.wait_for(
            open_connection(),
            timeout=10,  # Hard cap: TCP + SSH handshake combined
        )
    except TimeoutError as exc:
        raise SSHError(f"Connection to {target} timed out after 10s") from exc
    except asyncssh.HostKeyNotVerifiable as exc:
        if checker is not None and checker.refusal:
            raise HostKeyRefusedError(checker.refusal) from exc
        if checker is not None and not checker.consulted:
            # asyncssh opens a ProxyJump connection itself, with the config alone.
            raise HostKeyRefusedError(
                f"A jump host on the way to {host} was refused: {exc.reason}. sshler checks "
                "a jump host against your own known hosts files only: connect to it once "
                "with `ssh`, which records its key, then try again."
            ) from exc
        raise HostKeyRefusedError(str(exc)) from exc
    except (OSError, asyncssh.Error, ValueError) as exc:
        # asyncssh raises ValueError for a config it cannot load: ConfigParseError, a file
        # that is not text, a bad ProxyJump port. None of them is an asyncssh.Error.
        raise SSHError(str(exc)) from exc
    return connection


async def _open(prepared: dict[str, Any], **checking: Any) -> asyncssh.SSHClientConnection:
    """``asyncssh.connect`` with ``prepared``, the host key ``checking`` and the limits."""
    return await asyncssh.connect(
        **prepared,
        **checking,
        login_timeout=10,  # Fail fast if host is unreachable (default is OS TCP timeout ~30s)
        keepalive_interval=30,  # Send keepalive every 30 seconds
        keepalive_count_max=3,  # Give up after 3 failed keepalives (90s total)
    )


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
