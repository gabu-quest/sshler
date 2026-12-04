"""Reader of Claude Code session transcripts, for the local box and a remote one.

Claude Code streams every conversation to
``<config-dir>/projects/<encoded-cwd>/<session-uuid>.jsonl`` as it runs. Each
``.jsonl`` file is one resumable session (``claude --resume <uuid>``). This
module reads those files to power the sshler "Claude sessions" page, where each
session can be resumed into its own browser terminal.

A transcript is never parsed whole (a busy one is gigabytes). Two things are
taken from it: its first ``HEAD_BYTES`` (cwd, version, branch, the first typed
prompt), and its newest title burst. A title line is a whole line that starts with
one of ``TITLE_PREFIXES`` (``{"type":"custom-title"``, ``{"type":"ai-title"``,
``{"type":"last-prompt"``) and is at most ``TITLE_LINE_MAX`` bytes. Claude Code
writes its title lines in bursts, a few lines apart, every few turns, and the
newest burst holds every title the session has. So the file is read backwards
from its end: from the newest title line on, title lines are collected while they
are less than ``BURST_GAP`` lines apart, and reading stops when the first burst
holding a ``custom-title`` or ``ai-title`` ends (``burst_titles``, the one rule),
keeping the newest line of each kind. No title
line is looked for further back than ``SCAN_BYTES`` from the end; without one the
title falls back to the first typed prompt. A last line not yet ended by a newline
is never read. One parser (``_fields_of``) reads the head's lines and the burst for
both kinds of box; only where the bytes come from, and where the rule runs, differs:

* the local box reads them from this file system (``list_claude_sessions``,
  ``get_claude_session``), cached per ``(path, mtime, size)``;
* a remote box reads them on the box itself over SSH, with POSIX shell, GNU
  ``find`` and GNU ``tac``, and nothing installed (``list_remote_claude_sessions``,
  ``get_remote_claude_session``): one command lists the transcripts with their
  mtime and size, one batched command sends the head and the (at most three)
  burst lines of each file not cached, the rule run on the box by ``tac`` piped to
  ``awk``, and one finds the repo roots of the cwds not cached. An answer that
  failed or was cut short is never cached. Every value that reaches the box's
  shell is a quoted word given to a fixed script, never part of its text.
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
from typing import BinaryIO, Protocol

logger = logging.getLogger(__name__)

# The head a transcript's metadata is read from; how far back from the end a title
# line is looked for at most (a safety cap: the largest measured distance from the
# end to the newest burst, mid-turn, is about 6 MB); the longest line that counts as
# a title line; and the gap in lines that ends a burst (two title lines of one burst
# are at most 3 lines apart, measured on a 1.5 GB transcript).
HEAD_BYTES = 256 * 1024
SCAN_BYTES = 64 * 1024 * 1024
TITLE_LINE_MAX = 256 * 1024
BURST_GAP = 3
# The block size of the local backwards read.
_BACK_BLOCK = 64 * 1024
# The one rule of a title line: a line starting with one of these (Claude Code writes
# every title line with its type first, without spaces), in the order of the kinds.
TITLE_PREFIXES = (b'{"type":"custom-title"', b'{"type":"ai-title"', b'{"type":"last-prompt"')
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
NO_GNU_FIND = "this box has no GNU find or tac; Claude sessions can't be read here"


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
    """The box lacks the tools the reader needs (POSIX shell, GNU ``find`` and ``tac``)."""


class ClaudeBoxReadError(Exception):
    """A command of the reader failed on the box, or its answer was cut short."""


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


def title_kind(line: bytes) -> int | None:
    """The kind (an index into ``TITLE_PREFIXES``) of a title line, or None when
    *line* is not one: it must start with a prefix and be at most ``TITLE_LINE_MAX``
    bytes. A line that only holds the text of a prefix further in does not count."""
    if len(line) > TITLE_LINE_MAX:
        return None
    for kind, prefix in enumerate(TITLE_PREFIXES):
        if line.startswith(prefix):
            return kind
    return None


def head_lines(head: bytes) -> list[bytes]:
    """The whole lines of a transcript's head: what follows its last newline (a line
    cut by the head's edge, or the file's last line, not yet ended) is dropped."""
    end = head.rfind(b"\n")
    return head[:end].split(b"\n") if end != -1 else []


def burst_titles(lines: Iterable[bytes]) -> list[bytes]:
    """The title lines of a transcript whose lines are given newest first: the newest
    of each kind (in kind order), up to the end of its newest full burst. A burst is
    title lines less than ``BURST_GAP`` lines apart; a full burst holds a
    ``last-prompt`` and a ``custom-title`` or ``ai-title``, as Claude Code writes them
    every few turns. Any other burst (a lone ``last-prompt`` at the end of a turn, a
    lone rename, a lone first AI title) is passed, its lines still the newest of their
    kinds. Stops taking lines as soon as a full burst ends, or once every kind is
    held. ``REMOTE_READ_SCRIPT`` runs the same rule in awk."""
    found: list[bytes | None] = [None] * len(TITLE_PREFIXES)
    since: int | None = None  # lines since the newest title line seen, once one is
    has_title = has_prompt = False  # what the current burst holds
    for line in lines:
        kind = title_kind(line)
        if kind is not None:
            if found[kind] is None:
                found[kind] = line
                if all(found):
                    break
            if kind == 2:
                has_prompt = True
            else:
                has_title = True
            since = 0
        elif since is not None:
            since += 1
            if since >= BURST_GAP:
                if has_title and has_prompt:
                    break
                since = None  # not a full burst: on to the next one
                has_title = has_prompt = False
    return [line for line in found if line is not None]


def scan_window(size: int) -> tuple[int, int, bool]:
    """Where a file of *size* bytes is read backwards: ``(offset, length, cut)``. The
    read covers the last ``SCAN_BYTES``; when that starts inside the file it starts
    one byte earlier and ``cut`` is true, so its first line (cut by the edge, or
    empty when the byte before is a newline) is dropped."""
    start = max(0, size - SCAN_BYTES)
    if start == 0:
        return 0, size, False
    return start - 1, size - start + 1, True


def lines_backward(handle: BinaryIO, size: int) -> Iterator[bytes]:
    """The whole lines of the last ``SCAN_BYTES`` of the file *handle* of *size*
    bytes, newest first, read in ``_BACK_BLOCK`` blocks from the end, and only as far
    as they are taken. The last piece, not ended by a newline, is never given, nor
    is a line cut by the read's start. A line longer than ``TITLE_LINE_MAX`` is given
    as an empty line as soon as that is known, without reading the rest of it."""
    offset, _, cut = scan_window(size)
    pos = size
    pending = b""  # the newest line's part read so far (its start not yet read)
    ended = False  # past the file's last newline
    long_line = False  # the pending line was already given (empty: too long)
    while pos > offset:
        step = min(_BACK_BLOCK, pos - offset)
        pos -= step
        handle.seek(pos)
        parts = (handle.read(step) + pending).split(b"\n")
        if not ended:
            if len(parts) == 1:
                pending = b""
                continue
            parts.pop()  # the last piece, not ended
            ended = True
        pending = parts[0]
        for line in reversed(parts[1:]):
            if long_line:
                long_line = False
                continue
            yield line
        if len(pending) > TITLE_LINE_MAX:
            if not long_line:
                yield b""
            long_line = True
            pending = b""
    if ended and not cut and not long_line:
        yield pending


@dataclass(frozen=True)
class _Fields:
    cwd: str
    title: str
    last_prompt: str | None
    git_branch: str | None
    version: str | None


def _fields_of(head: Iterable[bytes], titles: Iterable[bytes]) -> _Fields:
    """What the transcript says: from its *head*'s lines the first cwd, version and
    branch and the first typed prompt; from its *titles* (its newest burst) the
    title lines. Title priority mirrors Claude Code's ``/resume`` picker:
    ``customTitle`` (a user ``/rename``) → ``aiTitle`` → ``lastPrompt`` → first
    typed user prompt → "(untitled session)". Head lines are JSON-parsed only until
    the metadata and first prompt are found; malformed lines are skipped."""
    cwd: str | None = None
    version: str | None = None
    git_branch: str | None = None
    first_prompt: str | None = None
    for raw in head:
        if not (cwd is None or version is None or git_branch is None or first_prompt is None):
            break
        obj = _loads(raw.decode("utf-8", errors="ignore"))
        if obj is None:
            continue
        if cwd is None and isinstance(obj.get("cwd"), str):
            cwd = obj["cwd"]
        if version is None and isinstance(obj.get("version"), str):
            version = obj["version"]
        if git_branch is None and isinstance(obj.get("gitBranch"), str):
            git_branch = obj["gitBranch"]
        if (
            first_prompt is None
            and obj.get("type") == "user"
            and obj.get("promptSource") == "typed"
        ):
            first_prompt = _user_text(obj)

    custom_title: str | None = None
    ai_title: str | None = None
    last_prompt: str | None = None
    for raw in titles:
        if title_kind(raw) is None:
            continue
        obj = _loads(raw.decode("utf-8", errors="ignore"))
        if obj is None:
            continue
        obj_type = obj.get("type")
        if obj_type == "custom-title" and isinstance(obj.get("customTitle"), str):
            custom_title = obj["customTitle"]
        elif obj_type == "ai-title" and isinstance(obj.get("aiTitle"), str):
            ai_title = obj["aiTitle"]
        elif obj_type == "last-prompt" and isinstance(obj.get("lastPrompt"), str):
            last_prompt = obj["lastPrompt"]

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


@dataclass(frozen=True)
class _Read:
    """What is taken from one transcript: its head and its newest title burst."""

    head: bytes
    titles: list[bytes]

    def fields(self) -> _Fields:
        return _fields_of(head_lines(self.head), self.titles)


def _read_local(path: Path) -> tuple[_Read, float, int] | None:
    """The head and newest title burst of *path*, with the mtime and size they were
    read at (nothing past that size is read); None when it cannot be read."""
    try:
        with path.open("rb") as handle:
            stat = os.fstat(handle.fileno())
            size = stat.st_size
            head = handle.read(min(size, HEAD_BYTES))
            titles = burst_titles(lines_backward(handle, size))
            return _Read(head, titles), stat.st_mtime, size
    except OSError:
        return None


def _parse_session_file(path: Path) -> ClaudeSessionInfo | None:
    """Parse one local transcript through its head and title lines, or None if
    unreadable."""
    taken = _read_local(path)
    if taken is None:
        return None
    read, mtime, size = taken
    fields = read.fields()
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


def _parse_cached(path: Path, stat: os.stat_result) -> ClaudeSessionInfo | None:
    """Parse *path*, whose ``stat`` the caller took, reusing the cache when mtime and
    size are unchanged."""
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

    listed: list[tuple[os.stat_result, Path]] = []
    for path in base.glob("*/*.jsonl"):
        if not _within(path, resolved_base):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if cutoff is not None and stat.st_mtime < cutoff:
            continue
        listed.append((stat, path))
    listed.sort(key=lambda item: item[0].st_mtime, reverse=True)

    infos: list[ClaudeSessionInfo] = []
    for stat, path in listed[: max(0, limit)]:
        info = _parse_cached(path, stat)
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
        try:
            stat = path.stat()
        except OSError:
            continue
        info = _parse_cached(path, stat)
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


# Limits of the remote commands: the listing, and one batch of reads.
LIST_TIMEOUT = 30.0
READ_TIMEOUT = 120.0
# Files read per batched command: bounds the size of one command line and of one
# answer (each file sends its head and at most three title lines).
READ_BATCH = 100
# The status the listing script exits with when the box has no GNU find.
_NO_GNU_FIND_STATUS = 3

# Lists ``<config-dir>/projects/*/*.jsonl`` (only top-level session files; the
# projects folder may be a symlink, as ``"$base/"`` is followed; a symlink inside
# it is neither followed nor listed). $1 is the frame mark, $2 the name pattern, $3
# find's -printf format (built from the mark). Records end in NUL: first the
# projects folder, then one per transcript. Exits 3 without GNU find or GNU tac
# (``tac -b``, which busybox lacks, stands for it).
REMOTE_LIST_SCRIPT = r"""mark=$1
command -v find >/dev/null 2>&1 || exit 3
find / -maxdepth 0 -printf '' >/dev/null 2>&1 || exit 3
command -v tac >/dev/null 2>&1 || exit 3
tac -b </dev/null >/dev/null 2>&1 || exit 3
base=${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects
printf '%s\tB\t%s\0' "$mark" "$base"
[ -d "$base" ] || exit 0
find "$base/" -mindepth 2 -maxdepth 2 -type f -name "$2" -printf "$3" 2>/dev/null
exit 0
"""

# Sends the head and the newest title burst of each file. $1 is the frame mark, $2
# to $4 the three ``TITLE_PREFIXES`` (in their order), $5 ``TITLE_LINE_MAX``, $6
# ``SCAN_BYTES``, $7 ``BURST_GAP``; then two words per file: the head's length and
# the path. Each part is preceded by a frame line, a newline then
# ``<mark> <index> <h|s>``; the mark is a random word made for this command, so no
# file's bytes can hold it. A file that is not a readable regular file sends no
# frame. The answer ends with ``<mark> end``.
# ``burst_titles`` runs in awk, in bytes (LC_ALL=C), over the file's lines from
# ``tac`` (which reads a file backwards; it stops when awk exits). When the file does
# not end in a newline, tac joins its unended last piece to the front of the last
# complete line, so awk's first record is the two together: the piece's byte length
# (``cut``, from ``tail -n 1``) is cut off its front, leaving the complete line. awk
# stops past ``SCAN_BYTES``.
REMOTE_READ_SCRIPT = r"""mark=$1; c=$2; a=$3; l=$4; max=$5; cap=$6; gap=$7; shift 7
i=0
while [ $# -ge 2 ]; do
    if [ -f "$2" ] && [ -r "$2" ]; then
        printf '\n%s %s h\n' "$mark" "$i"
        head -c "$1" -- "$2" 2>/dev/null
        printf '\n%s %s s\n' "$mark" "$i"
        case $(tail -c 1 -- "$2" 2>/dev/null | od -An -tx1) in
            *0a*) cut=0 ;;
            *) cut=$(tail -n 1 -- "$2" 2>/dev/null | wc -c) ;;
        esac
        tac -- "$2" 2>/dev/null |
            LC_ALL=C awk -v cut="$cut" -v max="$max" -v cap="$cap" -v gap="$gap" \
                -v c="$c" -v a="$a" -v l="$l" '
                { used += length($0) + 1 }
                used > cap { exit }
                NR == 1 && cut > 0 {
                    if (length($0) <= cut) next
                    $0 = substr($0, cut + 1)
                }
                {
                    k = ""
                    if (length($0) <= max) {
                        if (index($0, c) == 1) k = "c"
                        else if (index($0, a) == 1) k = "a"
                        else if (index($0, l) == 1) k = "l"
                    }
                    if (k != "") {
                        if (k == "c" && kc == "") kc = $0
                        if (k == "a" && ka == "") ka = $0
                        if (k == "l" && kl == "") kl = $0
                        if (kc != "" && ka != "" && kl != "") exit
                        if (k == "l") bp = 1
                        else bt = 1
                        since = 0
                        seen = 1
                    } else if (seen && ++since >= gap) {
                        if (bt && bp) exit
                        seen = 0
                        bt = 0
                        bp = 0
                    }
                }
                END {
                    if (kc != "") print kc
                    if (ka != "") print ka
                    if (kl != "") print kl
                }'
    fi
    i=$((i + 1))
    shift 2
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
exit 0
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


def _read_words(item: _Listed) -> list[str]:
    """The two words ``REMOTE_READ_SCRIPT`` takes for *item*: its head's length (from
    its listed size) and its path."""
    return [str(min(item.size, HEAD_BYTES)), item.path]


def parse_reads(output: str, mark: str, listed: Sequence[_Listed]) -> list[_Read | None]:
    """What ``REMOTE_READ_SCRIPT`` sent for each of *listed*, in order: None for a file
    it could not read (no head frame, or an empty head for a file listed as not
    empty). Raises ``ClaudeBoxReadError`` when the answer has no ``end`` frame: it
    was cut short."""
    found: list[dict[str, bytes]] = [{} for _ in listed]
    pieces = output.split(f"\n{mark} ")
    ended = False
    for piece in pieces[1:]:
        header, _, content = piece.partition("\n")
        if header == "end":
            ended = True
            continue
        words = header.split(" ")
        if len(words) != 2 or words[1] not in ("h", "s"):
            continue
        try:
            index = int(words[0])
        except ValueError:
            continue
        if 0 <= index < len(listed):
            found[index][words[1]] = content.encode("utf-8")
    if not ended:
        raise ClaudeBoxReadError("the box's answer was cut short")
    reads: list[_Read | None] = []
    for item, frames in zip(listed, found, strict=True):
        head = frames.get("h")
        if head is None or "s" not in frames or (not head and item.size > 0):
            reads.append(None)
            continue
        titles = [line for line in frames["s"].split(b"\n") if title_kind(line) is not None]
        reads.append(_Read(head, titles))
    return reads


