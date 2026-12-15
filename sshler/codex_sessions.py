"""Reader of Codex sessions, for the local box and a remote one (``agent_sessions``).

Codex writes every session to
``${CODEX_HOME:-~/.codex}/sessions/YYYY/MM/DD/rollout-<timestamp>-<uuid>.jsonl``
(``codex resume <uuid>``). A rollout is never parsed whole: only its first
``HEAD_BYTES`` are read. Its first line is the ``session_meta`` record (the id, the
cwd, the CLI version); a first line longer than the head, or one that is not
``session_meta`` (rollouts of 2025 began with a bare ``{"id":...}``), gives no cwd,
and the id then comes from the file name.

The title is the newest ``thread_name`` the append-only ``session_index.jsonl`` holds
for the id (the latest line for an id wins; a line that is not JSON is skipped). The
index is read whole, once per listing when its mtime or size changed. Without a name
it is the first typed user prompt in the head, else "(untitled session)".

A typed prompt is an ``event_msg`` ``user_message`` (older Codex) or a user-role
``message`` (``response_item`` payload, or a top-level record in 2025 rollouts). Codex
also puts the context it injects in user-role messages: each such block starts with
one of ``INJECTED_PREFIXES`` (``# AGENTS.md instructions for ...``,
``<environment_context>``, ``<user_instructions>``), which typed text never does, so
those blocks are dropped and a message with no other text is not the prompt.

* The local box globs the folder, cached per ``(path, mtime, size)``.
* A remote box (POSIX shell and GNU ``find``): one command lists the rollouts with
  their mtime and size and the index's, one batched command sends the head of each
  rollout not cached, one sends the index when it changed, and the repo roots come
  from ``claude_sessions.remote_git_roots``. Caches per ``(box, path, mtime, size)``
  and per box for the index ``(mtime, size)``. Every value reaches the box's shell as
  a quoted word given to a fixed script.

Only the user's interactive sessions are listed. A rollout whose ``session_meta``
``source`` is an object holding a ``subagent`` key is a thread Codex started for
itself (a spawned sub-thread, a guardian review), and one whose ``source`` is
``exec`` is a ``codex exec`` run; neither is listed. Any other ``source`` (``cli``,
``vscode``, none) or no ``session_meta`` is listed. An empty rollout is not listed (it holds
no session to resume). ``since_days`` is applied to the listing before anything is
read; ``limit`` counts listed sessions, so rollouts are taken newest-first in batches
until ``limit`` user sessions are found or the listing ends. A remote box first sends
only the first line of each rollout not cached (the listing rule needs no more),
then the head of the user's threads among them.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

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
    within,
)
from .claude_sessions import git_root, remote_git_roots, remote_repo_root

HEAD_BYTES = 256 * 1024
INDEX_NAME = "session_index.jsonl"
INJECTED_PREFIXES = (
    "# AGENTS.md instructions for ",
    "<environment_context>",
    "<user_instructions>",
)
NO_GNU_FIND = "this box has no GNU find; Codex sessions can't be read here"

LIST_TIMEOUT = 30.0
READ_TIMEOUT = 120.0
READ_BATCH = 100

_FILE_ID_RE = re.compile(
    r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl$", re.IGNORECASE
)


@dataclass(frozen=True)
class _Head:
    """What a rollout's head says."""

    id: str
    cwd: str
    version: str | None
    first_prompt: str | None
    hidden: bool = False


# (box, path) -> (mtime, size, head)
_HEAD_CACHE: dict[tuple[str, str], tuple[float, int, _Head]] = {}
# (box, path) -> (mtime, size, not listed), from a remote rollout's first line
_KIND_CACHE: dict[tuple[str, str], tuple[float, int, bool]] = {}
# box -> (mtime, size, id -> thread name)
_INDEX_CACHE: dict[str, tuple[float, int, dict[str, str]]] = {}


def clear_caches() -> None:
    _HEAD_CACHE.clear()
    _KIND_CACHE.clear()
    _INDEX_CACHE.clear()


