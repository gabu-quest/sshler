# ruff: noqa: F811 - the fixtures imported from test_claude_sessions are used by name
"""The Codex and agy readers and the one Sessions contract (``/api/v1/agent-sessions``).

Fixtures are shaped like the real files: a Codex rollout's first line is its
``session_meta`` (id, cwd, CLI version, about 28 KB of instructions), then developer
messages, then the user message Codex injects (``AGENTS.md`` and the environment),
then the typed prompt; ``session_index.jsonl`` is an append-only log of
``{"id","thread_name","updated_at"}``. agy's ``conversation_summaries.db`` is a WAL
SQLite database with the real table's columns that are read.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from test_claude_sessions import (  # noqa: F401
    REMOTE_BOX,
    TEST_TOKEN,
    _clear_scanner_cache,
    posix_box,
    remote,
    tmux_spy,
)

from sshler import agy_sessions, codex_sessions
from sshler.agent_sessions import UNTITLED
from sshler.webapp import ServerSettings, make_app

CX_A = "01a23e0e-05ab-7712-8b9a-590b507f970b"
CX_B = "019c685f-f603-7622-a784-64b16e9a1f88"
CX_C = "01a1dc6a-2afa-70d1-b5ad-ab88c827f111"
CX_D = "2f7162f3-6f27-4622-bc02-682dead542a4"
AG_A = "ed3dd00a-35d2-4e06-a84e-8984a82fcd38"
AG_B = "22b07d56-4f4d-45f2-8135-73f114ed9e83"
AG_C = "cf5e69be-1d0b-4163-ae30-33aa668eacf7"
AG_D = "ed9fd63d-e78c-40b3-86a4-a229c34c5a3c"
AG_E = "07b6e9d9-8119-45ba-b937-5c2dae89e111"
AG_CHILD = "5b0c6f0e-7a2d-4c1e-9f3a-0d8e1b2c3d4e"

BASE_TIME = 1_765_000_000.0


def _headers() -> dict[str, str]:
    return {"X-SSHLER-TOKEN": TEST_TOKEN}


def _dumps(obj: dict) -> str:
    return json.dumps(obj, separators=(",", ":"))


# --------------------------------------------------------------------------- #
# Codex fixtures
# --------------------------------------------------------------------------- #


def _meta(session_id: str, cwd: str, *, pad: int = 28_000) -> dict:
    return {
        "timestamp": "2026-12-03T22:37:26.318Z",
        "type": "session_meta",
        "payload": {
            "session_id": session_id,
            "id": session_id,
            "cwd": cwd,
            "originator": "codex-tui",
            "cli_version": "0.172.0",
            "base_instructions": {"text": "x" * pad},
        },
    }


def _message(role: str, *texts: str) -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": role,
            "content": [{"type": "input_text", "text": text} for text in texts],
        },
    }


def _injected(cwd: str) -> dict:
    """The user-role message Codex injects before the first typed prompt."""
    return _message(
        "user",
        f"# AGENTS.md instructions for {cwd}\n\n<INSTRUCTIONS>\nBe terse.\n</INSTRUCTIONS>",
        f"<environment_context>\n  <cwd>{cwd}</cwd>\n</environment_context>",
    )


def _rollout(home: Path, day: str, session_id: str, lines: list[dict | str], mtime: float) -> Path:
    path = home / "sessions" / day / f"rollout-{day.replace('/', '-')}T07-37-16-{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    text = [line if isinstance(line, str) else _dumps(line) for line in lines]
    path.write_text("\n".join(text) + "\n", encoding="utf-8")
    os.utime(path, (mtime, mtime))
    return path


def _codex_corpus(home: Path, work: Path) -> None:
    """Four rollouts, newest first:

    * CX_A (BASE+400): named "Answer APK loading lag brief" in the index, renamed
      later in the index to "APK lag, second look"; a line that is not JSON between.
    * CX_B (BASE+300): no index name; the injected message, then the typed prompt
      "Fix the boss timer" (title).
    * CX_C (BASE+200): no prompt at all (a subagent): "(untitled session)".
    * CX_D (BASE+100): a 2025 rollout, first line a bare ``{"id":...}``; its typed
      prompt is an ``event_msg`` ``user_message``; no cwd (id from the file name).
    """
    developer = _message("developer", "You are Codex, an agent.")
    _rollout(
        home,
        "2026/12/04",
        CX_A,
        [_meta(CX_A, str(work)), developer, _injected(str(work)), _message("user", "Read it")],
        BASE_TIME + 400,
    )
    _rollout(
        home,
        "2026/12/04",
        CX_B,
        [
            _meta(CX_B, str(work / "sub")),
            {"type": "event_msg", "payload": {"type": "task_started"}},
            developer,
            _injected(str(work / "sub")),
            {"type": "turn_context", "payload": {}},
            _message("user", "Fix the boss timer"),
            _message("assistant", "On it."),
        ],
        BASE_TIME + 300,
    )
    _rollout(
        home,
        "2026/11/17",
        CX_C,
        [_meta(CX_C, str(work)), developer, _injected(str(work)), _message("assistant", "ok")],
        BASE_TIME + 200,
    )
    _rollout(
        home,
        "2025/09/05",
        CX_D,
        [
            {"id": CX_D, "timestamp": "2025-09-05T09:39:55.378Z", "instructions": None},
            {"record_type": "state"},
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "<environment_context>x"}],
            },
            {"type": "event_msg", "payload": {"type": "user_message", "message": "Old prompt"}},
        ],
        BASE_TIME + 100,
    )
    index = [
        _dumps({"id": CX_A, "thread_name": "Answer APK loading lag brief", "updated_at": "a"}),
        "{not json",
        _dumps({"id": CX_A, "thread_name": "APK lag, second look", "updated_at": "b"}),
    ]
    (home / "session_index.jsonl").write_text("\n".join(index) + "\n", encoding="utf-8")


def _work(root: Path) -> Path:
    work = root / "work"
    (work / ".git").mkdir(parents=True)
    (work / "sub").mkdir()
    return work


# --------------------------------------------------------------------------- #
# agy fixtures
# --------------------------------------------------------------------------- #

_AGY_TABLE = (
    "CREATE TABLE `conversation_summaries` (`conversation_id` text,"
    '`title` text NOT NULL DEFAULT "",`preview` text NOT NULL DEFAULT "",'
    "`step_count` integer NOT NULL DEFAULT 0,`last_modified_time` datetime NOT NULL,"
    '`workspace_uris` text NOT NULL,`status` text NOT NULL DEFAULT "",'
    '`parent_conversation_id` text NOT NULL DEFAULT "",'
    "PRIMARY KEY (`conversation_id`))"
)


def _agy_row(
    conversation_id: str, title: str, preview: str, modified: str, uris: str, parent: str = ""
) -> tuple:
    return (conversation_id, title, preview, 3, modified, uris, "CASCADE_RUN_STATUS_IDLE", parent)


def _agy_db(folder: Path, work: Path) -> Path:
    """A WAL database of five conversations; AG_E is committed to the WAL only (the
    connection closes without a checkpoint, as while agy runs).

    Newest first: AG_E (12:50, in the WAL only), AG_A (12:43, title, cwd work),
    AG_B (11:00, no title: its preview; a Windows ``file:///C:/...`` workspace),
    AG_C (10:00, empty workspace list), AG_D (09:00, workspace not JSON). AG_CHILD
    (12:45) is a research agent AG_A started (``parent_conversation_id`` AG_A): agy's,
    not the user's, so never listed.
    """
    folder.mkdir(parents=True, exist_ok=True)
    db = folder / agy_sessions.DB_NAME
    connection = sqlite3.connect(db)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute(_AGY_TABLE)
    uri = (work.as_uri(),)
    rows = [
        _agy_row(
            AG_A,
            "Self-Explanatory Screens Plan",
            "p",
            "2026-12-06 12:43:06.349409168+00:00",
            json.dumps([*uri, "file:///elsewhere"]),
        ),
        _agy_row(
            AG_B, "", "Neon Topic 17", "2026-12-06 11:00:00+00:00", '["file:///C:/Users/Me%20Two"]'
        ),
        _agy_row(AG_C, "Empty", "", "2026-12-06 10:00:00+00:00", "[]"),
        _agy_row(AG_D, "Broken", "", "2026-12-06 09:00:00+00:00", "not json"),
        _agy_row(
            AG_CHILD, "Research", "", "2026-12-06 12:45:00+00:00", json.dumps(uri), parent=AG_A
        ),
    ]
    connection.executemany("INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)", rows)
    connection.commit()
    connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    connection.setconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE, True)
    connection.execute(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?,?)",
        _agy_row(AG_E, "Only in the WAL", "", "2026-12-06 12:50:00+00:00", json.dumps(uri)),
    )
    connection.commit()
    connection.close()
    assert (folder / agy_sessions.WAL_NAME).stat().st_size > 0
    return db


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in sorted(folder.iterdir())}


# --------------------------------------------------------------------------- #
# The local box
# --------------------------------------------------------------------------- #


@pytest.fixture
def local_env(tmp_path, monkeypatch):
    """A local box whose home is a temp folder (Codex, agy and Claude all read it)."""
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / ".claude"))
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "boxes.yaml").write_text(yaml.safe_dump({"boxes": []}), encoding="utf-8")
    monkeypatch.setenv("SSHLER_CONFIG_DIR", str(config_dir))
    return home


def _client() -> TestClient:
    return TestClient(make_app(ServerSettings(csrf_token=TEST_TOKEN)))


def _rows(data: list[dict]) -> list[tuple]:
    return [(row["tool"], row["id"], row["title"], row["cwd"], row["repo_root"]) for row in data]


def test_codex_list_on_the_local_box(local_env, tmp_path):
    work = _work(tmp_path)
    _codex_corpus(local_env / ".codex", work)
    resp = _client().get("/api/v1/agent-sessions?tool=codex", headers=_headers())
    assert resp.status_code == 200
    data = resp.json()
    assert _rows(data) == [
        ("codex", CX_A, "APK lag, second look", str(work), str(work)),
        ("codex", CX_B, "Fix the boss timer", str(work / "sub"), str(work)),
        ("codex", CX_C, UNTITLED, str(work), str(work)),
        ("codex", CX_D, "Old prompt", "", None),
    ]
    assert [row["last_active"] for row in data] == [BASE_TIME + t for t in (400, 300, 200, 100)]
    assert [row["version"] for row in data] == ["0.172.0", "0.172.0", "0.172.0", None]
    assert [row["git_branch"] for row in data] == [None, None, None, None]
    assert data[0]["project_dir"] == "2026/12/04"
    assert data[3]["project_dir"] == "2025/09/05"


def test_codex_limit_and_since_days_apply_to_the_listing(local_env, tmp_path, monkeypatch):
    _codex_corpus(local_env / ".codex", _work(tmp_path))
    monkeypatch.setattr(codex_sessions.time, "time", lambda: BASE_TIME + 400 + 0.5 * 86400)
    read: list[str] = []
    real = codex_sessions.parse_head

    def spy(head: bytes, name: str):
        read.append(name)
        return real(head, name)

    monkeypatch.setattr(codex_sessions, "parse_head", spy)
    sessions = codex_sessions.list_codex_sessions(limit=2, since_days=1)
    assert [info.id for info in sessions] == [CX_A, CX_B]
    assert len(read) == 2


def test_codex_index_rename_is_read_again_when_the_index_changes(local_env, tmp_path):
    home = local_env / ".codex"
    _codex_corpus(home, _work(tmp_path))
    assert codex_sessions.list_codex_sessions()[1].title == "Fix the boss timer"
    with (home / "session_index.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(_dumps({"id": CX_B, "thread_name": "Boss timer", "updated_at": "c"}) + "\n")
    assert codex_sessions.list_codex_sessions()[1].title == "Boss timer"


def test_codex_first_line_over_the_head_gives_no_cwd(local_env, tmp_path):
    home = local_env / ".codex"
    _rollout(
        home,
        "2026/12/05",
        CX_A,
        [_meta(CX_A, "/w", pad=codex_sessions.HEAD_BYTES + 10), _message("user", "late")],
        BASE_TIME,
    )
    [info] = codex_sessions.list_codex_sessions()
    assert (info.id, info.cwd, info.title, info.version) == (CX_A, "", UNTITLED, None)


@pytest.mark.parametrize(
    "texts, expected",
    [
        (["# AGENTS.md instructions for /w\n\nx"], None),
        (["<environment_context>\n</environment_context>"], None),
        (["<user_instructions>\nx</user_instructions>"], None),
        (["# AGENTS.md instructions for /w", "real prompt"], "real prompt"),
        (["  typed <environment_context> later"], "typed <environment_context> later"),
    ],
)
def test_codex_injected_blocks_are_not_the_prompt(texts, expected):
    head = _dumps(_meta(CX_A, "/w", pad=10)) + "\n" + _dumps(_message("user", *texts)) + "\n"
    parsed = codex_sessions.parse_head(head.encode(), f"rollout-x-{CX_A}.jsonl")
    assert parsed is not None
    assert parsed.first_prompt == expected


def test_codex_index_lines_that_are_not_json_are_skipped():
    data = b'{"id":"A","thread_name":"one"}\n{oops\n[1]\n\xff\n{"id":"A","thread_name":"two"}\n'
    assert codex_sessions.parse_index(data) == {"a": "two"}


def test_agy_list_reads_the_wal_and_leaves_the_files_alone(local_env, tmp_path):
    work = _work(tmp_path)
    folder = local_env / ".gemini" / "antigravity-cli"
    _agy_db(folder, work)
    before = _snapshot(folder)
    resp = _client().get("/api/v1/agent-sessions?tool=agy", headers=_headers())
    assert resp.status_code == 200
    data = resp.json()
    assert _rows(data) == [
        # agy records the folder as a file URI, so a Windows cwd reads C:/..., as recorded.
        ("agy", AG_E, "Only in the WAL", work.as_posix(), str(work)),
        ("agy", AG_A, "Self-Explanatory Screens Plan", work.as_posix(), str(work)),
        ("agy", AG_B, "Neon Topic 17", "C:/Users/Me Two", None),
        ("agy", AG_C, "Empty", "", None),
        ("agy", AG_D, "Broken", "", None),
    ]
    assert data[1]["last_active"] == pytest.approx(1796560986.349409)
    assert [(row["size_bytes"], row["git_branch"]) for row in data] == [(0, None)] * 5
    assert _snapshot(folder) == before


def test_agy_without_a_database_lists_nothing(local_env):
    resp = _client().get("/api/v1/agent-sessions?tool=agy", headers=_headers())
    assert resp.status_code == 200
    assert resp.json() == []


@pytest.mark.parametrize(
    "raw, expected",
    [
        ('["file:///home/me/repo"]', "/home/me/repo"),
        ('["file:///home/me/a%20b%27c"]', "/home/me/a b'c"),
        ('["file:///C:/Users/Me"]', "C:/Users/Me"),
        ('["file:///c%3A/x"]', "c:/x"),
        ('["file://localhost/srv"]', "/srv"),
        ('["file://server/share"]', ""),
        ('["https://example.com/x"]', ""),
        ('["vscode-remote://ssh/x"]', ""),
        ("[]", ""),
        ("not json", ""),
        ('{"a": 1}', ""),
        ("[5]", ""),
        ('["file:///a%00b"]', ""),
    ],
)
def test_agy_workspace_cwd(raw, expected):
    assert agy_sessions.workspace_cwd(raw) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("2026-12-06 12:43:06.349409168+00:00", 1796560986.349409),
        ("2026-12-06T12:43:06Z", 1796560986.0),
        ("2026-12-06 21:43:06+09:00", 1796560986.0),
        ("2026-12-06 12:43:06", 1796560986.0),
        (1796560986, 1796560986.0),
        ("yesterday", 0.0),
    ],
)
def test_agy_stamp_seconds(raw, expected):
    assert agy_sessions.stamp_seconds(raw) == pytest.approx(expected)


# --------------------------------------------------------------------------- #
# The contract
# --------------------------------------------------------------------------- #


def test_the_tool_defaults_to_claude(local_env):
    project = local_env / ".claude" / "projects" / "-w"
    project.mkdir(parents=True)
    line = {"type": "user", "promptSource": "typed", "cwd": "/w", "message": {"content": "hi"}}
    (project / f"{CX_A}.jsonl").write_text(_dumps(line) + "\n", encoding="utf-8")
    resp = _client().get("/api/v1/agent-sessions", headers=_headers())
    assert resp.status_code == 200
    assert [(row["tool"], row["id"], row["title"]) for row in resp.json()] == [
        ("claude", CX_A, "hi")
    ]


def test_an_unknown_tool_is_not_found(local_env):
    client = _client()
    listed = client.get("/api/v1/agent-sessions?tool=gemini", headers=_headers())
    opened = client.post(f"/api/v1/agent-sessions/gemini/{CX_A}/open", headers=_headers())
    assert (listed.status_code, listed.json()["reason"]) == (404, "not_found")
    assert (opened.status_code, opened.json()["reason"]) == (404, "not_found")


def test_the_old_claude_routes_are_gone(local_env):
    client = _client()
    assert client.get("/api/v1/claude/sessions", headers=_headers()).status_code == 404
    gone = client.post(f"/api/v1/claude/sessions/{CX_A}/open", headers=_headers())
    assert gone.status_code == 404


@pytest.mark.parametrize("tool", ["codex", "agy"])
def test_a_bad_id_is_invalid(local_env, tool):
    resp = _client().post(f"/api/v1/agent-sessions/{tool}/not-a-uuid/open", headers=_headers())
    assert (resp.status_code, resp.json()["reason"]) == (400, "invalid")


# --------------------------------------------------------------------------- #
# Opening, on the local box
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "tool, session_id, command, window",
    [
        ("codex", CX_B, f"codex resume {CX_B}", f"cx-fix-the-bo-{CX_B[:4]}"),
        ("agy", AG_A, f"agy --conversation {AG_A}", f"ag-self-expla-{AG_A[:4]}"),
    ],
)
def test_open_twice_gives_one_window_and_one_typed_command(
    local_env, tmp_path, tmux_spy, tool, session_id, command, window
):
    work = _work(tmp_path)
    _codex_corpus(local_env / ".codex", work)
    _agy_db(local_env / ".gemini" / "antigravity-cli", work)
    client = _client()
    url = f"/api/v1/agent-sessions/{tool}/{session_id}/open"
    first = client.post(url, headers=_headers())
    second = client.post(url, headers=_headers())
    assert first.status_code == 200
    assert first.json() == {
        "tool": tool,
        "box": "local",
        "session_name": "work",
        "working_directory": str(work),
        "window": window,
        "already_open": False,
    }
    assert second.json()["already_open"] is True
    assert second.json()["window"] == window
    fake = tmux_spy["fake"]
    assert fake.windows("work") == [(window, f"{tool}:{session_id}")]
    typed = [args for _, args in tmux_spy["runs"] if args[:1] == ["send-keys"] and "-l" in args]
    assert typed == [["send-keys", "-t", "@0", "-l", command]]
    assert tmux_spy["created"][0]["metadata"] == {
        "kind": tool,
        "session_id": session_id,
        "window": window,
        "title": _title(tool),
    }


def _title(tool: str) -> str:
    return {"codex": "Fix the boss timer", "agy": "Self-Explanatory Screens Plan"}[tool]


def test_a_claude_mark_does_not_take_a_codex_session_with_the_same_id(
    local_env, tmp_path, tmux_spy
):
    work = _work(tmp_path)
    _codex_corpus(local_env / ".codex", work)
    fake = tmux_spy["fake"]
    fake.window("work", "cl-x-01a2", mark=f"claude:{CX_A}")
    fake.window("work", "cl-y-01a2", claude_mark=CX_A)
    body = _client().post(f"/api/v1/agent-sessions/codex/{CX_A}/open", headers=_headers()).json()
    assert body["already_open"] is False
    assert fake.windows("work")[2] == (body["window"], f"codex:{CX_A}")


def test_a_window_a_1_4_0_build_marked_counts_as_claude(local_env, tmp_path, tmux_spy):
    work = _work(tmp_path)
    project = local_env / ".claude" / "projects" / "-work"
    project.mkdir(parents=True)
    line = {"type": "user", "promptSource": "typed", "cwd": str(work), "message": {"content": "x"}}
    (project / f"{CX_A}.jsonl").write_text(_dumps(line) + "\n", encoding="utf-8")
    fake = tmux_spy["fake"]
    fake.window("work", "zsh")
    old = fake.window("work", "renamed-by-user", claude_mark=CX_A)
    body = _client().post(f"/api/v1/agent-sessions/claude/{CX_A}/open", headers=_headers()).json()
    assert (body["already_open"], body["window"]) == (True, "renamed-by-user")
    assert fake.windows("work") == [("zsh", ""), ("renamed-by-user", f"claude:{CX_A}")]
    assert [args for _, args in tmux_spy["runs"]][-2:] == [
        ["set-option", "-w", "-t", old, "@sshler_session", f"claude:{CX_A}"],
        ["select-window", "-t", old],
    ]


# --------------------------------------------------------------------------- #
# A remote box, through the loopback SSH server
# --------------------------------------------------------------------------- #


def _remote_home(remote) -> Path:
    return Path(remote.box.env["HOME"])


@posix_box
def test_remote_codex_list_matches_the_local_reader(remote, tmp_path, monkeypatch):
    home = _remote_home(remote)
    work = _work(tmp_path / "remote-tree")
    _codex_corpus(home / ".codex", work)
    url = f"/api/v1/agent-sessions?tool=codex&box={REMOTE_BOX}"
    resp = remote.client.get(url, headers=_headers())
    assert resp.status_code == 200
    assert _rows(resp.json()) == [
        ("codex", CX_A, "APK lag, second look", str(work), str(work)),
        ("codex", CX_B, "Fix the boss timer", str(work / "sub"), str(work)),
        ("codex", CX_C, UNTITLED, str(work), str(work)),
        ("codex", CX_D, "Old prompt", "", None),
    ]
    scripts = [words[2] for words in remote.box.commands if words[:2] == ["sh", "-c"]]
    assert scripts.count(codex_sessions.REMOTE_CAT_SCRIPT) == 1
    assert scripts.count(codex_sessions.REMOTE_HEAD_SCRIPT) == 1

    # Unchanged files and index: nothing is read again.
    remote.box.commands.clear()
    again = remote.client.get(url, headers=_headers())
    assert _rows(again.json()) == _rows(resp.json())
    assert [words[2] for words in remote.box.commands if words[:2] == ["sh", "-c"]] == [
        codex_sessions.REMOTE_LIST_SCRIPT
    ]


@posix_box
def test_remote_codex_limit_reads_only_the_shown(remote, tmp_path):
    _codex_corpus(_remote_home(remote) / ".codex", _work(tmp_path / "remote-tree"))
    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=codex&box={REMOTE_BOX}&limit=1", headers=_headers()
    )
    assert [row["id"] for row in resp.json()] == [CX_A]
    heads = [w for w in remote.box.commands if w[2:3] == [codex_sessions.REMOTE_HEAD_SCRIPT]]
    assert len(heads) == 1
    assert len(heads[0][5:]) == 2  # one file: its length and its path


@posix_box
def test_remote_agy_list_copies_the_database_and_reads_the_wal(remote, tmp_path):
    work = _work(tmp_path / "remote-tree")
    folder = _remote_home(remote) / ".gemini" / "antigravity-cli"
    _agy_db(folder, work)
    before = _snapshot(folder)
    url = f"/api/v1/agent-sessions?tool=agy&box={REMOTE_BOX}"
    resp = remote.client.get(url, headers=_headers())
    assert resp.status_code == 200
    assert _rows(resp.json()) == [
        ("agy", AG_E, "Only in the WAL", str(work), str(work)),
        ("agy", AG_A, "Self-Explanatory Screens Plan", str(work), str(work)),
        ("agy", AG_B, "Neon Topic 17", "C:/Users/Me Two", None),
        ("agy", AG_C, "Empty", "", None),
        ("agy", AG_D, "Broken", "", None),
    ]
    assert _snapshot(folder) == before
    # Unchanged: the stat only, no copy.
    remote.box.commands.clear()
    remote.client.get(url, headers=_headers())
    assert [w[2] for w in remote.box.commands if w[:2] == ["sh", "-c"]] == [
        agy_sessions.REMOTE_STAT_SCRIPT
    ]


@posix_box
def test_remote_agy_without_a_database_lists_nothing(remote):
    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=agy&box={REMOTE_BOX}", headers=_headers()
    )
    assert (resp.status_code, resp.json()) == (200, [])


@posix_box
@pytest.mark.parametrize(
    "tool, session_id, command",
    [("codex", CX_B, f"codex resume {CX_B}"), ("agy", AG_A, f"agy --conversation {AG_A}")],
)
def test_remote_open_twice_gives_one_window(remote, tmp_path, tool, session_id, command):
    work = _work(tmp_path / "remote-tree")
    _codex_corpus(_remote_home(remote) / ".codex", work)
    _agy_db(_remote_home(remote) / ".gemini" / "antigravity-cli", work)
    url = f"/api/v1/agent-sessions/{tool}/{session_id}/open"
    first = remote.client.post(url, json={"box": REMOTE_BOX}, headers=_headers())
    second = remote.client.post(url, json={"box": REMOTE_BOX}, headers=_headers())
    assert first.status_code == 200
    assert (first.json()["tool"], first.json()["already_open"]) == (tool, False)
    assert second.json()["already_open"] is True
    assert remote.box.tmux.windows("work") == [(first.json()["window"], f"{tool}:{session_id}")]
    typed = [c for c in remote.box.tmux.calls if c[:1] == ["send-keys"] and "-l" in c]
    assert typed == [["send-keys", "-t", "@0", "-l", command]]


@posix_box
@pytest.mark.parametrize("tool", ["codex", "agy", "claude"])
def test_remote_bad_id_is_refused_before_any_ssh(remote, tool):
    resp = remote.client.post(
        f"/api/v1/agent-sessions/{tool}/not-a-uuid/open",
        json={"box": REMOTE_BOX},
        headers=_headers(),
    )
    assert (resp.status_code, resp.json()["reason"]) == (400, "invalid")
    assert remote.box.commands == []
    assert remote.box.connections == []


@posix_box
def test_remote_codex_hostile_folder_reaches_the_box_as_words(remote, tmp_path):
    hostile = tmp_path / "remote-tree" / "it's $(touch ran)"
    (hostile / ".git").mkdir(parents=True)
    _rollout(
        _remote_home(remote) / ".codex",
        "2026/12/04",
        CX_A,
        [_meta(CX_A, str(hostile), pad=10), _message("user", "go")],
        BASE_TIME,
    )
    listed = remote.client.get(
        f"/api/v1/agent-sessions?tool=codex&box={REMOTE_BOX}", headers=_headers()
    )
    opened = remote.client.post(
        f"/api/v1/agent-sessions/codex/{CX_A}/open", json={"box": REMOTE_BOX}, headers=_headers()
    )
    assert _rows(listed.json()) == [("codex", CX_A, "go", str(hostile), str(hostile))]
    assert opened.status_code == 200
    assert ["test", "-d", str(hostile)] in remote.box.commands
    assert not any("ran" in path.name for path in remote.box.workdir.iterdir())
    assert not (hostile / "ran").exists()


@posix_box
@pytest.mark.parametrize("tool", ["codex", "agy"])
def test_remote_box_without_gnu_find_is_invalid(remote, tool):
    script = {
        "codex": codex_sessions.REMOTE_LIST_SCRIPT,
        "agy": agy_sessions.REMOTE_STAT_SCRIPT,
    }[tool]
    remote.box.status_of[script] = 3
    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool={tool}&box={REMOTE_BOX}", headers=_headers()
    )
    assert (resp.status_code, resp.json()["reason"]) == (400, "invalid")
    assert "GNU find" in resp.json()["detail"]


# --------------------------------------------------------------------------- #
# Codex sub-threads and codex exec runs are not listed
# --------------------------------------------------------------------------- #

CX_SUB = [f"0aaaaaaa-0000-7000-8000-{n:012x}" for n in range(1, 6)]


def _subagent_meta(session_id: str, cwd: str) -> dict:
    """A spawned sub-thread's ``session_meta``, shaped as Codex writes it."""
    return _sourced_meta(session_id, cwd, "subagent", {"subagent": {"thread_spawn": {"depth": 1}}})


def _sourced_meta(session_id: str, cwd: str, thread_source: object, source: object) -> dict:
    meta = _meta(session_id, cwd, pad=100)
    if thread_source is not None:
        meta["payload"]["thread_source"] = thread_source
    meta["payload"]["source"] = source
    return meta


def _mixed_corpus(home: Path, work: Path) -> None:
    """The four rollouts of ``_codex_corpus`` (CX_A, CX_B, CX_C, CX_D at BASE+400 down
    to BASE+100), CX_A's ``session_meta`` saying ``thread_source: "user"``, and five
    sub-threads between them: CX_SUB[0..1] newer than CX_A (BASE+500, +450),
    CX_SUB[2..3] between CX_A and CX_B (+350, +340), CX_SUB[4] between CX_C and CX_D
    (+150). Newest first the user sessions are CX_A, CX_B, CX_C, CX_D."""
    _codex_corpus(home, work)
    developer = _message("developer", "You are Codex, an agent.")
    meta = _meta(CX_A, str(work))
    meta["payload"]["thread_source"] = "user"
    _rollout(
        home,
        "2026/12/04",
        CX_A,
        [meta, developer, _injected(str(work)), _message("user", "Read it")],
        BASE_TIME + 400,
    )
    for session_id, offset in zip(CX_SUB, (500, 450, 350, 340, 150), strict=True):
        _rollout(
            home,
            "2026/12/05",
            session_id,
            [_subagent_meta(session_id, str(work)), _message("user", "sub task")],
            BASE_TIME + offset,
        )


@pytest.mark.parametrize(
    ("limit", "expected"),
    [(1, [CX_A]), (2, [CX_A, CX_B]), (3, [CX_A, CX_B, CX_C]), (10, [CX_A, CX_B, CX_C, CX_D])],
)
def test_codex_lists_only_the_users_threads(local_env, tmp_path, limit, expected):
    _mixed_corpus(local_env / ".codex", _work(tmp_path))
    resp = _client().get(f"/api/v1/agent-sessions?tool=codex&limit={limit}", headers=_headers())
    assert [row["id"] for row in resp.json()] == expected


@posix_box
@pytest.mark.parametrize(
    ("limit", "expected"),
    [(1, [CX_A]), (2, [CX_A, CX_B]), (3, [CX_A, CX_B, CX_C]), (10, [CX_A, CX_B, CX_C, CX_D])],
)
def test_remote_codex_lists_only_the_users_threads(remote, tmp_path, limit, expected):
    _mixed_corpus(_remote_home(remote) / ".codex", _work(tmp_path / "remote-tree"))
    url = f"/api/v1/agent-sessions?tool=codex&box={REMOTE_BOX}&limit={limit}"
    resp = remote.client.get(url, headers=_headers())
    assert [row["id"] for row in resp.json()] == expected
    # A refresh reads no head again.
    remote.box.commands.clear()
    again = remote.client.get(url, headers=_headers())
    assert [row["id"] for row in again.json()] == expected
    assert not [w for w in remote.box.commands if w[2:3] == [codex_sessions.REMOTE_HEAD_SCRIPT]]


CX_SHAPES = {
    "empty": "0bbbbbbb-0000-7000-8000-000000000001",
    "guardian": "0bbbbbbb-0000-7000-8000-000000000002",
    "cli": "0bbbbbbb-0000-7000-8000-000000000003",
    "spawn": "0bbbbbbb-0000-7000-8000-000000000004",
    "exec": "0bbbbbbb-0000-7000-8000-000000000005",
    "none": "0bbbbbbb-0000-7000-8000-000000000006",
}


def _source_corpus(home: Path, work: Path) -> None:
    """One rollout per ``source`` shape Codex writes, newest first:

    * empty (BASE+1000): a 0-byte rollout (not listed: nothing to resume);
    * guardian (+950): ``source: {"subagent": {"other": "guardian"}}``,
      ``thread_source: "guardian_review"`` (not listed);
    * cli (+900): ``source: "cli"``, no ``thread_source`` (listed);
    * spawn (+800): ``source: {"subagent": {"thread_spawn": ...}}`` (not listed);
    * exec (+700): ``source: "exec"``, ``thread_source: "user"``, a ``codex exec`` run (not listed);
    * none (+500): ``source: null`` (listed).
    """
    path = home / "sessions" / "2026" / "12" / "06" / f"rollout-x-{CX_SHAPES['empty']}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    os.utime(path, (BASE_TIME + 1000, BASE_TIME + 1000))
    shapes = [
        ("guardian", "guardian_review", {"subagent": {"other": "guardian"}}, 950),
        ("cli", None, "cli", 900),
        ("spawn", "subagent", {"subagent": {"thread_spawn": {"depth": 1}}}, 800),
        ("exec", "user", "exec", 700),
        ("none", None, None, 500),
    ]
    for name, thread_source, source, offset in shapes:
        session_id = CX_SHAPES[name]
        meta = _sourced_meta(session_id, str(work), thread_source, source)
        _rollout(home, "2026/12/06", session_id, [meta, _message("user", name)], BASE_TIME + offset)


_SHAPE_CASES = [
    (1, ["cli"]),
    (2, ["cli", "none"]),
    (10, ["cli", "none"]),
]


@pytest.mark.parametrize(("limit", "expected"), _SHAPE_CASES)
def test_codex_lists_only_interactive_sessions_by_source(local_env, tmp_path, limit, expected):
    _source_corpus(local_env / ".codex", _work(tmp_path))
    resp = _client().get(f"/api/v1/agent-sessions?tool=codex&limit={limit}", headers=_headers())
    assert [row["id"] for row in resp.json()] == [CX_SHAPES[name] for name in expected]


@posix_box
@pytest.mark.parametrize(("limit", "expected"), _SHAPE_CASES)
def test_remote_codex_lists_only_interactive_sessions_by_source(remote, tmp_path, limit, expected):
    home = _remote_home(remote) / ".codex"
    _source_corpus(home, _work(tmp_path / "remote-tree"))
    url = f"/api/v1/agent-sessions?tool=codex&box={REMOTE_BOX}&limit={limit}"
    resp = remote.client.get(url, headers=_headers())
    assert [row["id"] for row in resp.json()] == [CX_SHAPES[name] for name in expected]
    # Only the listed threads' heads are sent; the others send their first line only.
    heads = [w for w in remote.box.commands if w[2:3] == [codex_sessions.REMOTE_HEAD_SCRIPT]]
    sent = [path[-42:-6] for words in heads for path in words[6::2]]
    assert sent == [CX_SHAPES[name] for name in expected]


CX_AFTER_NOID = {
    "b": "0ccccccc-0000-7000-8000-000000000001",
    "c": "0ccccccc-0000-7000-8000-000000000002",
}


def _noid_corpus(home: Path, work: Path) -> None:
    """Newest first: a guardian and a spawned sub-thread (+950, +900), then
    ``rollout-noid.jsonl`` (+800), whose first line is ``{"x": 1}``: it is no
    sub-thread, yet gives no session (no id in its content or name), then the user's
    threads B (+700) and C (+600). At limit 2 the list is B and C on either box."""
    for name, source, offset in (
        ("0ccccccc-0000-7000-8000-0000000000a1", {"subagent": {"other": "guardian"}}, 950),
        ("0ccccccc-0000-7000-8000-0000000000a2", {"subagent": {"thread_spawn": {}}}, 900),
    ):
        meta = _sourced_meta(name, str(work), "subagent", source)
        _rollout(home, "2026/12/06", name, [meta, _message("user", "sub")], BASE_TIME + offset)
    noid = home / "sessions" / "2026" / "12" / "06" / "rollout-noid.jsonl"
    noid.write_bytes(b'{"x": 1}\n')
    os.utime(noid, (BASE_TIME + 800, BASE_TIME + 800))
    for key, offset in (("b", 700), ("c", 600)):
        session_id = CX_AFTER_NOID[key]
        meta = _sourced_meta(session_id, str(work), None, "cli")
        _rollout(home, "2026/12/06", session_id, [meta, _message("user", key)], BASE_TIME + offset)


def test_codex_a_rollout_without_a_session_gives_its_place_to_the_next(local_env, tmp_path):
    _noid_corpus(local_env / ".codex", _work(tmp_path))
    resp = _client().get("/api/v1/agent-sessions?tool=codex&limit=2", headers=_headers())
    assert [row["id"] for row in resp.json()] == [CX_AFTER_NOID["b"], CX_AFTER_NOID["c"]]


@posix_box
def test_remote_codex_a_rollout_without_a_session_gives_its_place_to_the_next(remote, tmp_path):
    _noid_corpus(_remote_home(remote) / ".codex", _work(tmp_path / "remote-tree"))
    url = f"/api/v1/agent-sessions?tool=codex&box={REMOTE_BOX}&limit=2"
    resp = remote.client.get(url, headers=_headers())
    assert [row["id"] for row in resp.json()] == [CX_AFTER_NOID["b"], CX_AFTER_NOID["c"]]


def _agy_ids(data: list[dict]) -> list[str]:
    return [row["id"] for row in data]


def test_agy_lists_only_conversations_without_a_parent(local_env, tmp_path):
    _agy_db(local_env / ".gemini" / "antigravity-cli", _work(tmp_path))
    resp = _client().get("/api/v1/agent-sessions?tool=agy", headers=_headers())
    assert _agy_ids(resp.json()) == [AG_E, AG_A, AG_B, AG_C, AG_D]


@posix_box
def test_remote_agy_lists_only_conversations_without_a_parent(remote, tmp_path):
    _agy_db(_remote_home(remote) / ".gemini" / "antigravity-cli", _work(tmp_path / "remote-tree"))
    resp = remote.client.get(
        f"/api/v1/agent-sessions?tool=agy&box={REMOTE_BOX}", headers=_headers()
    )
    assert _agy_ids(resp.json()) == [AG_E, AG_A, AG_B, AG_C, AG_D]


def test_agy_find_is_blind_to_case_on_the_local_box(local_env, tmp_path, tmux_spy):
    _agy_db(local_env / ".gemini" / "antigravity-cli", _work(tmp_path))
    resp = _client().post(
        f"/api/v1/agent-sessions/agy/{AG_A.upper()}/open", json={"box": "local"}, headers=_headers()
    )
    assert (resp.status_code, resp.json()["tool"]) == (200, "agy")


@posix_box
def test_agy_find_is_blind_to_case_on_a_remote_box(remote, tmp_path):
    _agy_db(_remote_home(remote) / ".gemini" / "antigravity-cli", _work(tmp_path / "remote-tree"))
    resp = remote.client.post(
        f"/api/v1/agent-sessions/agy/{AG_A.upper()}/open",
        json={"box": REMOTE_BOX},
        headers=_headers(),
    )
    assert (resp.status_code, resp.json()["tool"]) == (200, "agy")
