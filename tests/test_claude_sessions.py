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

from sshler import claude_sessions as scanner
from sshler import ssh_pool, state
from sshler import tmux as tmux_module
from sshler.api import claude_sessions as claude_api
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


@pytest.fixture(autouse=True)
def _clear_scanner_cache():
    _clear_caches()
    yield
    _clear_caches()


def _write_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_jsonl(path: Path, objs: list[dict]) -> None:
    _write_lines(path, [json.dumps(obj) for obj in objs])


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
    giant = json.dumps(
        {
            "type": "assistant",
            "sessionId": UUID_C,
            "message": {"role": "assistant", "content": "x" * 2_000_000},
        }
    )
    _write_lines(
        path,
        [
            json.dumps(
                {
                    "type": "user",
                    "promptSource": "typed",
                    "cwd": "/p",
                    "message": {"role": "user", "content": "first"},
                    "sessionId": UUID_C,
                }
            ),
            giant,
            json.dumps({"type": "custom-title", "customTitle": "survived", "sessionId": UUID_C}),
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
            json.dumps({"type": "mode", "mode": "normal", "sessionId": UUID_D}),
            "this is not json {{{",
            "",
            json.dumps(
                {
                    "type": "user",
                    "promptSource": "typed",
                    "cwd": "/proj/d",
                    "message": {"role": "user", "content": "good prompt D"},
                    "sessionId": UUID_D,
                }
            ),
            json.dumps({"type": "ai-title", "aiTitle": "Title D", "sessionId": UUID_D}),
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


@pytest.fixture
def tmux_spy(monkeypatch):
    """Patch tmux + persistence; record every interaction. No real tmux."""
    runs: list[tuple[str, list[str]]] = []
    created: list[dict] = []
    live: set[str] = set()  # live tmux sessions
    windows: set[str] = set()  # window names in the (single) session under test

    async def fake_run(name, args):
        runs.append((name, list(args)))

    async def fake_discover():
        return LiveSessions(frozenset(live))

    async def fake_windows(session):
        return set(windows)

    async def fake_configure(session):
        return None

    async def fake_record(name, directory):
        return None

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

    monkeypatch.setattr(claude_api, "_run_local_tmux_command", fake_run)
    monkeypatch.setattr(claude_api, "discover_local_sessions", fake_discover)
    monkeypatch.setattr(claude_api, "list_local_window_names", fake_windows)
    monkeypatch.setattr(claude_api, "_configure_tmux_bindings", fake_configure)
    monkeypatch.setattr(claude_api, "record_ts_history", fake_record)
    monkeypatch.setattr(state, "create_or_update_session_async", fake_create)

    return {"runs": runs, "created": created, "live": live, "windows": windows}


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
    resp = client.post("/api/v1/claude/sessions/not-a-uuid/open", headers=_headers())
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
        resp = client.post(f"/api/v1/claude/sessions/{UUID_A}{suffix}/open", headers=_headers())
        assert resp.status_code == 400
        assert resp.json()["detail"] == "Invalid Claude session id"
    assert tmux_spy["runs"] == []
    assert tmux_spy["created"] == []
    # Positive control: the same id without the suffix is a real session.
    ok = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers())
    assert ok.status_code == 200
    assert len(tmux_spy["created"]) == 1


def test_open_unknown_id_returns_404(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.post(f"/api/v1/claude/sessions/{UUID_C}/open", headers=_headers())
    assert resp.status_code == 404
    assert tmux_spy["runs"] == []


def test_open_spawns_and_sends_resume(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    resp = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 200
    body = resp.json()
    session = body["session_name"]
    window = body["window"]
    assert body["box"] == "local"
    assert body["working_directory"] == str(work)
    assert session == "work"  # ts basename of the dir (no hash)
    assert window == f"cl-work-sessi-{UUID_A.replace('-', '')[:4]}"  # slug of title "Work Session"
    assert body["already_open"] is False
    target = f"{session}:{window}"

    # dir session created, then the conversation's own window inside it.
    assert (session, ["new-session", "-d", "-s", session, "-c", str(work)]) in tmux_spy["runs"]
    new_window = (session, ["new-window", "-t", session, "-n", window, "-c", str(work)])
    assert new_window in tmux_spy["runs"]
    # resume typed into that window literally, then Enter, then focus it.
    resume_keys = (session, ["send-keys", "-t", target, "-l", f"claude --resume {UUID_A}"])
    assert resume_keys in tmux_spy["runs"]
    assert (session, ["send-keys", "-t", target, "Enter"]) in tmux_spy["runs"]
    assert (session, ["select-window", "-t", target]) in tmux_spy["runs"]

    # Persisted as a claude-kind session under the dir session name.
    assert len(tmux_spy["created"]) == 1
    record = tmux_spy["created"][0]
    assert record["box"] == "local"
    assert record["session_name"] == session
    assert record["metadata"]["kind"] == "claude"
    assert record["metadata"]["claude_session_id"] == UUID_A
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

    resp = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 200
    body = resp.json()
    session = body["session_name"]
    window = body["window"]
    # Session name + persisted dir are the repo root (the tmux session it groups
    # under), NOT the subdir.
    assert session == "myrepo"
    assert body["working_directory"] == str(repo)
    target = f"{session}:{window}"
    # But the window's shell starts in the EXACT subdir so `claude --resume` (which
    # is cwd-scoped) can find the session; the repo-root session is created first.
    assert (session, ["new-session", "-d", "-s", session, "-c", str(repo)]) in tmux_spy["runs"]
    sub_window = (session, ["new-window", "-t", session, "-n", window, "-c", str(sub)])
    assert sub_window in tmux_spy["runs"]
    resume_keys = (session, ["send-keys", "-t", target, "-l", f"claude --resume {UUID_A}"])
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
        f"/api/v1/claude/sessions/{UUID_A}/open",
        headers=_headers(),
        json={"command_template": "claudeee --resume {id} --foo"},
    )
    assert resp.status_code == 200
    body = resp.json()
    target = f"{body['session_name']}:{body['window']}"
    # The {id} placeholder is replaced with the validated UUID; the rest is typed verbatim.
    assert (
        body["session_name"],
        ["send-keys", "-t", target, "-l", f"claudeee --resume {UUID_A} --foo"],
    ) in tmux_spy["runs"]


def test_open_rejects_template_without_id_placeholder(tmp_path, monkeypatch, tmux_spy):
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))
    resp = client.post(
        f"/api/v1/claude/sessions/{UUID_A}/open",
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
        f"/api/v1/claude/sessions/{UUID_A}/open",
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

    a = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers()).json()
    b = client.post(f"/api/v1/claude/sessions/{UUID_B}/open", headers=_headers()).json()

    assert a["session_name"] == b["session_name"] == "work"  # same dir session
    assert a["window"] != b["window"]  # distinct windows
    # slug of title "Work Session"
    assert a["window"] == f"cl-work-sessi-{UUID_A.replace('-', '')[:4]}"
    # slug of title "two" (first-prompt fallback)
    assert b["window"] == f"cl-two-{UUID_B.replace('-', '')[:4]}"


