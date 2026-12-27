"""Canonical Mino application version reader and strict SemVer validator."""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Optional


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_APP_VERSION = "0.0.0"

# Strict ASCII SemVer 2.0.0: rejects non-ASCII digits (1２.2.3, 1.2.3-rc.2٣),
# leading zeros (01.2.3), empty prerelease segments (1.2.3-rc..2), and token strings (ghp_*).
STRICT_SEMVER_RE = re.compile(
    r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$",
    re.ASCII,
)


def sanitize_app_version(value: Any) -> str:
    """Validate an application version string strictly as ASCII SemVer 2.0.0, falling back to 0.0.0."""
    if value is None:
        return DEFAULT_APP_VERSION
    text = str(value).strip()
    if not text or len(text) > 64 or not STRICT_SEMVER_RE.fullmatch(text):
        return DEFAULT_APP_VERSION
    return text


def get_app_version(version_file: Optional[Path] = None) -> str:
    """Read and strictly validate the canonical version string from repository VERSION file."""
    path = version_file if version_file is not None else (REPO_ROOT / "VERSION")
    try:
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return sanitize_app_version(text)
    except (OSError, UnicodeDecodeError):
        pass
    return DEFAULT_APP_VERSION
