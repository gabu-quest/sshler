from __future__ import annotations

import glob
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SSH_CONFIG_ENV = "SSHLER_SSH_CONFIG"
DEFAULT_SSH_CONFIG = Path.home() / ".ssh" / "config"


def split_config_line(line: str) -> list[str]:
    """The words of an ssh config line, split by OpenSSH's rule (``argv_split`` in misc.c).

    Words are split on spaces and tabs; a ``#`` that starts a word ends the line, and
    one inside a word (``Host a#b``) or inside quotes is kept. Quotes may open anywhere
    in a word and are removed. A backslash escapes a quote or a backslash, and a space
    outside quotes; any other backslash is kept, so ``C:\\Users\\me\\key`` reads as
    written. The keyword may be joined to its value by one ``=`` (``Port=22``,
    ``Port = 22``). asyncssh 2.24.2 splits lines by the same rule.

    Raises:
        ValueError: a quote is never closed (OpenSSH refuses the line).
    """
    words: list[str] = []
    index = 0
    while index < len(line):
        if line[index] in " \t":
            index += 1
            continue
        if line[index] == "#":
            break
        word: list[str] = []
        quote = ""
        while index < len(line):
            char = line[index]
            following = line[index + 1 : index + 2]
            if char == "\\" and (following in ("'", '"', "\\") or (following == " " and not quote)):
                index += 1
                word.append(following)
            elif not quote and char in " \t":
                break
            elif not quote and char in ("'", '"'):
                quote = char
            elif quote and char == quote:
                quote = ""
            else:
                word.append(char)
            index += 1
        if quote:
            raise ValueError("Invalid quotes")
        words.append("".join(word))
    if words:
        keyword, equals, value = words[0].partition("=")
        rest = words[1:]
        if not equals and rest and rest[0].startswith("="):
            rest = ([rest[0][1:]] if rest[0] != "=" else []) + rest[1:]
        words = [keyword] + ([value] if value else []) + rest
    return words


def _include_files(pattern: str) -> list[Path]:
    """The files an ``Include`` pattern names, as OpenSSH and asyncssh 2.24.2 find them:
    ``~`` expanded, a relative pattern under ``~/.ssh``, hidden files only when named,
    in sorted order."""
    expanded = os.path.expanduser(pattern)
    if not os.path.isabs(expanded):
        ssh_dir = glob.escape(os.path.expanduser(os.path.join("~", ".ssh")))
        expanded = os.path.join(ssh_dir, expanded)
    return [Path(match) for match in sorted(glob.glob(expanded)) if os.path.isfile(match)]


@dataclass
class HostConfig:
    """Subset of SSH host configuration important to sshler."""

    name: str
    hostname: str | None = None
    user: str | None = None
    port: int | None = None
    identity_files: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


def _port_number(value: str | None) -> int | None:
    """The port a ``Port`` line names, or None for one sshler cannot read as a number
    (``Port ssh``, a bare ``Port``): it costs that host its port, never the server its start."""
    try:
        return int(value) if value is not None else None
    except ValueError:
        return None


def _expand_path(value: str, *, base_dir: Path) -> str:
    expanded = os.path.expandvars(os.path.expanduser(value))
    expanded_path = Path(expanded)
    if expanded_path.is_absolute():
        return str(expanded_path)
    return str((base_dir / expanded_path).resolve())


def _parse_file(path: Path, *, seen: set[Path]) -> dict[str, HostConfig]:
    hosts: dict[str, HostConfig] = {}
    if not path.exists() or not path.is_file():
        return hosts

    real_path = path.resolve()
    if real_path in seen:
        return hosts
    seen.add(real_path)

    current_patterns: list[str] = []
    current_options: dict[str, Any] = {}

    def flush() -> None:
        nonlocal current_patterns, current_options
        if not current_patterns:
            return
        for pattern in current_patterns:
            if any(ch in pattern for ch in "*? "):
                continue
            entry = HostConfig(
                name=pattern,
                hostname=current_options.get("hostname"),
                user=current_options.get("user"),
                port=_port_number(current_options.get("port")),
                identity_files=[
                    _expand_path(value, base_dir=path.parent)
                    for value in current_options.get("identityfile", [])
                ],
                raw=current_options.copy(),
            )
            hosts[pattern] = entry
        current_patterns = []
        current_options = {}

    # A byte that is not UTF-8 (a comment saved in a legacy code page) must not stop sshler,
    # nor a file it may not read: the hosts are what it can read.
    try:
        with path.open("r", encoding="utf-8", errors="replace") as file_pointer:
            lines = file_pointer.readlines()
    except OSError:
        return hosts

    for line in lines:
        try:
            tokens = split_config_line(line.strip())
        except ValueError:
            continue
        if not tokens:
            continue

        keyword = tokens[0].lower()
        values = tokens[1:]
        if keyword == "host":
            flush()
            current_patterns = values
            current_options = {}
            continue

        if keyword == "include":
            for include_pattern in values:
                for include_path in _include_files(include_pattern):
                    hosts.update(_parse_file(include_path, seen=seen))
            continue

        if keyword == "match":
            flush()
            current_patterns = []
            current_options = {}
            continue

        if not current_patterns:
            continue

        if keyword in {"hostname", "user", "port"} and values:
            current_options[keyword] = values[-1]
        elif keyword == "identityfile" and values:
            current_options.setdefault("identityfile", []).extend(values)
        else:
            current_options[keyword] = values[-1] if values else None

    flush()
    return hosts


def load_ssh_config(explicit_path: str | None = None) -> dict[str, HostConfig]:
    explicit = explicit_path or os.getenv(SSH_CONFIG_ENV)
    seen: set[Path] = set()
    candidates: list[Path] = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    else:
        candidates.append(DEFAULT_SSH_CONFIG)

    aggregated: dict[str, HostConfig] = {}
    for candidate in candidates:
        aggregated.update(_parse_file(candidate, seen=seen))
    return aggregated
