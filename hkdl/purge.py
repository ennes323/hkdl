"""Purge deleted records and exclusive snapshot objects.

The purge command holds the exclusive root lock through stop checks,
confirmation, garbage collection, and the atomic moves that release names.
It uses lifecycle records to select Variants and keeps their locks through
cleanup. Garbage collection inherits both root and Variant locks. Purge
discards the regenerable commit-graph cache and delegates Git administration
to gitstore.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import sys
import time
import uuid
from contextlib import ExitStack
from pathlib import Path

from . import gitstore, lifecycle
from .diagnostics import get_logger
from .errors import Conflict, HkdlError, InvalidInput
from .layout import Root, RunRef, read_json, write_atomic
from .locks import Lock

logger = get_logger(__name__)


def command(root: Root, noun: str, target: str, yes: bool = False, recursive: bool = False) -> int:
    started = time.time()
    expected = 2 if noun == 'variant' else 1
    if len(target.split('/')) != expected:
        raise InvalidInput('use <experiment>/<variant>' if expected == 2 else 'use <experiment>')
    # Purge bypasses lifecycle.admission(): a stop must leave pending intents intact.
    with Lock(root.hkdl / 'lock', exclusive=True) as root_lock:
        if purge_trash(root, target):
            print(f'Finished purge cleanup for {target}')
            return 0
        ref = root.resolve(target)
        if not yes and not sys.stdin.isatty():
            raise InvalidInput('purge needs a terminal on stdin or --yes')
        purge(root, ref, yes, started, root_fd=root_lock.fd, recursive=recursive)
    return 0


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
        for variant, item in lifecycle.variant_entries(root, experiment):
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
    started = time.time() if started is None else started
    name = root.display(ref)
    experiment = ref.experiment
    entries = dict(lifecycle.variant_entries(root, experiment))
    exp = root.require_experiment(experiment)
    if ref.variant is None:
        if not exp.get('deleted_at'):
            raise Conflict(f'purge requires a deleted Experiment: {name}')
        selected = set(entries)
        anchor_dir = root.experiment_dir(experiment)
        anchor_path = anchor_dir / 'experiment.json'
        anchor = exp
    else:
        selected = lifecycle.descendants(entries, experiment, {ref.variant}) if recursive else {ref.variant}
        anchor_dir = root.variant_dir(experiment, ref.variant)
        anchor_path = anchor_dir / 'variant.json'
        anchor = entries[ref.variant]
    with ExitStack() as held:
        locks = []
        for key in sorted(selected):
            lock_path = root.variant_dir(experiment, key) / 'lock'
            try:
                locks.append(held.enter_context(Lock(lock_path, exclusive=True)))
            except Conflict:
                raise Conflict(f'purge blocked by live command in {root.display(RunRef(experiment, key))} ({lock_path})') from None
        root.restart_lookup()
        entries = dict(lifecycle.variant_entries(root, experiment))
        for key in sorted(selected):
            if not entries[key].get('deleted_at'):
                raise Conflict(f'purge requires a deleted Variant: {root.display(RunRef(experiment, key))}')
        for other_exp in root.experiments():
            for variant, item in lifecycle.variant_entries(root, other_exp):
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
            if os.path.lexists(Path(path)):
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
        for key in sorted(selected, key=lambda key: (len(lifecycle.descendants(entries, experiment, {key})), key)):
            member = root.display(RunRef(experiment, key))
            own = hashlib.sha256(member.encode()).hexdigest()
            os.rename(root.variant_dir(experiment, key), trash / (own + '--' + group + '--' + uuid.uuid4().hex))
        if ref.variant is None:
            os.rename(anchor_dir, trash / (group + '--' + group + '--' + uuid.uuid4().hex))
        purge_trash(root)
        root.restart_lookup()
        print(f'Purged {name}')
        logger.info('purge complete experiment=%s variants=%s', experiment, sorted(selected))
