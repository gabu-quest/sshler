"""Sessions page endpoints: Claude Code, Codex and agy sessions, one contract.

Lists the resumable sessions of one tool on one box (the local box by default, or any
remote box the tool's reader can read; ``sshler.agent_sessions`` names the readers)
and resumes a chosen one (``claude --resume <id>``, ``codex resume <id>``,
``agy --conversation <id>``) into a window inside the directory's ``ts`` tmux session
on that box, which the browser then attaches to via the normal ``/ws/term`` flow. Only
the box asked for is contacted.
"""

from __future__ import annotations

import contextlib
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path

import asyncssh
from fastapi import APIRouter, Depends, Query

from .. import state
from ..agent_sessions import (
    BoxReadError,
    BoxUnreadableError,
    Reader,
    SessionBox,
    SessionInfo,
    is_valid_session_id,
)
from ..agy_sessions import READER as AGY_READER
from ..claude_sessions import READER as CLAUDE_READER
from ..codex_sessions import READER as CODEX_READER
from ..config import AppConfig, Box
from ..ssh import sftp_session
from ..ssh_pool import get_pool
from ..tmux import (
    discover_local_sessions,
    record_ts_history,
    remote_ts_history_words,
    tmux_session_setup_args,
    ts_session_name,
)
from .box_files import is_local
from .box_runner import BoxRunner, Ran, box_runner
from .dependencies import APIDependencies
from .failure import (
    REASON_FAILED,
    REASON_INVALID,
    REASON_NOT_FOUND,
    REASON_UNREACHABLE,
    Failure,
)
from .models import APIAgentSession, APISessionOpenRequest, APISessionOpenResult
from .run_failures import ProgramNotFoundError

logger = logging.getLogger(__name__)

READERS: dict[str, Reader] = {
    reader.tool: reader for reader in (CLAUDE_READER, CODEX_READER, AGY_READER)
}

# The command typed into a freshly-resumed session of each tool. `{id}` is replaced
# with the validated session UUID. Clients may override it (globally or per-session)
# to inject their own launcher/flags, e.g. `mywrapper --resume {id}`.
DEFAULT_RESUME_TEMPLATES = {
    "claude": "claude --resume {id}",
    "codex": "codex resume {id}",
    "agy": "agy --conversation {id}",
}

# The label prefix of each tool's window name.
WINDOW_PREFIXES = {"claude": "cl", "codex": "cx", "agy": "ag"}


def _reader(tool: str) -> Reader:
    reader = READERS.get(tool)
    if reader is None:
        raise Failure(REASON_NOT_FOUND, f"Unknown session tool: {tool[:40]}")
    return reader


def _resolve_resume_command(tool: str, template: str | None, session_id: str) -> str:
    """Validate a resume-command template and substitute the (validated) id.

    The template's non-``{id}`` text is typed verbatim into the user's own
    interactive shell, so it's only as privileged as the terminal already is.
    We still reject control characters (a newline would fire an extra Enter
    mid-command) and require the ``{id}`` placeholder so the resume targets the
    chosen session.
    """
    chosen = (template or "").strip() or DEFAULT_RESUME_TEMPLATES[tool]
    if "{id}" not in chosen:
        raise Failure(REASON_INVALID, "Resume command template must contain {id}")
    if any(ch in chosen for ch in ("\n", "\r", "\x00")):
        raise Failure(REASON_INVALID, "Resume command template contains illegal characters")
    return chosen.replace("{id}", session_id)


_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slugify_title(title: str, length: int = 10) -> str:
    """Lowercase alnum-dash slug of a title, truncated to stay short and readable."""
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")
    return slug[:length].strip("-") or "session"


def _window_name(info: SessionInfo) -> str:
    """Tmux window (tab) name for a session within its dir session: the tool's
    prefix, a slug of the title so tabs are recognizable at a glance, plus a short id
    suffix so several conversations in one directory don't collide. The name is only
    a label: the window is found by its ``SESSION_OPTION`` mark."""
    prefix = WINDOW_PREFIXES[info.tool]
    return f"{prefix}-{_slugify_title(info.title)}-{info.id.replace('-', '')[:4]}"