async def _remote_listing(runner: CommandRunner, box: str, pattern: str) -> list[_Listed]:
    mark = _mark()
    ran = await runner.run(
        ["sh", "-c", REMOTE_LIST_SCRIPT, "sh", mark, pattern, f"{mark}\\tF\\t%T@\\t%s\\t%P\\0"],
        folder=None,
        timeout=LIST_TIMEOUT,
        program="sh",
    )
    if ran.status == _NO_GNU_FIND_STATUS:
        raise ClaudeBoxUnreadableError(NO_GNU_FIND)
    if ran.status != 0:
        raise ClaudeBoxReadError(f"could not list the Claude sessions on {box}")
    return parse_listing(ran.output, mark)


async def _read_remote(
    runner: CommandRunner, box: str, files: Sequence[_Listed]
) -> list[_Read | None]:
    """The reads of *files*, in batched commands. A batch counts only when it exited
    0 and its answer ended; else ``ClaudeBoxReadError`` is raised and nothing of any
    batch is kept."""
    prefixes = [prefix.decode("ascii") for prefix in TITLE_PREFIXES]
    reads: list[_Read | None] = []
    for start in range(0, len(files), READ_BATCH):
        batch = files[start : start + READ_BATCH]
        mark = _mark()
        words = ["sh", "-c", REMOTE_READ_SCRIPT, "sh", mark, *prefixes]
        words += [str(TITLE_LINE_MAX), str(SCAN_BYTES), str(BURST_GAP)]
        for item in batch:
            words += _read_words(item)
        ran = await runner.run(words, folder=None, timeout=READ_TIMEOUT, program="sh")
        if ran.status != 0:
            raise ClaudeBoxReadError(f"could not read the Claude sessions on {box}")
        try:
            reads += parse_reads(ran.output, mark, batch)
        except ClaudeBoxReadError as exc:
            raise ClaudeBoxReadError(f"could not read the Claude sessions on {box}") from exc
    return reads