def test_open_reselects_existing_window(tmp_path, monkeypatch, tmux_spy):
    """Re-opening a conversation whose window already exists selects it and does
    NOT re-type the resume command (never disturb a running claude)."""
    work = tmp_path / "work"
    work.mkdir()
    (work / ".git").mkdir()  # make it its own repo root (repo_root == work)
    client = _make_client(tmp_path, monkeypatch, work_cwd=str(work))

    first = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers()).json()
    session, window = first["session_name"], first["window"]
    assert first["already_open"] is False
    assert len([r for r in tmux_spy["runs"] if r[1][:1] == ["send-keys"]]) == 2

    # Simulate the session live AND this window already present, then re-open.
    tmux_spy["runs"].clear()
    tmux_spy["created"].clear()
    tmux_spy["live"].add(session)
    tmux_spy["windows"].add(window)

    second = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers())
    assert second.status_code == 200
    body = second.json()
    assert body["already_open"] is True
    assert body["session_name"] == session
    assert body["window"] == window
    # Selected the existing window; nothing spawned, typed, or persisted.
    assert (session, ["select-window", "-t", f"{session}:{window}"]) in tmux_spy["runs"]
    assert not any(r[1][:1] == ["send-keys"] for r in tmux_spy["runs"])
    assert not any(r[1][:1] == ["new-window"] for r in tmux_spy["runs"])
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

    resp = client.get("/api/v1/claude/sessions", headers=_headers())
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

    resp = client.get("/api/v1/claude/sessions", headers=_headers())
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
    resp = client.get("/api/v1/claude/sessions")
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

    monkeypatch.setattr(claude_api, "discover_local_sessions", incomplete)

    resp = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers())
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

    monkeypatch.setattr(claude_api, "discover_local_sessions", incomplete)

    resp = client.post(f"/api/v1/claude/sessions/{UUID_A}/open", headers=_headers())
    assert resp.status_code == 200
    assert not any(args[0] == "new-session" for _, args in tmux_spy["runs"])
    assert any(args[0] == "new-window" for _, args in tmux_spy["runs"])


