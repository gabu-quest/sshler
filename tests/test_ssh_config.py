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

from sshler.ssh_config import load_ssh_config, split_config_line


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


def test_sshlers_own_reader_keeps_a_hash_inside_a_word(tmp_path):
    config = tmp_path / "config"
    config.write_text("Host a#b # it's a host\n    HostName a#b.example # and its name\n")

    hosts = load_ssh_config(str(config))

    assert list(hosts) == ["a#b"]
    assert hosts["a#b"].hostname == "a#b.example"


def test_sshlers_reader_keeps_a_windows_key_path_whole(tmp_path):
    config = tmp_path / "config"
    config.write_text(
        "Host box\n    IdentityFile C:\\Users\\me\\.ssh\\id_ed25519 # the laptop's key\n"
    )

    hosts = load_ssh_config(str(config))

    assert hosts["box"].raw["identityfile"] == ["C:\\Users\\me\\.ssh\\id_ed25519"]


def test_sshlers_reader_finds_the_hosts_asyncssh_connects_with(home, tmp_path):
    """Every Include form asyncssh 2.24.2 reads, checked against asyncssh's own parser:
    a relative pattern under ~/.ssh, a `~` path, an absolute path, two patterns on one
    line, and `Key=value`."""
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
    )

    hosts = load_ssh_config(str(config))

    assert sorted(hosts) == ["absolute", "alpha", "second", "tilde"]
    seen = {
        name: (hosts[name].hostname, hosts[name].user, hosts[name].port) for name in sorted(hosts)
    }
    by_asyncssh = {}
    for name in sorted(hosts):
        options = SSHClientConfig.load(None, [config], False, False, False, "local", (), name, ())
        by_asyncssh[name] = (
            options.get("Hostname") if options.get("Hostname") != name else None,
            options.get("User"),
            options.get("Port"),
        )
    assert (
        seen
        == by_asyncssh
        == {
            "absolute": (None, "deploy", None),
            "alpha": ("alpha.example", None, None),
            "second": (None, None, 2202),
            "tilde": (None, None, 2201),
        }
    )


def test_sshlers_reader_reads_a_config_that_is_not_utf8(tmp_path):
    config = tmp_path / "config"
    config.write_bytes(b"Host box # caf\xe9\n    Port 2200\n")

    hosts = load_ssh_config(str(config))

    assert hosts["box"].port == 2200


@pytest.mark.parametrize(
    "port_line", ["Port ssh", "Port", "Port="], ids=["service", "bare", "equals"]
)
def test_a_port_sshler_cannot_read_costs_that_host_its_port_only(tmp_path, port_line):
    config = tmp_path / "config"
    config.write_text(f"Host box\n    {port_line}\nHost other\n    Port 2200\n")

    hosts = load_ssh_config(str(config))

    assert (hosts["box"].port, hosts["other"].port) == (None, 2200)


@pytest.mark.posix_only("a file mode that refuses its owner")
def test_an_include_sshler_cannot_read_is_skipped(home, tmp_path):
    locked = home / ".ssh" / "locked.conf"
    locked.write_text("Host locked\n")
    locked.chmod(0)
    config = home / ".ssh" / "config"
    config.write_text("Include locked.conf\nHost box\n")
    try:
        hosts = load_ssh_config(str(config))
    finally:
        locked.chmod(0o600)

    assert list(hosts) == ["box"]


def test_a_relative_include_works_under_a_home_folder_with_glob_characters(tmp_path, monkeypatch):
    home = tmp_path / "h[1]"
    (home / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    (home / ".ssh" / "a.conf").write_text("Host alpha\n")
    config = home / ".ssh" / "config"
    config.write_text("Include a.conf\n")

    assert list(load_ssh_config(str(config))) == ["alpha"]