# The window option that marks a window with the session it resumed, as
# ``<tool>:<id>``: a window is found by it, never by its name, so a changed title can
# never open a second window and type the resume command twice.
SESSION_OPTION = "@sshler_session"
# The mark an unreleased 1.4.0 build gave a Claude window (the bare id): it counts as
# ``claude:<id>``.
CLAUDE_ID_OPTION = "@sshler_claude_id"
# The window list: the fields that cannot hold free text first, the name last.
_WINDOW_FORMAT = (
    "#{window_id}\t#{" + SESSION_OPTION + "}\t#{" + CLAUDE_ID_OPTION + "}\t#{window_name}"
)


def _mark_of(info: SessionInfo) -> str:
    return f"{info.tool}:{info.id}"


def _is_legacy_window(name: str, session_id: str) -> bool:
    """A Claude window an older sshler opened, before windows were marked: named
    ``cl-<slug>-<4hex>`` or ``cl-<6hex>`` from the session id."""
    compact = session_id.replace("-", "")
    return name == f"cl-{compact[:6]}" or (
        name.startswith("cl-") and name.endswith(f"-{compact[:4]}")
    )


def _find_window(listing: str, info: SessionInfo) -> tuple[str, str, bool] | None:
    """The window of *info* in a ``_WINDOW_FORMAT`` listing: ``(id, name, marked)``.
    A window marked ``<tool>:<id>`` wins; for Claude, then a window a 1.4.0 build
    marked with the bare id, then an unmarked window an older sshler named."""
    wanted = _mark_of(info)
    claude = info.tool == "claude"
    older: tuple[str, str, bool] | None = None
    for line in listing.split("\n"):
        parts = line.split("\t", 3)
        if len(parts) != 4 or not parts[0].startswith("@"):
            continue
        window_id, mark, claude_mark, name = parts
        if mark == wanted:
            return window_id, name, True
        if mark or not claude:
            continue
        if claude_mark == info.id:
            older = (window_id, name, False)
        elif not claude_mark and older is None and _is_legacy_window(name, info.id):
            older = (window_id, name, False)
    return older


def _api_session(info: SessionInfo) -> APIAgentSession:
    return APIAgentSession(
        tool=info.tool,
        id=info.id,
        cwd=info.cwd,
        title=info.title,
        last_prompt=info.last_prompt,
        last_active=info.last_active,
        git_branch=info.git_branch,
        version=info.version,
        size_bytes=info.size_bytes,
        project_dir=info.project_dir,
        repo_root=info.repo_root,
    )


def _session_metadata(window: str, info: SessionInfo) -> dict:
    return {"kind": info.tool, "session_id": info.id, "window": window, "title": info.title}