# --- the one parser ----------------------------------------------------------


def _loads(raw: bytes) -> dict | None:
    try:
        obj = json.loads(raw.decode("utf-8", errors="ignore"))
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _typed_text(message: dict) -> str | None:
    """The typed text of a user-role ``message``: its text blocks that Codex did not
    inject, joined; None when nothing is left."""
    content = message.get("content")
    if isinstance(content, str):
        content = [{"text": content}]
    if not isinstance(content, list):
        return None
    parts = [
        block["text"]
        for block in content
        if isinstance(block, dict)
        and isinstance(block.get("text"), str)
        and not block["text"].lstrip().startswith(INJECTED_PREFIXES)
    ]
    joined = " ".join(parts).strip()
    return joined or None


def _prompt_of(obj: dict) -> str | None:
    kind = obj.get("type")
    payload = obj.get("payload")
    if kind == "event_msg" and isinstance(payload, dict):
        said = payload.get("message")
        if payload.get("type") == "user_message" and isinstance(said, str):
            text = said.strip()
            if text and not text.startswith(INJECTED_PREFIXES):
                return text
        return None
    message = payload if kind == "response_item" else obj
    if (
        isinstance(message, dict)
        and message.get("type") == "message"
        and message.get("role") == "user"
    ):
        return _typed_text(message)
    return None


def _not_listed(first: dict | None) -> bool:
    """True iff *first*, a rollout's first record, is the ``session_meta`` of a thread
    that is not the user's interactive session: its ``source`` is an object with
    ``subagent`` (Codex started it for itself) or ``exec`` (a ``codex exec`` run)."""
    if first is None or first.get("type") != "session_meta":
        return False
    meta = first.get("payload")
    source = meta.get("source") if isinstance(meta, dict) else None
    return source == "exec" or (isinstance(source, dict) and "subagent" in source)


def first_line_not_listed(line: bytes) -> bool:
    """The listing rule on a rollout's first line (with or without its newline)."""
    return _not_listed(_loads(line.split(b"\n", 1)[0]))


def parse_head(head: bytes, file_name: str) -> _Head | None:
    """The fields of a rollout from its *head* (whole lines only: a line cut by the
    head's edge is dropped). None when no UUID is found for it."""
    end = head.rfind(b"\n")
    lines = head[:end].split(b"\n") if end != -1 else []
    session_id: str | None = None
    cwd = ""
    version: str | None = None
    first = _loads(lines[0]) if lines else None
    hidden = _not_listed(first)
    if first is not None and first.get("type") == "session_meta":
        meta = first.get("payload")
        if isinstance(meta, dict):
            if isinstance(meta.get("id"), str) and is_valid_session_id(meta["id"]):
                session_id = meta["id"].lower()
            if isinstance(meta.get("cwd"), str):
                cwd = meta["cwd"]
            if isinstance(meta.get("cli_version"), str):
                version = meta["cli_version"]
    if session_id is None:
        found = _FILE_ID_RE.search(file_name)
        if found is None:
            return None
        session_id = found.group(1).lower()
    prompt: str | None = None
    for raw in lines[1:]:
        obj = _loads(raw)
        if obj is not None:
            prompt = _prompt_of(obj)
            if prompt:
                break
    return _Head(id=session_id, cwd=cwd, version=version, first_prompt=prompt, hidden=hidden)


def parse_index(data: bytes) -> dict[str, str]:
    """id -> the newest ``thread_name`` of *data*, a ``session_index.jsonl`` (the
    latest line for an id wins; a line that is not JSON is skipped; an empty name
    clears the id's name)."""
    names: dict[str, str] = {}
    for raw in data.split(b"\n"):
        obj = _loads(raw)
        if obj is None:
            continue
        session_id, name = obj.get("id"), obj.get("thread_name")
        if not isinstance(session_id, str) or not isinstance(name, str):
            continue
        if name.strip():
            names[session_id.lower()] = name
        else:
            names.pop(session_id.lower(), None)
    return names


