"""Package metadata export for sshler."""

import warnings
from importlib import metadata

__all__ = ["__version__"]

# asyncssh's crypto modules name DSA key types at import, and cryptography 51 warns
# "DSA is deprecated" for each: noise on every server command, with nothing for the user
# to do. Set here, before any sshler module imports asyncssh. The filter is matched on
# the message and those modules (the category, CryptographyDeprecationWarning, is a
# UserWarning; naming it would import cryptography on the client commands too). Remove
# it when asyncssh stops importing DSA.
warnings.filterwarnings(
    "ignore",
    message="DSA is deprecated",
    category=UserWarning,
    module=r"asyncssh\.crypto\.",
)

try:
    __version__ = metadata.version("sshler")
except metadata.PackageNotFoundError:  # pragma: no cover - fallback for editable installs
    __version__ = "0.0.0"
