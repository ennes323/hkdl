"""Name lifecycle, real-state continuation, and write admission.

CLI rename owns exclusive root admission and sorted exclusive Variant locks.
Ordinary writers enter admission shared; a pending intent releases that lock,
recovers under exclusive root/Variant locks, then restarts name resolution.
Preflight reads only. Intent precedes moves and branch changes; completion is
published last. After a crash, paths, registrations and refs decide which steps
remain. Ambiguous registration states require manual repair; recovery never
edits Git registration files. Purge discards the regenerable commit-graph cache.
Delete retains root admission and sorted exclusive Variant locks through
confirmation, directory/registration/branch removal, and deleted_at publication.
Experiment delete owns root exclusive; Variant delete owns it shared. Stopped
create recovery upgrades to root exclusive, checks create.json and the branch base,
rejects index flags that hide edits, proves worktree ownership, reuses the removal
steps, removes the partial record directory, then restarts resolution.
Purge holds root exclusive through stop checks, confirmation, GC and the atomic
record moves that release names; every selected Variant lock lives through
cleanup and is inherited by the GC child together with root admission.
Each administration command owns git.lock only for its own lifetime.
"""
from __future__ import annotations

import hashlib
import os
import shutil
import stat
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import gitstore
from .diagnostics import get_logger
from .errors import Conflict, HkdlError, InvalidInput
from .io import notice
from .layout import Root, RunRef, now, read_json, validate_name
from .locks import Lock

logger = get_logger(__name__)


def _repair(root: Root, detail: str):
    raise HkdlError(f"rename needs repair: {detail}. Inspect git -C {root.code_git} worktree list --porcelain, "
                    "the old/new directories, their .git files and branch refs. Restore exactly one registered "
                    "worktree at its old or new path with its matching branch, then retry the same rename. "
                    "Keep pending_rename; do not edit git administration files.")


def _exists(path: Path) -> bool:
    return os.path.lexists(path)


def _worktrees(root: Root) -> dict:
    found = {}
    for block in gitstore.admin_git('worktree', 'list', '--porcelain', cwd=root.code_git).strip().split('\n\n'):
        fields = dict(line.split(' ', 1) for line in block.splitlines() if ' ' in line)
        if 'worktree' in fields:
            found[fields['worktree']] = fields
    return found


def _state(root: Root, old: Path, new: Path, old_branch: str, new_branch: str) -> tuple:
    """Classify a linked worktree using both registration directions and refs."""
    if _exists(old) == _exists(new):
        _repair(root, f"both or neither Variant paths exist: {old}, {new}")
    moved = _exists(new)
    top = new if moved else old
    try:
        listing = _worktrees(root)
    except HkdlError as error:
        _repair(root, str(error))
    entry = listing.get(str(top))
    try:
        pointer = (top / '.git').read_text().strip()
        if not pointer.startswith('gitdir: '):
            _repair(root, f"invalid .git at {top}")
        admin = (top / pointer[8:]).resolve()
        admin.relative_to(root.code_git / 'worktrees')
        if Path((admin / 'gitdir').read_text().strip()).resolve() != (top / '.git').resolve():
            _repair(root, f".git names another registration at {top}")
    except (OSError, ValueError):
        _repair(root, f"cannot verify registration at {top}")
    old_ref = gitstore.git('rev-parse', '--verify', '--quiet', 'refs/heads/' + old_branch, cwd=root.code_git, check=False).strip()
    new_ref = gitstore.git('rev-parse', '--verify', '--quiet', 'refs/heads/' + new_branch, cwd=root.code_git, check=False).strip()
    if bool(old_ref) == bool(new_ref):
        _repair(root, f"both or neither branch refs exist: {old_branch}, {new_branch}")
    renamed = bool(new_ref)
    branch = new_branch if renamed else old_branch
    if entry is None or entry.get('branch') != 'refs/heads/' + branch or (renamed and not moved):
        _repair(root, f"path/branch registration disagrees at {top}")
    return moved, renamed


def _variants(root: Root, experiment: str):
    return [(key, root.require_variant(experiment, key)) for key in root.variants(experiment)]


def _jobs(root: Root, experiment: str, variant=None):
    exp = root.require_experiment(experiment)
    if variant is not None:
        record = root.require_variant(experiment, variant)
        target = record['pending_rename']
        return [(variant, record, root.path / exp['name'] / record['name'], root.path / exp['name'] / target,
                 record['branch'], f"hkdl/{exp['name']}/{target}")]
    target = exp['pending_rename']
    return [(key, record, root.path / exp['name'] / record['name'], root.path / target / record['name'],
             f"hkdl/{exp['name']}/{record['name']}", f"hkdl/{target}/{record['name']}")
            for key, record in _variants(root, experiment) if not record.get('deleted_at')]


