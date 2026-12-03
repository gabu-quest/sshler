"""Claude Code session dashboard endpoints.

Lists the resumable Claude sessions of one box (the local box by default, or any
remote box with GNU find; ``sshler.claude_sessions`` reads them) and resumes a
chosen one (``claude --resume <uuid>``) into a new window inside the directory's
``ts`` tmux session on that box, which the browser then attaches to via the
normal ``/ws/term`` flow. Only the box asked for is contacted.
"""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path

from fastapi import APIRouter, Depends, Query

from .. import state
from ..claude_sessions import (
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
    _configure_tmux_bindings,
    _run_local_tmux_command,
    discover_local_sessions,
    list_local_window_names,
    record_ts_history,
    remote_ts_history_words,
    tmux_session_setup_args,
    ts_session_name,
)
from .box_files import is_local
from .box_runner import BoxRunner, box_runner
from .dependencies import APIDependencies
from .failure import (
    REASON_FAILED,
    REASON_INVALID,
    REASON_NOT_FOUND,
    REASON_UNREACHABLE,
    Failure,
)
from .models import APIClaudeOpenRequest, APIClaudeOpenResult, APIClaudeSession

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
    suffix so multiple conversations in one directory don't collide."""
    return f"cl-{_slugify_title(title)}-{session_id.replace('-', '')[:4]}"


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


async def _open_remote(
    runner: BoxRunner, box: Box, session_id: str, command: str
) -> APIClaudeOpenResult:
    """Open (or select) the session's window on the remote ``box``, as the local open
    does: the repo root's ``ts`` session on its own ``tmux -L ts-<name>`` server, the
    window's cwd the session's exact cwd. Every value reaches the box as a quoted word
    (``BoxRunner``)."""
    try:
        info = await get_remote_claude_session(runner, box.name, session_id)
    except ClaudeBoxUnreadableError as exc:
        raise Failure(REASON_INVALID, str(exc)) from exc
    if info is None or not info.cwd:
        raise Failure(REASON_NOT_FOUND, "Claude session not found")
    session_dir = info.repo_root or info.cwd
    window_dir = info.cwd
    if (
        not window_dir.startswith("/")
        or not (
            await runner.run(["test", "-d", window_dir], folder=None, timeout=_CHECK_TIMEOUT)
        ).ok
    ):
        raise Failure(REASON_NOT_FOUND, "Working directory no longer exists")

    session = ts_session_name(session_dir)
    window = _window_name(session_id, info.title)
    target = f"{session}:{window}"

    async def tmux(args: list[str]) -> None:
        ran = await runner.tmux(session, args)
        if not ran.ok:
            raise Failure(REASON_FAILED, f"tmux {args[0]} on {box.name}: {ran.errors.strip()}")

    if not (await runner.tmux(session, ["has-session", "-t", f"={session}"])).ok:
        await tmux(["new-session", "-d", "-s", session, "-c", session_dir])
        for args in tmux_session_setup_args(session):
            await runner.tmux(session, args)

    listed = await runner.tmux(session, ["list-windows", "-t", session, "-F", "#{window_name}"])
    already_open = listed.ok and window in {line.strip() for line in listed.output.splitlines()}
    if already_open:
        await tmux(["select-window", "-t", target])
    else:
        await tmux(["new-window", "-t", session, "-n", window, "-c", window_dir])
        await tmux(["send-keys", "-t", target, "-l", command])
        await tmux(["send-keys", "-t", target, "Enter"])
        await tmux(["select-window", "-t", target])
        # Best-effort, as on the local box: a box without ts-add records nothing.
        try:
            await runner.run(
                remote_ts_history_words(session, session_dir),
                folder=None,
                timeout=_CHECK_TIMEOUT,
            )
        except Exception as exc:  # noqa: BLE001 - history is optional
            logger.debug("ts-add on %s failed: %s", box.name, exc)
        await state.create_or_update_session_async(
            box_name=box.name,
            session_name=session,
            working_directory=session_dir,
            metadata=_session_metadata(session_id, window, info),
        )
    return APIClaudeOpenResult(
        box=box.name,
        session_name=session,
        working_directory=session_dir,
        window=window,
        already_open=already_open,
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
        if not is_local(found):
            async with box_runner(deps, found, application_config) as runner:
                return await _open_remote(runner, found, session_id, command)

        info = await asyncio.to_thread(get_claude_session, session_id)
        if info is None or not info.cwd:
            raise Failure(REASON_NOT_FOUND, "Claude session not found")

        # The tmux SESSION is the repo root's, so a conversation that ran in a
        # subdirectory (e.g. repo/replay-server) lands as a tab in the repo's
        # top-level session, matching how the user organizes these. But the
        # window's shell must start in the session's EXACT cwd: `claude --resume
        # <uuid>` is cwd-scoped (it only finds sessions whose project folder maps
        # to the current directory), so running it from the repo root fails with
        # "No conversation found". `-c info.cwd` cd's the window there natively —
        # no shell escaping of the path required.
        session_dir = info.repo_root or info.cwd  # repo root → the tmux session
        window_dir = info.cwd  # exact cwd → where `claude --resume` actually runs
        if not Path(window_dir).is_dir():
            raise Failure(REASON_NOT_FOUND, "Working directory no longer exists")

        session = ts_session_name(session_dir)
        window = _window_name(session_id, info.title)
        target = f"{session}:{window}"

        # Ensure the repo-root session exists.
        live = await discover_local_sessions()
        if session not in live.names:
            if not live.complete:
                # A server could not be asked: the session may run there, and
                # `new-session` would start a second one.
                raise Failure(REASON_UNREACHABLE, "Could not list local tmux sessions")
            await _run_local_tmux_command(
                session, ["new-session", "-d", "-s", session, "-c", session_dir]
            )
            await _configure_tmux_bindings(session)

        # Idempotent + non-destructive: if this conversation already has a
        # window, just select it (never re-type into a running claude); the UI
        # toasts "already open". Otherwise open a new window and resume there.
        already_open = window in await list_local_window_names(session)
        if already_open:
            await _run_local_tmux_command(session, ["select-window", "-t", target])
        else:
            await _run_local_tmux_command(
                session, ["new-window", "-t", session, "-n", window, "-c", window_dir]
            )
            # Type the command literally (-l), then Enter as a separate key.
            await _run_local_tmux_command(session, ["send-keys", "-t", target, "-l", command])
            await _run_local_tmux_command(session, ["send-keys", "-t", target, "Enter"])
            await _run_local_tmux_command(session, ["select-window", "-t", target])
            await record_ts_history(session, session_dir)
            await state.create_or_update_session_async(
                box_name=found.name,
                session_name=session,
                working_directory=session_dir,
                metadata=_session_metadata(session_id, window, info),
            )

        return APIClaudeOpenResult(
            box=found.name,
            session_name=session,
            working_directory=session_dir,
            window=window,
            already_open=already_open,
        )

    return router
