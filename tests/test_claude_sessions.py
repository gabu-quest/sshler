"""Tests for the Claude session scanner and dashboard endpoints.

The scanner reads transcript ``.jsonl`` files under ``CLAUDE_CONFIG_DIR`` and
the ``open`` endpoint resumes a session into a local tmux session. tmux and the
session-state persistence are patched so no real tmux server is touched.
"""

import asyncio
import json
import os
import shlex
import socket
import threading
from dataclasses import dataclass
from pathlib import Path

import asyncssh
import pytest
import yaml
from fastapi.testclient import TestClient
from platform_support import make_symlink

from sshler import agy_sessions, codex_sessions, ssh_pool, state
from sshler import claude_sessions as scanner
from sshler import tmux as tmux_module
from sshler.api import agent_sessions as sessions_api
from sshler.api.box_runner import LocalRunner, Ran, TmuxTimeoutError
from sshler.api.run_failures import ProgramNotFoundError
from sshler.ssh_pool import SSHConnectionPool
from sshler.tmux import LiveSessions
from sshler.webapp import ServerSettings, make_app

TEST_TOKEN = "claude-test-token"

UUID_A = "aaaaaaaa-0000-4000-8000-000000000001"
UUID_B = "bbbbbbbb-0000-4000-8000-000000000002"
UUID_C = "cccccccc-0000-4000-8000-000000000003"
UUID_D = "dddddddd-0000-4000-8000-000000000004"
UUID_E = "eeeeeeee-0000-4000-8000-000000000005"

BASE_TIME = 1_700_000_000.0


def _clear_caches() -> None:
    scanner._CACHE.clear()
    scanner._GIT_ROOT_CACHE.clear()
    scanner._REMOTE_CACHE.clear()
    scanner._REMOTE_GIT_ROOT_CACHE.clear()
    codex_sessions.clear_caches()
    agy_sessions.clear_caches()


@pytest.fixture(autouse=True)
def _clear_scanner_cache():
    _clear_caches()
    yield
    _clear_caches()


def _dumps(obj: dict) -> str:
    """One transcript line as Claude Code writes it: compact, its type first."""
    return json.dumps(obj, separators=(",", ":"))


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, objs: list[dict]) -> None:
    _write_lines(path, [_dumps(obj) for obj in objs])


def _set_mtime(path: Path, when: float) -> None:
    os.utime(path, (when, when))


# --------------------------------------------------------------------------- #
# Scanner
# --------------------------------------------------------------------------- #


def _build_corpus(root: Path) -> Path:
    """Write a deterministic corpus under <root>/projects and return projects dir."""
    projects = root / "projects"

    # Session A: early ai-title overridden by a final one BEYOND the head window
    # (65 filler lines > _HEAD_LINES), so only the tail read can capture it.
    filler = [
        {"type": "assistant", "sessionId": UUID_A, "message": {"role": "assistant", "content": []}}
        for _ in range(65)
    ]
    a_path = projects / "-proj-one" / f"{UUID_A}.jsonl"
    _write_jsonl(
        a_path,
        [
            {"type": "mode", "mode": "normal", "sessionId": UUID_A},
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": "/proj/one",
                "version": "2.1.0",
                "gitBranch": "main",
                "message": {"role": "user", "content": "first prompt A"},
                "sessionId": UUID_A,
            },
            {"type": "ai-title", "aiTitle": "Title A v1", "sessionId": UUID_A},
            *filler,
            {"type": "ai-title", "aiTitle": "Title A FINAL", "sessionId": UUID_A},
            {"type": "last-prompt", "lastPrompt": "last prompt A", "sessionId": UUID_A},
        ],
    )
    _set_mtime(a_path, BASE_TIME + 300)

    # Session B: no ai-title -> title falls back to last-prompt.
    b_path = projects / "-proj-one" / f"{UUID_B}.jsonl"
    _write_jsonl(
        b_path,
        [
            {"type": "mode", "mode": "normal", "sessionId": UUID_B},
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": "/proj/one",
                "message": {"role": "user", "content": "ignored first B"},
                "sessionId": UUID_B,
            },
            {"type": "last-prompt", "lastPrompt": "only last B", "sessionId": UUID_B},
        ],
    )
    _set_mtime(b_path, BASE_TIME + 200)

    # Session C: no ai-title, no last-prompt -> title falls back to first prompt.
    c_path = projects / "-proj-two" / f"{UUID_C}.jsonl"
    _write_jsonl(
        c_path,
        [
            {"type": "mode", "mode": "normal", "sessionId": UUID_C},
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": "/proj/two",
                "message": {"role": "user", "content": "the only prompt C"},
                "sessionId": UUID_C,
            },
        ],
    )
    _set_mtime(c_path, BASE_TIME + 100)
    return projects