def _preflight(root: Root, experiment: str, variant, target: str):
    exp = root.require_experiment(experiment)
    record = exp if variant is None else root.require_variant(experiment, variant)
    if exp.get('deleted_at') or record.get('deleted_at'):
        raise Conflict('only an active Experiment or Variant can be renamed')
    validate_name('Experiment' if variant is None else 'Variant', target)
    root.check_available(None if variant is None else experiment, target, owner=experiment if variant is None else variant)
    new = root.path / target if variant is None else root.path / exp['name'] / target
    if _exists(new):
        raise Conflict(f"rename target exists: {new}")
    entries = _variants(root, experiment) if variant is None else [(variant, record)]
    for key, item in entries:
        if item.get('deleted_at'):
            continue
        old = root.path / exp['name'] / item['name']
        branch = f"hkdl/{target}/{item['name']}" if variant is None else f"hkdl/{exp['name']}/{target}"
        if gitstore.git('rev-parse', '--verify', '--quiet', 'refs/heads/' + branch, cwd=root.code_git, check=False).strip():
            raise Conflict(f"rename branch exists: {branch}")
        _state(root, old, new / item['name'] if variant is None else new, item['branch'], branch)
        # An initialized submodule has a .git entry, including nested gitlinks.
        for line in gitstore.git('ls-files', '--stage', '-z', cwd=old).split('\0'):
            if line.startswith('160000 '):
                path = line.split('\t', 1)[1]
                if _exists(old / path / '.git'):
                    raise Conflict(f"initialized submodule prevents rename: {old / path}")
    return record


# Flow: classify -> move worktrees and other entries -> rename branches
#       -> validate completion -> publish Variant metadata and final intent record.
def _finish(root: Root, experiment: str, variant=None):
    record_path = root.experiment_dir(experiment) / 'experiment.json' if variant is None else root.variant_dir(experiment, variant) / 'variant.json'
    record = dict(root.require_experiment(experiment) if variant is None else root.require_variant(experiment, variant))
    target = record['pending_rename']
    logger.info('rename continue experiment=%s variant=%s target=%s', experiment, variant, target)
    jobs = _jobs(root, experiment, variant)
    states = [_state(root, old, new, before, after) for _, _, old, new, before, after in jobs]
    old_parent, new_parent = root.path / record['name'], root.path / target
    if variant is None:
        if any(_exists(path) and not path.is_dir() for path in (old_parent, new_parent)):
            _repair(root, 'an Experiment path is not a directory')
        if _exists(old_parent) and _exists(new_parent):
            for path in old_parent.iterdir():
                if _exists(new_parent / path.name):
                    _repair(root, f"both paths exist for Experiment entry {path.name}")
    had_old_parent = old_parent.exists()
    try:
        if variant is None:
            new_parent.mkdir(exist_ok=True)
        for (_, _, old, new, before, after), (moved, renamed) in zip(jobs, states):
            if not moved:
                gitstore.admin_git('worktree', 'move', str(old), str(new), cwd=root.code_git, exclusive=True)
        if variant is None and old_parent.exists():
            for path in old_parent.iterdir():
                os.rename(path, new_parent / path.name)
            old_parent.rmdir()
        for (_, _, old, new, before, after), (_, renamed) in zip(jobs, states):
            if not renamed:
                gitstore.admin_git('branch', '-m', before, after, cwd=root.code_git)
    except (OSError, HkdlError) as error:
        actual = [_state(root, old, new, before, after) for _, _, old, new, before, after in jobs]
        unchanged = all(state == (False, False) for state in actual)
        if variant is None:
            if (unchanged and (not had_old_parent or old_parent.exists())
                    and new_parent.is_dir() and not any(new_parent.iterdir())):
                new_parent.rmdir()
            unchanged = unchanged and old_parent.exists() == had_old_parent and not new_parent.exists()
        if unchanged:
            record.pop('pending_rename', None)
            root.publish(record_path, record)
        raise Conflict(f"rename interrupted: {error}; retry the same rename") from None
    # Validate completed real state before publishing any current-name changes.
    for _, _, old, new, before, after in jobs:
        if _state(root, old, new, before, after) != (True, True):
            _repair(root, f"rename did not complete at {new}")
    if variant is None:
        for key, item in _variants(root, experiment):
            item['branch'] = f"hkdl/{target}/{item['name']}"
            root.publish(root.variant_dir(experiment, key) / 'variant.json', item)
    else:
        record['branch'] = jobs[0][-1]
    record['former_names'] = list(dict.fromkeys([*record.get('former_names', []), record['name']]))
    record['name'] = target
    record.pop('pending_rename', None)
    root.publish(record_path, record)
    logger.info("rename complete experiment=%s variant=%s target=%s", experiment, variant, target)


def _recover(root: Root, experiments):
    # The caller already holds root exclusive. Acquire all affected Variant locks
    # before the first mutation, and release every descriptor on any conflict.
    with ExitStack() as held:
        for experiment in sorted(experiments):
            affected = root.variants(experiment) if root.require_experiment(experiment).get('pending_rename') else [key for key, item in _variants(root, experiment) if item.get('pending_rename')]
            for key in sorted(affected):
                held.enter_context(Lock(root.variant_dir(experiment, key) / 'lock', exclusive=True))
        for experiment in sorted(experiments):
            if root.require_experiment(experiment).get('pending_rename'):
                _finish(root, experiment)
            for key, item in _variants(root, experiment):
                if item.get('pending_rename'):
                    _finish(root, experiment, key)


def _pending(root: Root, experiments):
    return {key for key in experiments if key is not None and (
        root.require_experiment(key).get('pending_rename') or
        any(item.get('pending_rename') for _, item in _variants(root, key)))}


@contextmanager
def admission(root: Root, experiments, exclusive: bool = False, leftovers=None):
    """Yield shared admission, upgrading pending recovery and restarting lookup."""
    while True:
        lock = Lock(root.hkdl / 'lock', exclusive=exclusive)
        lock.__enter__()
        try:
            pending = _pending(root, experiments())
            if pending and exclusive:
                _recover(root, pending)
                pending = set()
            leftover = leftovers() if leftovers is not None and not pending else None
            if not pending and leftover is None:
                yield lock
                return
        finally:
            lock.close()
        with Lock(root.hkdl / 'lock', exclusive=True):
            root.restart_lookup()
            _recover(root, pending)
            if leftover is not None:
                _recover_create(root, leftover)
        root.restart_lookup()