def _info(
    head: _Head,
    names: dict[str, str],
    *,
    project_dir: str,
    mtime: float,
    size: int,
    repo_root: str | None,
) -> SessionInfo:
    title = names.get(head.id) or head.first_prompt or UNTITLED
    return SessionInfo(
        tool="codex",
        id=head.id,
        cwd=head.cwd,
        title=clip_title(title),
        last_prompt=None,
        last_active=mtime,
        git_branch=None,
        version=head.version,
        size_bytes=size,
        project_dir=project_dir,
        repo_root=repo_root,
    )


# --- the local box -----------------------------------------------------------


def _codex_home() -> Path:
    base = os.environ.get("CODEX_HOME")
    return Path(base) if base else Path.home() / ".codex"


def _local_index() -> dict[str, str]:
    path = _codex_home() / INDEX_NAME
    try:
        stat = path.stat()
    except OSError:
        return {}
    cached = _INDEX_CACHE.get("local")
    if cached is not None and cached[:2] == (stat.st_mtime, stat.st_size):
        return cached[2]
    try:
        data = path.read_bytes()
    except OSError:
        return {}
    names = parse_index(data)
    _INDEX_CACHE["local"] = (stat.st_mtime, stat.st_size, names)
    return names


def _local_head(path: Path, stat: os.stat_result) -> _Head | None:
    key = ("local", str(path))
    cached = _HEAD_CACHE.get(key)
    if cached is not None and cached[:2] == (stat.st_mtime, stat.st_size):
        return cached[2]
    try:
        with path.open("rb") as handle:
            head = handle.read(HEAD_BYTES)
    except OSError:
        return None
    parsed = parse_head(head, path.name)
    if parsed is not None:
        _HEAD_CACHE[key] = (stat.st_mtime, stat.st_size, parsed)
    return parsed


def _local_sessions(pattern: str, limit: int, since_days: float | None) -> list[SessionInfo]:
    base = _codex_home() / "sessions"
    if not base.is_dir():
        return []
    resolved = base.resolve()
    cutoff = time.time() - since_days * 86400 if since_days else None
    listed: list[tuple[os.stat_result, Path]] = []
    for path in base.glob(f"*/*/*/{pattern}"):
        if not within(path, resolved):
            continue
        try:
            stat = path.stat()
        except OSError:
            continue
        if stat.st_size == 0 or (cutoff is not None and stat.st_mtime < cutoff):
            continue
        listed.append((stat, path))
    listed.sort(key=lambda item: item[0].st_mtime, reverse=True)
    names = _local_index()
    infos: list[SessionInfo] = []
    for stat, path in listed:
        if len(infos) >= limit:
            break
        head = _local_head(path, stat)
        if head is None or head.hidden:
            continue
        infos.append(
            _info(
                head,
                names,
                project_dir=path.parent.relative_to(base).as_posix(),
                mtime=stat.st_mtime,
                size=stat.st_size,
                repo_root=git_root(head.cwd),
            )
        )
    return infos


def list_codex_sessions(limit: int = 100, since_days: float | None = None) -> list[SessionInfo]:
    """The local box's Codex sessions, most recently active first."""
    return _local_sessions("rollout-*.jsonl", limit, since_days)


def get_codex_session(session_id: str) -> SessionInfo | None:
    """One local Codex session by UUID, or None (not found, or not a UUID)."""
    if not is_valid_session_id(session_id):
        return None
    found = _local_sessions(f"rollout-*-{session_id}.jsonl", 1, None)
    return _the(found, session_id)


def _the(found: list[SessionInfo], session_id: str) -> SessionInfo | None:
    """The session of *session_id* among *found* (a rollout named for one id whose
    head names another is not it)."""
    return next((info for info in found if info.id == session_id.lower()), None)


# --- a remote box ------------------------------------------------------------