def test_scanner_parses_title_prompt_cwd_branch(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _build_corpus(tmp_path)

    sessions = scanner.list_claude_sessions()
    assert len(sessions) == 3

    by_id = {s.id: s for s in sessions}
    a = by_id[UUID_A]
    assert a.title == "Title A FINAL"  # latest ai-title, captured via tail read
    assert a.last_prompt == "last prompt A"
    assert a.cwd == "/proj/one"
    assert a.git_branch == "main"
    assert a.version == "2.1.0"
    assert a.project_dir == "-proj-one"

    assert by_id[UUID_B].title == "only last B"  # falls back to last-prompt
    assert by_id[UUID_C].title == "the only prompt C"  # falls back to first prompt


def test_custom_title_takes_priority_over_ai_title(tmp_path, monkeypatch):
    """`/resume` shows the user's /rename (custom-title) over the auto aiTitle."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "-proj" / f"{UUID_A}.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": "/p",
                "message": {"role": "user", "content": "first"},
                "sessionId": UUID_A,
            },
            {"type": "ai-title", "aiTitle": "auto-generated-title", "sessionId": UUID_A},
            {"type": "custom-title", "customTitle": "camera", "sessionId": UUID_A},
        ],
    )
    session = scanner.get_claude_session(UUID_A)
    assert session is not None
    assert session.title == "camera"


def test_latest_custom_title_wins(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "-proj" / f"{UUID_B}.jsonl"
    _write_jsonl(
        path,
        [
            {"type": "custom-title", "customTitle": "old-name", "sessionId": UUID_B},
            {"type": "ai-title", "aiTitle": "auto", "sessionId": UUID_B},
            {"type": "custom-title", "customTitle": "new-name", "sessionId": UUID_B},
        ],
    )
    session = scanner.get_claude_session(UUID_B)
    assert session is not None
    assert session.title == "new-name"


def test_title_found_after_oversized_line(tmp_path, monkeypatch):
    """A giant tool-output line (larger than the read block, no newline within
    a block) must be skipped without breaking the scan — the title after it is
    still found, and header cwd from before it is retained."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "-proj" / f"{UUID_C}.jsonl"
    giant = _dumps(
        {
            "type": "assistant",
            "sessionId": UUID_C,
            "message": {"role": "assistant", "content": "x" * 2_000_000},
        }
    )
    _write_lines(
        path,
        [
            _dumps(
                {
                    "type": "user",
                    "promptSource": "typed",
                    "cwd": "/p",
                    "message": {"role": "user", "content": "first"},
                    "sessionId": UUID_C,
                }
            ),
            giant,
            _dumps({"type": "custom-title", "customTitle": "survived", "sessionId": UUID_C}),
        ],
    )
    session = scanner.get_claude_session(UUID_C)
    assert session is not None
    assert session.title == "survived"
    assert session.cwd == "/p"


def test_scanner_orders_by_last_active_desc(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _build_corpus(tmp_path)

    sessions = scanner.list_claude_sessions()
    assert [s.id for s in sessions] == [UUID_A, UUID_B, UUID_C]
    assert sessions[0].last_active == BASE_TIME + 300


def test_scanner_limit_caps_results(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _build_corpus(tmp_path)

    sessions = scanner.list_claude_sessions(limit=2)
    assert [s.id for s in sessions] == [UUID_A, UUID_B]


def test_scanner_since_days_filters_old(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    projects = _build_corpus(tmp_path)
    # An ancient session ~100 days before the corpus.
    old_path = projects / "-proj-two" / f"{UUID_E}.jsonl"
    _write_jsonl(
        old_path,
        [{"type": "ai-title", "aiTitle": "Ancient", "sessionId": UUID_E, "cwd": "/x"}],
    )
    _set_mtime(old_path, BASE_TIME - 100 * 86400)

    # Reference "now" is the newest corpus mtime; cutoff = now - 30 days excludes E.
    import time as _time

    monkeypatch.setattr(_time, "time", lambda: BASE_TIME + 300)
    sessions = scanner.list_claude_sessions(since_days=30)
    assert [s.id for s in sessions] == [UUID_A, UUID_B, UUID_C]


def test_scanner_skips_malformed_lines(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "-proj-d" / f"{UUID_D}.jsonl"
    _write_lines(
        path,
        [
            _dumps({"type": "mode", "mode": "normal", "sessionId": UUID_D}),
            "this is not json {{{",
            "",
            _dumps(
                {
                    "type": "user",
                    "promptSource": "typed",
                    "cwd": "/proj/d",
                    "message": {"role": "user", "content": "good prompt D"},
                    "sessionId": UUID_D,
                }
            ),
            _dumps({"type": "ai-title", "aiTitle": "Title D", "sessionId": UUID_D}),
        ],
    )

    session = scanner.get_claude_session(UUID_D)
    assert session is not None
    assert session.title == "Title D"
    assert session.cwd == "/proj/d"


def test_scanner_ignores_symlink_escape(tmp_path, monkeypatch):
    """A symlink under projects/ pointing outside must not be followed."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    projects = tmp_path / "projects"
    projects.mkdir(parents=True)
    # A transcript that lives OUTSIDE the projects tree.
    outside = tmp_path / "outside"
    outside.mkdir()
    _write_jsonl(
        outside / f"{UUID_E}.jsonl",
        [{"type": "ai-title", "aiTitle": "SECRET", "sessionId": UUID_E, "cwd": "/x"}],
    )
    # A symlink inside projects/ pointing at it — glob() would otherwise follow it.
    make_symlink(projects / "evil", outside, target_is_directory=True)

    assert scanner.list_claude_sessions() == []
    assert scanner.get_claude_session(UUID_E) is None


def test_repo_root_resolves_git_root_for_subdir(tmp_path, monkeypatch):
    """A session run in repo/sub reports repo_root=repo (matching /resume grouping)."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    scanner._GIT_ROOT_CACHE.clear()
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "server"
    sub.mkdir()

    path = tmp_path / "projects" / "-enc-a" / f"{UUID_A}.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": str(sub),
                "message": {"role": "user", "content": "hi"},
                "sessionId": UUID_A,
            },
            {"type": "ai-title", "aiTitle": "server session", "sessionId": UUID_A},
        ],
    )

    info = scanner.get_claude_session(UUID_A)
    assert info is not None
    # Exact cwd is preserved (resume lands in the subdir's own tmux session)…
    assert info.cwd == str(sub)
    # …but grouping collapses it under the repo root.
    assert info.repo_root == str(repo)


def test_repo_root_none_outside_git(tmp_path, monkeypatch):
    """A session with no .git anywhere up-tree reports repo_root=None.

    The recorded cwd is a synthetic absolute path that is NOT under the pytest
    tmp dir on purpose: this machine has a stray ``/tmp/.git``, and pytest's
    tmp_path lives under ``/tmp``, so a tmp-based cwd would (correctly) resolve
    to ``/tmp``. A path under a nonexistent root has no ``.git`` ancestor.
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    scanner._GIT_ROOT_CACHE.clear()

    path = tmp_path / "projects" / "-enc-b" / f"{UUID_B}.jsonl"
    _write_jsonl(
        path,
        [
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": "/nonexistent-sshler-test/lonely",
                "message": {"role": "user", "content": "hi"},
                "sessionId": UUID_B,
            },
        ],
    )

    info = scanner.get_claude_session(UUID_B)
    assert info is not None
    assert info.repo_root is None


@pytest.mark.parametrize(
    "value,expected",
    [
        (UUID_A, True),
        ("4BB8041B-F0BE-4E24-9372-52EAFA3468DB", True),  # uppercase ok
        ("not-a-uuid", False),
        ("../../etc/passwd", False),
        ("aaaaaaaa-0000-4000-8000-000000000001; rm -rf /", False),
        ("", False),
        # Mutations killed, case by case (checked by running each mutation):
        # "\n": ``match`` instead of ``fullmatch`` (``$`` accepts one trailing
        # newline), and any ``strip()``/``rstrip()`` before matching.
        (UUID_A + "\n", False),
        # "\r\n": ``strip()``/``rstrip()`` before matching only; plain ``match``
        # already rejects it, so this case does not kill that mutation.
        (UUID_A + "\r\n", False),
        # trailing / leading space: stripping spaces before matching only.
        (UUID_A + " ", False),
        (" " + UUID_A, False),
    ],
)
def test_is_valid_session_id(value, expected):
    assert scanner.is_valid_session_id(value) is expected


# --------------------------------------------------------------------------- #
# Endpoints
# --------------------------------------------------------------------------- #


class _FakeTmux:
    """tmux on one box: its sessions and their windows (id, name, Claude id mark),
    every call logged. ``failing`` names the subcommands that fail."""

    def __init__(self) -> None:
        self.sessions: dict[str, list[dict[str, str]]] = {}
        self.calls: list[list[str]] = []
        self.failing: set[str] = set()
        self._next = 0

    def window(self, session: str, name: str, mark: str = "", claude_mark: str = "") -> str:
        """Add a window (as tmux or an older sshler made it); its id. *mark* is its
        ``@sshler_session``, *claude_mark* the ``@sshler_claude_id`` of a 1.4.0 build."""
        window_id = f"@{self._next}"
        self._next += 1
        self.sessions.setdefault(session, []).append(
            {"id": window_id, "name": name, "mark": mark, "claude_mark": claude_mark}
        )
        return window_id

    def run(self, args: list[str]) -> tuple[int, bytes]:
        self.calls.append(args)
        if args[0] in self.failing:
            return 1, b""
        if args[0] == "has-session":
            return (0 if args[2].removeprefix("=") in self.sessions else 1), b""
        if args[0] == "new-session":
            self.sessions[args[args.index("-s") + 1]] = []
            return 0, b""
        if args[0] == "list-windows":
            name = args[args.index("-t") + 1]
            if name not in self.sessions:
                return 1, b""
            assert args[args.index("-F") + 1] == sessions_api._WINDOW_FORMAT
            lines = [
                f"{w['id']}\t{w['mark']}\t{w['claude_mark']}\t{w['name']}\n"
                for w in self.sessions[name]
            ]
            return 0, "".join(lines).encode()
        if args[0] == "new-window":
            window_id = self.window(args[args.index("-t") + 1], args[args.index("-n") + 1])
            return 0, (f"{window_id}\n" if "-P" in args else "").encode()
        if args[:2] == ["set-option", "-w"] and args[4] == sessions_api.SESSION_OPTION:
            for windows in self.sessions.values():
                for w in windows:
                    if w["id"] == args[3]:
                        w["mark"] = args[5]
        return 0, b""

    def answer(self, words: list[str]) -> tuple[int, bytes]:
        """A remote tmux command line, ``tmux -L ts-<name> ARGS``."""
        assert words[1] == "-L" and words[2].startswith("ts-")
        return self.run(words[3:])

    def windows(self, session: str) -> list[tuple[str, str]]:
        return [(w["name"], w["mark"]) for w in self.sessions.get(session, [])]


@pytest.fixture
def tmux_spy(monkeypatch):
    """The local box's tmux is a ``_FakeTmux`` (no real tmux); persistence is patched.
    ``runs`` logs ``(session, args)``; a session is live when the fake holds it."""
    fake = _FakeTmux()
    runs: list[tuple[str, list[str]]] = []
    created: list[dict] = []
    history: list[tuple[str, str]] = []

    async def fake_tmux(self, session, args, *, timeout=None):
        runs.append((session, list(args)))
        status, out = fake.run(list(args))
        return Ran(status, out.decode(), "")

    async def fake_discover():
        return LiveSessions(frozenset(fake.sessions))

    async def fake_record(name, directory):
        history.append((name, directory))

    async def fake_create(box_name, session_name, working_directory, metadata=None):
        created.append(
            {
                "box": box_name,
                "session_name": session_name,
                "working_directory": working_directory,
                "metadata": metadata or {},
            }
        )
        return None

    monkeypatch.setattr(LocalRunner, "tmux", fake_tmux)
    monkeypatch.setattr(sessions_api, "discover_local_sessions", fake_discover)
    monkeypatch.setattr(sessions_api, "record_ts_history", fake_record)
    monkeypatch.setattr(state, "create_or_update_session_async", fake_create)

    return {"runs": runs, "created": created, "fake": fake, "history": history}


def _make_client(tmp_path, monkeypatch, *, work_cwd: str) -> TestClient:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "boxes.yaml").write_text(
        yaml.safe_dump({"boxes": []}, sort_keys=False), encoding="utf-8"
    )
    monkeypatch.setenv("SSHLER_CONFIG_DIR", str(config_dir))

    claude_root = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_root))
    # One transcript whose cwd is a directory that actually exists.
    transcript = claude_root / "projects" / "-work" / f"{UUID_A}.jsonl"
    _write_jsonl(
        transcript,
        [
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": work_cwd,
                "message": {"role": "user", "content": "hi"},
                "sessionId": UUID_A,
            },
            {"type": "ai-title", "aiTitle": "Work Session", "sessionId": UUID_A},
        ],
    )
    return TestClient(make_app(ServerSettings(csrf_token=TEST_TOKEN)))


def _headers() -> dict[str, str]:
    return {"X-SSHLER-TOKEN": TEST_TOKEN}


def test_open_invalid_id_returns_400(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.post("/api/v1/agent-sessions/claude/not-a-uuid/open", headers=_headers())
    assert resp.status_code == 400
    assert tmux_spy["runs"] == []


def test_open_rejects_percent_encoded_newline_id(tmp_path, monkeypatch, tmux_spy):
    """Mutations killed: ``%0A`` kills ``_UUID_RE.match`` (``$`` allows a trailing newline)
    and ``strip()``; ``%20`` kills stripping spaces before validation only (plain ``match``
    rejects a trailing space, so ``%20`` does not kill that mutation).

    Each suffix decodes in the path param; the route must answer 400 (not 200 for
    the real session) and must not touch tmux.
    """
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    for suffix in ("%0A", "%20"):
        resp = client.post(
            f"/api/v1/agent-sessions/claude/{UUID_A}{suffix}/open", headers=_headers()
        )
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid Claude session id"
    assert tmux_spy["runs"] == []
    assert tmux_spy["created"] == []
    # Positive control: the same id without the suffix is a real session.
    ok = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())
    assert ok.status_code == 200
    assert len(tmux_spy["created"]) == 1


def test_open_unknown_id_returns_404(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_C}/open", headers=_headers())
    assert resp.status_code == 404
    assert tmux_spy["runs"] == []


def test_open_spawns_and_sends_resume(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 200
    body = resp.json()
    session = body["session_name"]
    window = body["window"]
    assert body["box"] == "local"
    assert body["working_directory"] == str(work)
    assert session == "work"  # ts basename of the dir (no hash)
    assert window == f"cl-work-sessi-{UUID_A.replace('-', '')[:4]}"  # slug of title "Work Session"
    assert body["already_open"] is False

    # The dir session is made and set up, then the conversation's own window inside
    # it, marked with the session id; the resume is typed into it literally, then
    # Enter, then it is focused.
    color = tmux_module._tmux_color_for_session(session)
    assert [args for _, args in tmux_spy["runs"]] == [
        ["new-session", "-d", "-s", session, "-c", str(work)],
        ["bind-key", "c", "new-window", "-c", "#{pane_current_path}"],
        ["set-option", "-t", session, "status-style", f"bg={color},fg=colour231"],
        ["list-windows", "-t", session, "-F", sessions_api._WINDOW_FORMAT],
        ["new-window", "-P", "-F", "#{window_id}", "-t", session, "-n", window, "-c", str(work)],
        ["set-option", "-w", "-t", "@0", sessions_api.SESSION_OPTION, f"claude:{UUID_A}"],
        ["send-keys", "-t", "@0", "-l", f"claude --resume {UUID_A}"],
        ["send-keys", "-t", "@0", "Enter"],
        ["select-window", "-t", "@0"],
    ]
    assert {name for name, _ in tmux_spy["runs"]} == {session}
    assert tmux_spy["history"] == [(session, str(work))]

    # Persisted as a claude-kind session under the dir session name.
    assert len(tmux_spy["created"]) == 1
    record = tmux_spy["created"][0]
    assert record["box"] == "local"
    assert record["session_name"] == session
    assert record["metadata"]["kind"] == "claude"
    assert record["metadata"]["session_id"] == UUID_A
    assert record["metadata"]["window"] == window


def test_open_resumes_subdir_session_into_repo_root(tmp_path, monkeypatch, tmux_spy):
    """A session that ran in repo/server resumes into the repo-ROOT tmux session
    (top-level session + shell), not the subdir's own session."""
    scanner._GIT_ROOT_CACHE.clear()
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "server"
    sub.mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(sub))

    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 200
    body = resp.json()
    session = body["session_name"]
    window = body["window"]
    # Session name + persisted dir are the repo root (the tmux session it groups
    # under), NOT the subdir.
    assert session == "myrepo"
    assert body["working_directory"] == str(repo)
    # But the window's shell starts in the EXACT subdir so `claude --resume` (which
    # is cwd-scoped) can find the session; the repo-root session is created first.
    assert (session, ["new-session", "-d", "-s", session, "-c", str(repo)]) in tmux_spy["runs"]
    sub_window = ["new-window", "-P", "-F", "#{window_id}", "-t", session, "-n", window]
    assert (session, [*sub_window, "-c", str(sub)]) in tmux_spy["runs"]
    resume_keys = (session, ["send-keys", "-t", "@0", "-l", f"claude --resume {UUID_A}"])
    assert resume_keys in tmux_spy["runs"]
    # Persisted under the repo-root session name.
    assert tmux_spy["created"][0]["session_name"] == "myrepo"
    assert tmux_spy["created"][0]["working_directory"] == str(repo)


def test_open_uses_custom_command_template(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    resp = client.post(
        f"/api/v1/agent-sessions/claude/{UUID_A}/open",
        headers=_headers(),
        json={"command_template": "claudeee --resume {id} --foo"},
    )
    assert resp.status_code == 200
    body = resp.json()
    # The {id} placeholder is replaced with the validated UUID; the rest is typed verbatim.
    assert (
        body["session_name"],
        ["send-keys", "-t", "@0", "-l", f"claudeee --resume {UUID_A} --foo"],
    ) in tmux_spy["runs"]


def test_open_rejects_template_without_id_placeholder(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.post(
        f"/api/v1/agent-sessions/claude/{UUID_A}/open",
        headers=_headers(),
        json={"command_template": "claude --continue"},
    )
    assert resp.status_code == 400
    assert tmux_spy["runs"] == []


def test_open_rejects_template_with_control_chars(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.post(
        f"/api/v1/agent-sessions/claude/{UUID_A}/open",
        headers=_headers(),
        json={"command_template": "claude --resume {id}\nrm -rf ~"},
    )
    assert resp.status_code == 400
    assert tmux_spy["runs"] == []


def test_open_same_session_distinct_windows_for_same_dir(tmp_path, monkeypatch, tmux_spy):
    """Two conversations in ONE dir → one shared session, two distinct windows."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    # Add a second transcript sharing the same cwd.
    second = tmp_path / "claude" / "projects" / "-work" / f"{UUID_B}.jsonl"
    _write_jsonl(
        second,
        [
            {
                "type": "user",
                "promptSource": "typed",
                "cwd": str(work),
                "message": {"role": "user", "content": "two"},
                "sessionId": UUID_B,
            }
        ],
    )

    a = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers()).json()
    b = client.post(f"/api/v1/agent-sessions/claude/{UUID_B}/open", headers=_headers()).json()

    assert a["session_name"] == b["session_name"] == "work"  # same dir session
    assert a["window"] != b["window"]  # distinct windows
    # slug of title "Work Session"
    assert a["window"] == f"cl-work-sessi-{UUID_A.replace('-', '')[:4]}"
    # slug of title "two" (first-prompt fallback)
    assert b["window"] == f"cl-two-{UUID_B.replace('-', '')[:4]}"


def _typed(runs: list[tuple[str, list[str]]]) -> list[str]:
    """The text typed into a window (``send-keys -l``), in order."""
    return [args[-1] for _, args in runs if args[:1] == ["send-keys"] and "-l" in args]


def test_open_reselects_existing_window(tmp_path, monkeypatch, tmux_spy):
    """Re-opening a conversation whose window already exists selects it and does
    NOT re-type the resume command (never disturb a running claude)."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    first = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers()).json()
    session, window = first["session_name"], first["window"]
    assert first["already_open"] is False
    runs_after_first = len(tmux_spy["runs"])

    second = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())
    assert second.status_code == 200
    body = second.json()
    assert body["already_open"] is True
    assert body["session_name"] == session
    assert body["window"] == window
    # Selected the existing window; nothing spawned, typed, or persisted.
    assert [args for _, args in tmux_spy["runs"][runs_after_first:]] == [
        ["list-windows", "-t", session, "-F", sessions_api._WINDOW_FORMAT],
        ["select-window", "-t", "@0"],
    ]
    assert _typed(tmux_spy["runs"]) == [f"claude --resume {UUID_A}"]
    assert len(tmux_spy["created"]) == 1


def test_open_twice_with_the_title_changed_between_gives_one_window(
    tmp_path, monkeypatch, tmux_spy
):
    """Regression (F10): the window was found by a name built from the title, so a
    title that changed between two opens (a rename, a new AI title) made a second
    window and typed ``claude --resume`` into it while the first still ran. The
    window is now found by its session-id mark."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    url = f"/api/v1/agent-sessions/claude/{UUID_A}/open"

    first = client.post(url, headers=_headers()).json()
    transcript = tmp_path / "claude" / "projects" / "-work" / f"{UUID_A}.jsonl"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_dumps({"type": "custom-title", "customTitle": "Renamed Later"}) + "\n")
    second = client.post(url, headers=_headers()).json()

    assert first["window"] == f"cl-work-sessi-{UUID_A.replace('-', '')[:4]}"
    assert second["already_open"] is True
    assert second["window"] == first["window"]
    assert tmux_spy["fake"].windows("work") == [(first["window"], f"claude:{UUID_A}")]
    assert _typed(tmux_spy["runs"]) == [f"claude --resume {UUID_A}"]


def test_open_selects_and_marks_a_window_an_older_sshler_opened(tmp_path, monkeypatch, tmux_spy):
    """A window from before the mark (named ``cl-<slug>-<4hex>``, any slug) is this
    session's: it is marked and selected, never typed into."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    fake = tmux_spy["fake"]
    fake.window("work", "zsh")
    fake.window("work", "cl-old-title-bbbb")  # another session's, by its id suffix
    old = fake.window("work", "cl-old-title-aaaa")

    body = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers()).json()

    assert body["already_open"] is True
    assert body["window"] == "cl-old-title-aaaa"
    assert old == "@2"
    assert fake.windows("work") == [
        ("zsh", ""),
        ("cl-old-title-bbbb", ""),
        ("cl-old-title-aaaa", f"claude:{UUID_A}"),
    ]
    assert [args for _, args in tmux_spy["runs"]][-2:] == [
        ["set-option", "-w", "-t", "@2", sessions_api.SESSION_OPTION, f"claude:{UUID_A}"],
        ["select-window", "-t", "@2"],
    ]
    assert _typed(tmux_spy["runs"]) == []
    assert tmux_spy["created"] == []


@pytest.mark.parametrize(
    "failure",
    [
        lambda: TmuxTimeoutError("tmux timed out"),
        lambda: ProgramNotFoundError("tmux", "local"),
    ],
    ids=["timeout", "error"],
)
def test_open_survives_a_failing_session_setup_command(tmp_path, monkeypatch, tmux_spy, failure):
    """Regression (N5): the setup commands are best effort, yet a timeout or error in
    one failed the open after the session was made."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    spied = LocalRunner.tmux

    async def failing_setup(self, session, args, *, timeout=None):
        if args[0] == "bind-key" or (args[0] == "set-option" and "status-style" in args):
            raise failure()
        return await spied(self, session, args, timeout=timeout)

    monkeypatch.setattr(LocalRunner, "tmux", failing_setup)

    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())

    assert resp.status_code == 200
    assert resp.json()["already_open"] is False
    assert ["send-keys", "-t", "@0", "Enter"] in [args for _, args in tmux_spy["runs"]]


def test_open_fails_when_the_window_list_fails(tmp_path, monkeypatch, tmux_spy):
    """Regression (F9): a failed ``list-windows`` was read as "not open", so the
    resume command was typed again. It fails the request; nothing is typed."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    tmux_spy["fake"].window("work", "zsh")
    tmux_spy["fake"].failing.add("list-windows")

    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())

    assert resp.status_code == 500
    assert resp.json() == {"detail": "tmux list-windows on local failed", "reason": "failed"}
    assert _typed(tmux_spy["runs"]) == []
    assert not any(args[0] == "new-window" for _, args in tmux_spy["runs"])
    assert tmux_spy["created"] == []


def test_list_endpoint_returns_sessions_sorted(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    # Add an older second session.
    older = tmp_path / "claude" / "projects" / "-work" / f"{UUID_B}.jsonl"
    _write_jsonl(
        older,
        [{"type": "ai-title", "aiTitle": "Older Session", "sessionId": UUID_B, "cwd": str(work)}],
    )
    _set_mtime(older, BASE_TIME)
    _set_mtime(tmp_path / "claude" / "projects" / "-work" / f"{UUID_A}.jsonl", BASE_TIME + 500)

    resp = client.get("/api/v1/agent-sessions?tool=claude", headers=_headers())
    assert resp.status_code == 200
    data = resp.json()
    assert [s["id"] for s in data] == [UUID_A, UUID_B]
    assert data[0]["title"] == "Work Session"
    assert data[1]["title"] == "Older Session"


def test_list_endpoint_forwards_repo_root(tmp_path, monkeypatch, tmux_spy):
    """The API response must carry repo_root end-to-end (guards the endpoint
    from silently dropping the field, which would make repo grouping inert)."""
    scanner._GIT_ROOT_CACHE.clear()
    repo = tmp_path / "myrepo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "server"
    sub.mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(sub))

    resp = client.get("/api/v1/agent-sessions?tool=claude", headers=_headers())
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["cwd"] == str(sub)
    assert data[0]["repo_root"] == str(repo)


def test_endpoints_require_token(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.get("/api/v1/agent-sessions?tool=claude")
    assert resp.status_code == 403


def test_open_answers_502_when_the_session_list_is_incomplete(tmp_path, monkeypatch, tmux_spy):
    """A listing that could not ask every tmux server must not lead to `new-session`:
    the session may already run on the server that was not asked."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    async def incomplete():
        return LiveSessions(frozenset(), complete=False)

    monkeypatch.setattr(sessions_api, "discover_local_sessions", incomplete)

    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 502
    assert resp.json() == {"detail": "Could not list local tmux sessions", "reason": "unreachable"}
    assert tmux_spy["runs"] == []
    assert tmux_spy["created"] == []


def test_open_seen_session_is_used_even_when_the_list_is_incomplete(
    tmp_path, monkeypatch, tmux_spy
):
    """A session that was seen needs no complete list: no `new-session`, the window opens."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    async def incomplete():
        return LiveSessions(frozenset({"work"}), complete=False)

    monkeypatch.setattr(sessions_api, "discover_local_sessions", incomplete)
    tmux_spy["fake"].window("work", "zsh")

    resp = client.post(f"/api/v1/agent-sessions/claude/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 200
    assert not any(args[0] == "new-session" for _, args in tmux_spy["runs"])
    assert any(args[0] == "new-window" for _, args in tmux_spy["runs"])


# --------------------------------------------------------------------------- #
# A transcript is read as its head and its newest title burst
# --------------------------------------------------------------------------- #

HEAD = scanner.HEAD_BYTES
SCAN = scanner.SCAN_BYTES
BLOCK = scanner._BACK_BLOCK
MB = 1024 * 1024


def _filler_line(length: int) -> bytes:
    """One assistant line of exactly ``length`` bytes, newline included (no title)."""
    stem = b'{"type":"assistant","pad":"'
    end = b'"}\n'
    return stem + b"x" * (length - len(stem) - len(end)) + end


def _line(obj: dict) -> bytes:
    return _dumps(obj).encode() + b"\n"


_HEADER = {
    "type": "user",
    "promptSource": "typed",
    "cwd": "/w",
    "version": "2.1.0",
    "gitBranch": "main",
    "message": {"role": "user", "content": "first typed"},
}


class _CountingFile:
    """A file handle that adds every byte it reads to ``counter[0]``."""

    def __init__(self, handle, counter: list[int]) -> None:
        self._handle = handle
        self._counter = counter

    def read(self, *args):
        data = self._handle.read(*args)
        self._counter[0] += len(data)
        return data

    def __getattr__(self, name):
        return getattr(self._handle, name)

    def __iter__(self):
        for line in self._handle:
            self._counter[0] += len(line)
            yield line

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._handle.close()


@pytest.fixture
def bytes_read(monkeypatch) -> list[int]:
    """How many bytes every ``Path.open`` handle read, in ``bytes_read[0]``."""
    counter = [0]
    real_open = Path.open

    def counting_open(self, *args, **kwargs):
        return _CountingFile(real_open(self, *args, **kwargs), counter)

    monkeypatch.setattr(Path, "open", counting_open)
    return counter


def _transcript(tmp_path: Path, monkeypatch, body: bytes) -> Path:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "projects" / "-w" / f"{UUID_A}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_a_title_past_the_first_megabyte_is_found(tmp_path, monkeypatch, bytes_read):
    """The newest title (2.5 MB into a 3 MB file, the last 0.5 MB without one) is
    found, reading the head and, backwards, only as far as the title's burst."""
    body = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "old"})
    body += _filler_line(1000) * 2500  # 2.5 MB of assistant lines
    burst = _line({"type": "last-prompt", "lastPrompt": "lp"})
    burst += _line({"type": "custom-title", "customTitle": "renamed late"})
    body += burst + _filler_line(1000) * 500
    _transcript(tmp_path, monkeypatch, body)
    assert len(body) > 3_000_000

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "renamed late"
    assert info.cwd == "/w"
    assert info.version == "2.1.0"
    assert info.git_branch == "main"
    assert info.size_bytes == len(body)
    # Back to the newline before the third line under the burst (a single line here).
    stop = len(body) - 500 * 1000 - len(burst) - 3 * 1000
    assert bytes_read[0] == HEAD + -(-(len(body) - stop + 1) // BLOCK) * BLOCK


def test_a_5_mb_deep_burst_of_a_20_mb_transcript_reads_about_5_mb(
    tmp_path, monkeypatch, bytes_read
):
    """The burst rule stops reading where the newest burst ends: about 5 MB of a
    20 MB file, not the 64 MB cap."""
    burst = _line({"type": "last-prompt", "lastPrompt": "lp"})
    burst += _line({"type": "custom-title", "customTitle": "renamed"})
    burst += _filler_line(1000) + _line({"type": "ai-title", "aiTitle": "by ai"})
    before = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "old"})
    before += _filler_line(1000) * 15_000
    body = before + burst + _filler_line(1000) * 5_000
    _transcript(tmp_path, monkeypatch, body)

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "renamed"
    # Reading stops at the third line under the burst; blocks are read from the end.
    stop = len(before) - 3 * 1000
    assert bytes_read[0] == HEAD + -(-(len(body) - stop + 1) // BLOCK) * BLOCK
    assert 5_000_000 < bytes_read[0] - HEAD < 5_000_000 + 2 * BLOCK  # 5 MB of filler


def _sparse_transcript(tmp_path: Path, monkeypatch, size: int, at: int, middle: bytes) -> Path:
    """A transcript of ``size`` bytes, most of it a hole of NUL bytes (no newline: one
    long line, never a title): ``_HEADER`` and a ``custom-title`` "REAL" first,
    ``middle`` written at offset ``at``, and its last bytes a newline then a filler
    line."""
    path = _transcript(tmp_path, monkeypatch, b"")
    end = b"\n" + _filler_line(1000)
    with path.open("r+b") as handle:
        handle.write(_line(_HEADER) + _line({"type": "custom-title", "customTitle": "REAL"}))
        handle.seek(at)
        handle.write(middle)
        handle.seek(size - len(end))
        handle.write(end)
    assert path.stat().st_size == size
    return path


def test_a_transcript_over_the_cap_is_read_back_no_further_than_the_cap(
    tmp_path, monkeypatch, bytes_read
):
    """The line under the burst is one long line (the hole) reaching past the cap:
    reading goes back to the cap and no further."""
    size = SCAN + 8 * MB
    late = b"\n" + _line({"type": "custom-title", "customTitle": "late"})
    _sparse_transcript(tmp_path, monkeypatch, size, size - 10_000, late)

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "late"
    assert info.cwd == "/w"
    assert bytes_read[0] == HEAD + SCAN + 1


def test_a_line_cut_by_the_scan_edge_is_not_parsed(tmp_path, monkeypatch):
    """The cap falls inside a line whose cut-off end is itself a valid title line:
    parsing it would give the title FAKE. The cut line is dropped; with no title line
    within the cap the title is the first typed prompt (REAL, in the head, is too far
    back to count)."""
    size = SCAN + 8 * MB
    fake = _line({"type": "custom-title", "customTitle": "FAKE"})
    _sparse_transcript(tmp_path, monkeypatch, size, size - SCAN, fake)  # a NUL before it

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "first typed"


def test_a_line_that_starts_at_the_scan_edge_is_read(tmp_path, monkeypatch):
    """The same place, but the byte before the cap is a newline: the line is whole
    and counts."""
    size = SCAN + 8 * MB
    edge = b"\n" + _line({"type": "custom-title", "customTitle": "EDGE"})
    _sparse_transcript(tmp_path, monkeypatch, size, size - SCAN - 1, edge)

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "EDGE"


@pytest.mark.parametrize(
    "data,expected",
    [
        (b'{"a":1}\n{"b":2}\n', [b'{"a":1}', b'{"b":2}']),
        (b'{"a":1}\n{"cut', [b'{"a":1}']),
        (b"no newline in the head", []),
    ],
)
def test_head_lines(data, expected):
    assert scanner.head_lines(data) == expected


_T = {
    "c": b'{"type":"custom-title","customTitle":"c"}',
    "c0": b'{"type":"custom-title","customTitle":"c0"}',
    "a": b'{"type":"ai-title","aiTitle":"a"}',
    "a0": b'{"type":"ai-title","aiTitle":"a0"}',
    "l": b'{"type":"last-prompt","lastPrompt":"l"}',
    "l0": b'{"type":"last-prompt","lastPrompt":"l0"}',
    "x": b'{"type":"assistant"}',
}


@pytest.mark.parametrize(
    "newest_first,expected,taken",
    [
        # Lines before the first title line are passed; the newest of each kind kept.
        (["x", "x", "a", "l", "x", "a0", "x", "x", "x", "c0"], ["a", "l"], 9),
        # Two title lines 3 lines apart are one burst; 4 apart are not.
        (["a", "x", "x", "l", "x", "x", "x", "c"], ["a", "l"], 7),
        # A burst of a lone last-prompt (the end of a turn) is passed; its line stays
        # the newest of its kind.
        (["x", "l", "x", "x", "x", "x", "a", "l0", "x", "x", "x", "c"], ["a", "l"], 11),
        # Without any custom- or ai-title, every line is taken.
        (["l", "x", "x", "x", "l0", "x", "x", "x", "x"], ["l"], 9),
        # A burst stops the read only when it holds a last-prompt and a custom or AI
        # title: a lone rename (or lone AI title) is kept and the read goes on, so
        # the older last-prompt is still found (N2, N3).
        (["c", "x", "x", "x", "x", "l0", "a0", "c0"], ["c", "a0", "l0"], 7),
        (["a", "x", "x", "x", "x", "l0", "c0", "a0"], ["c0", "a", "l0"], 7),
        # Once every kind is held, nothing more is taken.
        (["l", "c", "a", "c0", "x"], ["c", "a", "l"], 3),
        # A line holding a prefix further in is not a title line.
        (["a", b'{"x":1,"type":"custom-title"}', "x", "x"], ["a"], 4),
        ([], [], 0),
    ],
)
def test_burst_titles(newest_first, expected, taken):
    lines = [_T.get(line, line) if isinstance(line, str) else line for line in newest_first]
    seen: list[bytes] = []

    def given():
        for line in lines:
            seen.append(line)
            yield line

    assert scanner.burst_titles(given()) == [_T[name] for name in expected]
    assert len(seen) == taken


@pytest.mark.parametrize(
    "body,expected",
    [
        (b"a\nb\nc\n", [b"c", b"b", b"a"]),
        (b"a\nb\nunended", [b"b", b"a"]),
        (b"unended", []),
        (b"\n\n", [b"", b""]),
    ],
)
def test_lines_backward(tmp_path, body, expected):
    path = tmp_path / "t"
    path.write_bytes(body)
    with path.open("rb") as handle:
        assert list(scanner.lines_backward(handle, len(body))) == expected


def test_lines_backward_gives_a_long_line_once_as_empty_without_reading_it_all(
    tmp_path, bytes_read
):
    """Lines across block edges come back whole; a line longer than the title limit
    comes back once, empty, as soon as it is known to be too long."""
    long = b"L" * (4 * MB)
    tail = b"".join(b"%06d" % n + b"y" * 993 + b"\n" for n in range(200))  # 1000 B lines
    path = tmp_path / "t"
    path.write_bytes(b"first\n" + long + b"\n" + tail)
    size = path.stat().st_size

    with path.open("rb") as handle:
        lines = scanner.lines_backward(handle, size)
        newest = [next(lines) for _ in range(201)]
        read_then = bytes_read[0]
        rest = list(lines)

    assert newest[:200] == [b"%06d" % n + b"y" * 993 for n in reversed(range(200))]
    assert newest[200] == b""
    assert read_then <= len(tail) + scanner.TITLE_LINE_MAX + 2 * BLOCK
    assert rest == [b"first"]


def test_a_listing_with_an_error_line_mixed_in_reads_only_marked_records():
    mark = "f" * 32
    output = (
        "Welcome to the box!\n"
        f"{mark}\tB\t/home/u/.claude/projects\0"
        "find: '/home/u/.claude/projects/locked': Permission denied\n"
        f"{mark}\tF\t1700000000.5\t42\t-proj/{UUID_A}.jsonl\0"
        "garbage\tF\t1\t2\t-x/y.jsonl\0"
        f"{mark}\tF\tnot-a-time\t1\t-p/{UUID_B}.jsonl\0"
        f"{mark}\tF\t1700000001\t7\t-deep/sub/{UUID_C}.jsonl\0"
    )
    listed = scanner.parse_listing(output, mark)
    assert len(listed) == 1
    assert listed[0].path == f"/home/u/.claude/projects/-proj/{UUID_A}.jsonl"
    assert listed[0].project_dir == "-proj"
    assert listed[0].session_id == UUID_A
    assert listed[0].mtime == 1700000000.5
    assert listed[0].size == 42


# --------------------------------------------------------------------------- #
# A remote box, through a real SSH server on the loopback interface
# --------------------------------------------------------------------------- #

REMOTE_BOX = "lb-claude"
_SCRIPTS = (
    scanner.REMOTE_LIST_SCRIPT,
    scanner.REMOTE_READ_SCRIPT,
    scanner.REMOTE_GIT_ROOT_SCRIPT,
    codex_sessions.REMOTE_LIST_SCRIPT,
    codex_sessions.REMOTE_HEAD_SCRIPT,
    codex_sessions.REMOTE_FIRST_LINE_SCRIPT,
    codex_sessions.REMOTE_CAT_SCRIPT,
    agy_sessions.REMOTE_STAT_SCRIPT,
)


class _RemoteBox:
    """An asyncssh server on its own event loop (so a sync test client can reach it)
    standing in for a remote box. A command line is split into words with ``shlex``
    and never handed to a shell: the reader's own scripts run as ``sh -c SCRIPT``
    with their arguments as words, ``test -d`` is answered in Python, tmux by
    ``_FakeTmux``; any other command answers 127. ``commands`` logs every word list.
    ``status_of`` forces the exit status of a script; a script in ``cut`` sends only
    the first half of its output, as a connection lost part-way would. SFTP serves
    this machine's files, as the box's."""

    def __init__(self, tmp_path: Path, claude_dir: Path, path: str) -> None:
        self.env = {"PATH": path, "HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(claude_dir)}
        self.workdir = tmp_path / "remote-cwd"
        self.workdir.mkdir()
        self.tmux = _FakeTmux()
        self.commands: list[list[str]] = []
        self.status_of: dict[str, int] = {}
        self.cut: set[str] = set()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        keys = tmp_path / "keys"
        keys.mkdir()
        host_key = asyncssh.generate_private_key("ssh-ed25519")
        client_key = asyncssh.generate_private_key("ssh-ed25519")
        self.client_key = keys / "id_client"
        client_key.write_private_key(str(self.client_key))
        self.client_key.chmod(0o600)
        client_key.write_public_key(str(keys / "authorized_keys"))
        self.connections: list[asyncssh.SSHServerConnection] = []
        connections = self.connections

        class Tracked(asyncssh.SSHServer):
            def connection_made(self, conn: asyncssh.SSHServerConnection) -> None:
                connections.append(conn)

        self.server = self._run(
            asyncssh.listen(
                "127.0.0.1",
                0,
                server_factory=Tracked,
                server_host_keys=[host_key],
                authorized_client_keys=str(keys / "authorized_keys"),
                process_factory=self._answer,
                sftp_factory=True,  # the box's own file system, for the files copied off it
                encoding=None,
            )
        )
        self.port = self.server.get_port()
        self.known_hosts = keys / "known_hosts"
        public = host_key.export_public_key("openssh").decode().strip()
        self.known_hosts.write_text(f"[127.0.0.1]:{self.port} {public}\n", encoding="utf-8")

    def _run(self, awaitable):
        async def _await():
            return await awaitable

        return asyncio.run_coroutine_threadsafe(_await(), self.loop).result(timeout=30)

    async def _answer(self, process: asyncssh.SSHServerProcess) -> None:
        words = shlex.split(process.command)
        if words[-1:] == ["2>/dev/null"]:  # the runner drops the error output
            words = words[:-1]
        self.commands.append(words)
        status, out = 127, b""
        if words[0] == "tmux":
            status, out = self.tmux.answer(words)
        elif words[:2] == ["test", "-d"] and len(words) == 3:
            status = 0 if os.path.isdir(words[2]) else 1
        elif words[:2] == ["sh", "-c"] and words[2] in _SCRIPTS:
            child = await asyncio.create_subprocess_exec(
                *words,
                env=self.env,
                cwd=self.workdir,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            out, _ = await child.communicate()
            status = self.status_of.get(words[2], child.returncode or 0)
            if words[2] in self.cut:
                out = out[: len(out) // 2]
        process.stdout.write(out)
        process.exit(status)

    def reads(self) -> list[list[str]]:
        """The batched reads, each the list of the paths it read (the second of the two
        words of each file)."""
        return [w[11:][1::2] for w in self.commands if w[2:3] == [scanner.REMOTE_READ_SCRIPT]]

    def close(self) -> None:
        async def _close() -> None:
            for conn in self.connections:
                conn.close()
            self.server.close()
            await self.server.wait_closed()

        self._run(_close())
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=30)
        self.loop.close()


@dataclass
class _Remote:
    client: TestClient
    box: _RemoteBox
    projects: Path  # <remote claude dir>/projects
    created: list[dict]


def _remote_env(tmp_path, monkeypatch, path: str | None = None):
    claude_dir = tmp_path / "remote-claude"
    projects = claude_dir / "projects"
    projects.mkdir(parents=True)
    box = _RemoteBox(tmp_path, claude_dir, path or os.environ["PATH"])
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    entries = [
        {
            "name": REMOTE_BOX,
            "host": "127.0.0.1",
            "user": "tester",
            "port": box.port,
            "keyfile": str(box.client_key),
            "known_hosts": str(box.known_hosts),
        },
        {
            "name": "lb-closed",
            "host": "127.0.0.1",
            "user": "tester",
            "port": _closed_port(),
            "keyfile": str(box.client_key),
            "known_hosts": str(box.known_hosts),
        },
    ]
    (config_dir / "boxes.yaml").write_text(yaml.safe_dump({"boxes": entries}), encoding="utf-8")
    ssh_config = tmp_path / "ssh_config"
    ssh_config.write_text("", encoding="utf-8")
    monkeypatch.setenv("SSHLER_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("SSHLER_SSH_CONFIG", str(ssh_config))
    # The local box's transcripts are elsewhere: a remote answer never comes from here.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "local-claude"))
    monkeypatch.setattr(ssh_pool, "_global_pool", SSHConnectionPool())
    created: list[dict] = []

    async def fake_create(box_name, session_name, working_directory, metadata=None):
        created.append(
            {
                "box": box_name,
                "session_name": session_name,
                "working_directory": working_directory,
                "metadata": metadata or {},
            }
        )

    monkeypatch.setattr(state, "create_or_update_session_async", fake_create)
    client = TestClient(make_app(ServerSettings(csrf_token=TEST_TOKEN)))
    return _Remote(client=client, box=box, projects=projects, created=created)


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture
def remote(tmp_path, monkeypatch):
    env = _remote_env(tmp_path, monkeypatch)
    try:
        yield env
    finally:
        env.client.close()
        env.box.close()


posix_box = pytest.mark.posix_only("a remote box whose reader runs POSIX sh, GNU find and GNU tac")


@posix_box
def test_remote_list_reads_titles_in_priority_order(remote):
    _build_corpus(remote.projects.parent)
    big = remote.projects / "-proj-big" / f"{UUID_D}.jsonl"
    big.parent.mkdir()
    big.write_bytes(
        _line({**_HEADER, "cwd": "/proj/big"})
        + _filler_line(1000) * 2000
        + _line({"type": "ai-title", "aiTitle": "big tail title"})
    )
    _set_mtime(big, BASE_TIME + 400)

    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
    )

    assert resp.status_code == 200
    data = resp.json()
    assert [s["id"] for s in data] == [UUID_D, UUID_A, UUID_B, UUID_C]
    assert [s["title"] for s in data] == [
        "big tail title",
        "Title A FINAL",
        "only last B",
        "the only prompt C",
    ]
    assert data[1]["cwd"] == "/proj/one"
    assert data[1]["version"] == "2.1.0"
    assert data[1]["git_branch"] == "main"
    assert data[1]["last_prompt"] == "last prompt A"
    assert data[1]["project_dir"] == "-proj-one"
    assert data[1]["last_active"] == BASE_TIME + 300
    assert data[0]["size_bytes"] == big.stat().st_size
    assert data[1]["repo_root"] is None
    # One batched read of the four files.
    assert remote.box.reads() == [
        [
            str(big),
            f"{remote.projects}/-proj-one/{UUID_A}.jsonl",
            f"{remote.projects}/-proj-one/{UUID_B}.jsonl",
            f"{remote.projects}/-proj-two/{UUID_C}.jsonl",
        ]
    ]


@posix_box
def test_remote_list_reads_only_changed_files_and_only_those_shown(remote):
    _build_corpus(remote.projects.parent)
    url = f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}"

    first = remote.client.get(url + "&limit=2", headers=_headers())
    second = remote.client.get(url + "&limit=2", headers=_headers())
    path_b = remote.projects / "-proj-one" / f"{UUID_B}.jsonl"
    _set_mtime(path_b, BASE_TIME + 250)
    third = remote.client.get(url, headers=_headers())

    assert [s["id"] for s in first.json()] == [UUID_A, UUID_B]
    assert second.json() == first.json()
    assert [s["id"] for s in third.json()] == [UUID_A, UUID_B, UUID_C]
    assert remote.box.reads() == [
        [f"{remote.projects}/-proj-one/{UUID_A}.jsonl", str(path_b)],
        # the second list read nothing; the third only B (changed) and C (now shown)
        [str(path_b), f"{remote.projects}/-proj-two/{UUID_C}.jsonl"],
    ]


@posix_box
def test_remote_since_days_is_applied_before_reading(remote, monkeypatch):
    _build_corpus(remote.projects.parent)
    import time as _time

    monkeypatch.setattr(_time, "time", lambda: BASE_TIME + 300 + 86400 * 0.5)

    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}&since_days=0.5", headers=_headers()
    )

    assert [s["id"] for s in resp.json()] == [UUID_A]
    assert remote.box.reads() == [[f"{remote.projects}/-proj-one/{UUID_A}.jsonl"]]


