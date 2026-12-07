"""Reader of agy (Antigravity CLI) conversations, for the local box and a remote one
(``agent_sessions``).

agy keeps a summary of every conversation in the SQLite database
``~/.gemini/antigravity-cli/conversation_summaries.db``, table
``conversation_summaries`` (``agy --conversation <id>``). It is a WAL database: a row
can be committed to the ``-wal`` file and not yet to the main file, and opening it
read-only in place fails ("attempt to write a readonly database"), while
``immutable=1`` would not see the WAL. So the database and its ``-wal`` are copied
into a temp folder, the copy is read with Python's ``sqlite3`` (its first connection
rebuilds the WAL index, so the ``-shm`` is not needed), and the copy is deleted. The
user's files are only read. The per-conversation databases are left alone.

* The local box copies the files from this file system.
* A remote box (POSIX shell and GNU ``find``): one command gives the folder and the
  mtime and size of the database and its ``-wal``; when they changed, both are copied
  over SFTP (``agent_sessions.FileFetcher``) and read here. Repo roots come from
  ``claude_sessions.remote_git_roots``.

Cached per ``(box, mtime, size)`` of the database and of its WAL. A box without the
database lists nothing. Title: ``title``, else ``preview``, else "(untitled
session)". cwd: the first ``workspace_uris`` entry decoded as a path (``file://``,
percent-escapes, a Windows drive ``file:///C:/x`` as ``C:/x``); an entry that is not
a local file URI, or a list that is empty or not JSON, gives no cwd. Last active:
``last_modified_time``. A conversation with a ``parent_conversation_id`` was started
by agy for another one (a research agent), not by the user, so it is not listed.
"""

from __future__ import annotations

import asyncio
import json
import re
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .agent_sessions import (
    GNU_FIND_PROBE,
    UNTITLED,
    BoxReadError,
    CommandRunner,
    SessionBox,
    SessionInfo,
    check_listed,
    clip_title,
    is_valid_session_id,
    mark,
    records,
)
from .claude_sessions import git_root, remote_git_roots, remote_repo_root

DB_NAME = "conversation_summaries.db"
WAL_NAME = DB_NAME + "-wal"
NO_GNU_FIND = "this box has no GNU find; agy sessions can't be read here"
LIST_TIMEOUT = 30.0

_QUERY = (
    "SELECT conversation_id, title, preview, last_modified_time, workspace_uris "
    "FROM conversation_summaries"
)
# A conversation agy started for another (a research agent) names its parent here.
_PARENT_COLUMN = "parent_conversation_id"


@dataclass(frozen=True)
class _Row:
    id: str
    title: str
    cwd: str
    last_active: float


# The stamp of what was read: (db mtime, db size, wal mtime, wal size) (the WAL's
# None when there is none).
_Stamp = tuple[float, int, float | None, int | None]

# box -> (stamp, rows)
_CACHE: dict[str, tuple[_Stamp, list[_Row]]] = {}


def clear_caches() -> None:
    _CACHE.clear()


# --- the one parser ----------------------------------------------------------

_DRIVE_RE = re.compile(r"^/?([A-Za-z]:)(/.*)?$")
_STAMP_RE = re.compile(r"^(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d)(?:\.(\d+))?\s*(Z|[+-]\d\d:?\d\d)?$")


def uri_path(uri: object) -> str:
    """The local path of a ``file://`` URI, or "" for anything else."""
    if not isinstance(uri, str):
        return ""
    try:
        parts = urlsplit(uri)
    except ValueError:
        return ""
    if parts.scheme.lower() != "file":
        return ""
    netloc = unquote(parts.netloc)
    path = unquote(parts.path)
    if re.fullmatch(r"[A-Za-z]:", netloc):  # file://C:/x
        path, netloc = netloc + path, ""
    if netloc not in ("", "localhost") or "\0" in path:
        return ""
    drive = _DRIVE_RE.match(path)
    if drive is not None:
        return drive.group(1) + (drive.group(2) or "/")
    return path if path.startswith("/") else ""


def workspace_cwd(raw: object) -> str:
    """The cwd of a ``workspace_uris`` value: its first entry as a path."""
    if not isinstance(raw, str):
        return ""
    try:
        uris = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(uris, list) or not uris:
        return ""
    return uri_path(uris[0])