# Lists the rollouts under ``${CODEX_HOME:-$HOME/.codex}/sessions`` (``"$base/"``, so a
# symlinked folder is followed) four levels down, and the index. $1 is the frame mark,
# $2 the name pattern, $3 and $4 find's -printf formats of the index and a rollout.
# Records end in NUL: first the sessions folder, then the index, then one per rollout.
# Exits 3 without GNU find.
REMOTE_LIST_SCRIPT = (
    "mark=$1\n"
    + GNU_FIND_PROBE
    + r"""home=${CODEX_HOME:-$HOME/.codex}
printf '%s\tB\t%s\0' "$mark" "$home/sessions"
[ -d "$home" ] || exit 0
find "$home/" -mindepth 1 -maxdepth 1 -type f -name session_index.jsonl -printf "$3" 2>/dev/null
[ -d "$home/sessions" ] || exit 0
find "$home/sessions/" -mindepth 4 -maxdepth 4 -type f -name "$2" -printf "$4" 2>/dev/null
exit 0
"""
)

# Sends the head of each file: $1 the frame mark, then two words per file, the
# head's length and the path. Each head is preceded by a newline then
# ``<mark> <index> h``; the answer ends with ``<mark> end``.
REMOTE_HEAD_SCRIPT = r"""mark=$1; shift
i=0
while [ $# -ge 2 ]; do
    if [ -f "$2" ] && [ -r "$2" ]; then
        printf '\n%s %s h\n' "$mark" "$i"
        head -c "$1" -- "$2" 2>/dev/null
    fi
    i=$((i + 1))
    shift 2
done
printf '\n%s end\n' "$mark"
"""

# Sends the first line of each file's first $2 bytes (the head the local box reads, so
# both boxes decide on the same bytes): $1 the frame mark, then one path per file, framed
# as ``REMOTE_HEAD_SCRIPT`` frames its heads.
REMOTE_FIRST_LINE_SCRIPT = r"""mark=$1; cap=$2; shift 2
i=0
for f in "$@"; do
    if [ -f "$f" ] && [ -r "$f" ]; then
        printf '\n%s %s h\n' "$mark" "$i"
        head -c "$cap" -- "$f" 2>/dev/null | head -n 1
    fi
    i=$((i + 1))
done
printf '\n%s end\n' "$mark"
"""

# Sends the file $2 whole, between a line holding the mark $1 and ``<mark> end``.
REMOTE_CAT_SCRIPT = r"""printf '%s\n' "$1"
cat -- "$2" || exit 1
printf '\n%s end\n' "$1"
"""


@dataclass(frozen=True)
class _Listed:
    path: str
    project_dir: str
    mtime: float
    size: int


@dataclass(frozen=True)
class _Listing:
    files: list[_Listed]
    index: tuple[str, float, int] | None  # path, mtime, size


def parse_listing(output: str, frame_mark: str) -> _Listing:
    base: str | None = None
    files: list[_Listed] = []
    index: tuple[str, float, int] | None = None
    for fields in records(output, frame_mark):
        if fields[0] == "B" and len(fields) >= 2 and base is None:
            base = "\t".join(fields[1:])
            continue
        if fields[0] not in ("F", "I") or len(fields) < 4 or base is None:
            continue
        try:
            mtime = float(fields[1])
            size = int(fields[2])
        except ValueError:
            continue
        name = "\t".join(fields[3:])
        if fields[0] == "I":
            index = (name, mtime, size)
            continue
        folder, _, file_name = name.rpartition("/")
        if folder.count("/") != 2 or not file_name.endswith(".jsonl"):
            continue
        if size == 0:  # an empty rollout holds no session
            continue
        files.append(_Listed(path=f"{base}/{name}", project_dir=folder, mtime=mtime, size=size))
    return _Listing(files=files, index=index)