def rename(root: Root, source: str, destination: str, experiment: bool = False):
    """Own exclusive admission from preflight through intent completion."""
    with Lock(root.hkdl / 'lock', exclusive=True), ExitStack() as held:
        ref = root.resolve(source, stored=True)
        if (experiment and ref.variant is not None) or (not experiment and (ref.variant is None or ref.run is not None)):
            raise InvalidInput('use <experiment> <new>' if experiment else 'use <experiment>/<variant> <experiment>/<new>')
        parts = destination.split('/')
        if len(parts) != (1 if experiment else 2):
            raise InvalidInput('use <experiment> <new>' if experiment else 'use <experiment>/<variant> <experiment>/<new>')
        if not experiment and root.resolve(parts[0], stored=True).experiment != ref.experiment:
            raise InvalidInput('both names must have the same Experiment')
        keys = root.variants(ref.experiment) if experiment or root.require_experiment(ref.experiment).get('pending_rename') else {ref.variant, *[key for key, item in _variants(root, ref.experiment) if item.get('pending_rename')]}
        for key in sorted(keys):
            held.enter_context(Lock(root.variant_dir(ref.experiment, key) / 'lock', exclusive=True))
        was_pending = bool(_pending(root, {ref.experiment}))
        requested = root.require_experiment(ref.experiment) if experiment else root.require_variant(ref.experiment, ref.variant)
        requested_pending = requested.get('pending_rename')
        if was_pending:
            if root.require_experiment(ref.experiment).get('pending_rename'):
                _finish(root, ref.experiment)
            for key, item in _variants(root, ref.experiment):
                if item.get('pending_rename'):
                    _finish(root, ref.experiment, key)
        record = root.require_experiment(ref.experiment) if experiment else root.require_variant(ref.experiment, ref.variant)
        if requested_pending == parts[-1] and record['name'] == parts[-1]:
            print(root.display(ref))
            return
        root.resolve(source)
        target = parts[-1]
        record = _preflight(root, ref.experiment, None if experiment else ref.variant, target)
        record['pending_rename'] = target
        path = root.experiment_dir(ref.experiment) / 'experiment.json' if experiment else root.variant_dir(ref.experiment, ref.variant) / 'variant.json'
        root.publish(path, record)
        _finish(root, ref.experiment, None if experiment else ref.variant)
        print(root.display(ref))


def annotate(root: Root, target: str, field: str, text: str) -> None:
    """Update a declaration under root admission without locking its working space."""
    parts = target.split('/')
    if len(parts) not in (1, 2):
        raise InvalidInput('use <experiment> or <experiment>/<variant>')
    with admission(root, lambda: {root.resolve(parts[0], stored=True).experiment}, exclusive=True):
        ref = root.resolve(target)
        experiment = root.require_experiment(ref.experiment)
        record = experiment
        path = root.experiment_dir(ref.experiment) / 'experiment.json'
        if ref.variant is not None:
            record = root.require_variant(ref.experiment, ref.variant)
            path = root.variant_dir(ref.experiment, ref.variant) / 'variant.json'
        label = root.display(ref, deleted=True)
        if 'purge_started' in experiment or 'purge_started' in record:
            raise Conflict(f'purge has started for {label}')
        new_value = text if text != '' else None
        previous = record.get(field)
        if previous is not None and previous != new_value:
            notice(f"previous {field}: {' '.join(str(previous).splitlines())}")
        root.publish(path, {**record, field: new_value})
        print(label)


def _delete_repair(root: Root, detail: str):
    raise HkdlError(f"delete/create recovery needs repair: {detail}. Inspect git -C {root.code_git} "
                    "worktree list --porcelain and the directory's .git file and branch. "
                    "Preserve unowned files; restore the owned worktree or move those files aside, then retry. "
                    "Do not edit git administration files or run worktree prune.")


def _branch_exists(root: Root, branch: str) -> bool:
    return bool(gitstore.git('rev-parse', '--verify', '--quiet', 'refs/heads/' + branch,
                             cwd=root.code_git, check=False).strip())


def _removal_preflight(root: Root, top: Path, branch: str):
    """Check every branch holder before any directory in a delete is removed."""
    for path, entry in _worktrees(root).items():
        if entry.get('branch') == 'refs/heads/' + branch and Path(path) != top:
            raise Conflict(f"branch {branch} is used by worktree {path}")


def _remove_working(root: Root, top: Path, branch: str, expected_base=None):
    """Resume directory -> exactly this registration -> branch removal.

    Root/Variant admission belongs to the caller. Each Git administration command
    owns git.lock separately; a missing worktree still has a removable registration.
    """
    if _exists(top):
        if top.is_symlink() or not top.is_dir():
            top.unlink()
        else:
            shutil.rmtree(top)
    if str(top) in _worktrees(root):
        gitstore.admin_git('worktree', 'remove', '--force', str(top), cwd=root.code_git, exclusive=True)
    if _branch_exists(root, branch):
        if expected_base is None:
            gitstore.admin_git('branch', '-D', branch, cwd=root.code_git)
        else:
            # Ref deletion compares atomically against the journal's base.
            gitstore.git('update-ref', '-d', 'refs/heads/' + branch, expected_base, cwd=root.code_git)