def _remote_session(remote: _Remote, cwd: Path, title: str = "Remote Work") -> None:
    _write_jsonl(
        remote.projects / "-work" / f"{UUID_A}.jsonl",
        [{**_HEADER, "cwd": str(cwd)}, {"type": "ai-title", "aiTitle": title}],
    )


@posix_box
def test_remote_open_opens_the_window_then_only_selects_it(remote, tmp_path):
    repo = tmp_path / "remote-home" / "repo"
    (repo / ".git").mkdir(parents=True)
    sub = repo / "server"
    sub.mkdir()
    _remote_session(remote, sub)
    url = f"/api/v1/agent-sessions/claude/{UUID_A}/open"
    body = {"box": REMOTE_BOX}

    first = remote.client.post(url, json=body, headers=_headers())
    calls_after_first = list(remote.box.tmux.calls)
    second = remote.client.post(url, json=body, headers=_headers())

    assert first.status_code == 200
    window = "cl-remote-wor-aaaa"
    assert first.json() == {
        "tool": "claude",
        "box": REMOTE_BOX,
        "session_name": "repo",
        "working_directory": str(repo),
        "window": window,
        "already_open": False,
    }
    color = tmux_module._tmux_color_for_session("repo")
    assert calls_after_first == [
        ["has-session", "-t", "=repo"],
        ["new-session", "-d", "-s", "repo", "-c", str(repo)],
        ["bind-key", "c", "new-window", "-c", "#{pane_current_path}"],
        ["set-option", "-t", "repo", "status-style", f"bg={color},fg=colour231"],
        ["list-windows", "-t", "repo", "-F", sessions_api._WINDOW_FORMAT],
        ["new-window", "-P", "-F", "#{window_id}", "-t", "repo", "-n", window, "-c", str(sub)],
        ["set-option", "-w", "-t", "@0", sessions_api.SESSION_OPTION, f"claude:{UUID_A}"],
        ["send-keys", "-t", "@0", "-l", f"claude --resume {UUID_A}"],
        ["send-keys", "-t", "@0", "Enter"],
        ["select-window", "-t", "@0"],
    ]
    assert remote.created == [
        {
            "box": REMOTE_BOX,
            "session_name": "repo",
            "working_directory": str(repo),
            "metadata": {
                "kind": "claude",
                "session_id": UUID_A,
                "window": window,
                "title": "Remote Work",
            },
        }
    ]
    assert second.status_code == 200
    assert second.json()["already_open"] is True
    assert remote.box.tmux.calls[len(calls_after_first) :] == [
        ["has-session", "-t", "=repo"],
        ["list-windows", "-t", "repo", "-F", sessions_api._WINDOW_FORMAT],
        ["select-window", "-t", "@0"],
    ]
    assert len(remote.created) == 1


