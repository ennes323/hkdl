"""Read Run records. `running` and `incomplete` are derived here, never stored."""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import List, Optional

from . import control
from .errors import NotFound
from .layout import Root, RunRef, read_json


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_status(start: dict, end: Optional[dict], directory: Optional[Path] = None) -> str:
    if end is not None:
        return end["status"]
    if directory is not None:
        try:
            descriptor = control.open_writer(directory)
        except OSError:
            pass
        else:
            if descriptor is None:
                return "incomplete"
            os.close(descriptor)
            return "running"
    if start["host"] == socket.gethostname() and _alive(start["pid"]):
        return "running"
    return "incomplete"


def deletion_path(root: Root, ref: RunRef):
    """Markers belong to Variant records, outside the immutable Run directory."""
    return root.variant_dir(ref.experiment, ref.variant) / "deleted-runs" / (ref.run + ".json")


def load_run(root: Root, ref: RunRef) -> dict:
    directory = root.run_dir(ref)
    if not (directory / "start.json").is_file():
        raise NotFound(f"no Run: {root.display(ref, deleted=True)}")
    start = read_json(directory / "start.json")
    # Translate copies for readers; the immutable start.json retains its history.
    experiment = root.require_experiment(ref.experiment)
    variant = root.require_variant(ref.experiment, ref.variant)
    start["experiment"] = experiment["name"]
    start["variant"] = variant["name"]
    for use in start["uses"]:
        use["run"] = root.display(root.resolve(use["run"], stored=True))
    end = read_json(directory / "end.json") if (directory / "end.json").is_file() else None
    summary_path = directory / "summary.json"
    deleted = deletion_path(root, ref)
    return {
        "name": root.display(ref),
        "run": ref.run,
        "directory": str(directory),
        "start": start,
        "end": end,
        "status": run_status(start, end, directory),
        "deleted_at": read_json(deleted)["deleted_at"] if deleted.exists() else None,
        "variant_deleted_at": variant.get("deleted_at") or experiment.get("deleted_at") or None,
        "summary": read_json(summary_path) if summary_path.is_file() else {},
        "warnings": list((end or {}).get("warnings", [])),
    }


def variant_runs(root: Root, experiment: str, variant: str) -> List[dict]:
    base = root.variant_dir(experiment, variant) / "runs"
    names = [p.name for p in base.iterdir() if (p / "start.json").is_file()] if base.is_dir() else []
    names.sort(key=lambda name: int(name[1:]))
    return [load_run(root, RunRef(experiment, variant, name)) for name in names]