def create_leftover(root: Root, target):
    """Recognize a candidate under shared admission; exclusive admission proves it stopped."""
    experiment, variant = target.experiment, target.variant
    exp = root.require_experiment(experiment)
    if exp.get('deleted_at'):
        raise Conflict(f"Experiment is deleted: {exp['name']}")
    root.check_available(experiment, variant)
    directory = root.variant_dir(experiment, variant)
    if (directory / 'variant.json').is_file():
        return None
    branch = f"hkdl/{exp['name']}/{variant}"
    top = root.path / exp['name'] / variant
    if not _exists(directory) and _branch_exists(root, branch):
        raise Conflict(f"branch exists without an HKDL create record: {branch}")
    if _exists(directory) or _exists(top):
        return target
    return None


def _validate_stopped_create(root: Root, target):
    """Verify ownership and clean work without changing a stopped create."""
    from .declare import POINTERS
    directory = root.variant_dir(target.experiment, target.variant)
    if (directory / 'variant.json').is_file():
        return
    exp = root.require_experiment(target.experiment)
    branch = f"hkdl/{exp['name']}/{target.variant}"
    top = root.path / exp['name'] / target.variant
    tip = gitstore.git('rev-parse', '--verify', '--quiet', 'refs/heads/' + branch,
                       cwd=root.code_git, check=False).strip()
    if not directory.is_dir():
        if tip:
            raise Conflict(f"branch exists without an HKDL create record: {branch}")
        _delete_repair(root, f"no HKDL create record for {top}")
    intent = None
    journal = directory / 'create.json'
    if _exists(journal):
        try:
            intent = read_json(journal)
            if not isinstance(intent, dict) or intent.get('branch') != branch or not isinstance(intent.get('base_commit'), str) or not intent['base_commit']:
                raise ValueError(f"invalid create intent at {journal}")
        except (OSError, ValueError) as error:
            _delete_repair(root, str(error))
    entry = _worktrees(root).get(str(top))
    if (tip or _exists(top) or entry) and intent is None:
        _delete_repair(root, f"create.json does not prove ownership of {branch}")
    if tip and tip != intent['base_commit']:
        _delete_repair(root, f"branch {branch} no longer points at its recorded base")
    if entry and entry.get('branch') != 'refs/heads/' + branch:
        _delete_repair(root, f"wrong registered branch at {top}")
    if _exists(top) and not tip:
        _delete_repair(root, f"branch is missing for work directory {top}")
    if _exists(top):
        try:
            pointer = (top / '.git').read_text().strip()
            if not pointer.startswith('gitdir: '):
                raise ValueError(f"unowned directory {top}")
            admin = (top / pointer[8:]).resolve()
            admin.relative_to(root.code_git / 'worktrees')
            if Path((admin / 'gitdir').read_text().strip()).resolve() != (top / '.git').resolve():
                raise ValueError(f"wrong registration at {top}")
            entry = _worktrees(root).get(str(top), {})
            if entry.get('branch') != 'refs/heads/' + branch:
                raise ValueError(f"wrong HEAD at {top}")
            flags = gitstore.git('ls-files', '-v', '-z', cwd=top)
            if any(row and (row[0].islower() or row[0] in 'Ss') for row in flags.split('\0')):
                raise ValueError(f"index flags hide edits at {top}")
            status = gitstore.git('status', '--porcelain', '--ignored', '--untracked-files=all',
                                  cwd=top, env={'GIT_OPTIONAL_LOCKS': '0'})
            for line in status.splitlines():
                if line not in ('?? AGENTS.md', '!! AGENTS.md') or (top / 'AGENTS.md').read_text() not in POINTERS:
                    raise ValueError(f"unrecorded work at {top}")
        except (OSError, ValueError, HkdlError) as error:
            _delete_repair(root, str(error))
    _removal_preflight(root, top, branch)
    return directory, top, branch, intent['base_commit'] if intent else None


def _recover_create(root: Root, target):
    """Exclusive root admission excludes every running create before cleanup."""
    work = _validate_stopped_create(root, target)
    if work is None:
        return
    directory, top, branch, expected_base = work
    _remove_working(root, top, branch, expected_base)
    if _exists(directory):
        shutil.rmtree(directory)
    logger.info('stopped create recovered experiment=%s variant=%s', target.experiment, target.variant)


def _unkept(root: Root, ref) -> tuple:
    """Count files by path and blob identity; size gates every content read."""
    kept = {}
    branch = root.require_variant(ref.experiment, ref.variant)['branch']
    refs = ['refs/heads/' + branch] if _branch_exists(root, branch) else []
    runs = root.variant_dir(ref.experiment, ref.variant) / 'runs'
    if runs.is_dir():
        refs.extend(RunRef(ref.experiment, ref.variant, path.name).git_ref
                    for path in runs.iterdir() if (path / 'start.json').is_file())
    for git_ref in refs:
        for row in gitstore.git('ls-tree', '-r', '-l', '-z', git_ref, cwd=root.code_git).split('\0'):
            if not row:
                continue
            metadata, path = row.split('\t', 1)
            mode, kind, oid, size = metadata.split()
            if kind == 'blob':
                kept.setdefault(path, {}).setdefault(int(size), set()).add(oid)
    top = root.worktree(ref.experiment, ref.variant)
    if not top.is_dir():
        return 0, 0
    count, total = 0, 0
    batch = []
    pending = [top]
    while pending:
        parent = pending.pop()
        for path in parent.iterdir():
            if path == top / '.git':
                continue
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):
                pending.append(path)
                continue
            relative = path.relative_to(top).as_posix()
            candidates = kept.get(relative, {}).get(info.st_size, set())
            held = False
            if candidates:
                if stat.S_ISLNK(info.st_mode):
                    oid = gitstore.git('hash-object', '--stdin', cwd=root.code_git,
                                       stdin=os.fsencode(os.readlink(path))).strip()
                    held = oid in candidates
                elif stat.S_ISREG(info.st_mode):
                    name = str(path)
                    if '\n' not in name and '\r' not in name:
                        batch.append((name, info.st_size, candidates))
                        continue
                    oid = gitstore.git('hash-object', '--no-filters', name, cwd=root.code_git).strip()
                    held = oid in candidates
            if not held:
                count += 1
                total += info.st_size
    if batch:
        stdin = os.fsencode(''.join(name + '\n' for name, _, _ in batch))
        hashes = gitstore.git('hash-object', '--no-filters', '--stdin-paths', cwd=root.code_git, stdin=stdin).splitlines()
        if len(hashes) != len(batch):
            raise HkdlError('git hash-object did not return a hash for every preview path')
        for (_, size, candidates), oid in zip(batch, hashes):
            if oid not in candidates:
                count += 1
                total += size
    return count, total


