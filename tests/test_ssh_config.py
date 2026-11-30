"""The ssh config's comments, read by OpenSSH's rule, by sshler and by asyncssh.

OpenSSH ends a line at a `#` that starts a word. asyncssh before 2.24.2 split
each line like a shell command and never ended one at a trailing `#`, so an
apostrophe in a trailing comment left a quote open and the whole file failed;
sshler requires 2.24.2, and these tests read a config with such comments with
asyncssh's own parser. sshler's own reader of the file keeps the same rule.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from asyncssh.config import SSHClientConfig

from sshler.ssh_config import load_ssh_config, strip_comment


@pytest.mark.parametrize(
    "line,expected",
    [
        (
            "    LocalForward 8823 localhost:8822\t# the server's sshler",
            "    LocalForward 8823 localhost:8822",
        ),
        ("# a whole line, it's a comment", ""),
        ("   # an indented one", ""),
        ("Host a#b", "Host a#b"),
        ('HostName "x # y" # a comment', 'HostName "x # y"'),
        ("HostName 'x # y'", "HostName 'x # y'"),
        ("Port=22 #c", "Port=22"),
        ("Port=#c", "Port="),
        ("Port =#c", "Port ="),
        ("IdentityFile ~/.ssh/id\\#1", "IdentityFile ~/.ssh/id\\#1"),
        ("IdentityFile ~/my\\ keys/id #c", "IdentityFile ~/my\\ keys/id"),
        ("ProxyCommand sh -c 'nc %h %p' # it's the jump", "ProxyCommand sh -c 'nc %h %p'"),
        ('User "it\\"s" # quoted quote', 'User "it\\"s"'),
        ("Host plain", "Host plain"),
    ],
)
def test_a_comment_ends_where_openssh_ends_it(line, expected):
    assert strip_comment(line) == expected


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


def test_sshlers_own_reader_keeps_a_hash_inside_a_word(tmp_path):
    config = tmp_path / "config"
    config.write_text("Host a#b # it's a host\n    HostName a#b.example # and its name\n")

    hosts = load_ssh_config(str(config))

    assert list(hosts) == ["a#b"]
    assert hosts["a#b"].hostname == "a#b.example"