def stamp_seconds(raw: object) -> float:
    """Epoch seconds of a ``last_modified_time`` (``2026-12-06 12:43:06.349409168+00:00``,
    no zone meaning UTC; a number is taken as seconds); 0 when unreadable."""
    if isinstance(raw, int | float):
        return float(raw)
    if not isinstance(raw, str):
        return 0.0
    found = _STAMP_RE.match(raw.strip())
    if found is None:
        return 0.0
    day, clock, fraction, zone = found.groups()
    text = f"{day}T{clock}.{(fraction or '0')[:6].ljust(6, '0')}"
    if zone and zone != "Z":
        text += zone if ":" in zone else f"{zone[:3]}:{zone[3:]}"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return when.timestamp()


def read_rows(db: Path) -> list[_Row]:
    """The conversations of the database *db* (a private copy: it may be written to,
    as sqlite does when it replays a WAL). Raises ``sqlite3.Error``."""
    connection = sqlite3.connect(db)
    try:
        info = connection.execute("PRAGMA table_info(conversation_summaries)")
        columns = {row[1] for row in info}
        query = _QUERY
        if _PARENT_COLUMN in columns:
            query += f" WHERE coalesce({_PARENT_COLUMN}, '') = ''"
        fetched = connection.execute(query).fetchall()
    finally:
        connection.close()
    rows: list[_Row] = []
    for conversation_id, title, preview, modified, uris in fetched:
        if not isinstance(conversation_id, str) or not is_valid_session_id(conversation_id):
            continue
        shown = next(
            (text for text in (title, preview) if isinstance(text, str) and text.strip()),
            UNTITLED,
        )
        rows.append(
            _Row(
                id=conversation_id.lower(),
                title=clip_title(shown),
                cwd=workspace_cwd(uris),
                last_active=stamp_seconds(modified),
            )
        )
    rows.sort(key=lambda row: row.last_active, reverse=True)
    return rows


def _read_db(db: Path, box: str) -> list[_Row]:
    try:
        return read_rows(db)
    except sqlite3.Error as exc:
        raise BoxReadError(f"could not read the agy sessions on {box}: {exc}") from exc


def _select(rows: list[_Row], limit: int, since_days: float | None) -> list[_Row]:
    if since_days:
        cutoff = time.time() - since_days * 86400
        rows = [row for row in rows if row.last_active >= cutoff]
    return rows[: max(0, limit)]


def _info(row: _Row, repo_root: str | None) -> SessionInfo:
    return SessionInfo(
        tool="agy",
        id=row.id,
        cwd=row.cwd,
        title=row.title,
        last_prompt=None,
        last_active=row.last_active,
        git_branch=None,
        version=None,
        size_bytes=0,
        project_dir="",
        repo_root=repo_root,
    )


# --- the local box -----------------------------------------------------------


def _agy_dir() -> Path:
    return Path.home() / ".gemini" / "antigravity-cli"


def _local_stamp(folder: Path) -> _Stamp | None:
    try:
        db = (folder / DB_NAME).stat()
    except OSError:
        return None
    try:
        wal = (folder / WAL_NAME).stat()
        return db.st_mtime, db.st_size, wal.st_mtime, wal.st_size
    except OSError:
        return db.st_mtime, db.st_size, None, None


def _local_rows() -> list[_Row]:
    folder = _agy_dir()
    stamp = _local_stamp(folder)
    if stamp is None:
        return []
    cached = _CACHE.get("local")
    if cached is not None and cached[0] == stamp:
        return cached[1]

    with tempfile.TemporaryDirectory(prefix="sshler-agy-") as temp:
        copy = Path(temp)
        try:
            shutil.copyfile(folder / DB_NAME, copy / DB_NAME)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise BoxReadError(f"could not copy the agy database: {exc}") from exc
        try:
            shutil.copyfile(folder / WAL_NAME, copy / WAL_NAME)
        except FileNotFoundError:
            pass  # checkpointed since the stamp: the main file holds every row
        except OSError as exc:
            raise BoxReadError(f"could not copy the agy WAL: {exc}") from exc
        rows = _read_db(copy / DB_NAME, "local")
    _CACHE["local"] = (stamp, rows)
    return rows


def _local_root(cwd: str) -> str | None:
    """The repo root of a local cwd; a path this box cannot hold (a Windows drive on
    a POSIX box) has none, and is never walked from the server's own folder."""
    return git_root(cwd) if cwd and Path(cwd).is_absolute() else None


def list_agy_sessions(limit: int = 100, since_days: float | None = None) -> list[SessionInfo]:
    """The local box's agy conversations, most recently active first."""
    return [_info(row, _local_root(row.cwd)) for row in _select(_local_rows(), limit, since_days)]


def _row_of(rows: Sequence[_Row], session_id: str) -> _Row | None:
    """The row of *session_id* (any letter case) among *rows*, or None."""
    wanted = session_id.lower()
    return next((row for row in rows if row.id == wanted), None)


def get_agy_session(session_id: str) -> SessionInfo | None:
    if not is_valid_session_id(session_id):
        return None
    row = _row_of(_local_rows(), session_id)
    return None if row is None else _info(row, _local_root(row.cwd))


# --- a remote box ------------------------------------------------------------

# Gives the agy folder and the mtime and size of its database and WAL. $1 is the frame
# mark, $2 find's -printf format. Exits 3 without GNU find.
REMOTE_STAT_SCRIPT = (
    "mark=$1\n"
    + GNU_FIND_PROBE
    + r"""dir=$HOME/.gemini/antigravity-cli
printf '%s\tB\t%s\0' "$mark" "$dir"
[ -d "$dir" ] || exit 0
find "$dir/" -mindepth 1 -maxdepth 1 -type f \
    \( -name conversation_summaries.db -o -name conversation_summaries.db-wal \) \
    -printf "$2" 2>/dev/null
exit 0
"""
)


def parse_stat(output: str, frame_mark: str) -> tuple[str, _Stamp] | None:
    """The folder and stamp of a ``REMOTE_STAT_SCRIPT`` answer; None without a
    database."""
    folder: str | None = None
    found: dict[str, tuple[float, int]] = {}
    for fields in records(output, frame_mark):
        if fields[0] == "B" and len(fields) >= 2 and folder is None:
            folder = "\t".join(fields[1:])
        elif fields[0] == "F" and len(fields) == 4 and fields[3] in (DB_NAME, WAL_NAME):
            try:
                found[fields[3]] = (float(fields[1]), int(fields[2]))
            except ValueError:
                continue
    if folder is None or DB_NAME not in found:
        return None
    db = found[DB_NAME]
    wal = found.get(WAL_NAME)
    return folder, (db[0], db[1], wal[0] if wal else None, wal[1] if wal else None)


async def _remote_rows(box: SessionBox, runner: CommandRunner) -> list[_Row]:
    frame = mark()
    ran = await runner.run(
        ["sh", "-c", REMOTE_STAT_SCRIPT, "sh", frame, f"{frame}\\tF\\t%T@\\t%s\\t%f\\0"],
        folder=None,
        timeout=LIST_TIMEOUT,
        program="sh",
    )
    check_listed(
        ran, unreadable=NO_GNU_FIND, failed=f"could not list the agy sessions on {box.name}"
    )
    found = parse_stat(ran.output, frame)
    if found is None:
        return []
    folder, stamp = found
    cached = _CACHE.get(box.name)
    if cached is not None and cached[0] == stamp:
        return cached[1]
    fetcher = box.fetcher
    if fetcher is None:
        raise BoxReadError(f"no file copy to {box.name}")
    names = [DB_NAME] if stamp[2] is None else [DB_NAME, WAL_NAME]
    with tempfile.TemporaryDirectory(prefix="sshler-agy-") as temp:
        copy = Path(temp)
        await fetcher.fetch([(f"{folder}/{name}", copy / name) for name in names])
        rows = await asyncio.to_thread(_read_db, copy / DB_NAME, box.name)
    _CACHE[box.name] = (stamp, rows)
    return rows


async def _remote_infos(
    box: SessionBox, runner: CommandRunner, rows: Sequence[_Row]
) -> list[SessionInfo]:
    await remote_git_roots(runner, box.name, [row.cwd for row in rows if row.cwd])
    return [_info(row, remote_repo_root(box.name, row.cwd)) for row in rows]


class AgyReader:
    """The agy reader of the Sessions page (``agent_sessions.Reader``)."""

    tool = "agy"
    label = "agy"

    async def list(
        self, box: SessionBox, limit: int, since_days: float | None
    ) -> list[SessionInfo]:
        if box.runner is None:
            return await asyncio.to_thread(list_agy_sessions, limit, since_days)
        rows = _select(await _remote_rows(box, box.runner), limit, since_days)
        return await _remote_infos(box, box.runner, rows)

    async def find(self, box: SessionBox, session_id: str) -> SessionInfo | None:
        if not is_valid_session_id(session_id):
            return None
        if box.runner is None:
            return await asyncio.to_thread(get_agy_session, session_id)
        row = _row_of(await _remote_rows(box, box.runner), session_id)
        infos = await _remote_infos(box, box.runner, [] if row is None else [row])
        return infos[0] if infos else None


READER = AgyReader()
