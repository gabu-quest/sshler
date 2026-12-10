"""A refused host key keeps its own words, and recording a key works on every platform.

The loopback tests of ``tests/test_known_hosts.py`` run on POSIX only. These need no
server, so the recording path (its file lock is different code on Windows) and the two
failure caches are tested wherever the suite runs.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import asyncssh
import pytest

from sshler.api import dependencies
from sshler.api.dependencies import APIDependencies
from sshler.known_hosts import HostKeys
from sshler.ssh import HostKeyRefusedError
from sshler.ssh_pool import SSHConnectionPool

REFUSAL = "The host key of db1 changed: it presented SHA256:abc, which is not the key in f line 1"


def _public_key() -> asyncssh.SSHKey:
    return asyncssh.generate_private_key("ssh-ed25519").convert_to_public()


def _line(pattern: str, key: asyncssh.SSHKey) -> str:
    algorithm, data = key.export_public_key("openssh").decode().split()[:2]
    return f"{pattern} {algorithm} {data}"


def _meet(own: Path, host: str, port: int, key: asyncssh.SSHKey) -> tuple[bool, HostKeys]:
    """One connection's check of ``key``, as asyncssh drives it: the trusted keys first,
    then the question about a key that is none of them."""
    keys = HostKeys([], own)
    trusted = keys(host, "192.0.2.7", port if port != 22 else None)[0]
    if key in trusted:
        return True, keys
    return keys.validate(host, "192.0.2.7", port, key), keys


def test_a_new_host_is_recorded_once_and_trusted_after(tmp_path: Path):
    own = tmp_path / "config" / "known_hosts"
    key = _public_key()

    assert _meet(own, "db1", 22, key)[0] is True
    assert own.read_text(encoding="utf-8").splitlines() == [_line("db1", key)]

    # the second connection finds it among the trusted keys and records nothing
    assert HostKeys([], own)("db1", "192.0.2.7", None)[0] == [key]
    assert _meet(own, "db1", 22, key)[0] is True
    assert own.read_text(encoding="utf-8").splitlines() == [_line("db1", key)]


def test_a_port_other_than_22_is_recorded_in_brackets(tmp_path: Path):
    own = tmp_path / "known_hosts"
    key = _public_key()

    assert _meet(own, "db1", 2222, key)[0] is True

    assert own.read_text(encoding="utf-8").splitlines() == [_line("[db1]:2222", key)]
    assert HostKeys([], own)("db1", "192.0.2.7", 2222)[0] == [key]
    assert HostKeys([], own)("db1", "192.0.2.7", None)[0] == []


def test_a_changed_key_is_refused_with_the_line_and_nothing_is_recorded(tmp_path: Path):
    own = tmp_path / "known_hosts"
    first, second = _public_key(), _public_key()
    assert _meet(own, "db1", 22, first)[0] is True

    accepted, keys = _meet(own, "db1", 22, second)

    assert accepted is False
    assert keys.refusal == (
        f"The host key of db1 changed: it presented {second.get_fingerprint()}, which is "
        f"not the key in {own} line 1, so sshler refused the connection. If the server's "
        f"key was changed on purpose, remove line 1 of {own}, then connect again."
    )
    assert own.read_text(encoding="utf-8").splitlines() == [_line("db1", first)]


def test_two_first_contacts_that_both_saw_no_key_record_one_line(tmp_path: Path):
    """Both connections matched before either recorded; the second re-reads under the
    lock, finds the first one's line and adds none."""
    own = tmp_path / "known_hosts"
    key = _public_key()
    one, two = HostKeys([], own), HostKeys([], own)
    assert one("db1", "192.0.2.7", None)[0] == []
    assert two("db1", "192.0.2.7", None)[0] == []

    assert one.validate("db1", "192.0.2.7", 22, key) is True
    assert two.validate("db1", "192.0.2.7", 22, key) is True

    assert own.read_text(encoding="utf-8").splitlines() == [_line("db1", key)]


def test_the_second_of_two_first_contacts_with_another_key_is_refused(tmp_path: Path):
    own = tmp_path / "known_hosts"
    first, second = _public_key(), _public_key()
    one, two = HostKeys([], own), HostKeys([], own)
    one("db1", "192.0.2.7", None)
    two("db1", "192.0.2.7", None)

    assert one.validate("db1", "192.0.2.7", 22, first) is True
    assert two.validate("db1", "192.0.2.7", 22, second) is False

    assert two.refusal is not None
    assert two.refusal.startswith("The host key of db1 changed: it presented ")
    assert own.read_text(encoding="utf-8").splitlines() == [_line("db1", first)]


def test_a_box_with_its_own_file_refuses_a_host_not_in_it(tmp_path: Path):
    only = tmp_path / "only_hosts"
    only.write_text("", encoding="utf-8")
    keys = HostKeys([str(only)], None)
    assert keys("db1", "192.0.2.7", None)[0] == []

    assert keys.validate("db1", "192.0.2.7", 22, _public_key()) is False

    assert keys.refusal == (
        f"The host key of db1 is not in {only}, the one file this box trusts; add the "
        "host's key there to connect."
    )
    assert only.read_text(encoding="utf-8") == ""


@pytest.mark.asyncio
async def test_the_pool_answers_a_refused_key_with_the_refusal_every_time():
    """A refusal is an answer, not an unreachable box: the pool's failure cache would
    replace its words with "unreachable (cached, retry in 60s)" for a minute."""
    pool = SSHConnectionPool()
    attempts = 0

    async def refuse() -> asyncssh.SSHClientConnection:
        nonlocal attempts
        attempts += 1
        raise HostKeyRefusedError(REFUSAL)

    for _ in range(3):
        with pytest.raises(HostKeyRefusedError) as refused:
            await pool.acquire(SimpleNamespace(name="db1"), refuse)  # type: ignore[arg-type]
        assert str(refused.value) == REFUSAL
    assert attempts == 3


@pytest.mark.asyncio
async def test_the_box_connection_answers_a_refused_key_with_the_refusal_every_time(
    monkeypatch: pytest.MonkeyPatch,
):
    attempts = 0

    async def refuse(*args: object, **kwargs: object) -> asyncssh.SSHClientConnection:
        nonlocal attempts
        attempts += 1
        raise HostKeyRefusedError(REFUSAL)

    monkeypatch.setattr(dependencies, "connect", refuse)
    box = SimpleNamespace(name="db1", connect_host="db1", user=None, port=None, keyfile=None)
    box.known_hosts = None
    config = SimpleNamespace(ssh_config_path=None)

    for _ in range(3):
        with pytest.raises(HostKeyRefusedError) as refused:
            await APIDependencies.connect_for_box(None, box, config)  # type: ignore[arg-type]
        assert str(refused.value) == REFUSAL
    assert attempts == 3