def parse_heads(output: str, frame_mark: str, count: int) -> list[bytes | None]:
    """The head ``REMOTE_HEAD_SCRIPT`` sent for each of *count* files, in order (None
    for a file it could not read). Raises ``BoxReadError`` when the answer has no
    ``end`` frame: it was cut short."""
    found: list[bytes | None] = [None] * count
    ended = False
    for piece in output.split(f"\n{frame_mark} ")[1:]:
        header, _, content = piece.partition("\n")
        if header == "end":
            ended = True
            continue
        words = header.split(" ")
        if len(words) != 2 or words[1] != "h" or not words[0].isdigit():
            continue
        index = int(words[0])
        if index < count:
            found[index] = content.encode("utf-8")
    if not ended:
        raise BoxReadError("the box's answer was cut short")
    return found


async def _remote_listing(runner: CommandRunner, box: str, pattern: str) -> _Listing:
    frame = mark()
    ran = await runner.run(
        [
            "sh",
            "-c",
            REMOTE_LIST_SCRIPT,
            "sh",
            frame,
            pattern,
            f"{frame}\\tI\\t%T@\\t%s\\t%p\\0",
            f"{frame}\\tF\\t%T@\\t%s\\t%P\\0",
        ],
        folder=None,
        timeout=LIST_TIMEOUT,
        program="sh",
    )
    check_listed(ran, unreadable=NO_GNU_FIND, failed=f"could not list the Codex sessions on {box}")
    return parse_listing(ran.output, frame)


async def _remote_index(runner: CommandRunner, box: str, listing: _Listing) -> dict[str, str]:
    if listing.index is None:
        return {}
    path, mtime, size = listing.index
    cached = _INDEX_CACHE.get(box)
    if cached is not None and cached[:2] == (mtime, size):
        return cached[2]
    frame = mark()
    ran = await runner.run(
        ["sh", "-c", REMOTE_CAT_SCRIPT, "sh", frame, path],
        folder=None,
        timeout=READ_TIMEOUT,
        program="sh",
    )
    start = ran.output.find(frame + "\n")
    end = ran.output.rfind(f"\n{frame} end")
    if ran.status != 0 or start == -1 or end < start:
        raise BoxReadError(f"could not read the Codex session names on {box}")
    names = parse_index(ran.output[start + len(frame) + 1 : end].encode("utf-8"))
    _INDEX_CACHE[box] = (mtime, size, names)
    return names


def _remote_cached(box: str, item: _Listed) -> _Head | None:
    cached = _HEAD_CACHE.get((box, item.path))
    if cached is None or cached[:2] != (item.mtime, item.size):
        return None
    return cached[2]


def _remote_kind(box: str, item: _Listed) -> bool | None:
    """Whether a remote rollout is not listed, when known for its mtime and size."""
    head = _remote_cached(box, item)
    if head is not None:
        return head.hidden
    cached = _KIND_CACHE.get((box, item.path))
    if cached is None or cached[:2] != (item.mtime, item.size):
        return None
    return cached[2]


async def _read_kinds(runner: CommandRunner, box: str, files: Sequence[_Listed]) -> None:
    """Read the first line of *files* and cache whether each is not listed."""
    for start in range(0, len(files), READ_BATCH):
        batch = files[start : start + READ_BATCH]
        frame = mark()
        words = ["sh", "-c", REMOTE_FIRST_LINE_SCRIPT, "sh", frame, str(HEAD_BYTES)]
        words += [item.path for item in batch]
        ran = await runner.run(words, folder=None, timeout=READ_TIMEOUT, program="sh")
        if ran.status != 0:
            raise BoxReadError(f"could not read the Codex sessions on {box}")
        try:
            lines = parse_heads(ran.output, frame, len(batch))
        except BoxReadError as exc:
            raise BoxReadError(f"could not read the Codex sessions on {box}") from exc
        for item, line in zip(batch, lines, strict=True):
            if line:
                kind = first_line_not_listed(line)
                _KIND_CACHE[(box, item.path)] = (item.mtime, item.size, kind)


