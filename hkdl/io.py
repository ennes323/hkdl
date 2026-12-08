"""Terminal formatting shared by commands."""

from __future__ import annotations

import json
import sys


def format_bytes(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB", "PiB", "EiB"):
        if value < 1024 or unit == "EiB":
            return f"{size} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable size unit")


def print_json(payload: object) -> None:
    encoding = (getattr(sys.stdout, "encoding", None) or "").lower().replace("-", "")
    print(json.dumps(payload, ensure_ascii="utf" not in encoding, separators=(",", ":")))


def notice(text: str) -> None:
    """Print a status line on stderr, leaving the command's streams untouched."""
    try:
        print(f"[hkdl] {text}", file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass
