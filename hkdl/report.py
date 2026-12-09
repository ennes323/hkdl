"""Read commands and checkout creation.

CLI admission holds the shared root lock from resolution through worktree add;
status observes records without locks. Checkout never prunes registrations.
"""

from __future__ import annotations

import os
import shlex
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import gitstore
from .errors import Conflict, HkdlError, InvalidInput, NotFound
from .io import format_bytes, print_json
from .layout import Root, RunRef, resolve_run
from .records import deletion_path, load_run, variant_runs


def _fingerprint_groups(runs: Sequence[dict]) -> List[dict]:
    groups: Dict[str, dict] = {}
    for run in runs:
        fingerprint = run["start"]["fingerprint"]
        groups.setdefault(fingerprint, {"fingerprint": fingerprint, "runs": []})["runs"].append(run)
    return list(groups.values())


def _variant_view(root: Root, experiment: str, variant: str, all_objects: bool = False) -> dict:
    return {
        "record": root.require_variant(experiment, variant),
        "groups": _fingerprint_groups([run for run in variant_runs(root, experiment, variant) if all_objects or not run["deleted_at"]]),
    }


def _variant_json(root: Root, experiment: str, view: dict) -> dict:
    """Project only public fields and translate stored parent keys to current names."""
    record = view["record"]
    parent = record["parent"]
    if parent:
        parent = {
            "experiment": root.require_experiment(parent["experiment"])["name"],
            "variant": root.require_variant(parent["experiment"], parent["variant"])["name"],
            "run": parent["run"],
        }
    return {
        "name": f"{experiment}/{record['name']}", "experiment": experiment,
        "created_at": record["created_at"], "deleted_at": record.get("deleted_at"), "parent": parent,
        "source": record.get("source"), "base_commit": record.get("base_commit"),
        "note": record.get("note"), "conclusion": record.get("conclusion"),
        "groups": [{"fingerprint": group["fingerprint"], "runs": [_run_json(run) for run in group["runs"]]}
                   for group in view["groups"]],
    }


def _run_json(run: dict) -> dict:
    start, end = run["start"], run["end"] or {}
    return {
        "name": run["name"], "status": run["status"], "kind": start["kind"], "deleted_at": run["deleted_at"],
        "code_tree": start["code"]["tree"], "started_at": start["started_at"], "ended_at": end.get("ended_at"),
        "exit_code": end.get("exit_code"), "note": start.get("note"), "summary": run["summary"],
        "uses": start["uses"], "output_dirs": start.get("output_dirs", []), "warnings": run["warnings"],
    }


def _lineage_name(root: Root, ref: RunRef) -> str:
    if ref.run is not None and deletion_path(root, ref).exists():
        return f"{root.display(ref)} (deleted)"
    return root.display(ref, deleted=True)


def _origin(root: Root, record: dict) -> str:
    parent, source = record["parent"], record["source"]
    if parent:
        label = _lineage_name(root, RunRef(parent["experiment"], parent["variant"], parent["run"]))
        return f"from {label}"
    if source and source["kind"] != "empty":
        return f"{os.path.basename(source['location'].rstrip('/'))}@{source['commit'][:7]}"
    return "empty"


def _use_labels(root: Root, uses: Sequence[dict]) -> List[str]:
    return [f"{_lineage_name(root, root.resolve(item['run'], stored=True))}:{item['name']}" for item in uses]


def _group_line(root: Root, group: dict) -> str:
    runs = group["runs"]
    names = " ".join(run["run"] + (" (deleted)" if run["deleted_at"] or run["variant_deleted_at"] else "") for run in runs)
    counts: Dict[str, int] = {}
    for run in runs:
        counts[run["status"]] = counts.get(run["status"], 0) + 1
    state = ", ".join(f"{status} {count}" for status, count in counts.items())
    uses = _use_labels(root, [item for run in runs for item in run["start"]["uses"]])
    suffix = f"  uses {', '.join(dict.fromkeys(uses))}" if uses else ""
    kinds = "/".join(dict.fromkeys(run["start"]["kind"] for run in runs))
    return f"{group['fingerprint'][:7]}  {names}  {kinds}  {state}{suffix}"


def _print_tree(root: Root, experiment: dict, views: Sequence[dict], overview: bool) -> None:
    def annotation(value: str, continuation: str) -> str:
        return " ".join(value.splitlines()) if overview else value.replace("\n", "\n" + continuation)

    note = "  " + annotation(experiment["note"], "  ") if experiment.get("note") else ""
    label = experiment["name"] + (" (deleted)" if experiment.get("deleted_at") else "")
    print(f"{label}{note}")
    if experiment.get("conclusion"):
        print("  => " + annotation(experiment["conclusion"], "     "))
    for index, view in enumerate(views):
        last = index == len(views) - 1
        stem = '   ' if last else '|  '
        record = view["record"]
        note = '  "' + annotation(record["note"], stem + " ") + '"' if record.get("note") else ""
        label = record["name"] + (" (deleted)" if record.get("deleted_at") or experiment.get("deleted_at") else "")
        print(f"{'`--' if last else '|--'} {label}  {_origin(root, record)}{note}")
        if record.get("conclusion"):
            print(f"{stem} => " + annotation(record["conclusion"], stem + "    "))
        for position, group in enumerate(view["groups"]):
            branch = "`--" if position == len(view["groups"]) - 1 else "|--"
            print(f"{stem} {branch} {_group_line(root, group)}")