async def _open_window(
    runner: BoxRunner,
    box: Box,
    info: SessionInfo,
    command: str,
    *,
    session_exists: Callable[[str], Awaitable[bool]],
    record_history: Callable[[str, str], Awaitable[None]],
) -> APISessionOpenResult:
    """Open (or only select) the window of *info* on *box*, the one sequence of every
    tool and both kinds of box: the tmux SESSION is the repo root's, so a conversation
    that ran in a subdirectory (e.g. repo/replay-server) lands as a tab in the repo's
    top-level session, but the window's shell starts in the session's EXACT cwd,
    because a resume is cwd-scoped (`claude --resume <uuid>` from the repo root fails
    with "No conversation found"). ``-c`` sets that folder natively, no shell quoting
    needed.

    Idempotent and non-destructive: a window marked with the session (or one an
    older sshler opened) is only selected, never typed into again. Every tmux command
    that fails, the window list included, fails the request."""
    session_dir = info.repo_root or info.cwd  # repo root → the tmux session
    window_dir = info.cwd  # exact cwd → where the resume actually runs
    session = ts_session_name(session_dir)

    async def tmux(args: list[str]) -> Ran:
        ran = await runner.tmux(session, args)
        if not ran.ok:
            said = ran.errors.strip()
            detail = f"tmux {args[0]} on {box.name} failed" + (f": {said}" if said else "")
            raise Failure(REASON_FAILED, detail)
        return ran

    def result(window: str, already_open: bool) -> APISessionOpenResult:
        return APISessionOpenResult(
            tool=info.tool,
            box=box.name,
            session_name=session,
            working_directory=session_dir,
            window=window,
            already_open=already_open,
        )

    if not await session_exists(session):
        await tmux(["new-session", "-d", "-s", session, "-c", session_dir])
        for args in tmux_session_setup_args(session):
            # Best effort: a failure, a timeout or a missing tmux leaves a plain
            # session and never fails the open (the commands that follow say so).
            with contextlib.suppress(TimeoutError, ProgramNotFoundError):
                await runner.tmux(session, args)

    listed = await tmux(["list-windows", "-t", session, "-F", _WINDOW_FORMAT])
    found = _find_window(listed.output, info)
    if found is not None:
        window_id, window, marked = found
        if not marked:
            await tmux(["set-option", "-w", "-t", window_id, SESSION_OPTION, _mark_of(info)])
        await tmux(["select-window", "-t", window_id])
        return result(window, True)

    window = _window_name(info)
    made = await tmux(
        ["new-window", "-P", "-F", "#{window_id}", "-t", session, "-n", window, "-c", window_dir]
    )
    window_id = made.output.strip()
    if not window_id.startswith("@"):
        raise Failure(REASON_FAILED, f"tmux new-window on {box.name} gave no window id")
    # Marked before anything is typed: a later failure leaves a window that the next
    # open finds and only selects.
    await tmux(["set-option", "-w", "-t", window_id, SESSION_OPTION, _mark_of(info)])
    # Type the command literally (-l), then Enter as a separate key.
    await tmux(["send-keys", "-t", window_id, "-l", command])
    await tmux(["send-keys", "-t", window_id, "Enter"])
    await tmux(["select-window", "-t", window_id])
    await record_history(session, session_dir)
    await state.create_or_update_session_async(
        box_name=box.name,
        session_name=session,
        working_directory=session_dir,
        metadata=_session_metadata(window, info),
    )
    return result(window, False)


async def _local_session_exists(session: str) -> bool:
    live = await discover_local_sessions()
    if session in live.names:
        return True
    if not live.complete:
        # A server could not be asked: the session may run there, and `new-session`
        # would start a second one.
        raise Failure(REASON_UNREACHABLE, "Could not list local tmux sessions")
    return False


async def _found(reader: Reader, box: SessionBox, session_id: str) -> SessionInfo:
    try:
        info = await reader.find(box, session_id)
    except BoxUnreadableError as exc:
        raise Failure(REASON_INVALID, str(exc)) from exc
    except BoxReadError as exc:
        raise Failure(REASON_UNREACHABLE, str(exc)) from exc
    if info is None or not info.cwd:
        raise Failure(REASON_NOT_FOUND, f"{reader.label} session not found")
    return info


async def _open_local(
    runner: BoxRunner, box: Box, reader: Reader, session_id: str, command: str
) -> APISessionOpenResult:
    info = await _found(reader, SessionBox(box.name), session_id)
    if not Path(info.cwd).is_dir():
        raise Failure(REASON_NOT_FOUND, "Working directory no longer exists")
    return await _open_window(
        runner,
        box,
        info,
        command,
        session_exists=_local_session_exists,
        record_history=record_ts_history,
    )