def _descendants(entries: dict, experiment: str, selected: set) -> set:
    """Follow parent keys through active and deleted records in this Experiment."""
    selected = set(selected)
    while True:
        added = {key for key, item in entries.items() if item.get('parent') and
                 item['parent']['experiment'] == experiment and item['parent']['variant'] in selected}
        if added <= selected:
            return selected
        selected.update(added)


# Flow: select descendants -> lock all targets -> refresh and check descendants
#       -> preflight holders -> confirm -> remove active working spaces -> publish deletion.
def delete(root: Root, ref, recursive: bool = False, yes: bool = False):
    """Delete working spaces under caller-owned root admission; retain every record."""
    experiment = ref.experiment
    entries = dict(_variants(root, experiment))
    if ref.variant is None:
        if root.require_experiment(experiment).get('deleted_at'):
            return
        selected = {key for key, item in entries.items() if not item.get('deleted_at')}
    else:
        if entries[ref.variant].get('deleted_at'):
            return
        selected = {ref.variant}
        if recursive:
            selected = _descendants(entries, experiment, selected)
    with ExitStack() as held:
        # Deleted intermediate ancestors are locked for recursive deletion too:
        # --from one of their Runs must not publish a descendant after our recheck.
        for key in sorted(selected):
            held.enter_context(Lock(root.variant_dir(experiment, key) / 'lock', exclusive=True))
        root.restart_lookup()
        entries = dict(_variants(root, experiment))
        if recursive:
            added = _descendants(entries, experiment, {ref.variant}) - selected
            if added:
                names = ', '.join(root.display(RunRef(experiment, key)) for key in sorted(added))
                raise Conflict(f"descendants changed during recursive delete: {names}; retry")
        selected = {key for key in selected if not entries[key].get('deleted_at')}
        if ref.variant is not None and not selected:
            return
        jobs = [(key, root.worktree(experiment, key), entries[key]['branch']) for key in sorted(selected)]
        for key, top, branch in jobs:
            _removal_preflight(root, top, branch)
        leftovers = []
        if ref.variant is None:
            for path in sorted((root.experiment_dir(experiment) / 'variants').iterdir()):
                if path.is_dir() and not (path / 'variant.json').is_file():
                    target = RunRef(experiment, path.name)
                    _validate_stopped_create(root, target)
                    leftovers.append(target)
        count, total = 0, 0
        print('Remove working space and branch; keep every record:')
        for target in leftovers:
            print(f"  stopped create: {root.require_experiment(experiment)['name']}/{target.variant}")
        for key, top, branch in jobs:
            print(f"  {root.display(RunRef(experiment, key), deleted=True)}: {top}, {branch}")
            files, size = _unkept(root, RunRef(experiment, key))
            count += files
            total += size
            runs = root.variant_dir(experiment, key) / 'runs'
            if runs.is_dir():
                for path in sorted(runs.iterdir()):
                    if (path / 'start.json').is_file() and not (path / 'end.json').is_file():
                        print(f"  no end.json: {root.display(RunRef(experiment, key, path.name))}")
        print(f"{count} files, {total} bytes: no record keeps their content")
        if not yes:
            try:
                answer = input('Delete? [y/N] ').strip().lower()
            except EOFError:
                return
            if answer not in ('y', 'yes'):
                return
        for key, top, branch in jobs:
            _remove_working(root, top, branch)
            record = entries[key]
            if not record.get('deleted_at'):
                record = {**record, 'deleted_at': now()}
                root.publish(root.variant_dir(experiment, key) / 'variant.json', record)
        if ref.variant is None:
            for target in leftovers:
                _recover_create(root, target)
            record = root.require_experiment(experiment)
            top = root.path / record['name']
            if top.is_dir():
                if any(top.iterdir()):
                    print(f"directory remains: {top}")
                else:
                    top.rmdir()
            if not record.get('deleted_at'):
                root.publish(root.experiment_dir(experiment) / 'experiment.json', {**record, 'deleted_at': now()})
        logger.info('delete complete experiment=%s variants=%s', experiment, sorted(selected))


def purge_trash(root: Root, target=None) -> bool:
    """Remove completed record moves only under caller-owned exclusive root lock.

    A UUID destination prevents a later purge of a reused name from colliding.
    The destination includes a digest of the public name, so a retry remains
    recognizable even after partial cleanup removes variant.json. Set members
    also carry their anchor digest; only a moved anchor proves the complete set
    can be cleaned on a name retry. Other stopped purges never call this cleanup.
    """
    trash = root.hkdl / 'trash'
    matches = []
    wanted = hashlib.sha256(target.encode()).hexdigest() if target is not None else None
    if trash.is_dir():
        entries = sorted(trash.iterdir())
        for path in entries:
            matched = target is None
            if target is not None:
                matched = path.name.startswith(wanted + '--')
                if not matched and (path / 'variant.json').is_file():
                    item = read_json(path / 'variant.json')
                    exp_path = root.experiment_dir(item['experiment']) / 'experiment.json'
                    exp = read_json(exp_path) if exp_path.is_file() else {'name': item['experiment']}
                    matched = target == exp['name'] + '/' + item['name']
            if matched:
                matches.append(path)
        # A completed set's anchor identifies every moved member of that purge.
        if wanted is not None and any(path.name.startswith(wanted + '--' + wanted + '--') for path in matches):
            members = [path for path in entries if len(path.name.split('--')) >= 3 and path.name.split('--')[1] == wanted]
            matches = list(dict.fromkeys([*matches, *members]))
        # A retry identifies the group by its anchor. Keep that anchor until
        # every member is gone, including when cleanup fails between removals.
        matches.sort(key=lambda path: (len(path.name.split('--')) >= 3 and
                     path.name.split('--')[0] == path.name.split('--')[1], path.name))
        for path in matches:
            shutil.rmtree(path)
    return bool(matches)


def _purge_paths(root: Root, record: dict, snapshots: list) -> dict:
    """Keep added paths from all own trees durable before GC removes history."""
    if not snapshots:
        return {}
    revisions = list(snapshots)
    if gitstore.git('cat-file', '-t', record['base_commit'], cwd=root.code_git, check=False).strip() == 'commit':
        revisions.append(record['base_commit'])
    source = record.get('source')
    parent = record.get('parent')
    inherited = source['commit'] if source else record['base_commit']
    if parent and not parent.get('run'):
        inherited = gitstore.git('rev-parse', inherited + '^', cwd=root.code_git).strip()
    owned = {line.split()[0] for line in gitstore.git('rev-list', '--objects', *revisions,
              '--not', inherited, cwd=root.code_git).splitlines()}
    paths = {}
    own_commits = gitstore.git('rev-list', *revisions, '--not', inherited, cwd=root.code_git).splitlines()
    for commit in dict.fromkeys([*own_commits, *snapshots]):
        for line in gitstore.git('ls-tree', '-r', '-z', commit, cwd=root.code_git).split('\0'):
            if not line:
                continue
            meta, path = line.split('\t', 1)
            _, kind, oid = meta.split()
            if kind == 'blob' and oid in owned:
                paths.setdefault(path, set()).add(oid)
    return {path: sorted(oids) for path, oids in sorted(paths.items())}


def _purge_holders(root: Root, snapshots: list, own_refs: set, history: set):
    """Check snapshot blockers and private-root safety without mutating."""
    roots, indexes, removable, private = gitstore.purge_roots(root.code_git, own_refs, set(snapshots), history)
    commits = {}
    labels = {}
    for experiment in root.experiments():
        for variant, item in _variants(root, experiment):
            labels['refs/heads/' + item['branch']] = root.display(RunRef(experiment, variant), deleted=True)
            runs = root.variant_dir(experiment, variant) / 'runs'
            if runs.is_dir():
                for run in runs.iterdir():
                    if (run / 'start.json').is_file():
                        run_ref = RunRef(experiment, variant, run.name)
                        labels[run_ref.git_ref] = root.display(run_ref, deleted=True)
    for label, oid, release in sorted(roots, key=lambda item: (not item[0].startswith('refs/'), '@{' in item[0])):
        reached = gitstore.git('rev-list', oid, cwd=root.code_git).splitlines()
        if set(snapshots).intersection(reached):
            raise Conflict(f"purge blocked by {labels.get(label, label)}" + (f"; release: {release}" if release else ""))
        commits.setdefault(oid, labels.get(label, label))
    # Compare private closures against roots that bare GC will retain after our
    # refs are removed. Other private refs cannot protect one another from GC.
    if private or removable:
        oids = list(dict.fromkeys(oid for _, oid, _ in roots))
        kept = {line.split()[0] for line in gitstore.git('rev-list', '--objects', *oids,
                cwd=root.code_git).splitlines()} if oids else set()
        for _, blobs in indexes:
            kept.update(blobs)
        for label, oid, release, preserve in private:
            reached = gitstore.git('rev-list', '--objects', oid, cwd=root.code_git).splitlines()
            objects = {line.split()[0] for line in reached}
            if set(snapshots).intersection(objects):
                raise Conflict(f'purge blocked by {label}' + (f'; release: {release}' if release else ''))
            unprotected = objects - kept
            if unprotected:
                raise Conflict(f'purge blocked by {label}: object {sorted(unprotected)[0]} has no GC-visible holder; release: {preserve}')
        existing = [oid for oid in snapshots if gitstore.git('cat-file', '-t', oid, cwd=root.code_git, check=False).strip() == 'commit']
        allowed = set(kept)
        if existing:
            allowed.update(line.split()[0] for line in gitstore.git('rev-list', '--objects', *existing, cwd=root.code_git).splitlines())
        for item in removable:
            path = item['path']
            if item['locked']:
                import shlex
                release = shlex.join(['git', '-C', str(root.code_git), 'worktree', 'unlock', path])
                raise Conflict(f'purge blocked by locked checkout {path}; release: {release}')
            for name, oid in item['index']:
                if oid not in allowed:
                    raise Conflict(f'purge blocked by checkout {path}: index holds {name} ({oid}); preserve its index, then repeat the purge')
            for oid in dict.fromkeys(item['reflog']):
                objects = {line.split()[0] for line in gitstore.git('rev-list', '--objects', oid, cwd=root.code_git).splitlines()}
                if objects - allowed:
                    raise Conflict(f'purge blocked by checkout {path}: HEAD reflog holds {oid}; preserve its history, then repeat the purge')
    return commits, indexes, [item['path'] for item in removable]


