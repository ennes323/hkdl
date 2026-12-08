"""Run deletion owns output removal; immutable records and git remain untouched.

Admission stabilizes names until the create-once marker is published. The shared
Variant lock lasts through cleanup; the root lock is released before hashing.
Each pass indexes records once; cheap directory checks detect newly admitted Runs.
"""
from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

from . import capture, control, gitstore, lifecycle
from .errors import Conflict, InvalidInput, NotFound
from .layout import Root, RunRef, now, read_json, write_once
from .locks import Lock
from .records import deletion_path


def _record(path):
    try:
        value = read_json(path)
        if not isinstance(value, dict):
            raise ValueError('expected an object')
        if path.name == 'start.json':
            scopes = value.get('output_dirs', [])
            if not isinstance(scopes, list) or not all(isinstance(name, str) for name in scopes):
                raise ValueError('invalid output_dirs')
            if not isinstance(value.get('uses', []), list):
                raise ValueError('invalid uses')
        if path.name == 'end.json':
            outputs = value.get('outputs', {})
            files = outputs.get('files', [])
            if not isinstance(files, list) or not isinstance(outputs.get('count', 0), int):
                raise ValueError('invalid outputs')
            for item in files:
                if not isinstance(item['path'], str) or not isinstance(item['size'], int):
                    raise ValueError('invalid output file')
                if item.get('sha256') is not None and not isinstance(item['sha256'], str):
                    raise ValueError('invalid output hash')
            errors = value.get('recording_errors', [])
            if not isinstance(errors, list) or not all(isinstance(error, str) for error in errors):
                raise ValueError('invalid recording_errors')
        return value
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise Conflict(f'cannot read {path}: {error}') from None


def _path(top, name):
    return Path(os.path.abspath(top / name))


def _inside(path, directory):
    return path == directory or directory in path.parents


def _path_key(path):
    """Use filesystem identity for existing names, including case aliases."""
    try:
        info = path.stat()
        return info.st_dev, info.st_ino
    except OSError:
        return path


def _within(path, directory):
    if _inside(path, directory):
        return True
    key = _path_key(directory)
    return any(_path_key(parent) == key for parent in (path, *path.parents))


def _relative(path, directory):
    try:
        return path.relative_to(directory)
    except ValueError:
        key = _path_key(directory)
        for parent in (path, *path.parents):
            if _path_key(parent) == key:
                return path.relative_to(parent)
        raise


def _in_git(path):
    return any(parent.name.casefold() == '.git' and _path_key(parent) == _path_key(parent.parent / '.git')
               for parent in (path, *path.parents))


def _scan_error(end):
    return any(error.startswith(('before scan:', 'scan ', 'outputs:', 'outputs '))
               for error in end.get('recording_errors', []))


def _scope(root, top, directory, real):
    # Keep lexical exclusions as well as the resolved scope boundary.
    research, own = root.path, top.resolve()
    return (not _in_git(directory) and not _in_git(real)
            and not _within(research, real)
            and ((_inside(directory, top) and directory != top) or not _inside(directory, research))
            and capture._link_on_path(top, directory) is None
            and ((_within(real, own) and _path_key(real) != _path_key(own)) or not _within(real, research)))


def _run_directories(root):
    return {path for path in (root.hkdl / 'experiments').glob('*/variants/*/runs/*') if path.is_dir()}


def _index(root, target, start, end):
    """Read each Run record once for this pass, including reference sources."""
    known = _run_directories(root)
    records = {target: (start, end)}
    active = []
    for experiment in root.experiments():
        for variant in root.variants(experiment):
            deleted = _record(root.variant_dir(experiment, variant) / 'variant.json').get('deleted_at')
            base = root.variant_dir(experiment, variant) / 'runs'
            for directory in sorted(path for path in known if path.parent == base):
                ref = RunRef(experiment, variant, directory.name)
                if ref != target:
                    try:
                        records[ref] = (_record(directory / 'start.json'),
                                        _record(directory / 'end.json') if (directory / 'end.json').exists() else None)
                    except Conflict:
                        records[ref] = None
                if ref != target and not deleted and not deletion_path(root, ref).exists():
                    active.append(ref)
    claims = []
    for ref in active:
        label = root.display(ref)
        record = records[ref]
        if record is None:
            claims.append((f'claimed by {label} (unreadable record or no start.json)', [], set(), True, set()))
            continue
        try:
            start, end = record
            top = root.worktree(ref.experiment, ref.variant)
            outputs = end.get('outputs', {}) if end is not None else {}
            files = outputs.get('files', [])
            names = start.get('output_dirs', []) + [item['path'] for item in files]
            stale = any(os.path.isabs(name) and (_within(Path(name), root.path)
                                               or _within(Path(name).resolve(), root.path)) for name in names)
            scopes = {_path_key(_path(top, name).resolve()) for name in start.get('output_dirs', [])} or {_path_key(top.resolve())}
            paths = {_path_key(_path(top, item['path']).resolve()) for item in files}
            broad = end is None or _scan_error(end) or outputs.get('count', 0) > len(files)
            used = set()
            for use in start.get('uses', []):
                source = root.resolve(use['run'], stored=True, expected=3)
                source_record = records.get(source)
                if source_record is None or source_record[1] is None:
                    raise ValueError('unreadable reference source')
                source_top = root.worktree(source.experiment, source.variant)
                used.update(_path_key(_path(source_top, item['path']).resolve())
                            for item in source_record[1].get('outputs', {}).get('files', [])
                            if use['name'] in (item['path'], os.path.basename(item['path'])))
            reason = f'claimed by {label}' + (' (absolute path inside research root; delete that Run to allow output removal)' if stale else '')
            claims.append((reason, scopes, paths, broad, used))
            if stale:
                claims[-1] = (reason, [], paths, True, used)
        except (Conflict, NotFound, InvalidInput, KeyError, TypeError, ValueError, OSError):
            claims.append((f'claimed by {label} (unreadable record or reference)', [], set(), True, set()))
    return claims, known


def _others(index, path):
    reasons = []
    key = _path_key(path)
    ancestors = {key, *(_path_key(parent) for parent in path.parents)}
    for reason, scopes, paths, broad, used in index:
        if (not scopes and broad) or (any(scope in ancestors for scope in scopes) and (broad or key in paths)):
            reasons.append(reason)
        if key in used:
            reasons.append(reason.replace('claimed by', 'used by', 1))
    return reasons


def _parent_fd(scope, path):
    """Open the pinned absolute path from /, never following a component link."""
    path.relative_to(scope)
    descriptor = os.open(path.anchor, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[1:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        return descriptor
    except BaseException:
        os.close(descriptor)
        raise


def _snapshot_path(path, top, trees):
    names, identities = trees
    if _path_key(path) in identities:
        return True
    return _within(path, top) and str(_relative(path, top)) in names


def _classify(root, ref, start, end, trees, index):
    top = root.worktree(ref.experiment, ref.variant)
    scopes = [(directory, directory.resolve()) for directory in
              [_path(top, name) for name in start.get('output_dirs', [])]]
    scopes = [(directory, real) for directory, real in scopes if _scope(root, top, directory, real)]
    if end is None:
        return [], [('outputs', 'no end.json', 0, 0)], scopes
    if not start.get('output_dirs', []):
        return [], [('outputs', 'no --output-dir; no output file is removed', 0, 0)], scopes
    outputs = end.get('outputs', {})
    candidates, leaves = [], []
    unlisted = outputs.get('count', 0) - len(outputs.get('files', []))
    if unlisted > 0:
        leaves.append(('', 'not listed in the record', unlisted, max(0, outputs.get('bytes', 0) - sum(item['size'] for item in outputs.get('files', [])))))
    for item in outputs.get('files', []):
        path = _path(top, item['path'])
        selected = next(((directory, real) for directory, real in scopes if _within(path, directory) and _path_key(path) != _path_key(directory)), None)
        scope = selected[1] if selected else None
        if selected:
            path = scope / _relative(path, selected[0])
        reason = None
        if _scan_error(end):
            reason = 'output scan recording error'
        elif not item.get('sha256'):
            reason = 'no recorded sha256'
        elif scope is None:
            reason = 'outside a removal scope'
        elif _in_git(path):
            reason = 'git path'
        elif _snapshot_path(path, top.resolve(), trees):
            reason = 'code in the snapshot'
        elif item.get('created') is not True:
            reason = 'not created by this Run'
        else:
            blockers = _others(index, path)
            if blockers:
                reason = '; '.join(blockers)
            else:
                try:
                    parent = _parent_fd(scope, path)
                    try:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            reason = 'not a regular file'
                    finally:
                        os.close(parent)
                except OSError:
                    reason = 'missing, unreadable, or symlink on path'
        if reason:
            leaves.append((str(path), reason, 1, item['size']))
        else:
            candidates.append((path, scope, item))
    return candidates, leaves, scopes


def _remove(path, scope, item):
    parent = _parent_fd(scope, path)
    try:
        descriptor = os.open(path.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
        with os.fdopen(descriptor, 'rb') as stream:
            opened = os.fstat(stream.fileno())
            if not stat.S_ISREG(opened.st_mode) or opened.st_size != item['size']:
                return False
            digest = hashlib.sha256()
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
            current = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            if digest.hexdigest() != item['sha256'] or (opened.st_dev, opened.st_ino) != (current.st_dev, current.st_ino):
                return False
            os.unlink(path.name, dir_fd=parent)
            return True
    finally:
        os.close(parent)


def _leaves(leaves):
    groups = {}
    for path, reason, count, size in leaves:
        group = groups.setdefault(reason, [0, 0, []])
        group[0] += count
        group[1] += size
        if path and len(group[2]) < 3:
            group[2].append(path)
    for reason, (count, size, examples) in groups.items():
        suffix = ': ' + ', '.join(examples) if examples else ''
        print(f'  leave: {count} files, {size} bytes: {reason}{suffix}')


def _empty_parents(path, scope):
    """Only removed-file ancestors are eligible, stopping at a nonempty parent."""
    directory = path.parent
    while _inside(directory, scope):
        try:
            parent = _parent_fd(scope, directory)
            try:
                os.rmdir(directory.name, dir_fd=parent)
            finally:
                os.close(parent)
        except OSError:
            break
        if directory == scope:
            break
        directory = directory.parent


# Check and preview, confirm, publish the marker, then clean outputs under the
# Variant lock. Each pass has its own index; newly admitted Runs block removal.
def delete(root: Root, name: str, yes: bool = False) -> int:
    with lifecycle.admission(root, lambda: {root.resolve(name, stored=True, expected=3).experiment}) as admission:
        ref = root.resolve(name, expected=3)
        with Lock(root.variant_dir(ref.experiment, ref.variant) / 'lock'):
            if root.require_variant(ref.experiment, ref.variant).get('deleted_at'):
                raise Conflict('the Variant is deleted')
            directory = root.run_dir(ref)
            if not (directory / 'start.json').exists():
                raise NotFound(f'no Run: {root.display(ref)}')
            start = _record(directory / 'start.json')
            end = _record(directory / 'end.json') if (directory / 'end.json').exists() else None
            if end is not None and not isinstance(end.get('status'), str):
                raise Conflict(f'cannot read {directory / "end.json"}: missing status')
            live = control.open_writer(directory)
            if live is not None:
                os.close(live)
                raise Conflict(f'{root.display(ref)} is running')
            names = gitstore.git('ls-tree', '-r', '--name-only', '-z', ref.git_ref, cwd=root.code_git).split('\0')
            top = root.worktree(ref.experiment, ref.variant)
            trees = (set(names), {_path_key(top / name) for name in names if name})
            index, known = _index(root, ref, start, end)
            candidates, leaves, scopes = _classify(root, ref, start, end, trees, index)
            preview_leaves = set(leaves)
            print(f'delete {root.display(ref)} ({end["status"] if end else "incomplete"}, {start.get("started_at", "unknown")})')
            print('  keep: the record, the log, and the code snapshot')
            for scope in dict.fromkeys(scope for _, scope, _ in candidates):
                items = [item for _, directory, item in candidates if directory == scope]
                print(f'  remove if unchanged: {len(items)} files, {sum(item["size"] for item in items)} bytes in {scope}')
            _leaves(leaves)
            if not yes:
                if not sys.stdin.isatty():
                    raise InvalidInput('delete needs a terminal on stdin or --yes')
                try:
                    answer = input('Delete? [y/N] ').strip().lower()
                except EOFError:
                    return 0
                if answer not in ('y', 'yes'):
                    return 0
            marker = deletion_path(root, ref)
            already = marker.exists()
            if not already:
                marker.parent.mkdir(exist_ok=True)
                try:
                    write_once(marker, {'deleted_at': now()})
                except FileExistsError:
                    pass
            admission.close()
            count = total = failures = 0
            start = _record(directory / 'start.json')
            end = _record(directory / 'end.json') if (directory / 'end.json').exists() else None
            index, known = _index(root, ref, start, end)
            candidates, leaves, scopes = _classify(root, ref, start, end, trees, index)
            _leaves([leaf for leaf in leaves if leaf not in preview_leaves])
            removed = []
            changed_leaves = []
            for path, scope, item in candidates:
                blockers = _others(index, path)
                new = _run_directories(root) - known
                blockers.extend(f'claimed by newly appeared Run {directory}' for directory in sorted(new))
                if blockers:
                    changed_leaves.append((str(path), '; '.join(blockers), 1, item['size']))
                    continue
                try:
                    if _remove(path, scope, item):
                        count += 1
                        total += item['size']
                        removed.append((path, scope))
                    else:
                        print(f'  leave: {path}: content or file identity changed')
                except OSError as error:
                    failures += 1
                    print(f'  leave: {path}: removal failed: {error}')
            _leaves(changed_leaves)
            for path, scope in removed:
                _empty_parents(path, scope)
            if already and count == 0:
                print(f'{root.display(ref)} is already deleted')
            print(f'removed {count} files, {total} bytes')
            return 6 if failures else 0
