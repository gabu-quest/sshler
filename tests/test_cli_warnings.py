"""Server commands start without asyncssh's DSA deprecation warnings; other warnings still show."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


def _run(program: str, config_dir: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "SSHLER_CONFIG_DIR": str(config_dir)}
    env.pop("PYTHONWARNINGS", None)
    return subprocess.run(
        [sys.executable, "-c", program],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=False,
    )


def test_status_prints_no_dsa_warning(tmp_path: Path) -> None:
    result = _run(
        "import sys; sys.argv = ['sshler', 'status']; from sshler.cli import main; main()",
        tmp_path,
    )
    assert (result.stdout, result.stderr) == ("sshler is not running\n", "")


@pytest.mark.parametrize(
    ("message", "module"),
    [
        pytest.param("some other warning", "asyncssh.crypto.misc", id="other-message"),
        pytest.param("DSA is deprecated", "someone.else", id="other-module"),
    ],
)
def test_a_warning_the_filter_does_not_name_still_shows(
    message: str, module: str, tmp_path: Path
) -> None:
    result = _run(
        f"import warnings, sshler; warnings.warn_explicit("
        f"{message!r}, UserWarning, '<test>', 1, module={module!r})",
        tmp_path,
    )
    assert result.stderr == f"<test>:1: UserWarning: {message}\n"
