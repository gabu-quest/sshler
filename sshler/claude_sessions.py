"""Reader of Claude Code session transcripts, for the local box and a remote one.

Claude Code streams every conversation to
``<config-dir>/projects/<encoded-cwd>/<session-uuid>.jsonl`` as it runs. Each
``.jsonl`` file is one resumable session (``claude --resume <uuid>``). This
module reads those files to power the sshler "Claude sessions" page, where each
session can be resumed into its own browser terminal.

A transcript is never read whole (a busy one is gigabytes). It is read as two
windows: its first ``HEAD_BYTES`` (cwd, version, branch, the first typed prompt)
and its last ``TAIL_BYTES`` (Claude Code re-appends its ``custom-title``,
``ai-title`` and ``last-prompt`` lines every few turns, so the newest of each sits
near the end). A file of ``WHOLE_LIMIT`` bytes or less is read once, whole. A line
cut by a window's edge is dropped, never parsed. One parser (``_fields_of``) reads
the lines of both windows for both kinds of box; only where the bytes come from
differs:

* the local box reads them from this file system (``list_claude_sessions``,
  ``get_claude_session``), cached per ``(path, mtime, size)``;
* a remote box reads them on the box itself over SSH, with POSIX shell and GNU
  ``find`` and nothing installed (``list_remote_claude_sessions``,
  ``get_remote_claude_session``): one command lists the transcripts with their
  mtime and size, one batched command reads the windows of the files not cached,
  and one finds the repo roots of the cwds not cached. Every value that reaches
  the box's shell is a quoted word given to a fixed script, never part of its text.
"""

from __future__ import annotations

import json
import logging
import os
import posixpath
import re
import secrets
import time
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

# The two windows a transcript is read through, and the size up to which it is
# read once, whole (the two windows together: reading it whole costs no more).
HEAD_BYTES = 256 * 1024
TAIL_BYTES = 1024 * 1024
WHOLE_LIMIT = HEAD_BYTES + TAIL_BYTES
# Cap on the stored title so a pathological prompt can't bloat the payload.
_TITLE_MAX = 200

# Strict canonical UUID (Claude session ids / filenames). Used to validate
# anything that ends up in a shell command (see api/claude_sessions.py).
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

# path -> (mtime, size, info)
_CACHE: dict[str, tuple[float, int, ClaudeSessionInfo]] = {}

# cwd -> git repo root (or None). Many sessions share a cwd, so the upward
# ``.git`` walk runs once per directory rather than once per transcript.
_GIT_ROOT_CACHE: dict[str, str | None] = {}

# (box, path) -> (mtime, size, info): a remote transcript is read again only when
# its mtime or size changed. Lives for the process.
_REMOTE_CACHE: dict[tuple[str, str], tuple[float, int, ClaudeSessionInfo]] = {}

# (box, cwd) -> the repo root of cwd on that box (or None).
_REMOTE_GIT_ROOT_CACHE: dict[tuple[str, str], str | None] = {}

# The message of the one failure of a box that cannot be read.
NO_GNU_FIND = "this box has no GNU find; Claude sessions can't be read here"


@dataclass(frozen=True)
class ClaudeSessionInfo:
    id: str  # session UUID (the .jsonl filename stem)
    cwd: str  # working directory the session ran in (read from the file)
    title: str  # human-readable title (custom > ai-title > last-prompt > first prompt)
    last_prompt: str | None  # most recent user prompt, if recorded
    last_active: float  # epoch seconds (file mtime)
    git_branch: str | None
    version: str | None
    size_bytes: int
    project_dir: str  # encoded directory name under projects/
    repo_root: str | None  # git repo root containing cwd (for /resume-style grouping)


class ClaudeBoxUnreadableError(Exception):
    """The box lacks the tools the reader needs (POSIX shell and GNU ``find``)."""


def is_valid_session_id(session_id: str) -> bool:
    """True iff *session_id* is a canonical UUID (safe to interpolate)."""
    return bool(_UUID_RE.fullmatch(session_id))


# --- the one parser ----------------------------------------------------------


def _loads(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return None
    return obj if isinstance(obj, dict) else None


def _user_text(obj: dict) -> str | None:
    """Extract plain text from a ``user`` line's ``message.content``.

    Content may be a string or a list of content blocks; we join the text of
    any ``text`` blocks. Returns None if no text is present.
    """
    message = obj.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content or None
    if isinstance(content, list):
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]
        joined = " ".join(parts).strip()
        return joined or None
    return None


def _clip_title(value: str) -> str:
    value = value.strip().replace("\n", " ")
    return value[:_TITLE_MAX]


def window_lines(head: bytes, tail: bytes | None) -> Iterator[bytes]:
    """The whole lines of a transcript read as ``head`` and ``tail``, in file order.

    With ``tail`` None, ``head`` is the whole file and every line is given. Else
    ``head`` is the file's start and ``tail`` its end, apart: the head's last line,
    cut by its edge, and the tail's first, cut by its edge, are dropped (a head or
    tail with no newline at all is one cut line and gives nothing).
    """
    if tail is None:
        lines = head.split(b"\n")
        if lines and lines[-1] == b"":
            lines.pop()
        yield from lines
        return
    end = head.rfind(b"\n")
    if end != -1:
        yield from head[:end].split(b"\n")
    start = tail.find(b"\n")
    if start != -1:
        rest = tail[start + 1 :].split(b"\n")
        if rest and rest[-1] == b"":
            rest.pop()
        yield from rest


# Byte markers that make a line worth JSON-parsing for a title.
_TITLE_MARKERS = (b'"custom-title"', b'"ai-title"', b'"last-prompt"')


@dataclass(frozen=True)
class _Fields:
    cwd: str
    title: str
    last_prompt: str | None
    git_branch: str | None
    version: str | None


def _fields_of(lines: Iterable[bytes]) -> _Fields:
    """What the transcript's lines say: the first cwd, version and branch, the
    first typed prompt, and the last of each title line. Title priority mirrors
    Claude Code's ``/resume`` picker: latest ``customTitle`` (a user ``/rename``)
    → latest ``aiTitle`` → latest ``lastPrompt`` → first typed user prompt →
    "(untitled session)".

    Only lines holding a title marker (or, until found, the header metadata and
    first typed prompt) are JSON-parsed; malformed lines are skipped.
    """
    cwd: str | None = None
    version: str | None = None
    git_branch: str | None = None
    custom_title: str | None = None
    ai_title: str | None = None
    last_prompt: str | None = None
    first_prompt: str | None = None

    for raw in lines:
        need_meta = cwd is None or version is None or git_branch is None or first_prompt is None
        if not (need_meta or any(marker in raw for marker in _TITLE_MARKERS)):
            continue
        obj = _loads(raw.decode("utf-8", errors="ignore"))
        if obj is None:
            continue
        if cwd is None and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if version is None and isinstance(obj.get("version"), str):
            version = obj["version"]
        if git_branch is None and isinstance(obj.get("gitBranch"), str):
            git_branch = obj["gitBranch"]
        obj_type = obj.get("type")
        if obj_type == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"]
        elif obj_type == "ai-title" and isinstance(obj.get("aiTitle"), str):
            ai_title = obj["aiTitle"]
        elif obj_type == "last-prompt" and isinstance(obj.get("lastPrompt"), str):
            last_prompt = obj["lastPrompt"]
        elif first_prompt is None and obj_type == "user" and obj.get("promptSource") == "typed":
            first_prompt = _user_text(obj)

    display = custom_title or ai_title or last_prompt or first_prompt or "(untitled session)"
    return _Fields(
        cwd=cwd or "",
        title=_clip_title(display),
        last_prompt=_clip_title(last_prompt) if last_prompt else None,
        git_branch=git_branch,
        version=version,
    )


