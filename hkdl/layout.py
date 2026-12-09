"""Research root paths, names, and the write rules for JSON records.

Record paths and Run refs take immutable keys; worktrees and displays take
current names. The CLI resolver owns validation and translation. Full names have
one part for an Experiment, two for a Variant, and three for a Run; name
resolution never uses the current directory.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from heapq import heapify, heappop, heappush
from pathlib import Path
from typing import Any, Optional

from .diagnostics import get_logger
from .errors import Conflict, HkdlError, InvalidInput, NotFound
from .io import notice

logger = get_logger(__name__)

NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
RUN = re.compile(r"r[0-9]+")
RESERVED_EXPERIMENTS = {"checkouts"}


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def validate_name(kind: str, name: str) -> None:
    valid = (
        NAME.fullmatch(name)
        and ".." not in name
        and not name.endswith((".", ".lock"))
        and not (kind == "Variant" and RUN.fullmatch(name))
        and not (kind == "Experiment" and name in RESERVED_EXPERIMENTS)
    )
    if not valid:
        raise InvalidInput(f"invalid {kind} name: {name}")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from None


def _encoded(document: Any) -> bytes:
    return (json.dumps(document, ensure_ascii=False, indent=2) + "\n").encode("utf-8", "backslashreplace")


def _temporary(path: Path, data: bytes) -> str:
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
    return name


def write_atomic(path: Path, document: Any) -> None:
    os.replace(_temporary(path, _encoded(document)), path)


def write_once(path: Path, document: Any) -> None:
    """Publish a create-once file; `os.link` fails when the target exists.

    The link is the publication. After it succeeds the record exists, so a
    failure to remove the temporary name is reported and does not fail the write.
    """
    name = _temporary(path, _encoded(document))
    try:
        os.link(name, path)
    except BaseException:
        os.unlink(name)
        raise
    try:
        os.unlink(name)
    except OSError as error:
        logger.warning("temporary record cleanup failed path=%s", name, exc_info=True)
        notice(f"warning: cannot remove temporary file {name}: {error}")


@dataclass(frozen=True)
class RunRef:
    """Resolved keys for an Experiment, Variant, or Run; full is key identity."""

    experiment: str
    variant: Optional[str] = None
    run: Optional[str] = None

    @property
    def full(self) -> str:
        return "/".join(part for part in (self.experiment, self.variant, self.run) if part is not None)

    @property
    def git_ref(self) -> str:
        return f"refs/hkdl/runs/{self.full}"


@dataclass(frozen=True)
class Place:
    """Where the current directory sits inside the research root."""

    experiment: Optional[str] = None
    variant: Optional[str] = None
    relative: str = "."
    in_checkout: bool = False


@dataclass(frozen=True)
class Root:
    """One command's record snapshot and name indexes; never shared across commands."""

    path: Path
    _documents: dict = field(default_factory=dict, compare=False, repr=False)
    _names: dict = field(default_factory=dict, compare=False, repr=False)

    def _read(self, path: Path) -> dict:
        if path not in self._documents:
            self._documents[path] = read_json(path)
        return self._documents[path]

    def restart_lookup(self) -> None:
        """Discard a snapshot after releasing admission; a peer may have renamed."""
        self._documents.clear()
        self._names.clear()

    def publish(self, path: Path, document: dict) -> None:
        """Publish a lifecycle record and refresh this command's lookup snapshot."""
        write_atomic(path, document)
        self._documents[path] = document
        self._names.clear()

    @property
    def hkdl(self) -> Path:
        return self.path / ".hkdl"

    @property
    def code_git(self) -> Path:
        return self.hkdl / "code.git"

    def experiment_dir(self, experiment: str) -> Path:
        return self.hkdl / "experiments" / experiment

    def variant_dir(self, experiment: str, variant: str) -> Path:
        return self.experiment_dir(experiment) / "variants" / variant

    def worktree(self, experiment: str, variant: str) -> Path:
        exp = self.require_experiment(experiment)
        record = self.require_variant(experiment, variant)
        bases = [self.path / exp["name"]]
        if exp.get("pending_rename"):
            bases.append(self.path / exp["pending_rename"])
        names = [record["name"]]
        if record.get("pending_rename"):
            names.append(record["pending_rename"])
        candidates = list(dict.fromkeys(base / name for base in bases for name in names))
        found = [path for path in candidates if os.path.lexists(path)]
        if len(found) > 1:
            raise HkdlError("rename needs repair: multiple Variant paths exist; inspect old/new paths and worktree registrations, then retry")
        return found[0] if found else candidates[0]

    def run_dir(self, ref: RunRef) -> Path:
        return self.variant_dir(ref.experiment, ref.variant) / "runs" / ref.run

    def config(self) -> dict:
        return read_json(self.hkdl / "config.json")

    def require_experiment(self, experiment: str) -> dict:
        path = self.experiment_dir(experiment) / "experiment.json"
        if not path.is_file():
            raise NotFound(f"no Experiment: {experiment}")
        return self._read(path)

    def require_variant(self, experiment: str, variant: str) -> dict:
        path = self.variant_dir(experiment, variant) / "variant.json"
        if not path.is_file():
            raise NotFound(f"no Variant: {experiment}/{variant}")
        return self._read(path)

    def experiments(self) -> list:
        base = self.hkdl / "experiments"
        return sorted(p.name for p in base.iterdir() if (p / "experiment.json").is_file())

    def variants(self, experiment: str) -> list:
        records = dict(self._entries(experiment))
        order = {key: (record["created_at"], record["name"], key) for key, record in records.items()}
        ready, children = [], {}
        for key, record in records.items():
            parent = record.get("parent")
            if parent and parent["experiment"] == experiment and parent["variant"] in records:
                parent_key = parent["variant"]
                if order[key][0] == order[parent_key][0]:
                    children.setdefault(parent_key, []).append(key)
                    continue
            ready.append(order[key])
        heapify(ready)
        ordered = []
        while ready:
            _, _, key = heappop(ready)
            ordered.append(key)
            for child in children.get(key, ()):
                heappush(ready, order[child])
        if len(ordered) != len(records):
            raise ValueError(f"cyclic Variant lineage in {self.experiment_dir(experiment)}")
        return ordered

    def place(self) -> Place:
        cwd = Path(os.path.realpath(os.getcwd()))
        parts = cwd.relative_to(self.path).parts if cwd.is_relative_to(self.path) else ()
        if parts[:1] == ("checkouts",):
            return Place(in_checkout=True)
        place = Place()
        variant_top = None
        if parts:
            try:
                ref = self.resolve("/".join(parts[:2]))
            except (InvalidInput, NotFound):
                pass
            else:
                place = Place(ref.experiment, ref.variant, "/".join(parts[2:]) or ".")
                if ref.variant is not None and not self.require_variant(ref.experiment, ref.variant).get("deleted_at"):
                    variant_top = self.path.joinpath(*parts[:2])

        # Read linked worktree metadata directly so Run admission stays clear of git.lock.
        for top in (cwd, *cwd.parents):
            if top == variant_top:
                break
            git_file = top / ".git"
            try:
                if not git_file.is_file():
                    continue
                pointer = os.fsdecode(git_file.read_bytes()).rstrip("\r\n")
                if not pointer.startswith("gitdir: "):
                    continue
                admin = Path(os.path.realpath(top / pointer[8:]))
                if admin.parent == self.code_git / "worktrees":
                    return Place(in_checkout=True)
            except (OSError, ValueError):
                continue
        return place

    def _entries(self, experiment: Optional[str]):
        if experiment is None:
            keys = self.experiments()
        else:
            base = self.experiment_dir(experiment) / "variants"
            keys = sorted(p.name for p in base.iterdir() if (p / "variant.json").is_file())
        for key in keys:
            record = self.require_experiment(key) if experiment is None else self.require_variant(experiment, key)
            yield key, record

    def check_available(self, experiment: Optional[str], name: str, owner: Optional[str] = None) -> None:
        """Check reservations under root admission, including deleted records."""
        for key, record in self._entries(experiment):
            names = {key, record["name"], *record.get("former_names", [])}
            names.add(record.get("pending_rename"))
            if name in names and key != owner:
                kind = "Experiment" if experiment is None else "Variant"
                raise Conflict(f"{kind} exists: {name}")

    def resolve(self, text: str, stored: bool = False, expected: Optional[int] = None) -> RunRef:
        """Translate a full name once at entry; stored names may use history.

        The result contains keys only. Pending targets are accepted; historical
        CLI names fail with the current name. Readers use stored=True for records.
        """
        parts = text.split("/")
        if expected == 3 and (len(parts) != 3 or not RUN.fullmatch(parts[-1])):
            raise InvalidInput(f"not a Run name: {text}; use <experiment>/<variant>/r<N>")
        if len(parts) not in (1, 2, 3):
            raise InvalidInput("use <experiment>, <experiment>/<variant>, or <experiment>/<variant>/r<N>")
        if len(parts) == 3:
            resolve_run(text)
        else:
            validate_name("Experiment", parts[0])
            if len(parts) == 2:
                validate_name("Variant", parts[1])
        keys = []
        for index, name in enumerate(parts[:2]):
            experiment = keys[0] if index else None
            if experiment not in self._names:
                lookup = {}
                for key, record in self._entries(experiment):
                    for alias in {key, record["name"], *record.get("former_names", []), record.get("pending_rename")}:
                        if alias is not None:
                            lookup[alias] = (key, record)
                self._names[experiment] = lookup
            found = self._names[experiment].get(name)
            if found is None:
                kind = "Experiment" if not index else "Variant"
                raise NotFound(f"no {kind}: {'/'.join(parts[:index + 1])}")
            key, record = found
            keys.append(key)
            if not stored and name not in (record["name"], record.get("pending_rename")):
                current = record["name"] if not index else self.require_experiment(keys[0])["name"] + "/" + record["name"]
                raise NotFound(f"old name: {'/'.join(parts[:index + 1])}; current name: {current}")
        return RunRef(keys[0], keys[1] if len(keys) > 1 else None, parts[2] if len(parts) == 3 else None)

    def display(self, ref: RunRef, deleted: bool = False) -> str:
        parts = [self.require_experiment(ref.experiment)["name"]]
        if ref.variant is not None:
            parts.append(self.require_variant(ref.experiment, ref.variant)["name"])
        if ref.run is not None:
            parts.append(ref.run)
        removed = self.require_experiment(ref.experiment).get("deleted_at")
        if ref.variant is not None:
            removed = removed or self.require_variant(ref.experiment, ref.variant).get("deleted_at")
        suffix = " (deleted)" if deleted and removed else ""
        return "/".join(parts) + suffix


def is_run_name(text: str) -> bool:
    return len(text.split("/")) == 3


def resolve_run(text: str) -> RunRef:
    """Validate a full Run name independently of the current directory."""
    parts = text.split("/")
    if len(parts) != 3 or not RUN.fullmatch(parts[-1]):
        raise InvalidInput(f"not a Run name: {text}; use <experiment>/<variant>/r<N>")
    validate_name("Experiment", parts[0])
    validate_name("Variant", parts[1])
    return RunRef(*parts)
