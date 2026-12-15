"""Which host keys sshler trusts, and the recording of a new host's key.

The rule is ``ssh -o StrictHostKeyChecking=accept-new``: a host with no trusted key is
accepted and its key appended to sshler's own file, ``<config_dir>/known_hosts``; a
host that has a trusted key and presents another is refused. The trusted keys are what
``ssh`` would trust (the files asyncssh resolves from the ssh config, else
``~/.ssh/known_hosts``) plus sshler's own file. sshler never writes a file under
``~/.ssh``.

``HostKeys`` is one connection's check: asyncssh calls it as its ``known_hosts``
argument to get the trusted keys, and :func:`client_factory`'s client asks it about a
key that none of them is. ``connect`` in ``sshler/ssh.py`` only builds one.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import sys
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import asyncssh

from .config_dir import get_config_dir

logger = logging.getLogger(__name__)

OWN_FILE_NAME = "known_hosts"
DEFAULT_PORT = 22

# A host name written as it is; any other is hashed, so a comma, a bracket, a space or a
# pattern character in it can never make the line trust another host.
_PLAIN_NAME = re.compile(r"^[A-Za-z0-9._-]+$|^[0-9A-Fa-f:.]*:[0-9A-Fa-f:.]*$")

# One process records one line at a time; the file lock covers other processes.
_RECORD_LOCK = threading.Lock()


def own_file() -> Path:
    """sshler's own known-hosts file, where a new host's key is recorded."""
    return get_config_dir() / OWN_FILE_NAME


def user_files(resolved: Sequence[str] | None) -> list[str]:
    """The files ``ssh`` would trust, from asyncssh's own reading of the config.

    ``resolved`` is ``SSHClientConnectionOptions.known_hosts`` built without a
    ``known_hosts`` argument: ``None`` when the config says ``UserKnownHostsFile
    none``, the config's user and global files when it names any, else empty, which
    asyncssh reads as ``~/.ssh/known_hosts``."""
    if resolved is None:
        return []
    if resolved:
        return [str(Path(name).expanduser()) for name in resolved]
    return [str(Path("~", ".ssh", "known_hosts").expanduser())]


def host_pattern(host: str, port: int | None) -> str:
    """The pattern a known-hosts line names ``host`` by, ``[host]:port`` off port 22."""
    return f"[{host}]:{port}" if port and port != DEFAULT_PORT else host


def entry_line(host: str, port: int | None, key: asyncssh.SSHKey) -> str:
    """The line that records ``key`` for ``host``: plain for an ordinary name, hashed
    (OpenSSH's ``|1|`` form) for a name a plain line would read as more than one."""
    pattern = host_pattern(host, port)
    if not _PLAIN_NAME.match(host):
        salt = secrets.token_bytes(20)
        digest = hmac.new(salt, pattern.encode(), hashlib.sha1).digest()
        pattern = f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()}"
    algorithm, data = key.export_public_key("openssh").decode().split()[:2]
    return f"{pattern} {algorithm} {data}"


@dataclass(frozen=True)
class _Line:
    number: int
    entries: asyncssh.SSHKnownHosts


@dataclass(frozen=True)
class _File:
    path: str
    lines: tuple[_Line, ...]
    text: str  # the lines asyncssh can read, for the combined match


_PARSED: dict[str, tuple[tuple[int, int], _File]] = {}


def _parse(path: str, text: str) -> _File:
    lines: list[_Line] = []
    good: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        try:
            entries = asyncssh.import_known_hosts(stripped)
        except (ValueError, TypeError) as exc:
            # As OpenSSH does: a line it cannot read is skipped, the rest still count.
            logger.warning("Skipping line %d of %s: %s", number, path, exc)
            continue
        lines.append(_Line(number, entries))
        good.append(stripped)
    return _File(path, tuple(lines), "\n".join(good))


def _read(path: str) -> _File:
    """The readable lines of ``path``; a missing or unreadable file has none."""
    try:
        stat = os.stat(path)
        signature = (stat.st_mtime_ns, stat.st_size)
        cached = _PARSED.get(path)
        if cached and cached[0] == signature:
            return cached[1]
        with open(path, encoding="utf-8", errors="replace") as handle:
            parsed = _parse(path, handle.read())
    except FileNotFoundError:
        return _File(path, (), "")
    except OSError as exc:
        logger.warning("Cannot read known hosts file %s: %s", path, exc)
        return _File(path, (), "")
    _PARSED[path] = (signature, parsed)
    return parsed