def _info(
    fields: _Fields,
    *,
    session_id: str,
    project_dir: str,
    mtime: float,
    size: int,
    repo_root: str | None,
) -> ClaudeSessionInfo:
    return ClaudeSessionInfo(
        id=session_id,
        cwd=fields.cwd,
        title=fields.title,
        last_prompt=fields.last_prompt,
        last_active=mtime,
        git_branch=fields.git_branch,
        version=fields.version,
        size_bytes=size,
        project_dir=project_dir,
        repo_root=repo_root,
    )


# --- the local box -----------------------------------------------------------


def _projects_dir() -> Path:
    """Resolve ``<config-dir>/projects``, honoring ``CLAUDE_CONFIG_DIR``."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    root = Path(base) if base else Path.home() / ".claude"
    return root / "projects"


def _git_root(cwd: str) -> str | None:
    """Return the git repo root containing *cwd*, or None if not in a repo.

    Walks up from *cwd* looking for a ``.git`` entry (a directory for a normal
    checkout, a file for submodules/worktrees). This mirrors how Claude Code's
    ``/resume`` groups sessions: a transcript run in ``repo/sub/dir`` is grouped
    under ``repo``, not its exact cwd. Cached per directory.
    """
    if not cwd:
        return None
    if cwd in _GIT_ROOT_CACHE:
        return _GIT_ROOT_CACHE[cwd]
    root: str | None = None
    try:
        current = Path(cwd)
        for candidate in (current, *current.parents):
            if (candidate / ".git").exists():
                root = str(candidate)
                break
    except OSError:
        root = None
    _GIT_ROOT_CACHE[cwd] = root
    return root


def _read_local_windows(path: Path) -> tuple[bytes, bytes | None, float, int] | None:
    """The head and tail windows of *path* (tail None: the head is the whole file),
    with the mtime and size they were read at; None when it cannot be read."""
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            size = stat.st_size
            if size <= WHOLE_LIMIT:
                return handle.read(WHOLE_LIMIT), None, stat.st_mtime, size
            head = handle.read(HEAD_BYTES)
            handle.seek(size - TAIL_BYTES)
            tail = handle.read(TAIL_BYTES)
            return head, tail, stat.st_mtime, size
    except OSError:
        return None


def _parse_session_file(path: Path) -> ClaudeSessionInfo | None:
    """Parse one local transcript through its windows, or None if unreadable."""
    read = _read_local_windows(path)
    if read is None:
        return None
    head, tail, mtime, size = read
    fields = _fields_of(window_lines(head, tail))
    return _info(
        fields,
        session_id=path.stem,
        project_dir=path.parent.name,
        mtime=mtime,
        size=size,
        repo_root=_git_root(fields.cwd),
    )


def _within(path: Path, resolved_base: Path) -> bool:
    """True iff *path* resolves to a location inside *resolved_base*.

    ``Path.glob`` follows symlinks, so a symlink planted under projects/ could
    otherwise point the scanner at arbitrary ``.jsonl`` files elsewhere on disk.
    """
    try:
        return path.resolve().is_relative_to(resolved_base)
    except OSError:
        return False


def _parse_cached(path: Path) -> ClaudeSessionInfo | None:
    """Parse *path*, reusing the cache when mtime and size are unchanged."""
    try:
        stat = path.stat()
    except OSError:
        return None
    key = str(path)
    cached = _CACHE.get(key)
    if cached is not None and cached[0] == stat.st_mtime and cached[1] == stat.st_size:
        return cached[2]
    info = _parse_session_file(path)
    if info is None:
        return None
    _CACHE[key] = (info.last_active, info.size_bytes, info)
    return info


def list_claude_sessions(
    limit: int = 100, since_days: float | None = None
) -> list[ClaudeSessionInfo]:
    """Return the local box's sessions across all projects, most-recently-active
    first. *limit* caps the result count; *since_days* drops sessions whose
    transcript hasn't been touched within that many days. Both are applied to the
    listing, so only the transcripts shown are read.
    """
    base = _projects_dir()
    if not base.is_dir():
        return []
    resolved_base = base.resolve()
    cutoff = time.time() - since_days * 86400 if since_days else None

    listed: list[tuple[float, Path]] = []
    for path in base.glob("*/*.jsonl"):
        if not _within(path, resolved_base):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if cutoff is not None and mtime < cutoff:
            continue
        listed.append((mtime, path))
    listed.sort(key=lambda item: item[0], reverse=True)

    infos: list[ClaudeSessionInfo] = []
    for _, path in listed[: max(0, limit)]:
        info = _parse_cached(path)
        if info is not None:
            infos.append(info)
    infos.sort(key=lambda item: item.last_active, reverse=True)
    return infos


def get_claude_session(session_id: str) -> ClaudeSessionInfo | None:
    """Look up a single local session by UUID, or None if not found / invalid id."""
    if not is_valid_session_id(session_id):
        return None
    base = _projects_dir()
    if not base.is_dir():
        return None
    resolved_base = base.resolve()
    for path in base.glob(f"*/{session_id}.jsonl"):
        if not _within(path, resolved_base):
            continue
        info = _parse_cached(path)
        if info is not None:
            return info
    return None


# --- a remote box ------------------------------------------------------------


class _Ran(Protocol):
    @property
    def status(self) -> int | None: ...

    @property
    def output(self) -> str: ...


class CommandRunner(Protocol):
    """What the reader needs of a box's runner (``api.box_runner.BoxRunner``)."""

    async def run(
        self,
        words: Sequence[str],
        *,
        folder: str | None,
        timeout: float,
        program: str | None = None,
    ) -> _Ran: ...