@posix_box
def test_remote_open_refuses_a_cwd_that_is_gone(remote, tmp_path):
    _remote_session(remote, tmp_path / "gone")
    resp = remote.client.post(
        f"/api/v1/agent-sessions/claude/{UUID_A}/open", json={"box": REMOTE_BOX}, headers=_headers()
    )
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Working directory no longer exists", "reason": "not_found"}
    assert remote.box.tmux.calls == []


@posix_box
def test_hostile_names_reach_the_box_as_words_and_nothing_runs(remote, tmp_path):
    """A project folder and a cwd with a space, a quote and ``$(...)``: listed and
    opened with each value as one word, and the ``$(...)`` never runs (its output
    would show in a path)."""
    hostile = "it's $(printf ran) x"
    repo = tmp_path / "remote-home" / f"repo {hostile}"
    (repo / ".git").mkdir(parents=True)
    cwd = repo / f"sub {hostile}"
    cwd.mkdir()
    folder = remote.projects / f"-p {hostile}"
    _write_jsonl(
        folder / f"{UUID_A}.jsonl",
        [{**_HEADER, "cwd": str(cwd)}, {"type": "ai-title", "aiTitle": "hostile"}],
    )

    listed = remote.client.get(
        f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
    )
    opened = remote.client.post(
        f"/api/v1/agent-sessions/claude/{UUID_A}/open", json={"box": REMOTE_BOX}, headers=_headers()
    )

    assert listed.status_code == 200
    data = listed.json()
    assert len(data) == 1
    assert data[0]["project_dir"] == f"-p {hostile}"
    assert data[0]["cwd"] == str(cwd)
    assert data[0]["repo_root"] == str(repo)
    assert opened.status_code == 200
    assert opened.json()["working_directory"] == str(repo)
    new_session = [c for c in remote.box.tmux.calls if c[0] == "new-session"]
    new_window = [c for c in remote.box.tmux.calls if c[0] == "new-window"]
    assert new_session[0][-2:] == ["-c", str(repo)]
    assert new_window[0][-2:] == ["-c", str(cwd)]
    assert ["test", "-d", str(cwd)] in remote.box.commands
    # Every script ran from its own fixed text; the values were only its arguments.
    for words in remote.box.commands:
        if words[0] == "sh":
            assert words[2] in (*_SCRIPTS, *_HISTORY)
    assert not any("ran" in path.name for path in remote.box.workdir.iterdir())