def _purge_report(root: Root, paths: dict, commits: dict, indexes: list, actual: bool, started: float):
    """Assign each retained added path once: ref closure, index, then no holder."""
    keepers = {}
    for oid, label in commits.items():
        for line in gitstore.git('rev-list', '--objects', oid, cwd=root.code_git).splitlines():
            keepers.setdefault(line.split()[0], f'{label} ({oid})')
    commit_keepers = dict(keepers)
    for path, blobs in indexes:
        for oid in blobs:
            keepers.setdefault(oid, 'index ' + path)
    groups = {}
    for path, oids in paths.items():
        retained = [oid for oid in oids if (gitstore.git('cat-file', '-t', oid, cwd=root.code_git,
                    check=False).strip() == 'blob') and (actual or oid in keepers or
                    ((root.code_git / 'objects' / oid[:2] / oid[2:]).is_file() and
                     (root.code_git / 'objects' / oid[:2] / oid[2:]).stat().st_mtime > int(started) - 1))]
        if retained:
            holder = next((commit_keepers[oid] for oid in retained if oid in commit_keepers),
                          next((keepers[oid] for oid in retained if oid in keepers), 'no holder'))
            groups.setdefault(holder, []).append(path)
    print('Kept paths:' if actual else 'Predicted kept paths:')
    if not groups:
        print('  none')
    for holder, names in groups.items():
        print(f'  {holder}:')
        for name in names:
            print(f'    {name}')


