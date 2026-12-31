"""OpenHive - Multi-agent AI swarm control center for Windows (with Hexagon NPU support)."""

import os as _os

# Some security/EDR agents set SSLKEYLOGFILE to a virtual pipe path that breaks Python's ssl module.
# Remove it before urllib3/requests/ssl initialize so HTTPS calls work reliably (and keys are never logged).
_os.environ.pop("SSLKEYLOGFILE", None)

__version__ = "1.0.0"
