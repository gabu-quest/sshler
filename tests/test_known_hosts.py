"""Host keys are checked as ``ssh`` with accept-new checks them.

A host never seen is trusted and its key recorded in sshler's own file
(``<config_dir>/known_hosts``); a host with a trusted key that presents another is
refused; ``known_hosts: ignore`` checks nothing. Each test runs a real asyncssh server
on the loopback interface; the suite's autouse fixture points ``HOME`` and
``SSHLER_CONFIG_DIR`` at the test's temp folder, so no test reads or writes the real
``~/.ssh`` or sshler config.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import asyncssh
import pytest
import pytest_asyncio

from sshler.config_dir import get_config_dir
from sshler.ssh import SSHError, connect

pytestmark = pytest.mark.posix_only("a loopback SSH server and POSIX file modes")


@dataclass
class Server:
    port: int
    host_key: asyncssh.SSHKey
    client_key: Path
    authorized: Path
    acceptor: asyncssh.SSHAcceptor

    def line(self, key: asyncssh.SSHKey | None = None, pattern: str | None = None) -> str:
        algorithm, data = (key or self.host_key).export_public_key("openssh").decode().split()[:2]
        return f"{pattern or f'[127.0.0.1]:{self.port}'} {algorithm} {data}"


async def _listen(
    port: int, host_key: asyncssh.SSHKey, authorized: Path, **extra: object
) -> asyncssh.SSHAcceptor:
    return await asyncssh.listen(
        "127.0.0.1",
        port,
        server_host_keys=[host_key],
        authorized_client_keys=str(authorized),
        process_factory=lambda process: process.exit(0),
        **extra,  # type: ignore[arg-type]
    )


@pytest_asyncio.fixture
async def server(tmp_path: Path) -> AsyncIterator[Server]:
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key = asyncssh.generate_private_key("ssh-ed25519")
    client_key_path = tmp_path / "id_client"
    client_key.write_private_key(str(client_key_path))
    client_key_path.chmod(0o600)
    authorized = tmp_path / "authorized_keys"
    client_key.write_public_key(str(authorized))
    acceptor = await _listen(0, host_key, authorized)
    running = Server(acceptor.get_port(), host_key, client_key_path, authorized, acceptor)
    try:
        yield running
    finally:
        running.acceptor.close()
        await running.acceptor.wait_closed()


async def _connect(server: Server, **kwargs: object) -> None:
    connection = await connect(
        "127.0.0.1",
        "tester",
        port=server.port,
        keyfile=str(server.client_key),
        **kwargs,  # type: ignore[arg-type]
    )
    connection.close()
    await connection.wait_closed()


def _own() -> Path:
    return get_config_dir() / "known_hosts"


def _own_lines() -> list[str]:
    path = _own()
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def _user_file() -> Path:
    path = Path.home() / ".ssh" / "known_hosts"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


@pytest.mark.asyncio
async def test_first_contact_connects_and_records_one_line(server: Server):
    await _connect(server)

    assert _own_lines() == [server.line()]
    assert stat.S_IMODE(_own().stat().st_mode) == 0o600
    assert not (Path.home() / ".ssh").exists()


@pytest.mark.asyncio
async def test_a_second_connection_records_nothing_more(server: Server):
    await _connect(server)
    await _connect(server)

    assert _own_lines() == [server.line()]


@pytest.mark.asyncio
async def test_a_server_whose_key_changed_is_refused_and_nothing_is_recorded(
    server: Server,
):
    await _connect(server)
    server.acceptor.close()
    await server.acceptor.wait_closed()
    server.acceptor = await _listen(
        server.port, asyncssh.generate_private_key("ssh-ed25519"), server.authorized
    )

    with pytest.raises(SSHError) as refused:
        await _connect(server)

    pattern = f"[127.0.0.1]:{server.port}"
    assert str(refused.value).startswith(f"The host key of {pattern} changed: ")
    assert f"not the key in {_own()} line 1, so sshler refused the connection." in str(
        refused.value
    )
    assert str(refused.value).endswith(f"remove line 1 of {_own()}, then connect again.")
    assert _own_lines() == [server.line()]


@pytest.mark.asyncio
async def test_a_host_in_the_users_file_with_another_key_is_refused(server: Server):
    other = asyncssh.generate_private_key("ssh-ed25519")
    user_file = _user_file()
    user_file.write_text(f"# a comment\n{server.line(other)}\n", encoding="utf-8")

    with pytest.raises(SSHError) as refused:
        await _connect(server)

    pattern = f"[127.0.0.1]:{server.port}"
    assert f"not the key in {user_file} line 2," in str(refused.value)
    assert str(refused.value).endswith(
        f"run `ssh-keygen -f {user_file} -R '{pattern}'`, then connect again."
    )
    assert _own_lines() == []
    assert user_file.read_text(encoding="utf-8") == f"# a comment\n{server.line(other)}\n"


@pytest.mark.asyncio
async def test_a_host_in_the_users_file_with_its_key_records_nothing(server: Server):
    _user_file().write_text(f"{server.line()}\n", encoding="utf-8")

    await _connect(server)

    assert _own_lines() == []


@pytest.mark.asyncio
async def test_ignore_checks_nothing_and_records_nothing(server: Server):
    _user_file().write_text(
        f"{server.line(asyncssh.generate_private_key('ssh-ed25519'))}\n", encoding="utf-8"
    )

    await _connect(server, known_hosts="ignore")

    assert _own_lines() == []


@pytest.mark.asyncio
async def test_two_first_contacts_at_once_record_one_line(server: Server):
    await asyncio.gather(*(_connect(server) for _ in range(4)))

    assert _own_lines() == [server.line()]


@pytest.mark.asyncio
async def test_a_known_hosts_path_is_the_only_file_and_is_strict(server: Server, tmp_path: Path):
    only = tmp_path / "only_known_hosts"
    only.write_text("", encoding="utf-8")

    with pytest.raises(SSHError, match=re.escape(f"is not in {only}, the one file")):
        await _connect(server, known_hosts=str(only))

    assert _own_lines() == []


@pytest.mark.asyncio
async def test_the_configs_user_known_hosts_file_is_trusted(server: Server, tmp_path: Path):
    named = tmp_path / "named_known_hosts"
    named.write_text(f"{server.line(asyncssh.generate_private_key('ssh-ed25519'))}\n")
    config = tmp_path / "ssh_config"
    config.write_text(f"Host 127.0.0.1\n    UserKnownHostsFile {named}\n")

    with pytest.raises(SSHError, match=re.escape(f"not the key in {named} line 1,")):
        await _connect(server, ssh_config_path=str(config))

    assert _own_lines() == []


# Hostile shapes of the files.


@pytest.mark.asyncio
async def test_a_hashed_entry_in_the_users_file_is_matched(server: Server):
    pattern = f"[127.0.0.1]:{server.port}"
    hashed_known = _hashed(pattern, server.line(pattern="x").split(" ", 1)[1])
    _user_file().write_text(f"{hashed_known}\n", encoding="utf-8")
    await _connect(server)
    assert _own_lines() == []

    other = server.line(asyncssh.generate_private_key("ssh-ed25519"), pattern="x")
    _user_file().write_text(f"{_hashed(pattern, other.split(' ', 1)[1])}\n", encoding="utf-8")
    with pytest.raises(SSHError, match=re.escape(f"{_user_file()} line 1,")):
        await _connect(server)
    assert _own_lines() == []


def _hashed(pattern: str, key_text: str) -> str:
    import base64
    import hashlib
    import hmac

    salt = os.urandom(20)
    digest = hmac.new(salt, pattern.encode(), hashlib.sha1).digest()
    return f"|1|{base64.b64encode(salt).decode()}|{base64.b64encode(digest).decode()} {key_text}"


@pytest.mark.asyncio
async def test_a_revoked_key_is_refused_and_not_recorded(server: Server):
    _user_file().write_text(f"@revoked {server.line()}\n", encoding="utf-8")

    with pytest.raises(SSHError, match="Host key is revoked"):
        await _connect(server)

    assert _own_lines() == []


@pytest.mark.asyncio
async def test_a_host_signed_by_a_trusted_authority_connects_and_records_nothing(
    server: Server,
):
    authority = asyncssh.generate_private_key("ssh-ed25519")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    certificate = authority.generate_host_certificate(
        host_key, "loopback", principals=["127.0.0.1"]
    )
    server.acceptor.close()
    await server.acceptor.wait_closed()
    server.acceptor = await asyncssh.listen(
        "127.0.0.1",
        server.port,
        server_host_keys=[(host_key, certificate)],
        authorized_client_keys=str(server.authorized),
        process_factory=lambda process: process.exit(0),
    )
    _user_file().write_text(
        f"@cert-authority {server.line(authority, pattern='127.0.0.1')}\n", encoding="utf-8"
    )

    await _connect(server)

    assert _own_lines() == []


@pytest.mark.asyncio
async def test_a_broken_line_in_sshlers_file_is_skipped(server: Server):
    _own().write_text("not-a-known-hosts-line\n@bogus marker here\n", encoding="utf-8")

    await _connect(server)

    assert _own_lines() == [
        "not-a-known-hosts-line",
        "@bogus marker here",
        server.line(),
    ]


@pytest.mark.asyncio
async def test_sshlers_file_without_a_final_newline_gets_a_whole_line(server: Server):
    other = server.line(asyncssh.generate_private_key("ssh-ed25519"), pattern="elsewhere")
    _own().write_text(other, encoding="utf-8")

    await _connect(server)

    assert _own_lines() == [other, server.line()]


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads mode 000")
@pytest.mark.asyncio
async def test_an_unreadable_sshler_file_refuses_rather_than_trusting_unrecorded(
    server: Server,
):
    _own().write_text("", encoding="utf-8")
    _own().chmod(0)
    try:
        with pytest.raises(SSHError) as refused:
            await _connect(server)
    finally:
        _own().chmod(0o600)

    assert str(refused.value) == (
        f"sshler cannot record the host key of [127.0.0.1]:{server.port} in {_own()}: "
        "Permission denied; it refused the connection."
    )
    assert _own_lines() == []


@pytest.mark.parametrize(
    "host",
    ["a,b", "[a]:22", "a b", "*", "a?b", "!a"],
)
def test_a_host_name_a_plain_line_would_misread_is_recorded_hashed(host: str):
    from sshler.known_hosts import entry_line

    key = asyncssh.generate_private_key("ssh-ed25519")
    line = entry_line(host, 2222, key)

    assert line.startswith("|1|")
    known = asyncssh.import_known_hosts(line)
    assert known.match(host, "", 2222)[0] == [key.convert_to_public()]
    for other in {"a", "b", "a b", "x"} - {host}:
        assert known.match(other, "", 2222)[0] == []
        assert known.match(other, "", None)[0] == []


@pytest.mark.parametrize(
    ("host", "port", "pattern"),
    [
        ("example.org", 22, "example.org"),
        ("example.org", 2222, "[example.org]:2222"),
        ("::1", 2222, "[::1]:2222"),
        ("10.0.0.5", None, "10.0.0.5"),
    ],
)
def test_an_ordinary_host_name_is_recorded_plain(host: str, port: int | None, pattern: str):
    from sshler.known_hosts import entry_line

    key = asyncssh.generate_private_key("ssh-ed25519")
    algorithm, data = key.export_public_key("openssh").decode().split()[:2]

    assert entry_line(host, port, key) == f"{pattern} {algorithm} {data}"


@pytest.mark.asyncio
async def test_a_host_signed_by_an_authority_no_file_trusts_is_refused(server: Server):
    """The negative control of the trusted-authority test, and asyncssh's rule: a host
    certificate whose authority no file names is refused, never recorded (OpenSSH would
    fall back to the plain key)."""
    authority = asyncssh.generate_private_key("ssh-ed25519")
    stranger = asyncssh.generate_private_key("ssh-ed25519")
    host_key = asyncssh.generate_private_key("ssh-ed25519")
    certificate = authority.generate_host_certificate(
        host_key, "loopback", principals=["127.0.0.1"]
    )
    server.acceptor.close()
    await server.acceptor.wait_closed()
    server.acceptor = await asyncssh.listen(
        "127.0.0.1",
        server.port,
        server_host_keys=[(host_key, certificate)],
        authorized_client_keys=str(server.authorized),
        process_factory=lambda process: process.exit(0),
    )
    _user_file().write_text(
        f"@cert-authority {server.line(stranger, pattern='127.0.0.1')}\n", encoding="utf-8"
    )

    with pytest.raises(SSHError, match="Host CA key is not trusted"):
        await _connect(server)

    assert _own_lines() == []


# A jump host (ProxyJump): asyncssh opens that connection itself, so sshler's check never
# sees it; it is checked against the user's own files only.


class _Forwarding(asyncssh.SSHServer):
    def connection_requested(
        self, dest_host: str, dest_port: int, orig_host: str, orig_port: int
    ) -> bool:
        return True


async def _through_a_jump_host(server: Server, tmp_path: Path, jump_port: int) -> None:
    config = tmp_path / "ssh_config"
    config.write_text(
        f"Host target\n    HostName 127.0.0.1\n    Port {server.port}\n"
        f"    ProxyJump tester@127.0.0.1:{jump_port}\n"
        f"Host 127.0.0.1\n    IdentityFile {server.client_key}\n",
        encoding="utf-8",
    )
    connection = await connect(
        "target", "tester", keyfile=str(server.client_key), ssh_config_path=str(config)
    )
    connection.close()
    await connection.wait_closed()


@pytest.mark.asyncio
async def test_a_jump_host_in_the_users_file_lets_the_box_behind_it_be_recorded(
    server: Server, tmp_path: Path
):
    jump_key = asyncssh.generate_private_key("ssh-ed25519")
    jump = await _listen(0, jump_key, server.authorized, server_factory=_Forwarding)
    try:
        jump_line = server.line(jump_key, f"[127.0.0.1]:{jump.get_port()}")
        _user_file().write_text(f"{jump_line}\n", encoding="utf-8")

        await _through_a_jump_host(server, tmp_path, jump.get_port())
    finally:
        jump.close()
        await jump.wait_closed()

    assert _own_lines() == [server.line()]
    assert _user_file().read_text(encoding="utf-8") == f"{jump_line}\n"


@pytest.mark.asyncio
async def test_a_jump_host_the_users_files_do_not_know_is_refused_and_says_what_to_do(
    server: Server, tmp_path: Path
):
    jump = await _listen(
        0,
        asyncssh.generate_private_key("ssh-ed25519"),
        server.authorized,
        server_factory=_Forwarding,
    )
    try:
        with pytest.raises(SSHError) as refused:
            await _through_a_jump_host(server, tmp_path, jump.get_port())
    finally:
        jump.close()
        await jump.wait_closed()

    assert str(refused.value) == (
        "A jump host on the way to target was refused: Host key is not trusted for host "
        "127.0.0.1. sshler checks a jump host against your own known hosts files only: "
        "connect to it once with `ssh`, which records its key, then try again."
    )
    assert _own_lines() == []
