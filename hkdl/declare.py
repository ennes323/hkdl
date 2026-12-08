"""Declare Experiments and Variants under shared root admission.

The CLI holds root admission from resolution through publication. Variant
creation owns sorted source/shared and destination/exclusive locks through
record publication. create.json precedes branch creation and keeps failed creates
recoverable until variant.json publishes the Variant. Helpers snapshot
sources only after the declaring command has taken these locks.
"""

from __future__ import annotations

import errno
import os
import shutil
import tempfile
from contextlib import ExitStack
from pathlib import Path
from typing import Optional, Tuple

from . import gitstore
from .errors import Conflict, HkdlError, InvalidInput, NotFound
from .io import notice
from .layout import Root, RunRef, now, read_json, validate_name, write_once
from .locks import Lock

ROOT_POINTER = "Read ../../AGENTS.md first. It explains how HKDL records this directory.\n"
FALLBACK_POINTER = "Read ../../.hkdl/AGENTS.md first. It explains how HKDL records this directory.\n"
POINTER = ROOT_POINTER
POINTERS = (ROOT_POINTER, FALLBACK_POINTER)


def create_experiment(root: Root, name: str, note: Optional[str]) -> None:
    _create_experiment(root, name, note)


def _create_experiment(root: Root, name: str, note: Optional[str]) -> None:
    if len(name.split("/")) != 1:
        raise InvalidInput("use <experiment>")
    validate_name("Experiment", name)
    if os.path.lexists(root.path / name) and not (root.path / name).is_dir():
        raise Conflict(f"Experiment path is not a directory: {root.path / name}")
    root.check_available(None, name)
    directory = root.experiment_dir(name)
    # Stage outside experiments: neither readers nor reservations can see it.
    temporary = Path(tempfile.mkdtemp(prefix="experiment-", dir=root.hkdl))
    try:
        (temporary / "variants").mkdir()
        write_once(temporary / "experiment.json", {
            "name": name, "created_at": now(), "note": note, "conclusion": None,
        })
        (root.path / name).mkdir(exist_ok=True)
        try:
            os.rename(temporary, directory)
        except OSError as error:
            # Two creates can pass the reservation check under the shared root
            # lock; the rename onto the published directory decides the winner.
            if error.errno in (errno.EEXIST, errno.ENOTEMPTY):
                raise Conflict(f"Experiment exists: {name}") from None
            raise
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    print(name)


def _from_run(root: Root, text: RunRef) -> Tuple[str, dict]:
    ref = text
    if not (root.run_dir(ref) / "start.json").is_file():
        raise NotFound(f"no Run: {root.display(ref, deleted=True)}")
    base = gitstore.git("rev-parse", ref.git_ref, cwd=root.code_git).strip()
    return base, {"experiment": ref.experiment, "variant": ref.variant, "run": ref.run}


def _from_variant(root: Root, text: RunRef, max_text: int) -> Tuple[str, dict]:
    parent_experiment, parent = text.experiment, text.variant
    root.require_variant(parent_experiment, parent)
    top = root.worktree(parent_experiment, parent)
    if not top.is_dir():
        raise NotFound(f"{root.display(text)} has no directory; use one of its Runs")
    code = gitstore.snapshot(top, root.code_git, max_text, None, f"hkdl: state of {root.display(text)}")
    return code["commit"], {"experiment": parent_experiment, "variant": parent, "run": None}


def _from_source(root: Root, source: str, ref: Optional[str], max_text: int) -> Tuple[str, dict]:
    path = Path(source).expanduser()
    if not path.exists():
        base = gitstore.fetch_source(root.code_git, source, ref, False)
        return base, {"kind": "url", "location": source, "ref": ref, "commit": base}
    try:
        top = Path(gitstore.git("rev-parse", "--show-toplevel", cwd=path).strip())
        shallow = gitstore.git("rev-parse", "--is-shallow-repository", cwd=top).strip() == "true"
    except HkdlError:
        raise InvalidInput(f"{source} is not a git repository; run git init there first") from None
    commit = gitstore.fetch_source(root.code_git, str(top), ref, shallow)
    base = commit if ref else gitstore.import_local_work(top, root.code_git, commit, max_text)
    return base, {"kind": "path", "location": str(top), "ref": ref, "commit": commit}


