"""The ssh config: asyncssh owns every value of a box, sshler's walk finds the names.

OpenSSH ends a line at a `#` that starts a word. asyncssh before 2.24.2 split
each line like a shell command and never ended one at a trailing `#`, so an
apostrophe in a trailing comment left a quote open and the whole file failed;
sshler requires 2.24.2, and these tests read a config with such comments with
asyncssh's own parser. sshler's walk of the file for host names keeps the same rule.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path

import asyncssh
import pytest
import yaml
from asyncssh.config import SSHClientConfig
from fastapi.testclient import TestClient

from sshler import ssh as ssh_module
from sshler.api.dependencies import APIDependencies
from sshler.config import load_config
from sshler.ssh import resolve
from sshler.ssh_config import load_host_names, split_config_line
from sshler.webapp import ServerSettings, make_app


@pytest.mark.parametrize(
    "line,expected",
    [
        (
            "    LocalForward 8823 localhost:8822\t# the server's sshler",
            ["LocalForward", "8823", "localhost:8822"],
        ),
        ("# a whole line, it's a comment", []),
        ("   # an indented one", []),
        ("Host a#b", ["Host", "a#b"]),
        ('HostName "x # y" # a comment', ["HostName", "x # y"]),
        ("HostName 'x # y'", ["HostName", "x # y"]),
        (
            "IdentityFile C:\\Users\\me\\.ssh\\id_ed25519",
            ["IdentityFile", "C:\\Users\\me\\.ssh\\id_ed25519"],
        ),
        ("IdentityFile ~/.ssh/id\\#1", ["IdentityFile", "~/.ssh/id\\#1"]),
        ("IdentityFile /k/\\  #c", ["IdentityFile", "/k/ "]),
        ("IdentityFile ~/my\\ keys/id #c", ["IdentityFile", "~/my keys/id"]),
        ('User "it\\"s" # quoted quote', ["User", 'it"s']),
        ("HostName=h.example", ["HostName", "h.example"]),
        ("Port = 2200", ["Port", "2200"]),
        ("Port =2200", ["Port", "2200"]),
        ("Host=box # it's a host", ["Host", "box"]),
        ("ProxyCommand sh -c 'nc %h %p' # it's the jump", ["ProxyCommand", "sh", "-c", "nc %h %p"]),
    ],
)
def test_a_line_splits_into_the_words_openssh_reads(line, expected):
    assert split_config_line(line) == expected


def test_a_line_with_an_open_quote_is_refused():
    with pytest.raises(ValueError, match="Invalid quotes"):
        split_config_line("User o'brien")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A home folder with an empty `.ssh`, where asyncssh resolves a relative Include."""
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return home


def test_asyncssh_reads_trailing_comments_in_a_config_and_its_includes(home, tmp_path):
    ssh_dir = home / ".ssh"
    (ssh_dir / "conf.d").mkdir()
    (ssh_dir / "conf.d" / "box.conf").write_text(
        "Host box   # it's in conf.d\n    User deploy # the box's user\n"
    )
    config = ssh_dir / "config"
    config.write_text(
        "# the main file, it's commented\n"
        "Include conf.d/*.conf   # relative: asyncssh looks in ~/.ssh\n"
        "Host box\n"
        "    Port 2222  # the box's port\n"
        "    HostName a#b.example\n"
    )

    box = SSHClientConfig.load(None, [config], False, False, False, "local", (), "box", ())

    assert (box.get("User"), box.get("Port"), box.get("Hostname")) == (
        "deploy",
        2222,
        "a#b.example",
    )


def test_a_name_with_a_hash_is_found_and_asyncssh_resolves_its_block(tmp_path):
    config = tmp_path / "config"
    config.write_text("Host a#b # it's a host\n    HostName a#b.example # and its name\n")

    assert load_host_names(str(config)) == ["a#b"]
    assert resolve("a#b", ssh_config_path=str(config)).host == "a#b.example"