# Flow: select the set -> lock every member -> check all records and GC roots
#       -> predict and confirm once -> persist manifests/intents -> remove refs
#       -> GC with inherited admission -> recheck/report -> move leaves and anchor
#       -> remove confirmed trash and release descriptors.
@gitstore.purge_git()
def purge(root: Root, ref: RunRef, yes: bool = False, started=None, root_fd=None, recursive: bool = False):
    """Own one confirmed purge set under the CLI's exclusive root admission.

    Sorted Variant locks remain held across every step and pass to GC together
    with root admission. Dependencies and Run refs inside the set do not block
    one another. The anchor manifest/intent retains all paths and snapshots if
    a crash interrupts the leaf-first record moves. Its trash move is last; a
    matching retry then removes the whole confirmed group without a question.
    Git administration owns git.lock per command: exclusive for removal, shared
    for GC. A GC failure preserves the records and prints its exact retry.
    """
    import shlex
    import time
    import uuid
    from .layout import write_atomic
    started = time.time() if started is None else started
    name = root.display(ref)
    experiment = ref.experiment
    entries = dict(_variants(root, experiment))
    exp = root.require_experiment(experiment)
    if ref.variant is None:
        if not exp.get('deleted_at'):
            raise Conflict(f'purge requires a deleted Experiment: {name}')
        selected = set(entries)
        anchor_dir = root.experiment_dir(experiment)
        anchor_path = anchor_dir / 'experiment.json'
        anchor = exp
    else:
        selected = _descendants(entries, experiment, {ref.variant}) if recursive else {ref.variant}
        anchor_dir = root.variant_dir(experiment, ref.variant)
        anchor_path = anchor_dir / 'variant.json'
        anchor = entries[ref.variant]
    with ExitStack() as held:
        locks = []
        for key in sorted(selected):
            try:
                locks.append(held.enter_context(Lock(root.variant_dir(experiment, key) / 'lock', exclusive=True)))
            except Conflict:
                raise Conflict(f'purge blocked by live command in {root.display(RunRef(experiment, key))}') from None
        root.restart_lookup()
        entries = dict(_variants(root, experiment))
        for key in sorted(selected):
            if not entries[key].get('deleted_at'):
                raise Conflict(f'purge requires a deleted Variant: {root.display(RunRef(experiment, key))}')
        for other_exp in root.experiments():
            for variant, item in _variants(root, other_exp):
                if other_exp == experiment and variant in selected:
                    continue
                other = RunRef(other_exp, variant)
                parent = item.get('parent')
                if parent and parent['experiment'] == experiment and parent['variant'] in selected:
                    raise Conflict(f'purge blocked by child {root.display(other, deleted=True)}')
                runs = root.variant_dir(other_exp, variant) / 'runs'
                if runs.is_dir():
                    for path in sorted(runs.glob('*/start.json')):
                        for use in read_json(path).get('uses', []):
                            source = root.resolve(use['run'], stored=True)
                            if source.experiment == experiment and source.variant in selected:
                                raise Conflict(f'purge blocked by uses in {root.display(RunRef(other_exp, variant, path.parent.name), deleted=True)}')
        jobs, snapshots, own_refs, paths = [], list(anchor.get('purge_started', [])), set(), {}
        for key in sorted(selected):
            directory = root.variant_dir(experiment, key)
            record = entries[key]
            starts = sorted((directory / 'runs').glob('*/start.json'))
            commits = record.get('purge_started', list(dict.fromkeys(read_json(path)['code']['commit'] for path in starts)))
            snapshots.extend(commits)
            own_refs.update(RunRef(experiment, key, path.parent.name).git_ref for path in starts)
            manifest = directory / 'purge.json'
            content = read_json(manifest) if manifest.is_file() else _purge_paths(root, record, commits)
            for path, oids in content.items():
                paths.setdefault(path, set()).update(oids)
            jobs.append((key, directory, record, commits, content))
        if (anchor_dir / 'purge.json').is_file():
            for path, oids in read_json(anchor_dir / 'purge.json').items():
                paths.setdefault(path, set()).update(oids)
        snapshots = list(dict.fromkeys(snapshots))
        paths = {path: sorted(oids) for path, oids in sorted(paths.items())}
        # Snapshot history includes its ancestors; descendants introduced by an
        # outside holder are not part of this purge and cannot be released for it.
        tips = list(dict.fromkeys([*snapshots, *[record['base_commit'] for _, _, record, _, _ in jobs]]))
        tips = [oid for oid in tips if gitstore.git('cat-file', '-t', oid, cwd=root.code_git, check=False).strip() == 'commit']
        history = {line.split()[0] for line in gitstore.git('rev-list', '--objects', *tips, cwd=root.code_git).splitlines()} if tips else set()
        keepers, indexes, removable = _purge_holders(root, snapshots, own_refs, history)
        print(f'Remove records and exclusive snapshot objects: {name}')
        for key in sorted(selected):
            if ref.variant is None or key != ref.variant:
                print(f'  included: {root.display(RunRef(experiment, key), deleted=True)}')
        _purge_report(root, paths, keepers, indexes, actual=False, started=started)
        if not yes:
            try:
                answer = input('Purge? [y/N] ').strip().lower()
            except EOFError:
                return
            if answer not in ('y', 'yes'):
                return
        write_atomic(anchor_dir / 'purge.json', paths)
        root.publish(anchor_path, {**anchor, 'purge_started': snapshots})
        for key, directory, record, commits, content in jobs:
            if directory != anchor_dir:
                write_atomic(directory / 'purge.json', content)
                if 'purge_started' not in record:
                    root.publish(directory / 'variant.json', {**record, 'purge_started': commits})
        for path in removable:
            if _exists(Path(path)):
                raise Conflict(f'purge blocked by checkout {path}')
            gitstore.admin_git('worktree', 'remove', '--force', path, cwd=root.code_git, exclusive=True)
        for git_ref in sorted(own_refs):
            gitstore.git('update-ref', '-d', git_ref, cwd=root.code_git)
        args = ['-c', 'gc.reflogExpire=never', '-c', 'gc.reflogExpireUnreachable=never',
                '-c', 'gc.worktreePruneExpire=never', '-c', 'gc.bigPackThreshold=0', 'gc', f'--prune=@{int(started) - 1}']
        noun = 'experiment' if ref.variant is None else 'variant'
        retry = shlex.join(['hkdl', noun, 'purge', name, *(['--recursive'] if recursive else []), '--yes'])
        try:
            # Root/Variant admission excludes HKDL writers while these caches
            # leave. GC may recreate them from surviving refs; without refs it
            # leaves stale graphs, which make fsck report collected snapshots.
            info = root.code_git / 'objects/info'
            (info / 'commit-graph').unlink(missing_ok=True)
            if (info / 'commit-graphs').exists():
                shutil.rmtree(info / 'commit-graphs')
            descriptors = tuple(fd for fd in [root_fd, *[lock.fd for lock in locks]] if fd is not None)
            gitstore.admin_git(*args, cwd=root.code_git, pass_fds=descriptors)
        except HkdlError as error:
            repeat = 'GIT_NO_REPLACE_OBJECTS=1 ' + shlex.join(['git', '-C', str(root.code_git), *args])
            raise HkdlError(f'{error}; repeat: {repeat}; then repeat {retry}') from None
        try:
            keepers, indexes, _ = _purge_holders(root, snapshots, own_refs, history)
        except Conflict as error:
            raise Conflict(f'{error}; repeat {retry}') from None
        remaining = [oid for oid in snapshots if gitstore.git('cat-file', '-t', oid, cwd=root.code_git, check=False).strip() == 'commit']
        if remaining:
            raise Conflict(f'purge snapshot remains: {remaining[0]}; a newer object reaches it; repeat {retry}')
        _purge_report(root, paths, keepers, indexes, actual=True, started=started)
        trash = root.hkdl / 'trash'; trash.mkdir(exist_ok=True)
        group = hashlib.sha256(name.encode()).hexdigest()
        # Leaves move first so any surviving recursive members remain connected
        # to the anchor on retry. Its move releases the final name in the set.
        for key in sorted(selected, key=lambda key: (len(_descendants(entries, experiment, {key})), key)):
            member = root.display(RunRef(experiment, key))
            own = hashlib.sha256(member.encode()).hexdigest()
            os.rename(root.variant_dir(experiment, key), trash / (own + '--' + group + '--' + uuid.uuid4().hex))
        if ref.variant is None:
            os.rename(anchor_dir, trash / (group + '--' + group + '--' + uuid.uuid4().hex))
        purge_trash(root)
        root.restart_lookup()
        print(f'Purged {name}')
        logger.info('purge complete experiment=%s variants=%s', experiment, sorted(selected))
