"""The one contract of the session readers (Claude Code, Codex, agy).

Each tool is one reader (``Reader``) with the same two entry points, ``list`` (the
sessions of a box, most recently active first) and ``find`` (one session id on a box),
feeding the same record, ``SessionInfo``. The Sessions page cannot tell which tool a
record came from except by its ``tool``. The readers live beside this module:
``claude_sessions``, ``codex_sessions`` and ``agy_sessions``; ``READERS`` names them.

A box is given to a reader as a ``SessionBox``: the local box has no runner (the
reader reads this file system), a remote box has the ``BoxRunner`` of the request and,
for a reader that copies a file off the box (agy), a ``FileFetcher`` over SFTP.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

# Strict canonical UUID (every tool's session id). Checked before any file, SSH or
# tmux step, so an id is always safe to pass on.
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# Cap on a stored title so a pathological prompt can't bloat the payload.
TITLE_MAX = 200
UNTITLED = "(untitled session)"


@dataclass(frozen=True)
class SessionInfo:
    tool: str  # "claude", "codex" or "agy"
    id: str  # session UUID
    cwd: str  # working directory the session ran in ("" when unknown)
    title: str  # human-readable title (each reader's own priority)
    last_prompt: str | None  # most recent user prompt, if the tool records one
    last_active: float  # epoch seconds
    git_branch: str | None
    version: str | None
    size_bytes: int
    project_dir: str  # where the session's file sits under the tool's folder
    repo_root: str | None  # git repo root containing cwd (for /resume-style grouping)


class BoxUnreadableError(Exception):
    """The box lacks the tools a reader needs (POSIX shell, GNU ``find``, ...)."""


class BoxReadError(Exception):
    """A command of a reader failed on the box, or its answer was cut short."""


def is_valid_session_id(session_id: str) -> bool:
    """True iff *session_id* is a canonical UUID (safe to interpolate)."""
    return bool(_UUID_RE.fullmatch(session_id))


def clip_title(value: str) -> str:
    value = value.strip().replace("\n", " ")
    return value[:TITLE_MAX]


# --- a box, as a reader sees it -----------------------------------------------


class _Ran(Protocol):
    @property
    def status(self) -> int | None: ...

    @property
    def output(self) -> str: ...


class CommandRunner(Protocol):
    """What a reader needs of a box's runner (``api.box_runner.BoxRunner``)."""

    async def run(
        self,
        words: Sequence[str],
        *,
        folder: str | None,
        timeout: float,
        program: str | None = None,
    ) -> _Ran: ...


class FileFetcher(Protocol):
    """Copies files off a remote box (over SFTP)."""

    async def fetch(self, files: Sequence[tuple[str, Path]]) -> None:
        """Copy each remote absolute path to its local path; raises ``BoxReadError``."""
        ...


@dataclass(frozen=True)
class SessionBox:
    name: str
    runner: CommandRunner | None = None  # None: the local box
    fetcher: FileFetcher | None = None


class Reader(Protocol):
    tool: str
    label: str  # the tool's name in a message

    async def list(
        self, box: SessionBox, limit: int, since_days: float | None
    ) -> list[SessionInfo]: ...

    async def find(self, box: SessionBox, session_id: str) -> SessionInfo | None: ...


# --- framed answers of a remote box -------------------------------------------


def mark() -> str:
    """A random word for one command's frames: no file's bytes can hold it."""
    return secrets.token_hex(16)


def records(output: str, frame_mark: str) -> Iterator[list[str]]:
    """The NUL-ended records of *output* that carry *frame_mark*, each split on tabs
    after the mark. Anything else the box printed (a login banner, an error line) is
    skipped: a record is read only from its mark on."""
    for chunk in output.split("\0"):
        at = chunk.find(frame_mark + "\t")
        if at == -1:
            continue
        yield chunk[at + len(frame_mark) + 1 :].split("\t")


def within(path: Path, resolved_base: Path) -> bool:
    """True iff *path* resolves to a location inside *resolved_base*.

    ``Path.glob`` follows symlinks, so a symlink planted under a tool's folder could
    otherwise point a reader at arbitrary files elsewhere on disk.
    """
    try:
        return path.resolve().is_relative_to(resolved_base)
    except OSError:
        return False


# --- the GNU find probe of a remote box ----------------------------------------

# The status a listing script exits with when the box has no GNU find.
NO_GNU_FIND_STATUS = 3

# The first lines of every reader's listing script: exit ``NO_GNU_FIND_STATUS``
# unless the box has a ``find`` that takes ``-printf`` (GNU find; busybox's lacks it).
GNU_FIND_PROBE = r"""command -v find >/dev/null 2>&1 || exit 3
find / -maxdepth 0 -printf '' >/dev/null 2>&1 || exit 3
"""


def check_listed(ran: _Ran, *, unreadable: str, failed: str) -> None:
    """Raise for a listing script's status: ``BoxUnreadableError(unreadable)`` when
    the probe found no GNU find, ``BoxReadError(failed)`` for any other failure."""
    if ran.status == NO_GNU_FIND_STATUS:
        raise BoxUnreadableError(unreadable)
    if ran.status != 0:
        raise BoxReadError(failed)