def test_the_names_walk_finds_the_hosts_asyncssh_connects_with(home, tmp_path):
    """Every Include form asyncssh 2.24.2 reads: a relative pattern under ~/.ssh, a `~`
    path, an absolute path, two patterns on one line, and `Key=value`. The names come
    from sshler's walk; the values from asyncssh, matched against each name."""
    ssh_dir = home / ".ssh"
    (ssh_dir / "conf.d").mkdir()
    (ssh_dir / "conf.d" / "a.conf").write_text("Host alpha\n    HostName=alpha.example\n")
    (ssh_dir / "conf.d" / ".hidden.conf").write_text("Host hidden\n    HostName hidden.example\n")
    (home / "tilde.conf").write_text("Host tilde\n    Port 2201 # it's from ~\n")
    absolute = tmp_path / "elsewhere" / "abs.conf"
    absolute.parent.mkdir()
    absolute.write_text("Host absolute\n    User deploy\n")
    second = tmp_path / "elsewhere" / "second.conf"
    second.write_text("Host second\n    Port 2202\n")
    config = ssh_dir / "config"
    config.write_text(
        "Include conf.d/*.conf # relative: under ~/.ssh\n"
        "Include ~/tilde.conf\n"
        f"Include {absolute.as_posix()} {second.as_posix()}\n"
        "Host *\n    User everyone\n"
    )

    names = load_host_names(str(config))
    seen = {
        name: (found.host, found.user, found.port)
        for name in names
        for found in [resolve(name, ssh_config_path=str(config))]
    }

    assert names == ["alpha", "tilde", "absolute", "second"]
    assert seen == {
        "alpha": ("alpha.example", "everyone", 22),
        "tilde": ("tilde", "everyone", 2201),
        "absolute": ("absolute", "deploy", 22),
        "second": ("second", "everyone", 2202),
    }


def test_the_names_walk_reads_a_config_that_is_not_utf8(tmp_path):
    config = tmp_path / "config"
    config.write_bytes(b"Host box # caf\xe9\n    Port 2200\n")

    assert load_host_names(str(config)) == ["box"]


@pytest.mark.parametrize(
    "port_line,error",
    [
        ("Port ssh", "line 2: Invalid Port integer value: ssh"),
        ("Port", "line 2: Missing Port value"),
        ("Port=", "line 2: Missing Port value"),
    ],
    ids=["service", "bare", "equals"],
)
def test_a_port_asyncssh_refuses_costs_that_box_its_values_only(ssh_setup, home, port_line, error):
    """The box shows asyncssh's error, naming the file and line; the list keeps it and
    every other box."""
    app_config = ssh_setup(f"Host box\n    {port_line}\nHost other\n    Port 2200\n")
    boxes = {box.name: box for box in app_config.boxes}

    assert sorted(boxes) == ["box", "local", "other"]
    assert boxes["box"].error == f"{home / '.ssh' / 'config'} {error}"
    assert boxes["box"].resolved is None
    other = boxes["other"].resolved
    assert other is not None
    assert (other.port, boxes["other"].error) == (2200, None)


def test_an_include_of_a_missing_file_costs_nothing(ssh_setup):
    app_config = ssh_setup("Include no-such-file.conf\nHost box\n    Port 2200\n")
    box = app_config.get_box("box")

    assert box is not None
    assert box.resolved is not None
    assert (box.resolved.port, box.error) == (2200, None)


def test_a_name_with_a_percent_resolves_as_written(ssh_setup):
    app_config = ssh_setup("Host a%b\n    Port 2200\n")
    box = app_config.get_box("a%b")

    assert box is not None
    assert box.resolved is not None
    assert (box.resolved.host, box.resolved.port, box.error) == ("a%b", 2200, None)


def test_a_host_line_with_patterns_and_names_lists_the_names_only(tmp_path):
    config = tmp_path / "config"
    config.write_text('Host one *.example two "with space" t?o\n')

    assert load_host_names(str(config)) == ["one", "two"]


@pytest.mark.posix_only("a file mode that refuses its owner")
def test_an_include_sshler_cannot_read_is_skipped(home, tmp_path):
    locked = home / ".ssh" / "locked.conf"
    locked.write_text("Host locked\n")
    locked.chmod(0)
    config = home / ".ssh" / "config"
    config.write_text("Include locked.conf\nHost box\n")
    try:
        names = load_host_names(str(config))
    finally:
        locked.chmod(0o600)

    assert names == ["box"]


def test_a_relative_include_works_under_a_home_folder_with_glob_characters(tmp_path, monkeypatch):
    home = tmp_path / "h[1]"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    (home / ".ssh" / "a.conf").write_text("Host alpha\n")
    config = home / ".ssh" / "config"
    config.write_text("Include a.conf\n")

    assert load_host_names(str(config)) == ["alpha"]