@dataclass
class HostKeys:
    """One connection's host key check.

    ``files`` are the trusted files that are never written; ``own`` is sshler's file,
    read as trusted too and where a new host is recorded, or ``None`` for a box whose
    ``known_hosts`` names one file, which is then the only one and is strict."""

    files: Sequence[str]
    own: Path | None
    refusal: str | None = None
    # Whether asyncssh asked for this host's keys: it has not when the connection was
    # refused earlier, on a jump host.
    consulted: bool = False
    _known: list[asyncssh.SSHKey] = field(default_factory=list)

    def _sources(self) -> list[str]:
        sources = list(self.files)
        if self.own is not None:
            sources.append(str(self.own))
        return sources

    def __call__(self, host: str, addr: str, port: int | None) -> tuple[Sequence[object], ...]:
        """asyncssh's ``known_hosts`` callable: the trusted host keys, CA keys and
        revoked keys for ``host``, matched as asyncssh matches a list of files."""
        self.consulted = True
        combined = asyncssh.SSHKnownHosts()
        for source in self._sources():
            text = _read(source).text
            if text:
                combined.load(text)
        host_keys, ca_keys, revoked, x509_certs, revoked_certs, _, _ = combined.match(
            host, addr, port
        )
        self._known = list(host_keys)
        # X.509 subject patterns are left out: asyncssh would rebuild them from text.
        return (host_keys, ca_keys, revoked, x509_certs, revoked_certs, [], [])

    def validate(self, host: str, addr: str, port: int, key: asyncssh.SSHKey) -> bool:
        """Whether ``key``, which no trusted key is, may be used for ``host``: yes and
        recorded when the host has no trusted key, no when it has another."""
        if self._known:
            self.refusal = self._changed_text(host, addr, port, key)
            return False
        if self.own is None:
            only = self.files[0] if self.files else "the box's known_hosts file"
            self.refusal = (
                f"The host key of {host_pattern(host, port)} is not in {only}, the one "
                f"file this box trusts; add the host's key there to connect."
            )
            return False
        return self._record(host, addr, port, key)

    def _changed_text(self, host: str, addr: str, port: int, key: asyncssh.SSHKey) -> str:
        pattern = host_pattern(host, port)
        where, fix = "a known hosts file", "remove the host's old line, then connect again"
        for source in self._sources():
            line = _line_of(_read(source), self._known, host, addr, port)
            if line is not None:
                where = f"{source} line {line}"
                if self.own is not None and source == str(self.own):
                    fix = f"remove line {line} of {source}, then connect again"
                else:
                    fix = f"run `ssh-keygen -f {source} -R '{pattern}'`, then connect again"
                break
        return (
            f"The host key of {pattern} changed: it presented {key.get_fingerprint()}, "
            f"which is not the key in {where}, so sshler refused the connection. "
            f"If the server's key was changed on purpose, {fix}."
        )

    def _record(self, host: str, addr: str, port: int, key: asyncssh.SSHKey) -> bool:
        assert self.own is not None
        path = self.own
        try:
            with _locked(path) as (text, append):
                # Another connection may have recorded the host since the match.
                found = asyncssh.import_known_hosts(_parse(str(path), text).text).match(
                    host, addr, port if port != DEFAULT_PORT else None
                )[0]
                if key in found:
                    return True
                if found:
                    self._known = list(found)
                    self.refusal = self._changed_text(host, addr, port, key)
                    return False
                prefix = "" if not text or text.endswith("\n") else "\n"
                append(f"{prefix}{entry_line(host, port, key)}\n")
        except OSError as exc:
            self.refusal = (
                f"sshler cannot record the host key of {host_pattern(host, port)} "
                f"in {path}: {exc.strerror or exc}; it refused the connection."
            )
            return False
        logger.info(
            "Recorded the host key of %s (%s) in %s",
            host_pattern(host, port),
            key.get_fingerprint(),
            path,
        )
        return True


def _line_of(
    parsed: _File, keys: Sequence[asyncssh.SSHKey], host: str, addr: str, port: int
) -> int | None:
    """The number of the first line of ``parsed`` that gives ``host`` one of ``keys``."""
    match_port = port if port != DEFAULT_PORT else None
    for line in parsed.lines:
        if any(key in keys for key in line.entries.match(host, addr, match_port)[0]):
            return line.number
    return None


@contextmanager
def _locked(path: Path) -> Iterator[tuple[str, Callable[[str], None]]]:
    """``path``'s text and a writer that appends to it, held under an exclusive lock
    (this process's and the file's), so two first contacts record one line."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with _RECORD_LOCK:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o600)
        try:
            _lock_file(fd)
            chunks = []
            os.lseek(fd, 0, os.SEEK_SET)
            while chunk := os.read(fd, 65536):
                chunks.append(chunk)
            text = b"".join(chunks).decode("utf-8", "replace")

            def append(line: str) -> None:
                os.write(fd, line.encode("utf-8"))

            yield text, append
            _unlock_file(fd)
        finally:
            os.close(fd)  # closing releases the lock too


if sys.platform == "win32":  # pragma: no cover - exercised on Windows only
    import msvcrt

    def _lock_file(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_LOCK, 1)

    def _unlock_file(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock_file(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX)

    def _unlock_file(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class _Client(asyncssh.SSHClient):
    def __init__(self, keys: HostKeys) -> None:
        self._keys = keys

    def validate_host_public_key(
        self, host: str, addr: str, port: int, key: asyncssh.SSHKey
    ) -> bool:
        return self._keys.validate(host, addr, port, key)


def client_factory(keys: HostKeys) -> Callable[[], asyncssh.SSHClient]:
    """The client asyncssh asks about a host key none of ``keys``'s files trusts."""
    return lambda: _Client(keys)