# Limits of the remote commands: the listing, and one batch of windows.
LIST_TIMEOUT = 30.0
READ_TIMEOUT = 120.0
# Files read per batched command: bounds the size of one command line and of
# one answer (each file is at most WHOLE_LIMIT bytes).
READ_BATCH = 100
# The status the listing script exits with when the box has no GNU find.
_NO_GNU_FIND_STATUS = 3

# Lists ``<config-dir>/projects/*/*.jsonl`` (only top-level session files; a
# symlink is neither followed nor listed). $1 is the frame mark, $2 the name
# pattern, $3 find's -printf format (built from the mark). Records end in NUL:
# first the projects folder, then one per transcript. Exits 3 without GNU find.
REMOTE_LIST_SCRIPT = r"""mark=$1
command -v find >/dev/null 2>&1 || exit 3
find / -maxdepth 0 -printf '' >/dev/null 2>&1 || exit 3
base=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects
printf '%s\tB\t%s\0' "$mark" "$base"
[ -d "$base" ] || exit 0
find "$base" -mindepth 2 -maxdepth 2 -type f -name "$2" -printf "$3" 2>/dev/null
exit 0
"""

# Reads the windows of each file given after the first three arguments (the frame
# mark, the head size, the tail size). Each file argument is ``w:<path>`` (read
# whole) or ``p:<path>`` (head and tail). Each window is preceded by a frame line,
# a newline then ``<mark> <index> <w|h|t>``; the mark is a random word made for
# this command, so no file's bytes can hold it.
REMOTE_READ_SCRIPT = r"""mark=$1; head=$2; tail=$3; shift 3
i=0
for f do
    case $f in
        w:*)
            printf '\n%s %s w\n' "$mark" "$i"
            cat -- "${f#w:}" 2>/dev/null ;;
        p:*)
            printf '\n%s %s h\n' "$mark" "$i"
            dd if="${f#p:}" bs="$head" count=1 2>/dev/null
            printf '\n%s %s t\n' "$mark" "$i"
            tail -c "$tail" -- "${f#p:}" 2>/dev/null ;;
    esac
    i=$((i + 1))
done
printf '\n%s end\n' "$mark"
"""

# The repo root of each absolute folder given after the mark: the nearest folder,
# itself or above, holding ``.git``. One NUL-ended record per folder that has one.
REMOTE_GIT_ROOT_SCRIPT = r"""mark=$1; shift
i=0
for c do
    d=$c
    while :; do
        if [ -e "$d/.git" ]; then
            printf '%s\t%s\t%s\0' "$mark" "$i" "$d"
            break
        fi
        [ "$d" = / ] && break
        d=${d%/*}
        [ -n "$d" ] || d=/
    done
    i=$((i + 1))
done
"""