def _receipt(root: Root, run: dict) -> None:
    start, end = run["start"], run["end"] or {}
    code = start["code"]
    deleted = " (deleted)" if run["deleted_at"] or run["variant_deleted_at"] else ""
    print(f"{run['name']}{deleted}  {run['status']}  {start['kind']}")
    print(f"fingerprint  {start['fingerprint'][:7]}")
    print(f"command      {shlex.join(start['command']['argv'])}")
    print(f"cwd          {start['command']['cwd']}")
    if start["note"]:
        print(f"note         {start['note']}")
    print(f"code         {code['tree'][:7]}, {code['stored']} files, skipped {code['skipped']['count']}")
    for item in code["skipped"]["largest"]:
        print(f"  skipped    {item['path']} ({format_bytes(item['size'])})")
    for item in code["nested_repositories"]:
        print(f"  nested     {item['path']} at {item['commit'][:7]}, dirty: {item['dirty']}")
    for item in start["inputs"]:
        print(f"input        {item['path']}")
    for label in _use_labels(root, start["uses"]):
        print(f"uses         {label}")
    python = start["env"]["python"]
    if python:
        print(f"python       {python['version']} ({len(python['packages'])} packages)")
    for item in start["env"]["accelerators"] or []:
        print(f"accelerator  {item['name']}, driver {item['driver']}")
    outputs = end.get("outputs")
    if outputs:
        print(f"outputs      {outputs['count']} files, {format_bytes(outputs['bytes'])}")
        for item in outputs["files"][:10]:
            print(f"  {item['path']}")
    for source in end.get("results", []):
        print(f"results      {source['path']}")
    for key, value in run["summary"].items():
        print(f"metric       {key} = {value}")
    print(f"log          {run['directory']}/output.log")
    for item in run["warnings"]:
        text = item[9:] if item.startswith("warning: ") else item
        print(f"warning      {text}")
    for problem in end.get("recording_errors", []):
        print(f"problem      {problem}")


def status(root: Root, target: Optional[RunRef], as_json: bool, all_objects: bool = False) -> None:
    if target and target.run:
        run = load_run(root, target)
        print_json(run) if as_json else _receipt(root, run)
        return
    variant = None
    if target:
        names = [target.experiment]
        variant = target.variant
    else:
        names = root.experiments()
    documents = []
    for name in names:
        experiment = root.require_experiment(name)
        if experiment.get("deleted_at") and not all_objects and target is None:
            continue
        variants = [variant] if variant else root.variants(name)
        if not all_objects and variant is None and not experiment.get("deleted_at"):
            variants = [item for item in variants if not root.require_variant(name, item).get("deleted_at")]
        documents.append((experiment, [_variant_view(root, name, item, all_objects) for item in variants]))
    if as_json:
        print_json({"experiments": [
            {"name": experiment["name"], "created_at": experiment["created_at"],
             "deleted_at": experiment.get("deleted_at"), "note": experiment.get("note"),
             "conclusion": experiment.get("conclusion"),
             "variants": [_variant_json(root, experiment["name"], view) for view in views]}
            for experiment, views in documents
        ]})
        return
    if not documents:
        print("no Experiments")
    for experiment, views in documents:
        _print_tree(root, experiment, views, overview=target is None)


def checkout(root: Root, name: RunRef, directory: Optional[str]) -> None:
    _checkout(root, name, directory)


def _checkout(root: Root, name: RunRef, directory: Optional[str]) -> None:
    ref = name
    run = load_run(root, ref)
    if directory:
        target = Path(os.path.realpath(directory))
        ancestors = {target, *target.parents}
        # realpath follows symlinks but can preserve aliases on case-insensitive file systems.
        identities = set()
        for ancestor in ancestors:
            try:
                info = ancestor.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            identities.add((info.st_dev, info.st_ino))
        protected = [root.hkdl]
        protected.extend(root.worktree(experiment, variant)
                         for experiment in root.experiments()
                         for variant in root.variants(experiment)
                         if not root.require_variant(experiment, variant).get("deleted_at"))
        for scope in protected:
            message = f"checkout destination {target} is inside {scope}"
            if Path(os.path.realpath(scope)) in ancestors:
                raise InvalidInput(message)
            try:
                info = scope.stat()
            except (FileNotFoundError, NotADirectoryError):
                continue
            if (info.st_dev, info.st_ino) in identities:
                raise InvalidInput(message)
    else:
        target = root.path / "checkouts" / root.display(ref)
    if target.exists():
        raise Conflict(f"already exists: {target}")
    try:
        gitstore.admin_git("worktree", "add", "--force", "--detach", str(target), ref.git_ref, cwd=root.code_git, exclusive=True)
    except HkdlError as error:
        raise NotFound(f"cannot restore {root.display(ref, deleted=True)}: {error}") from None
    start = run["start"]
    print(target)
    print(f"command: {shlex.join(start['command']['argv'])}  (in {start['command']['cwd']})")
    copies = [item["copy"] for item in start["inputs"] if "copy" in item]
    if copies:
        print(f"input copies: {run['directory']}/inputs")