async def _remote_git_roots(runner: CommandRunner, box: str, cwds: Iterable[str]) -> None:
    """Find the repo root of each cwd not yet cached for *box*, in one command. A
    command that failed caches nothing and raises ``ClaudeBoxReadError``."""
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
        if ran.status != 0:
            raise ClaudeBoxReadError(f"could not find the repo roots on {box}")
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


def _remote_cached(box: str, item: _Listed) -> ClaudeSessionInfo | None:
    """The cached session of *item*, when its mtime and size are unchanged."""
    cached = _REMOTE_CACHE.get((box, item.path))
    if cached is None or cached[0] != item.mtime or cached[1] != item.size:
        return None
    return cached[2]


async def _remote_infos(
    runner: CommandRunner, box: str, listed: Sequence[_Listed]
) -> list[ClaudeSessionInfo]:
    """The sessions of *listed*, read through the cache: only the files whose mtime
    or size changed are read, in batched commands."""
    fresh = [item for item in listed if _remote_cached(box, item) is None]
    if fresh:
        reads = await _read_remote(runner, box, fresh)
        parsed = [(item, read.fields()) for item, read in zip(fresh, reads, strict=True) if read]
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
        hit = _remote_cached(box, item)
        if hit is not None:
            infos.append(hit)
    return infos


async def list_remote_claude_sessions(
    runner: CommandRunner, box: str, limit: int = 100, since_days: float | None = None
) -> list[ClaudeSessionInfo]:
    """The sessions of the remote *box*, most recently active first, read on the box
    through *runner*. *since_days* and *limit* are applied to the listing, so only
    the transcripts shown are read. Raises ``ClaudeBoxUnreadableError`` when the box has
    no GNU find, ``ClaudeBoxReadError`` when a command failed or was cut short."""
    listed = await _remote_listing(runner, box, "*.jsonl")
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
    listed = await _remote_listing(runner, box, f"{session_id}.jsonl")
    infos = await _remote_infos(runner, box, listed[:1])
    return infos[0] if infos else None