_HISTORY = (sessions_api.remote_ts_history_words("s", "/d")[2],)


@posix_box
def test_remote_open_refuses_a_bad_id_before_any_ssh_call(remote):
    resp = remote.client.post(
        "/api/v1/agent-sessions/claude/not-a-uuid/open",
        json={"box": REMOTE_BOX},
        headers=_headers(),
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid Claude session id"
    assert remote.box.commands == []
    assert remote.box.connections == []


@posix_box
def test_an_unknown_box_is_not_found(remote):
    resp = remote.client.get("/api/v1/agent-sessions?tool=claude&box=nowhere", headers=_headers())
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Box not found", "reason": "not_found"}


@posix_box
def test_an_unreachable_box_is_unreachable(remote):
    resp = remote.client.get("/api/v1/agent-sessions?tool=claude&box=lb-closed", headers=_headers())
    assert resp.status_code == 502
    assert resp.json()["reason"] == "unreachable"


@posix_box
@pytest.mark.parametrize("tool", ["find", "tac"])
def test_a_box_without_gnu_find_or_tac_is_invalid(tmp_path, monkeypatch, tool):
    """A ``find`` without ``-printf`` or a ``tac`` without ``-b`` (busybox, BSD)
    refuses the listing."""
    stub = tmp_path / "stub-bin"
    stub.mkdir()
    (stub / tool).write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (stub / tool).chmod(0o755)
    env = _remote_env(tmp_path, monkeypatch, path=f"{stub}:{os.environ['PATH']}")
    try:
        _build_corpus(env.projects.parent)
        resp = env.client.get(
            f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
        )
    finally:
        env.client.close()
        env.box.close()
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": "this box has no GNU find or tac; Claude sessions can't be read here",
        "reason": "invalid",
    }
    assert env.box.reads() == []