# --------------------------------------------------------------------------- #
# The windows: a transcript is read as its head and its tail
# --------------------------------------------------------------------------- #

HEAD = scanner.HEAD_BYTES
TAIL = scanner.TAIL_BYTES


def _filler_line(length: int) -> bytes:
    """One assistant line of exactly ``length`` bytes, newline included (no title)."""
    stem = b'{"type":"assistant","pad":"'
    end = b'"}\n'
    return stem + b"x" * (length - len(stem) - len(end)) + end


def _line(obj: dict) -> bytes:
    return json.dumps(obj).encode() + b"\n"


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


def test_a_title_past_the_first_megabyte_is_found_reading_only_the_windows(
    tmp_path, monkeypatch, bytes_read
):
    """Regression: the reader streamed the whole file, so a 1.5 GB session was read
    in full on every refresh after it grew. Now only the head and tail are read, and
    the newest title (2.5 MB into a 3 MB file) is still found."""
    body = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "old"})
    body += _filler_line(1000) * 2500  # 2.5 MB of assistant lines
    body += _line({"type": "custom-title", "customTitle": "renamed late"})
    body += _filler_line(1000) * 500
    _transcript(tmp_path, monkeypatch, body)
    assert len(body) > 3_000_000

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "renamed late"
    assert info.cwd == "/w"
    assert info.version == "2.1.0"
    assert info.git_branch == "main"
    assert info.size_bytes == len(body)
    assert bytes_read[0] == HEAD + TAIL  # 1,310,720 bytes of a 3 MB file


def test_a_file_under_the_whole_limit_is_read_once_whole(tmp_path, monkeypatch, bytes_read):
    """At 1.25 MB or less the two windows would overlap: the file is read once."""
    body = _line(_HEADER) + _filler_line(1000) * 600
    body += _line({"type": "ai-title", "aiTitle": "middle"}) + _filler_line(1000) * 600
    _transcript(tmp_path, monkeypatch, body)
    assert len(body) <= scanner.WHOLE_LIMIT

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "middle"
    assert bytes_read[0] == len(body)


def test_a_line_cut_by_the_tail_edge_is_not_parsed(tmp_path, monkeypatch):
    """The tail starts inside a line whose cut-off end is itself a valid title line:
    parsing it would give the title FAKE. The cut line is dropped; REAL stays."""
    head = _line(_HEADER) + _line({"type": "custom-title", "customTitle": "REAL"})
    fake = b'{"type":"custom-title","customTitle":"FAKE"}'
    straddling = b'{"pad":"' + b"y" * 1000 + b'"} ' + fake + b"\n"
    # The tail is the last TAIL bytes: `fake`, its newline, then `after`.
    rest = TAIL - len(fake) - 1
    after = _filler_line(1000) * (rest // 1000 - 1) + _filler_line(1000 + rest % 1000)
    body = head + _filler_line(1000) * 300 + straddling + after
    assert len(body) > scanner.WHOLE_LIMIT
    assert body[len(body) - TAIL :].startswith(fake)
    _transcript(tmp_path, monkeypatch, body)

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "REAL"


def test_a_line_longer_than_the_tail_window_gives_nothing_from_the_tail(tmp_path, monkeypatch):
    body = _line(_HEADER) + _line({"type": "ai-title", "aiTitle": "from the head"})
    body += _filler_line(TAIL + 500_000)  # one line longer than the whole tail
    _transcript(tmp_path, monkeypatch, body)

    info = scanner.get_claude_session(UUID_A)

    assert info is not None
    assert info.title == "from the head"
    assert info.cwd == "/w"


@pytest.mark.parametrize(
    "head,tail,expected",
    [
        (b'{"a":1}\n{"b":2}\n', None, [b'{"a":1}', b'{"b":2}']),
        (b'{"a":1}\n{"b":2}', None, [b'{"a":1}', b'{"b":2}']),
        (b'{"a":1}\n{"cu', b't":1}\n{"z":9}\n', [b'{"a":1}', b'{"z":9}']),
        (b"no newline in the head", b"nor in the tail", []),
    ],
)
def test_window_lines(head, tail, expected):
    assert list(scanner.window_lines(head, tail)) == expected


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
)