# --- asyncssh owns a box's values -------------------------------------------------
#
# sshler connects as `ssh <name>` does: it gives asyncssh the `Host` name and passes a
# user, port or key only when boxes.yaml sets one. These tests take the arguments
# sshler gives asyncssh.connect and build asyncssh's own options from them, so the
# values asserted are the ones a real connection would use. No test connects: the
# addresses are in TEST-NET (192.0.2.0/24) and nothing dials them.


@pytest.fixture
def no_name_server(monkeypatch):
    """Every name looks up to 192.0.2.1 at once: nothing here asks a name server."""

    def answer(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", answer)


@pytest.fixture
def ssh_setup(home, tmp_path, monkeypatch, no_name_server):
    """Write an ssh config and a boxes.yaml; return a function that loads sshler's
    config with them."""
    config = home / ".ssh" / "config"
    monkeypatch.setenv("SSHLER_SSH_CONFIG", str(config))
    sshler_dir = tmp_path / "sshler"
    sshler_dir.mkdir()
    monkeypatch.setenv("SSHLER_CONFIG_DIR", str(sshler_dir))

    def write(ssh_config: str, boxes: list[dict] | None = None):
        config.write_text(ssh_config)
        (sshler_dir / "boxes.yaml").write_text(yaml.safe_dump({"boxes": boxes or []}))
        return load_config()

    return write


def _key(path: Path, comment: str) -> Path:
    asyncssh.generate_private_key("ssh-ed25519", comment=comment).write_private_key(path)
    return path


async def _effective_options(monkeypatch, app_config, name: str):
    """The options asyncssh would connect box ``name`` with, from the arguments sshler
    passes to ``asyncssh.connect``."""
    passed: dict = {}

    async def capture(**kwargs):
        passed.update(kwargs)
        return "connection"

    monkeypatch.setattr(ssh_module.asyncssh, "connect", capture)
    box = app_config.get_box(name)
    assert box is not None
    assert await APIDependencies(ServerSettings()).connect_for_box(box, app_config) == "connection"
    return asyncssh.SSHClientConnectionOptions(**passed)


@pytest.mark.asyncio
async def test_a_host_star_user_and_port_reach_a_box(ssh_setup, monkeypatch):
    app_config = ssh_setup("Host z\n    HostName 192.0.2.10\nHost *\n    User me\n    Port 2222\n")

    options = await _effective_options(monkeypatch, app_config, "z")

    assert (options.host, options.port, options.username) == ("192.0.2.10", 2222, "me")


@pytest.mark.asyncio
async def test_a_block_with_a_hostname_keeps_its_proxyjump_and_second_identity_file(
    ssh_setup, monkeypatch, tmp_path
):
    first = _key(tmp_path / "first", "first-key")
    second = _key(tmp_path / "second", "second-key")
    app_config = ssh_setup(
        "Host z\n"
        "    HostName 192.0.2.10\n"
        "    ProxyJump jump.invalid\n"
        f"    IdentityFile {first.as_posix()}\n"
        f"    IdentityFile {second.as_posix()}\n"
    )

    options = await _effective_options(monkeypatch, app_config, "z")

    assert options.host == "192.0.2.10"
    assert options.tunnel == "jump.invalid"
    assert [key.get_comment() for key in options.client_keys] == ["first-key", "second-key"]


@pytest.mark.asyncio
async def test_the_first_value_of_a_repeated_key_wins(ssh_setup, monkeypatch):
    app_config = ssh_setup(
        "Host z\n    HostName 192.0.2.10\n    Port 1\n    Port 2\nHost z\n    Port 3\n"
    )

    options = await _effective_options(monkeypatch, app_config, "z")

    assert options.port == 1


@pytest.mark.asyncio
async def test_a_boxes_yaml_user_overrides_that_value_only(ssh_setup, monkeypatch):
    """The box's port is in its first block; a second block that names it too (shared
    settings for two hosts) must not lose it."""
    app_config = ssh_setup(
        "Host z\n    HostName 192.0.2.10\n    Port 2200\nHost z w\n    User shared\n",
        boxes=[{"name": "z", "user": "chosen"}],
    )

    options = await _effective_options(monkeypatch, app_config, "z")

    assert (options.host, options.port, options.username) == ("192.0.2.10", 2200, "chosen")


@pytest.mark.asyncio
async def test_a_missing_identity_file_is_skipped_and_the_one_that_exists_is_used(
    ssh_setup, monkeypatch, tmp_path
):
    present = _key(tmp_path / "present", "present-key")
    app_config = ssh_setup(
        "Host z\n"
        "    HostName 192.0.2.10\n"
        f"    IdentityFile {(tmp_path / 'missing').as_posix()}\n"
        f"    IdentityFile {present.as_posix()}\n"
    )

    options = await _effective_options(monkeypatch, app_config, "z")

    assert [key.get_comment() for key in options.client_keys] == ["present-key"]


@pytest.mark.asyncio
async def test_a_box_whose_only_identity_file_is_missing_connects_with_the_agent(
    ssh_setup, monkeypatch, tmp_path
):
    agent = tmp_path / "agent.sock"
    monkeypatch.setenv("SSH_AUTH_SOCK", str(agent))
    app_config = ssh_setup(
        f"Host z\n    HostName 192.0.2.10\n    IdentityFile {(tmp_path / 'missing').as_posix()}\n"
    )

    options = await _effective_options(monkeypatch, app_config, "z")

    assert options.agent_path == str(agent)


def test_one_box_that_cannot_be_resolved_leaves_the_list_whole(ssh_setup):
    app_config = ssh_setup(
        "Host good\n    HostName 192.0.2.10\n    User me\n"
        "Host bad\n    HostName bad%Q\n"
        "Host other\n    Port 2201\n"
    )

    boxes = {box.name: box for box in app_config.boxes}

    assert sorted(boxes) == ["bad", "good", "local", "other"]
    assert boxes["bad"].error == "Invalid token expansion: Q"
    assert (boxes["good"].error, boxes["other"].error) == (None, None)


def test_the_default_folder_follows_the_effective_user(ssh_setup):
    app_config = ssh_setup("Host z\n    HostName 192.0.2.10\nHost *\n    User me\n")

    box = app_config.get_box("z")

    assert box is not None
    assert box.default_dir == "/home/me"


def _api_client():
    return TestClient(make_app(ServerSettings(csrf_token="t")))


def test_the_api_shows_the_resolved_user_and_port(ssh_setup):
    ssh_setup("Host z\n    HostName 192.0.2.10\n    Port 2200\nHost *\n    User me\n")

    with _api_client() as client:
        answer = client.get("/api/v1/boxes/z", headers={"X-SSHLER-TOKEN": "t"})

    assert answer.status_code == 200
    assert (answer.json()["user"], answer.json()["port"]) == ("me", 2200)


def test_the_box_list_follows_an_edit_of_the_ssh_config(ssh_setup, home):
    ssh_setup("Host z\n    User before\n")
    config = home / ".ssh" / "config"

    with _api_client() as client:
        first = client.get("/api/v1/boxes/z", headers={"X-SSHLER-TOKEN": "t"}).json()["user"]
        config.write_text("Host z\n    User after\n")
        stat = config.stat()
        os.utime(config, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10_000_000))
        second = client.get("/api/v1/boxes/z", headers={"X-SSHLER-TOKEN": "t"}).json()["user"]

    assert (first, second) == ("before", "after")


def test_a_box_is_resolved_once_until_the_ssh_config_changes(ssh_setup, monkeypatch):
    """`Match exec` runs its command whenever asyncssh builds the options: the box
    list must build them once per change of the file, not once per request."""
    real = asyncssh.SSHClientConnectionOptions
    builds: list[str] = []

    def counting(*args, **kwargs):
        builds.append(kwargs.get("host", ""))
        return real(*args, **kwargs)

    monkeypatch.setattr(asyncssh, "SSHClientConnectionOptions", counting)
    ssh_setup("Host a\n    Port 2201\nHost b\n    Port 2202\n")

    with _api_client() as client:
        for _ in range(3):
            assert client.get("/api/v1/boxes", headers={"X-SSHLER-TOKEN": "t"}).status_code == 200
            client.post("/api/v1/boxes/a/pin", headers={"X-SSHLER-TOKEN": "t"})

    assert sorted(builds) == ["a", "b"]