# --------------------------------------------------------------------------- #
# One title rule on both boxes
# --------------------------------------------------------------------------- #

BOTH_BOXES = ["local", pytest.param("remote", marks=posix_box)]


def _session_on(box: str, request, tmp_path, monkeypatch, body: bytes) -> dict:
    """The session the box's reader makes of a transcript ``body`` (id ``UUID_A``)."""
    if box == "local":
        _transcript(tmp_path, monkeypatch, body)
        info = scanner.get_claude_session(UUID_A)
        assert info is not None
        return {"title": info.title, "cwd": info.cwd, "last_prompt": info.last_prompt}
    remote = request.getfixturevalue("remote")
    path = remote.projects / "-w" / f"{UUID_A}.jsonl"
    path.parent.mkdir()
    path.write_bytes(body)
    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    return data[0]


@pytest.mark.parametrize("box", BOTH_BOXES)
def test_a_title_5_mb_before_the_end_of_a_20_mb_transcript_is_shown(
    box, request, tmp_path, monkeypatch
):
    """Regression (F1): only the last 1 MB was read for titles, so a session read in
    the middle of a long turn (6 MB between two title lines was measured) showed its
    AI title, or its first prompt, instead of its /rename title."""
    body = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "auto"})
    body += _filler_line(1000) * 15_000
    body += _line({"type": "custom-title", "customTitle": "renamed"})
    body += _filler_line(1000) * 5_000
    assert len(body) > 20_000_000

    session = _session_on(box, request, tmp_path, monkeypatch, body)

    assert session["title"] == "renamed"
    assert session["cwd"] == "/w"