class _FakeTmux:
    """The tmux of the remote box: sessions and their windows, every call logged."""

    def __init__(self) -> None:
        self.sessions: dict[str, list[str]] = {}
        self.calls: list[list[str]] = []

    def answer(self, words: list[str]) -> tuple[int, bytes]:
        assert words[1] == "-L" and words[2].startswith("ts-")
        args = words[3:]
        self.calls.append(args)
        if args[0] == "has-session":
            return (0 if args[2].removeprefix("=") in self.sessions else 1), b""
        if args[0] == "new-session":
            self.sessions[args[args.index("-s") + 1]] = []
            return 0, b""
        if args[0] == "list-windows":
            name = args[args.index("-t") + 1]
            if name not in self.sessions:
                return 1, b""
            return 0, "".join(f"{w}\n" for w in self.sessions[name]).encode()
        if args[0] == "new-window":
            self.sessions[args[args.index("-t") + 1]].append(args[args.index("-n") + 1])
        return 0, b""


class _RemoteBox:
    """An asyncssh server on its own event loop (so a sync test client can reach it)
    standing in for a remote box. A command line is split into words with ``shlex``
    and never handed to a shell: the reader's own scripts run as ``sh -c SCRIPT``
    with their arguments as words, ``test -d`` is answered in Python, tmux by
    ``_FakeTmux``; any other command answers 127. ``commands`` logs every word list."""

    def __init__(self, tmp_path: Path, claude_dir: Path, path: str) -> None:
        self.env = {"PATH": path, "HOME": str(tmp_path), "CLAUDE_CONFIG_DIR": str(claude_dir)}
        self.workdir = tmp_path / "remote-cwd"
        self.workdir.mkdir()
        self.tmux = _FakeTmux()
        self.commands: list[list[str]] = []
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
            status = child.returncode or 0
        process.stdout.write(out)
        process.exit(status)

    def reads(self) -> list[list[str]]:
        """The batched window reads, each the list of its file arguments."""
        return [w[7:] for w in self.commands if w[2:3] == [scanner.REMOTE_READ_SCRIPT]]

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


posix_box = pytest.mark.posix_only("a remote box whose reader runs POSIX sh and GNU find")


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

    resp = remote.client.get(f"/api/v1/claude/sessions?box={REMOTE_BOX}", headers=_headers())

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
    # One batched read; the big file through its windows, the others whole.
    reads = remote.box.reads()
    assert len(reads) == 1
    assert sorted(word[:2] for word in reads[0]) == ["p:", "w:", "w:", "w:"]


@posix_box
def test_remote_list_reads_only_changed_files_and_only_those_shown(remote):
    _build_corpus(remote.projects.parent)
    url = f"/api/v1/claude/sessions?box={REMOTE_BOX}"

    first = remote.client.get(url + "&limit=2", headers=_headers())
    second = remote.client.get(url + "&limit=2", headers=_headers())
    path_b = remote.projects / "-proj-one" / f"{UUID_B}.jsonl"
    _set_mtime(path_b, BASE_TIME + 250)
    third = remote.client.get(url, headers=_headers())

    assert [s["id"] for s in first.json()] == [UUID_A, UUID_B]
    assert second.json() == first.json()
    assert [s["id"] for s in third.json()] == [UUID_A, UUID_B, UUID_C]
    assert remote.box.reads() == [
        [f"w:{remote.projects}/-proj-one/{UUID_A}.jsonl", f"w:{path_b}"],
        # the second list read nothing; the third only B (changed) and C (now shown)
        [f"w:{path_b}", f"w:{remote.projects}/-proj-two/{UUID_C}.jsonl"],
    ]


@posix_box
def test_remote_since_days_is_applied_before_reading(remote, monkeypatch):
    _build_corpus(remote.projects.parent)
    import time as _time

    monkeypatch.setattr(_time, "time", lambda: BASE_TIME + 300 + 86400 * 0.5)

    resp = remote.client.get(
        f"/api/v1/claude/sessions?box={REMOTE_BOX}&since_days=0.5", headers=_headers()
    )

    assert [s["id"] for s in resp.json()] == [UUID_A]
    assert remote.box.reads() == [[f"w:{remote.projects}/-proj-one/{UUID_A}.jsonl"]]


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
    url = f"/api/v1/claude/sessions/{UUID_A}/open"
    body = {"box": REMOTE_BOX}

    first = remote.client.post(url, json=body, headers=_headers())
    calls_after_first = list(remote.box.tmux.calls)
    second = remote.client.post(url, json=body, headers=_headers())

    assert first.status_code == 200
    window = "cl-remote-wor-aaaa"
    assert first.json() == {
        "box": REMOTE_BOX,
        "session_name": "repo",
        "working_directory": str(repo),
        "window": window,
        "already_open": False,
    }
    target = f"repo:{window}"
    color = tmux_module._tmux_color_for_session("repo")
    assert calls_after_first == [
        ["has-session", "-t", "=repo"],
        ["new-session", "-d", "-s", "repo", "-c", str(repo)],
        ["bind-key", "c", "new-window", "-c", "#{pane_current_path}"],
        ["set-option", "-t", "repo", "status-style", f"bg={color},fg=colour231"],
        ["list-windows", "-t", "repo", "-F", "#{window_name}"],
        ["new-window", "-t", "repo", "-n", window, "-c", str(sub)],
        ["send-keys", "-t", target, "-l", f"claude --resume {UUID_A}"],
        ["send-keys", "-t", target, "Enter"],
        ["select-window", "-t", target],
    ]
    assert remote.created == [
        {
            "box": REMOTE_BOX,
            "session_name": "repo",
            "working_directory": str(repo),
            "metadata": {
                "kind": "claude",
                "claude_session_id": UUID_A,
                "window": window,
                "ai_title": "Remote Work",
            },
        }
    ]
    assert second.status_code == 200
    assert second.json()["already_open"] is True
    assert remote.box.tmux.calls[len(calls_after_first) :] == [
        ["has-session", "-t", "=repo"],
        ["list-windows", "-t", "repo", "-F", "#{window_name}"],
        ["select-window", "-t", target],
    ]
    assert len(remote.created) == 1


@posix_box
def test_remote_open_refuses_a_cwd_that_is_gone(remote, tmp_path):
    _remote_session(remote, tmp_path / "gone")
    resp = remote.client.post(
        f"/api/v1/claude/sessions/{UUID_A}/open", json={"box": REMOTE_BOX}, headers=_headers()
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

    listed = remote.client.get(f"/api/v1/claude/sessions?box={REMOTE_BOX}", headers=_headers())
    opened = remote.client.post(
        f"/api/v1/claude/sessions/{UUID_A}/open", json={"box": REMOTE_BOX}, headers=_headers()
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


_HISTORY = (claude_api.remote_ts_history_words("s", "/d")[2],)


@posix_box
def test_remote_open_refuses_a_bad_id_before_any_ssh_call(remote):
    resp = remote.client.post(
        "/api/v1/claude/sessions/not-a-uuid/open", json={"box": REMOTE_BOX}, headers=_headers()
    )
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Invalid Claude session id"
    assert remote.box.commands == []
    assert remote.box.connections == []


@posix_box
def test_an_unknown_box_is_not_found(remote):
    resp = remote.client.get("/api/v1/claude/sessions?box=nowhere", headers=_headers())
    assert resp.status_code == 404
    assert resp.json() == {"detail": "Box not found", "reason": "not_found"}


@posix_box
def test_an_unreachable_box_is_unreachable(remote):
    resp = remote.client.get("/api/v1/claude/sessions?box=lb-closed", headers=_headers())
    assert resp.status_code == 502
    assert resp.json()["reason"] == "unreachable"


@posix_box
def test_a_box_without_gnu_find_is_invalid(tmp_path, monkeypatch):
    """A ``find`` without ``-printf`` (busybox, BSD) refuses the listing."""
    stub = tmp_path / "stub-bin"
    stub.mkdir()
    (stub / "find").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    (stub / "find").chmod(0o755)
    env = _remote_env(tmp_path, monkeypatch, path=f"{stub}:{os.environ['PATH']}")
    try:
        _build_corpus(env.projects.parent)
        resp = env.client.get(f"/api/v1/claude/sessions?box={REMOTE_BOX}", headers=_headers())
    finally:
        env.client.close()
        env.box.close()
    assert resp.status_code == 400
    assert resp.json() == {
        "detail": "this box has no GNU find; Claude sessions can't be read here",
        "reason": "invalid",
    }
    assert env.box.reads() == []
