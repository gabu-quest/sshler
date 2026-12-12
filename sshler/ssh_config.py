from __future__ import annotations

import glob
import os
from pathlib import Path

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


def _host_names_in(path: Path, *, seen: set[Path]) -> list[str]:
    """The names on the ``Host`` lines of ``path`` and the files it includes, in order.

    A pattern (``*``, ``?``) is no box. The values of a host are asyncssh's to read
    (``sshler.ssh.resolve``); this walk only finds the names."""
    names: list[str] = []
    if not path.exists() or not path.is_file():
        return names

    real_path = path.resolve()
    if real_path in seen:
        return names
    seen.add(real_path)

    # A byte that is not UTF-8 (a comment saved in a legacy code page) must not stop sshler,
    # nor a file it may not read: the hosts are what it can read.
    try:
        with path.open("r", encoding="utf-8", errors="replace") as file_pointer:
            lines = file_pointer.readlines()
    except OSError:
        return names

    for line in lines:
        try:
            tokens = split_config_line(line.strip())
        except ValueError:
            continue
        if not tokens:
            continue
        keyword = tokens[0].lower()
        if keyword == "host":
            names.extend(
                pattern for pattern in tokens[1:] if not any(ch in pattern for ch in "*? ")
            )
        elif keyword == "include":
            for include_pattern in tokens[1:]:
                for include_path in _include_files(include_pattern):
                    names.extend(_host_names_in(include_path, seen=seen))
    return names


def load_host_names(explicit_path: str | None = None) -> list[str]:
    """The host names of the ssh config (``explicit_path``, ``$SSHLER_SSH_CONFIG`` or
    ``~/.ssh/config``), each once, in the order they first appear."""
    explicit = explicit_path or os.getenv(SSH_CONFIG_ENV)
    path = Path(explicit).expanduser() if explicit else DEFAULT_SSH_CONFIG
    return list(dict.fromkeys(_host_names_in(path, seen=set())))