async def _open_remote(
    runner: BoxRunner, at: SessionBox, box: Box, reader: Reader, session_id: str, command: str
) -> APISessionOpenResult:
    """Open the session on the remote ``box``: its own ``tmux -L ts-<name>`` server,
    every value a quoted word (``BoxRunner``)."""
    info = await _found(reader, at, session_id)
    if (
        not info.cwd.startswith("/")
        or not (await runner.run(["test", "-d", info.cwd], folder=None, timeout=_CHECK_TIMEOUT)).ok
    ):
        raise Failure(REASON_NOT_FOUND, "Working directory no longer exists")

    async def session_exists(session: str) -> bool:
        return (await runner.tmux(session, ["has-session", "-t", f"={session}"])).ok

    async def record_history(session: str, directory: str) -> None:
        # Best-effort, as on the local box: a box without ts-add records nothing.
        try:
            await runner.run(
                remote_ts_history_words(session, directory), folder=None, timeout=_CHECK_TIMEOUT
            )
        except Exception as exc:  # noqa: BLE001 - history is optional
            logger.debug("ts-add on %s failed: %s", box.name, exc)

    return await _open_window(
        runner, box, info, command, session_exists=session_exists, record_history=record_history
    )


# The limit of a small check on a remote box (does a folder exist).
_CHECK_TIMEOUT = 15.0


class _SftpFetcher:
    """Copies files off a remote box over SFTP, on a pooled connection taken on the
    first copy and given back when the block of ``stack`` ends."""

    def __init__(
        self, deps: APIDependencies, box: Box, config: AppConfig, stack: contextlib.AsyncExitStack
    ) -> None:
        self._deps = deps
        self._box = box
        self._config = config
        self._stack = stack

    async def fetch(self, files: Sequence[tuple[str, Path]]) -> None:
        connection = await self._stack.enter_async_context(
            get_pool().connection(
                self._box, lambda: self._deps.connect_for_box(self._box, self._config)
            )
        )
        try:
            async with sftp_session(connection) as sftp:
                for remote, local in files:
                    await sftp.get(remote, str(local))
        except (asyncssh.SFTPError, OSError) as exc:
            raise BoxReadError(f"could not copy a file from {self._box.name}: {exc}") from exc


def get_router(deps: APIDependencies) -> APIRouter:
    router = APIRouter()

    @router.get("/agent-sessions", response_model=list[APIAgentSession])
    async def list_sessions(
        tool: str = Query("claude", min_length=1, max_length=40),
        box: str = Query("local", min_length=1, max_length=255),
        limit: int = Query(100, ge=1, le=500),
        since_days: float | None = Query(None, gt=0),
        application_config: AppConfig = Depends(deps.get_application_config),
    ) -> list[APIAgentSession]:
        reader = _reader(tool)
        found = deps.get_box_or_404(application_config, box)
        async with box_runner(deps, found, application_config) as runner:
            async with contextlib.AsyncExitStack() as stack:
                at = (
                    SessionBox(found.name)
                    if is_local(found)
                    else SessionBox(
                        found.name,
                        runner,
                        _SftpFetcher(deps, found, application_config, stack),
                    )
                )
                try:
                    infos = await reader.list(at, limit, since_days)
                except BoxUnreadableError as exc:
                    raise Failure(REASON_INVALID, str(exc)) from exc
                except BoxReadError as exc:
                    raise Failure(REASON_UNREACHABLE, str(exc)) from exc
        return [_api_session(info) for info in infos]

    @router.post("/agent-sessions/{tool}/{session_id}/open", response_model=APISessionOpenResult)
    async def open_session(
        tool: str,
        session_id: str,
        body: APISessionOpenRequest | None = None,
        application_config: AppConfig = Depends(deps.get_application_config),
    ) -> APISessionOpenResult:
        reader = _reader(tool)
        if not is_valid_session_id(session_id):
            raise Failure(REASON_INVALID, f"Invalid {reader.label} session id")

        command = _resolve_resume_command(tool, body.command_template if body else None, session_id)
        found = deps.get_box_or_404(application_config, body.box if body else "local")
        async with box_runner(deps, found, application_config) as runner:
            if is_local(found):
                return await _open_local(runner, found, reader, session_id, command)
            async with contextlib.AsyncExitStack() as stack:
                at = SessionBox(
                    found.name, runner, _SftpFetcher(deps, found, application_config, stack)
                )
                return await _open_remote(runner, at, found, reader, session_id, command)

    return router