@dataclass(frozen=True)
class _Listed:
    path: str  # absolute path on the box
    project_dir: str
    session_id: str
    mtime: float
    size: int


def _mark() -> str:
    return secrets.token_hex(16)


def _records(output: str, mark: str) -> Iterator[list[str]]:
    """The NUL-ended records of *output* that carry *mark*, each split on tabs after
    the mark. Anything else the box printed (a login banner, an error line) is
    skipped: a record is read only from its mark on."""
    for chunk in output.split("\0"):
        at = chunk.find(mark + "\t")
        if at == -1:
            continue
        yield chunk[at + len(mark) + 1 :].split("\t")


def parse_listing(output: str, mark: str) -> list[_Listed]:
    """The transcripts of a listing made by ``REMOTE_LIST_SCRIPT``."""
    base: str | None = None
    listed: list[_Listed] = []
    for fields in _records(output, mark):
        if fields[0] == "B" and len(fields) >= 2 and base is None:
            base = "\t".join(fields[1:])
            continue
        if fields[0] != "F" or len(fields) < 4 or base is None:
            continue
        relative = "\t".join(fields[3:])
        project_dir, slash, name = relative.partition("/")
        if not slash or "/" in name or not name.endswith(".jsonl") or not project_dir:
            continue
        try:
            mtime = float(fields[1])
            size = int(fields[2])
        except ValueError:
            continue
        listed.append(
            _Listed(
                path=f"{base}/{relative}",
                project_dir=project_dir,
                session_id=name[: -len(".jsonl")],
                mtime=mtime,
                size=size,
            )
        )
    return listed


def parse_windows(output: str, mark: str, count: int) -> list[tuple[bytes, bytes | None] | None]:
    """The windows of each of *count* files from the output of ``REMOTE_READ_SCRIPT``
    (None for a file with no frame in it)."""
    found: list[dict[str, bytes]] = [{} for _ in range(count)]
    pieces = output.split(f"\n{mark} ")
    for piece in pieces[1:]:
        header, _, content = piece.partition("\n")
        words = header.split(" ")
        if len(words) != 2 or words[1] not in ("w", "h", "t"):
            continue
        try:
            index = int(words[0])
        except ValueError:
            continue
        if 0 <= index < count:
            found[index][words[1]] = content.encode("utf-8")
    windows: list[tuple[bytes, bytes | None] | None] = []
    for frames in found:
        if "w" in frames:
            windows.append((frames["w"], None))
        elif "h" in frames and "t" in frames:
            windows.append((frames["h"], frames["t"]))
        else:
            windows.append(None)
    return windows


async def _remote_listing(runner: CommandRunner, pattern: str) -> list[_Listed]:
    mark = _mark()
    ran = await runner.run(
        ["sh", "-c", REMOTE_LIST_SCRIPT, "sh", mark, pattern, f"{mark}\\tF\\t%T@\\t%s\\t%P\\0"],
        folder=None,
        timeout=LIST_TIMEOUT,
        program="sh",
    )
    if ran.status == _NO_GNU_FIND_STATUS:
        raise ClaudeBoxUnreadableError(NO_GNU_FIND)
    return parse_listing(ran.output, mark)


async def _read_remote_windows(
    runner: CommandRunner, files: Sequence[_Listed]
) -> list[tuple[bytes, bytes | None] | None]:
    windows: list[tuple[bytes, bytes | None] | None] = []
    for start in range(0, len(files), READ_BATCH):
        batch = files[start : start + READ_BATCH]
        mark = _mark()
        words = ["sh", "-c", REMOTE_READ_SCRIPT, "sh", mark, str(HEAD_BYTES), str(TAIL_BYTES)]
        words += [f"{'w' if item.size <= WHOLE_LIMIT else 'p'}:{item.path}" for item in batch]
        ran = await runner.run(words, folder=None, timeout=READ_TIMEOUT, program="sh")
        windows += parse_windows(ran.output, mark, len(batch))
    return windows


