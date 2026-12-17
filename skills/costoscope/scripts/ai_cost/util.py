from __future__ import annotations

import datetime as dt
import os
import re
import subprocess
import sys
from functools import lru_cache
from pathlib import Path

APP_NAME = "costoscope"


def app_data_dir(explicit: str | Path | None = None) -> Path:
    """Return the private, per-user directory for the ledger and reports."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("COSTOSCOPE_HOME")
    if env:
        return Path(env).expanduser().resolve()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif os.name == "nt":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / APP_NAME


def utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def iso_from_milliseconds(value: int | float) -> str:
    return (
        dt.datetime.fromtimestamp(value / 1000, dt.timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def local_timezone():
    return dt.datetime.now().astimezone().tzinfo


def parse_bound(value: str, end: bool = False) -> str:
    """Convert a CLI date or ISO timestamp to a UTC bound.

    A bare date is a local calendar day. For end=True a bare date means the
    following midnight (exclusive). A timestamp with a time is taken exactly.
    """
    text = value.strip()
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        day = dt.date.fromisoformat(text)
        point = dt.datetime.combine(day, dt.time.min, tzinfo=local_timezone())
        if end:
            point += dt.timedelta(days=1)
        return point.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    point = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if point.tzinfo is None:
        point = point.replace(tzinfo=local_timezone())
    return point.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def local_date(iso_timestamp: str) -> str:
    point = dt.datetime.fromisoformat(iso_timestamp.replace("Z", "+00:00"))
    return point.astimezone(local_timezone()).date().isoformat()


@lru_cache(maxsize=None)
def repository_root(path: str) -> str:
    """Return the git worktree root for a logged cwd, or the cwd itself."""
    candidate = Path(path).expanduser()
    if candidate.is_file():
        candidate = candidate.parent
    try:
        result = subprocess.run(
            ["git", "-C", str(candidate), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return str(Path(result.stdout.strip()).resolve())
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        return str(candidate.resolve())
    except OSError:
        return str(candidate)


def path_is_inside(path: str | None, roots: list[str] | None) -> bool:
    if not roots:
        return True
    if not path:
        return False
    candidate = Path(path).expanduser()
    try:
        candidate = candidate.resolve()
    except OSError:
        candidate = candidate.absolute()
    for root in roots:
        try:
            if candidate == Path(root) or candidate.is_relative_to(Path(root)):
                return True
        except (OSError, ValueError):
            continue
    return False


def repository_slug(path: str) -> str:
    name = Path(path).name.lower()
    slug = re.sub(r"[^a-z0-9]+", "-", name).strip("-")
    return slug or "repository"


@lru_cache(maxsize=None)
def git_root(path: str) -> str:
    return repository_root(path)


def money(value: float) -> str:
    return f"¥{value:,.2f}"


def compact_money(value: float) -> str:
    if abs(value) >= 100:
        return f"¥{value:,.0f}"
    return f"¥{value:,.2f}"


def _strip_trailing_newline(text: str) -> str:
    return text[:-1] if text.endswith("\n") else text
