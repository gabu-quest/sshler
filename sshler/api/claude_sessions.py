"""Claude Code session dashboard endpoints.

Lists the resumable Claude sessions of one box (the local box by default, or any
remote box with GNU find and tac; ``sshler.claude_sessions`` reads them) and resumes a
chosen one (``claude --resume <uuid>``) into a new window inside the directory's
``ts`` tmux session on that box, which the browser then attaches to via the
normal ``/ws/term`` flow. Only the box asked for is contacted.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import APIRouter, Depends, Query

from .. import state
from ..claude_sessions import (
    ClaudeBoxReadError,
    ClaudeBoxUnreadableError,
    ClaudeSessionInfo,
    get_claude_session,
    get_remote_claude_session,
    is_valid_session_id,
    list_claude_sessions,
    list_remote_claude_sessions,
)
from ..config import AppConfig, Box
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
from .models import APIClaudeOpenRequest, APIClaudeOpenResult, APIClaudeSession
from .run_failures import ProgramNotFoundError

logger = logging.getLogger(__name__)

# Default command typed into a freshly-resumed session. `{id}` is replaced with
# the validated session UUID. Clients may override this (globally or per-session)
# to inject their own launcher/flags, e.g. `mywrapper --resume {id}`.
DEFAULT_RESUME_TEMPLATE = "claude --resume {id}"


def _resolve_resume_command(template: str | None, session_id: str) -> str:
    """Validate a resume-command template and substitute the (validated) id.

    The template's non-``{id}`` text is typed verbatim into the user's own
    interactive shell, so it's only as privileged as the terminal already is.
    We still reject control characters (a newline would fire an extra Enter
    mid-command) and require the ``{id}`` placeholder so the resume targets the
    chosen session.
    """
    chosen = (template or "").strip() or DEFAULT_RESUME_TEMPLATE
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


def _window_name(session_id: str, title: str) -> str:
    """Tmux window (tab) name for a Claude session within its dir session —
    a slug of the title so tabs are recognizable at a glance, plus a short id
    suffix so multiple conversations in one directory don't collide. The name is
    only a label: the window is found by its ``CLAUDE_ID_OPTION`` mark."""
    return f"cl-{_slugify_title(title)}-{session_id.replace('-', '')[:4]}"


# The window option that marks a window with the Claude session id it resumed: a
# window is found by it, never by its name, so a changed title can never open a
# second window and type the resume command twice.
CLAUDE_ID_OPTION = "@sshler_claude_id"
# The window list: the fields that cannot hold free text first, the name last.
_WINDOW_FORMAT = "#{window_id}\t#{" + CLAUDE_ID_OPTION + "}\t#{window_name}"


def _is_legacy_window(name: str, session_id: str) -> bool:
    """A window an older sshler opened, before windows were marked: named
    ``cl-<slug>-<4hex>`` or ``cl-<6hex>`` from the session id."""
    compact = session_id.replace("-", "")
    return name == f"cl-{compact[:6]}" or (
        name.startswith("cl-") and name.endswith(f"-{compact[:4]}")
    )


def _find_window(listing: str, session_id: str) -> tuple[str, str, bool] | None:
    """The window of *session_id* in a ``_WINDOW_FORMAT`` listing: ``(id, name,
    marked)``. A window marked with the id wins; else an unmarked legacy window."""
    legacy: tuple[str, str, bool] | None = None
    for line in listing.split("\n"):
        parts = line.split("\t", 2)
        if len(parts) != 3 or not parts[0].startswith("@"):
            continue
        window_id, mark, name = parts
        if mark == session_id:
            return window_id, name, True
        if not mark and legacy is None and _is_legacy_window(name, session_id):
            legacy = (window_id, name, False)
    return legacy


def _api_session(info: ClaudeSessionInfo) -> APIClaudeSession:
    return APIClaudeSession(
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


def _session_metadata(session_id: str, window: str, info: ClaudeSessionInfo) -> dict:
    return {
        "kind": "claude",
        "claude_session_id": session_id,
        "window": window,
        "ai_title": info.title,
    }


async def _open_window(
    runner: BoxRunner,
    box: Box,
    info: ClaudeSessionInfo,
    command: str,
    *,
    session_exists: Callable[[str], Awaitable[bool]],
    record_history: Callable[[str, str], Awaitable[None]],
) -> APIClaudeOpenResult:
    """Open (or only select) the window of *info* on *box*, the one sequence of both
    kinds of box: the tmux SESSION is the repo root's, so a conversation that ran in
    a subdirectory (e.g. repo/replay-server) lands as a tab in the repo's top-level
    session, but the window's shell starts in the session's EXACT cwd, because
    `claude --resume <uuid>` is cwd-scoped (from the repo root it fails with "No
    conversation found"). ``-c`` sets that folder natively, no shell quoting needed.

    Idempotent and non-destructive: a window marked with the session id (or an
    unmarked one an older sshler opened) is only selected, never typed into again.
    Every tmux command that fails, the window list included, fails the request."""
    session_dir = info.repo_root or info.cwd  # repo root → the tmux session
    window_dir = info.cwd  # exact cwd → where `claude --resume` actually runs
    session = ts_session_name(session_dir)

    async def tmux(args: list[str]) -> Ran:
        ran = await runner.tmux(session, args)
        if not ran.ok:
            said = ran.errors.strip()
            detail = f"tmux {args[0]} on {box.name} failed" + (f": {said}" if said else "")
            raise Failure(REASON_FAILED, detail)
        return ran

    if not await session_exists(session):
        await tmux(["new-session", "-d", "-s", session, "-c", session_dir])
        for args in tmux_session_setup_args(session):
            # Best effort: a failure, a timeout or a missing tmux leaves a plain
            # session and never fails the open (the commands that follow say so).
            with contextlib.suppress(TimeoutError, ProgramNotFoundError):
                await runner.tmux(session, args)

    listed = await tmux(["list-windows", "-t", session, "-F", _WINDOW_FORMAT])
    found = _find_window(listed.output, info.id)
    if found is not None:
        window_id, window, marked = found
        if not marked:
            await tmux(["set-option", "-w", "-t", window_id, CLAUDE_ID_OPTION, info.id])
        await tmux(["select-window", "-t", window_id])
        return APIClaudeOpenResult(
            box=box.name,
            session_name=session,
            working_directory=session_dir,
            window=window,
            already_open=True,
        )

    window = _window_name(info.id, info.title)
    made = await tmux(
        ["new-window", "-P", "-F", "#{window_id}", "-t", session, "-n", window, "-c", window_dir]
    )
    window_id = made.output.strip()
    if not window_id.startswith("@"):
        raise Failure(REASON_FAILED, f"tmux new-window on {box.name} gave no window id")
    # Marked before anything is typed: a later failure leaves a window that the next
    # open finds and only selects.
    await tmux(["set-option", "-w", "-t", window_id, CLAUDE_ID_OPTION, info.id])
    # Type the command literally (-l), then Enter as a separate key.
    await tmux(["send-keys", "-t", window_id, "-l", command])
    await tmux(["send-keys", "-t", window_id, "Enter"])
    await tmux(["select-window", "-t", window_id])
    await record_history(session, session_dir)
    await state.create_or_update_session_async(
        box_name=box.name,
        session_name=session,
        working_directory=session_dir,
        metadata=_session_metadata(info.id, window, info),
    )
    return APIClaudeOpenResult(
        box=box.name,
        session_name=session,
        working_directory=session_dir,
        window=window,
        already_open=False,
    )


async def _local_session_exists(session: str) -> bool:
    live = await discover_local_sessions()
    if session in live.names:
        return True
    if not live.complete:
        # A server could not be asked: the session may run there, and `new-session`
        # would start a second one.
        raise Failure(REASON_UNREACHABLE, "Could not list local tmux sessions")
    return False


async def _open_local(
    runner: BoxRunner, box: Box, session_id: str, command: str
) -> APIClaudeOpenResult:
    info = await asyncio.to_thread(get_claude_session, session_id)
    if info is None or not info.cwd:
        raise Failure(REASON_NOT_FOUND, "Claude session not found")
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
    runner: BoxRunner, box: Box, session_id: str, command: str
) -> APIClaudeOpenResult:
    """Open the session on the remote ``box``: its own ``tmux -L ts-<name>`` server,
    every value a quoted word (``BoxRunner``)."""
    try:
        info = await get_remote_claude_session(runner, box.name, session_id)
    except ClaudeBoxUnreadableError as exc:
        raise Failure(REASON_INVALID, str(exc)) from exc
    except ClaudeBoxReadError as exc:
        raise Failure(REASON_UNREACHABLE, str(exc)) from exc
    if info is None or not info.cwd:
        raise Failure(REASON_NOT_FOUND, "Claude session not found")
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


def get_router(deps: APIDependencies) -> APIRouter:
    router = APIRouter()

    @router.get("/claude/sessions", response_model=list[APIClaudeSession])
    async def list_sessions(
        box: str = Query("local", min_length=1, max_length=255),
        limit: int = Query(100, ge=1, le=500),
        since_days: float | None = Query(None, gt=0),
        application_config: AppConfig = Depends(deps.get_application_config),
    ) -> list[APIClaudeSession]:
        found = deps.get_box_or_404(application_config, box)
        if is_local(found):
            infos = await asyncio.to_thread(list_claude_sessions, limit, since_days)
        else:
            async with box_runner(deps, found, application_config) as runner:
                try:
                    infos = await list_remote_claude_sessions(runner, found.name, limit, since_days)
                except ClaudeBoxUnreadableError as exc:
                    raise Failure(REASON_INVALID, str(exc)) from exc
                except ClaudeBoxReadError as exc:
                    raise Failure(REASON_UNREACHABLE, str(exc)) from exc
        return [_api_session(info) for info in infos]

    @router.post("/claude/sessions/{session_id}/open", response_model=APIClaudeOpenResult)
    async def open_session(
        session_id: str,
        body: APIClaudeOpenRequest | None = None,
        application_config: AppConfig = Depends(deps.get_application_config),
    ) -> APIClaudeOpenResult:
        if not is_valid_session_id(session_id):
            raise Failure(REASON_INVALID, "Invalid Claude session id")

        command = _resolve_resume_command(body.command_template if body else None, session_id)
        found = deps.get_box_or_404(application_config, body.box if body else "local")
        async with box_runner(deps, found, application_config) as runner:
            if is_local(found):
                return await _open_local(runner, found, session_id, command)
            return await _open_remote(runner, found, session_id, command)

    return router