async def _remote_git_roots(runner: CommandRunner, box: str, cwds: Iterable[str]) -> None:
    """Find the repo root of each cwd not yet cached for *box*, in one command."""
    asked = sorted({cwd for cwd in cwds if (box, cwd) not in _REMOTE_GIT_ROOT_CACHE})
    if not asked:
        return
    absolute = [cwd for cwd in asked if cwd.startswith("/")]
    roots: dict[str, str] = {}
    if absolute:
        mark = _mark()
        normal = [posixpath.normpath(cwd) for cwd in absolute]
        ran = await runner.run(
            ["sh", "-c", REMOTE_GIT_ROOT_SCRIPT, "sh", mark, *normal],
            folder=None,
            timeout=LIST_TIMEOUT,
            program="sh",
        )
        for fields in _records(ran.output, mark):
            if len(fields) < 2:
                continue
            try:
                index = int(fields[0])
            except ValueError:
                continue
            if 0 <= index < len(absolute):
                roots[absolute[index]] = "\t".join(fields[1:])
    for cwd in asked:
        _REMOTE_GIT_ROOT_CACHE[(box, cwd)] = roots.get(cwd)


async def _remote_infos(
    runner: CommandRunner, box: str, listed: Sequence[_Listed]
) -> list[ClaudeSessionInfo]:
    """The sessions of *listed*, read through the cache: only the files whose mtime
    or size changed are read, in batched commands."""
    fresh: list[_Listed] = []
    for item in listed:
        cached = _REMOTE_CACHE.get((box, item.path))
        if cached is None or cached[0] != item.mtime or cached[1] != item.size:
            fresh.append(item)
    if fresh:
        windows = await _read_remote_windows(runner, fresh)
        parsed: list[tuple[_Listed, _Fields]] = []
        for item, window in zip(fresh, windows, strict=True):
            if window is not None:
                parsed.append((item, _fields_of(window_lines(*window))))
        await _remote_git_roots(runner, box, (fields.cwd for _, fields in parsed if fields.cwd))
        for item, fields in parsed:
            info = _info(
                fields,
                session_id=item.session_id,
                project_dir=item.project_dir,
                mtime=item.mtime,
                size=item.size,
                repo_root=_REMOTE_GIT_ROOT_CACHE.get((box, fields.cwd)) if fields.cwd else None,
            )
            _REMOTE_CACHE[(box, item.path)] = (item.mtime, item.size, info)
    infos: list[ClaudeSessionInfo] = []
    for item in listed:
        cached = _REMOTE_CACHE.get((box, item.path))
        if cached is not None and cached[0] == item.mtime and cached[1] == item.size:
            infos.append(cached[2])
    return infos


async def list_remote_claude_sessions(
    runner: CommandRunner, box: str, limit: int = 100, since_days: float | None = None
) -> list[ClaudeSessionInfo]:
    """The sessions of the remote *box*, most recently active first, read on the box
    through *runner*. *since_days* and *limit* are applied to the listing, so only
    the transcripts shown are read. Raises ``ClaudeBoxUnreadableError`` when the box has
    no GNU find."""
    listed = await _remote_listing(runner, "*.jsonl")
    if since_days:
        cutoff = time.time() - since_days * 86400
        listed = [item for item in listed if item.mtime >= cutoff]
    listed.sort(key=lambda item: item.mtime, reverse=True)
    return await _remote_infos(runner, box, listed[: max(0, limit)])


async def get_remote_claude_session(
    runner: CommandRunner, box: str, session_id: str
) -> ClaudeSessionInfo | None:
    """The session *session_id* on the remote *box*, or None (not found, or not a
    UUID: then nothing is run)."""
    if not is_valid_session_id(session_id):
        return None
    listed = await _remote_listing(runner, f"{session_id}.jsonl")
    infos = await _remote_infos(runner, box, listed[:1])
    return infos[0] if infos else None