def create_variant(root: Root, target: RunRef, source: Optional[str], ref: Optional[str], origin: Optional[RunRef], note: Optional[str]) -> None:
    with ExitStack() as held:
        _create_variant(root, target, source, ref, origin, note, held)


# Flow: reserve record and locks -> resolve source -> publish create intent
#       -> branch/worktree -> publish Variant -> remove intent.
def _create_variant(root: Root, target: RunRef, source: Optional[str], ref: Optional[str], origin: Optional[RunRef], note: Optional[str], held: ExitStack) -> None:
    experiment, variant = target.experiment, target.variant
    root.check_available(experiment, variant)
    root.require_experiment(experiment)
    max_text = root.config()["capture"]["max_text_mib"] << 20

    variants = {(experiment, variant): True}
    if origin:
        parent_experiment, parent_variant = origin.experiment, origin.variant
        root.require_variant(parent_experiment, parent_variant)
        variants.setdefault((parent_experiment, parent_variant), False)

    record_dir = root.variant_dir(experiment, variant)
    try:
        record_dir.mkdir()
    except FileExistsError:
        raise Conflict(f"Variant exists: {root.require_experiment(experiment)['name']}/{variant}") from None
    branch = f"hkdl/{root.require_experiment(experiment)['name']}/{variant}"
    worktree = root.path / root.require_experiment(experiment)["name"] / variant
    parent, source_record = None, None
    keep_record = False
    try:
        for (lock_experiment, lock_variant), exclusive in sorted(variants.items()):
            held.enter_context(Lock(root.variant_dir(lock_experiment, lock_variant) / "lock", exclusive))
        if origin and origin.run:
            base, parent = _from_run(root, origin)
        elif origin:
            base, parent = _from_variant(root, origin, max_text)
        elif source:
            base, source_record = _from_source(root, source, ref, max_text)
        else:
            base = gitstore.empty_commit(root.code_git)
            source_record = {"kind": "empty", "location": None, "ref": None, "commit": base}
        write_once(record_dir / "create.json", {"branch": branch, "base_commit": base})
        keep_record = True
        gitstore.git("branch", branch, base, cwd=root.code_git)
        try:
            gitstore.admin_git("worktree", "add", str(worktree), branch, cwd=root.code_git, exclusive=True)
        except HkdlError:
            if not os.path.lexists(worktree):
                intent = read_json(record_dir / "create.json")
                tip = gitstore.git("rev-parse", "--verify", "--quiet", "refs/heads/" + branch,
                                   cwd=root.code_git, check=False).strip()
                if isinstance(intent, dict) and intent.get("branch") == branch and intent.get("base_commit") == base and tip == base:
                    gitstore.admin_git("branch", "-D", branch, cwd=root.code_git)
                    keep_record = False
            raise
    except BaseException:
        # Keep intent through interruptions or incomplete rollback. Only a proven
        # branch rollback permits removal of its record directory.
        if not keep_record:
            shutil.rmtree(record_dir, ignore_errors=True)
        raise
    pointer = worktree / "AGENTS.md"
    if not pointer.exists():
        guide = root.path / "AGENTS.md"
        fallback = (root.hkdl / "AGENTS.md").is_file() and guide.exists()
        if fallback:
            with guide.open(encoding="utf-8", errors="replace") as stream:
                fallback = not stream.readline().startswith("<!-- HKDL-owned:")
        pointer.write_text(FALLBACK_POINTER if fallback else ROOT_POINTER, encoding="utf-8")
    (record_dir / "runs").mkdir()
    write_once(record_dir / "variant.json", {
        "experiment": experiment,
        "name": variant,
        "created_at": now(),
        "note": note,
        "parent": parent,
        "source": source_record,
        "branch": branch,
        "base_commit": base,
        "conclusion": None,
    })
    (record_dir / "create.json").unlink()
    notice(f"created {root.require_experiment(experiment)['name']}/{variant}")
    print(worktree)