@pytest.mark.parametrize("box", BOTH_BOXES)
def test_a_title_type_inside_a_line_does_not_count(box, request, tmp_path, monkeypatch):
    """Two later lines carry ``"type":"ai-title"`` but do not start with it: one in a
    tool output's string, one as a later key (JSON keeps the last, so the line parses
    as an AI title). Neither is a title line; REAL stays."""
    body = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "REAL"})
    body += _line({"type": "user", "toolUseResult": '{"type":"ai-title","aiTitle":"FAKE 1"}'})
    body += b'{"parentUuid":"p","type":"ai-title","aiTitle":"FAKE 2"}\n'

    session = _session_on(box, request, tmp_path, monkeypatch, body)

    assert session["title"] == "REAL"


@pytest.mark.parametrize("box", BOTH_BOXES)
def test_a_title_line_longer_than_the_limit_does_not_count(box, request, tmp_path, monkeypatch):
    body = _line(_HEADER) + _line({"type": "custom-title", "customTitle": "short"})
    body += _line({"type": "custom-title", "customTitle": "L" * scanner.TITLE_LINE_MAX})

    session = _session_on(box, request, tmp_path, monkeypatch, body)

    assert session["title"] == "short"


@pytest.mark.parametrize("box", BOTH_BOXES)
def test_a_file_shorter_than_the_head_keeps_its_unended_last_line_out(
    box, request, tmp_path, monkeypatch
):
    """The last line, still being written (no newline yet), never counts, even whole."""
    body = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "done"})
    body += _line({"type": "last-prompt", "lastPrompt": "lp"}) + _filler_line(100)
    body += b'{"type":"custom-title","customTitle":"unended"}'
    assert len(body) < HEAD

    session = _session_on(box, request, tmp_path, monkeypatch, body)

    assert session["title"] == "done"
    assert session["last_prompt"] == "lp"


@pytest.mark.parametrize("box", BOTH_BOXES)
def test_a_complete_title_line_before_an_unended_piece_counts(box, request, tmp_path, monkeypatch):
    """Regression (N1): on a remote box, ``tac`` joins the unended piece to the last
    complete line, and the script dropped that joined record, losing the line."""
    body = _line(_HEADER) + _line({"type": "custom-title", "customTitle": "old name"})
    body += _line({"type": "last-prompt", "lastPrompt": "older prompt"}) + _filler_line(100)
    body += _line({"type": "custom-title", "customTitle": "NEW NAME"})
    body += _line({"type": "last-prompt", "lastPrompt": "newest prompt"})
    body += b'{"type":"user","message":"still being wri'

    session = _session_on(box, request, tmp_path, monkeypatch, body)

    assert session["title"] == "NEW NAME"
    assert session["last_prompt"] == "newest prompt"


@pytest.mark.parametrize("box", BOTH_BOXES)
def test_a_lone_rename_burst_keeps_the_older_last_prompt(box, request, tmp_path, monkeypatch):
    """Regression (N2): a burst holding only a custom title stopped the read, so the
    row lost the last prompt the whole-file reader gives."""
    body = _line(_HEADER) + _line({"type": "last-prompt", "lastPrompt": "the prompt"})
    body += _line({"type": "ai-title", "aiTitle": "by ai"}) + _filler_line(100) * 5
    body += _line({"type": "custom-title", "customTitle": "renamed"}) + _filler_line(100) * 5

    session = _session_on(box, request, tmp_path, monkeypatch, body)

    assert session["title"] == "renamed"
    assert session["last_prompt"] == "the prompt"


# --------------------------------------------------------------------------- #
# A remote box's failures, and its window identity
# --------------------------------------------------------------------------- #


@posix_box
@pytest.mark.parametrize("how", ["cut", "status"])
def test_a_cut_read_answer_caches_nothing_and_fails(remote, how):
    """Regression (F4): the read's exit status and its ``end`` frame were never
    checked, so a cut answer was parsed and cached as if complete."""
    _build_corpus(remote.projects.parent)
    url = f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}"
    if how == "cut":
        remote.box.cut.add(scanner.REMOTE_READ_SCRIPT)
    else:
        remote.box.status_of[scanner.REMOTE_READ_SCRIPT] = 1

    failed = remote.client.get(url, headers=_headers())
    remote.box.cut.clear()
    remote.box.status_of.clear()
    after = remote.client.get(url, headers=_headers())

    assert failed.status_code == 502
    assert failed.json() == {
        "detail": f"could not read the Claude sessions on {REMOTE_BOX}",
        "reason": "unreachable",
    }
    assert [s["title"] for s in after.json()] == [
        "Title A FINAL",
        "only last B",
        "the only prompt C",
    ]
    # Nothing of the failed read was kept: the next list read all three again.
    assert [len(paths) for paths in remote.box.reads()] == [3, 3]


@posix_box
def test_a_failing_listing_is_unreachable(remote):
    """Regression (F5): a listing that failed for any reason but "no GNU find" was
    shown as "no Claude sessions"."""
    _build_corpus(remote.projects.parent)
    remote.box.status_of[scanner.REMOTE_LIST_SCRIPT] = 1

    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
    )

    assert resp.status_code == 502
    assert resp.json() == {
        "detail": f"could not list the Claude sessions on {REMOTE_BOX}",
        "reason": "unreachable",
    }
    assert remote.box.reads() == []


@posix_box
def test_a_failing_repo_root_command_caches_nothing(remote, tmp_path):
    """Regression (F5): a failed repo-root command cached "no repo" for every cwd it
    asked about, for the life of the process."""
    repo = tmp_path / "remote-home" / "repo"
    (repo / ".git").mkdir(parents=True)
    _remote_session(remote, repo)
    url = f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}"
    remote.box.status_of[scanner.REMOTE_GIT_ROOT_SCRIPT] = 1

    failed = remote.client.get(url, headers=_headers())
    remote.box.status_of.clear()
    after = remote.client.get(url, headers=_headers())

    assert failed.status_code == 502
    assert failed.json()["reason"] == "unreachable"
    assert scanner._REMOTE_GIT_ROOT_CACHE[(REMOTE_BOX, str(repo))] == str(repo)
    assert [s["repo_root"] for s in after.json()] == [str(repo)]


@posix_box
def test_a_symlinked_projects_folder_is_listed(remote, tmp_path):
    """Regression (F3): ``find "$base"`` does not follow a symlink given as its
    start, so a projects folder moved to another disk and linked listed nothing."""
    moved = tmp_path / "other-disk" / "projects"
    moved.mkdir(parents=True)
    remote.projects.rmdir()
    make_symlink(remote.projects, moved, target_is_directory=True)
    _build_corpus(moved.parent)

    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
    )

    assert resp.status_code == 200
    assert [s["id"] for s in resp.json()] == [UUID_A, UUID_B, UUID_C]


@posix_box
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads any file")
def test_an_unreadable_remote_transcript_is_dropped(remote):
    """Regression (F6): a transcript that could not be read became a row titled
    "(untitled session)" with no cwd; the local reader drops it, and so does this."""
    _build_corpus(remote.projects.parent)
    locked = remote.projects / "-proj-one" / f"{UUID_B}.jsonl"
    locked.chmod(0)
    try:
        resp = remote.client.get(
            f"/api/v1/agent-sessions?tool=claude&box={REMOTE_BOX}", headers=_headers()
        )
    finally:
        locked.chmod(0o600)

    assert resp.status_code == 200
    assert [s["id"] for s in resp.json()] == [UUID_A, UUID_C]


@posix_box
def test_remote_open_twice_with_the_title_changed_between_gives_one_window(remote, tmp_path):
    repo = tmp_path / "remote-home" / "repo"
    (repo / ".git").mkdir(parents=True)
    _remote_session(remote, repo, title="First Title")
    url = f"/api/v1/agent-sessions/claude/{UUID_A}/open"
    body = {"box": REMOTE_BOX}

    first = remote.client.post(url, json=body, headers=_headers()).json()
    transcript = remote.projects / "-work" / f"{UUID_A}.jsonl"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_dumps({"type": "ai-title", "aiTitle": "A New Title"}) + "\n")
    second = remote.client.post(url, json=body, headers=_headers()).json()

    assert first["window"] == "cl-first-titl-aaaa"
    assert second["already_open"] is True
    assert second["window"] == "cl-first-titl-aaaa"
    assert remote.box.tmux.windows("repo") == [("cl-first-titl-aaaa", f"claude:{UUID_A}")]
    typed = [c[-1] for c in remote.box.tmux.calls if c[0] == "send-keys" and "-l" in c]
    assert typed == [f"claude --resume {UUID_A}"]