async def _read_heads(runner: CommandRunner, box: str, files: Sequence[_Listed]) -> None:
    """Read and cache the heads of *files*; a batch that failed caches nothing."""
    for start in range(0, len(files), READ_BATCH):
        batch = files[start : start + READ_BATCH]
        frame = mark()
        words = ["sh", "-c", REMOTE_HEAD_SCRIPT, "sh", frame]
        for item in batch:
            words += [str(min(item.size, HEAD_BYTES)), item.path]
        ran = await runner.run(words, folder=None, timeout=READ_TIMEOUT, program="sh")
        if ran.status != 0:
            raise BoxReadError(f"could not read the Codex sessions on {box}")
        try:
            heads = parse_heads(ran.output, frame, len(batch))
        except BoxReadError as exc:
            raise BoxReadError(f"could not read the Codex sessions on {box}") from exc
        for item, head in zip(batch, heads, strict=True):
            if head is None or (not head and item.size > 0):
                continue
            parsed = parse_head(head, item.path.rpartition("/")[2])
            if parsed is not None:
                _HEAD_CACHE[(box, item.path)] = (item.mtime, item.size, parsed)


async def _remote_sessions(
    runner: CommandRunner, box: str, pattern: str, limit: int, since_days: float | None
) -> list[SessionInfo]:
    listing = await _remote_listing(runner, box, pattern)
    files = listing.files
    if since_days:
        cutoff = time.time() - since_days * 86400
        files = [item for item in files if item.mtime >= cutoff]
    files.sort(key=lambda item: item.mtime, reverse=True)
    names = await _remote_index(runner, box, listing)
    present: list[tuple[_Listed, _Head]] = []
    at = 0
    while at < len(files) and len(present) < limit:
        # The first batch is just what the limit still needs (all of it, when every
        # rollout is the user's); later ones are full, as unlisted rollouts came between.
        # First lines are read for the whole batch; heads only for the user threads
        # the limit still needs, in order, so a thread not shown sends no head and a
        # thread with no head gives its place to the next of the batch, as on the local box.
        size = limit - len(present) if at == 0 else max(limit - len(present), READ_BATCH)
        batch = files[at : at + size]
        at += len(batch)
        unknown = [item for item in batch if _remote_kind(box, item) is None]
        if unknown:
            await _read_kinds(runner, box, unknown)
        users = [item for item in batch if _remote_kind(box, item) is False]
        while users and len(present) < limit:
            needed = limit - len(present)
            take, users = users[:needed], users[needed:]
            fresh = [item for item in take if _remote_cached(box, item) is None]
            if fresh:
                await _read_heads(runner, box, fresh)
            for item in take:
                head = _remote_cached(box, item)
                if head is not None:
                    present.append((item, head))
    await remote_git_roots(runner, box, _cwds(head for _, head in present))
    return [
        _info(
            head,
            names,
            project_dir=item.project_dir,
            mtime=item.mtime,
            size=item.size,
            repo_root=remote_repo_root(box, head.cwd),
        )
        for item, head in present
    ]


def _cwds(heads: Iterable[_Head]) -> list[str]:
    return [head.cwd for head in heads if head.cwd]


class CodexReader:
    """The Codex reader of the Sessions page (``agent_sessions.Reader``)."""

    tool = "codex"
    label = "Codex"

    async def list(
        self, box: SessionBox, limit: int, since_days: float | None
    ) -> list[SessionInfo]:
        if box.runner is None:
            return await asyncio.to_thread(list_codex_sessions, limit, since_days)
        return await _remote_sessions(box.runner, box.name, "rollout-*.jsonl", limit, since_days)

    async def find(self, box: SessionBox, session_id: str) -> SessionInfo | None:
        if not is_valid_session_id(session_id):
            return None
        if box.runner is None:
            return await asyncio.to_thread(get_codex_session, session_id)
        found = await _remote_sessions(
            box.runner, box.name, f"rollout-*-{session_id}.jsonl", 1, None
        )
        return _the(found, session_id)


READER = CodexReader()
