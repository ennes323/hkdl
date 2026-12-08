"""Git plumbing for Variant creation and Run snapshots.

Capture works on a temporary copy of the index, so the user's index, HEAD, and
branch stay unchanged. Selection never stops a Run; a git failure does. Source
fetches use command-private refs, and local imports copy their object closure
from the source repository into `code.git`. Purge root discovery separates
external snapshot holders, indexed blobs and removable absent checkouts; it
reads Git administration but never edits its files.
"""

from __future__ import annotations

import ast
import logging
from contextlib import contextmanager
from contextvars import ContextVar
import os
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .diagnostics import get_logger
from .errors import Conflict, HkdlError
from .locks import Lock

logger = get_logger(__name__)

IDENTITY = {
    "GIT_AUTHOR_NAME": "hkdl",
    "GIT_AUTHOR_EMAIL": "hkdl@localhost",
    "GIT_COMMITTER_NAME": "hkdl",
    "GIT_COMMITTER_EMAIL": "hkdl@localhost",
}
ZERO = "0" * 40
TEXT_PROBE_BYTES = 8000
SKIPPED_LISTED = 100
UPDATE_ATTEMPTS = 3
_PURGING = ContextVar('purging', default=False)


@contextmanager
def purge_git():
    """Read and collect stored objects for this purge, regardless of replacements.

    The context also covers delegated helpers and GC children; other commands in
    this process keep their usual Git environment after it ends.
    """
    token = _PURGING.set(True)
    try:
        yield
    finally:
        _PURGING.reset(token)


def git(
    *args: str,
    cwd: Path,
    env: Optional[Dict[str, str]] = None,
    stdin: Optional[bytes] = None,
    check: bool = True,
    pass_fds: Tuple[int, ...] = (),
) -> str:
    started = time.monotonic()
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env={**os.environ, **(env or {}), **({'GIT_NO_REPLACE_OBJECTS': '1'} if _PURGING.get() else {})},
            input=stdin,
            capture_output=True,
            pass_fds=pass_fds,
        )
    except OSError as error:
        logger.debug("git argv=%r cwd=%s exit_code=None duration=%.6f stderr=%r", args, cwd, time.monotonic() - started, str(error))
        raise
    if logger.isEnabledFor(logging.DEBUG):
        logger.debug("git argv=%r cwd=%s exit_code=%s duration=%.6f stderr=%r", args, cwd, result.returncode, time.monotonic() - started, result.stderr.decode("utf-8", "replace"))
    if result.returncode != 0 and check:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise HkdlError(f"git {args[0]} failed: {detail}")
    return result.stdout.decode("utf-8", "surrogateescape")


def admin_git(*args: str, cwd: Path, exclusive: bool = False, pass_fds: Tuple[int, ...] = ()) -> str:
    """Run one code.git command under the waiting worktree-administration lock.

    Callers already hold root/Variant admission and take no locks inside this
    scope. Use exclusive for worktree add/move/remove/prune; shared for commands
    reading every worktree (fetch, branch -D/-f/-m, worktree list). Other Git calls,
    including every Run snapshot operation, use git directly. The git child
    inherits the lock descriptor, so the lock covers the whole git command even
    when this process dies first. GC callers also pass root/Variant descriptors
    so admission stays held if its parent dies before Git finishes.
    """
    with Lock(cwd.parent / "git.lock", exclusive=exclusive, wait=True) as lock:
        return git(*args, cwd=cwd, pass_fds=(*pass_fds, lock.fd))


def empty_commit(code_git: Path) -> str:
    tree = git("mktree", cwd=code_git, stdin=b"").strip()
    return git("commit-tree", tree, "-m", "hkdl: empty Variant", cwd=code_git, env=IDENTITY).strip()


def _untracked_probe(path: Path, max_bytes: int) -> Tuple[str, Optional[int]]:
    """Classify an untracked path without following links or waiting on special files."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return "vanished", None
    except OSError:
        return "skipped", 0
    if stat.S_ISLNK(info.st_mode):
        return "selected", None
    if not stat.S_ISREG(info.st_mode):
        return "skipped", info.st_size
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except (FileNotFoundError, NotADirectoryError):
        return "vanished", None
    except OSError:
        return "skipped", info.st_size
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode):
            return "skipped", opened.st_size
        if opened.st_size > max_bytes:
            return "skipped", opened.st_size
        try:
            chunks, remaining = [], TEXT_PROBE_BYTES
            while remaining:
                chunk = os.read(descriptor, remaining)
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            data = b"".join(chunks)
        except OSError:
            return "skipped", opened.st_size
        return ("selected" if b"\0" not in data else "skipped"), opened.st_size
    finally:
        os.close(descriptor)


def _repository_head(path: Path) -> Optional[str]:
    """Return HEAD only when `path` is its own repository, not a parent directory."""
    try:
        top = Path(git("rev-parse", "--show-toplevel", cwd=path).strip()).resolve()
        if top != path.resolve():
            return None
        return git("rev-parse", "HEAD", cwd=path).strip()
    except (HkdlError, OSError):
        return None


def _select_untracked(top: Path, max_bytes: int) -> Tuple[List[str], List[dict]]:
    """Apply the capture rule; nested repositories arrive with a trailing slash."""
    listed = git(
        "ls-files", "--others", "--exclude-standard", "-z", cwd=top, check=False
    )
    selected, skipped = [], []
    for name in filter(None, listed.split("\0")):
        if name.endswith("/"):
            name = name.rstrip("/")
            path = top / name
            try:
                info = os.lstat(path)
            except (FileNotFoundError, NotADirectoryError):
                continue
            except OSError:
                skipped.append({"path": name, "size": 0})
                continue
            if not stat.S_ISDIR(info.st_mode):
                outcome, size = _untracked_probe(path, max_bytes)
                if outcome == "selected":
                    selected.append(name)
                elif outcome == "skipped":
                    skipped.append({"path": name, "size": size or 0})
                continue
            if _repository_head(path) is None:
                skipped.append({"path": name, "size": 0})
            else:
                selected.append(name)
            continue
        path = top / name
        outcome, size = _untracked_probe(path, max_bytes)
        if outcome == "selected":
            selected.append(name)
        elif outcome == "skipped":
            skipped.append({"path": name, "size": size or 0})
    return selected, skipped


def _index_flags(top: Path, env: Dict[str, str]) -> Tuple[set, List[str]]:
    """Return skip-worktree paths and paths whose assume-unchanged flag must clear."""
    hidden, assumed = set(), []
    listed = git("ls-files", "-v", "-z", cwd=top, env=env)
    for line in filter(None, listed.split("\0")):
        if len(line) < 3:
            continue
        tag, name = line[:1], line[2:]
        if tag in ("S", "s"):
            hidden.add(name)
        if tag.islower():
            assumed.append(name)
    return hidden, assumed


def _index_entries(top: Path, env: Dict[str, str]) -> List[Tuple[str, str]]:
    entries = []
    listed = git("ls-files", "--stage", "-z", cwd=top, env=env)
    for record in filter(None, listed.split("\0")):
        meta, name = record.split("\t", 1)
        mode, _, _ = meta.split(" ")
        entries.append((mode, name))
    return entries


def _tracked_updatable(path: Path) -> bool:
    """Tell whether update-index can safely read this tracked path."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    if not stat.S_ISREG(info.st_mode):
        return False
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except (FileNotFoundError, NotADirectoryError):
        return True
    except OSError:
        return False
    try:
        return stat.S_ISREG(os.fstat(descriptor).st_mode)
    except OSError:
        return False
    finally:
        os.close(descriptor)


def _gitlink_has_commit(path: Path) -> bool:
    return _repository_head(path) is not None


def _tracked_paths(top: Path, env: Dict[str, str], hidden: set) -> Tuple[List[str], List[str]]:
    """List paths safe for update-index and omitted paths that keep their index entry."""
    paths, blocked, seen = [], [], set()
    for mode, name in _index_entries(top, env):
        if name in seen:
            continue
        seen.add(name)
        if name in hidden:
            continue
        if mode == "160000":
            if _gitlink_has_commit(top / name):
                paths.append(name)
            else:
                blocked.append(name)
        elif _tracked_updatable(top / name):
            paths.append(name)
        else:
            blocked.append(name)
    return paths, blocked


def capture_tree(top: Path, max_bytes: int, env: Optional[Dict[str, str]] = None) -> Tuple[str, List[dict]]:
    """Write the tree of a working directory; return it and the skipped files."""
    selected, skipped = _select_untracked(top, max_bytes)
    scratch = tempfile.mkdtemp(prefix="hkdl-index-")
    try:
        index = os.path.join(scratch, "index")
        source = top / git("rev-parse", "--git-path", "index", cwd=top, env=env).strip()
        if source.exists():
            shutil.copyfile(source, index)
        scoped = {**(env or {}), "GIT_INDEX_FILE": index}
        hidden, assumed = _index_flags(top, scoped)
        if assumed:
            names = "\0".join(assumed).encode("utf-8", "surrogateescape")
            git("update-index", "--no-assume-unchanged", "-z", "--stdin", cwd=top, env=scoped, stdin=names)
        paths, blocked = _tracked_paths(top, scoped, hidden)
        seen = set(paths)
        for name in selected:
            if name in seen or any(
                name == path or name.startswith(path + "/") for path in blocked
            ):
                continue
            seen.add(name)
            paths.append(name)
        if paths:
            names = "\0".join(paths).encode("utf-8", "surrogateescape")
            # A file that vanishes between git's lstat and its open stops
            # update-index, and git then leaves the index unchanged. The next
            # attempt sees the path missing, and --remove drops it.
            for attempt in range(UPDATE_ATTEMPTS):
                try:
                    git("update-index", "--add", "--remove", "-z", "--stdin", cwd=top, env=scoped, stdin=names)
                    break
                except HkdlError:
                    if attempt == UPDATE_ATTEMPTS - 1:
                        raise
                    logger.warning("retry update-index attempt=%s", attempt + 1, exc_info=True)
        return git("write-tree", cwd=top, env=scoped).strip(), skipped
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def tree_entries(code_git: Path, tree: str) -> List[Tuple[str, str, str]]:
    """List a tree as (mode, object, path) entries."""
    entries = []
    for line in filter(None, git("ls-tree", "-r", "-z", tree, cwd=code_git).split("\0")):
        meta, path = line.split("\t", 1)
        mode, _, name = meta.split(" ")
        entries.append((mode, name, path))
    return entries


def _nested(top: Path, entries: List[Tuple[str, str, str]]) -> List[dict]:
    found = []
    for mode, commit, path in entries:
        if mode == "160000":
            try:
                dirty = bool(git("status", "--porcelain", cwd=top / path).strip())
            except (HkdlError, OSError):
                dirty = None
            found.append({"path": path, "commit": commit, "dirty": dirty})
    return found


def snapshot(top: Path, code_git: Path, max_bytes: int, ref: Optional[str], message: str) -> dict:
    """Store a working directory as a commit whose parent is the current HEAD.

    Without `ref` the caller keeps the commit reachable, as Variant creation does
    through its new branch. Worktrees share `code.git`, so the objects are stored.
    """
    head = git("rev-parse", "HEAD", cwd=top).strip()
    tree, skipped = capture_tree(top, max_bytes)
    commit = git("commit-tree", tree, "-p", head, "-m", message, cwd=top, env=IDENTITY).strip()
    if ref:
        git("update-ref", ref, commit, ZERO, cwd=code_git)
    entries = tree_entries(code_git, tree)
    skipped.sort(key=lambda item: item["size"], reverse=True)
    return {
        "commit": commit,
        "tree": tree,
        "base": head,
        "stored": len(entries),
        "skipped": {
            "count": len(skipped),
            "bytes": sum(item["size"] for item in skipped),
            "largest": skipped[:SKIPPED_LISTED],
        },
        "nested_repositories": _nested(top, entries),
    }


def fetch_source(code_git: Path, location: str, ref: Optional[str], shallow: bool) -> str:
    """Fetch one source into a private ref, resolve it, and remove the ref."""
    args = ["fetch", "--no-tags"]
    if shallow:
        args.append("--update-shallow")
    private = f"refs/hkdl/fetch/{uuid.uuid4().hex}"
    failure = None
    try:
        admin_git(*args, location, f"+{ref or 'HEAD'}:{private}", cwd=code_git)
        return git("rev-parse", f"{private}^{{commit}}", cwd=code_git).strip()
    except BaseException as error:
        failure = error
        raise
    finally:
        try:
            git("update-ref", "-d", private, cwd=code_git)
        except HkdlError:
            if failure is None:
                raise
            logger.warning("private fetch ref cleanup failed ref=%s", private, exc_info=True)


def _transfer_objects(
    source: Path,
    code_git: Path,
    tree: str,
    base: str,
    env: Dict[str, str],
) -> None:
    """Stream the tree closure from the source object store into code.git.

    The source is read-only. Pipes keep large blobs out of memory.
    """
    # Flow: rev-list -> object IDs -> pack-objects -> unpack-objects, then report failures.
    scoped = {**os.environ, **env}
    # Parenthesized context managers need Python 3.10, so the line continues.
    with tempfile.TemporaryFile() as rev_errors, tempfile.TemporaryFile() as pack_errors, \
            tempfile.TemporaryFile() as unpack_errors:
        try:
            revision_started = time.monotonic()
            logger.debug("git starting rev-list cwd=%s", source)
            revision = subprocess.Popen(
                ["git", "rev-list", "--objects", tree, "--not", base],
                cwd=source, env=scoped, stdout=subprocess.PIPE, stderr=rev_errors,
            )
        except OSError as error:
            logger.debug("git argv=%r cwd=%s exit_code=None duration=%.6f stderr=%r", ("rev-list", "--objects", tree, "--not", base), source, time.monotonic() - revision_started, str(error))
            raise HkdlError(f"git rev-list failed: {error}") from None
        try:
            packing_started = time.monotonic()
            logger.debug("git starting pack-objects cwd=%s", source)
            packing = subprocess.Popen(
                ["git", "pack-objects", "--stdout", "-q"],
                cwd=source, env=scoped, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=pack_errors,
            )
        except OSError as error:
            logger.debug("git argv=%r cwd=%s exit_code=None duration=%.6f stderr=%r", ("pack-objects", "--stdout", "-q"), source, time.monotonic() - packing_started, str(error))
            revision.kill()
            revision.wait()
            raise HkdlError(f"git pack-objects failed: {error}") from None
        try:
            unpacking_started = time.monotonic()
            logger.debug("git starting unpack-objects cwd=%s", code_git)
            unpacking = subprocess.Popen(
                ["git", "-C", str(code_git), "unpack-objects", "-q"],
                cwd=source, stdin=packing.stdout, stdout=subprocess.DEVNULL,
                stderr=unpack_errors,
            )
        except OSError as error:
            logger.debug("git argv=%r cwd=%s exit_code=None duration=%.6f stderr=%r", ("-C", str(code_git), "unpack-objects", "-q"), source, time.monotonic() - unpacking_started, str(error))
            packing.kill()
            revision.kill()
            packing.wait()
            revision.wait()
            raise HkdlError(f"git unpack-objects failed: {error}") from None

        assert revision.stdout is not None
        assert packing.stdin is not None
        assert packing.stdout is not None
        packing.stdout.close()
        try:
            for line in revision.stdout:
                oid = line.split(b" ", 1)[0].strip()
                if oid:
                    packing.stdin.write(oid + b"\n")
        except BrokenPipeError:
            pass
        finally:
            try:
                packing.stdin.close()
            except OSError:
                pass
            revision.stdout.close()

        revision_code = revision.wait()
        packing_code = packing.wait()
        unpacking_code = unpacking.wait()
        if logger.isEnabledFor(logging.DEBUG):
            for args, cwd, code, stream, began in (
                (("rev-list", "--objects", tree, "--not", base), source, revision_code, rev_errors, revision_started),
                (("pack-objects", "--stdout", "-q"), source, packing_code, pack_errors, packing_started),
                (("-C", str(code_git), "unpack-objects", "-q"), source, unpacking_code, unpack_errors, unpacking_started),
            ):
                stream.seek(0)
                logger.debug("git argv=%r cwd=%s exit_code=%s duration=%.6f stderr=%r", args, cwd, code, time.monotonic() - began, stream.read().decode("utf-8", "replace"))
        failures = []
        for name, code, stream in (
            ("rev-list", revision_code, rev_errors),
            ("pack-objects", packing_code, pack_errors),
            ("unpack-objects", unpacking_code, unpack_errors),
        ):
            if code != 0:
                stream.seek(0)
                detail = stream.read().decode("utf-8", "replace").strip()
                failures.append(f"{name} exited {code}: {detail}")
    if failures:
        raise HkdlError("git object transfer failed: " + "; ".join(failures))


def import_local_work(source: Path, code_git: Path, base: str, max_bytes: int) -> str:
    """Add a local repository's uncommitted work without writing to its objects."""
    objects = source / git("rev-parse", "--git-path", "objects", cwd=source).strip()
    env = {
        "GIT_OBJECT_DIRECTORY": str(code_git / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(objects.resolve()),
    }
    tree, _ = capture_tree(source, max_bytes, env)
    if tree == git("rev-parse", f"{base}^{{tree}}", cwd=code_git).strip():
        return base
    _transfer_objects(source, code_git, tree, base, env)
    message = "hkdl: import uncommitted work"
    return git("commit-tree", tree, "-p", base, "-m", message, cwd=code_git, env=IDENTITY).strip()


# Flow: read registrations/indexes -> collect refs and both reflog sides ->
#       assess whole release groups against surviving roots -> return GC roots.
def purge_roots(code_git: Path, own_refs: set, snapshots: set, history: set):
    """Read GC roots and describe releases without changing repository state.

    Root/Variant admission belongs to the caller. Registration reads take shared
    git.lock; the caller later removes approved missing registrations exclusively.
    Loss is measured after removing a whole command's holders, including rewritten
    reflog old sides. Private refs are roots for release safety, but bare GC cannot
    see them, so they remain a separate preflight result.
    """
    import shlex
    roots, indexes, removable, private = [], [], [], []
    nodes, logs = [], []
    reached, closures = {}, {}
    def commits(oid):
        if oid not in reached:
            reached[oid] = set(git('rev-list', oid, cwd=code_git).splitlines())
        return reached[oid]
    def objects(oid):
        if oid not in closures:
            closures[oid] = {line.split()[0] for line in git('rev-list', '--objects', oid, cwd=code_git).splitlines()}
        return closures[oid]
    def add(label, oid, kind, admin, ref=None):
        node = {'label': label, 'oid': oid, 'kind': kind, 'admin': admin, 'ref': ref, 'id': len(nodes)}
        nodes.append(node)
        return node
    def union(items, read=objects):
        return set().union(*(read(node['oid']) for node in items))
    def losses(group, candidates=None, extra=(), remove_indexes=()):
        selected = {node['id'] for node in group}
        other = union(node for node in nodes if node['id'] not in selected)
        for oid in extra: other.update(objects(oid))
        for admin, blobs in index_roots.items():
            if admin not in remove_indexes: other.update(blobs)
        return union(group if candidates is None else candidates) - history - other
    def preserve(oid):
        kind = git('cat-file', '-t', oid, cwd=code_git).strip()
        command, placeholder = ('branch', '<new-branch>') if kind == 'commit' else ('tag', '<new-tag>')
        return shlex.join(['git', '--git-dir=' + str(code_git), command, placeholder, oid])
    def recovery(label, lost):
        return label + ('; removes recovery history: ' + ', '.join(sorted(lost)) if lost else '')

    registrations, missing = {}, {}
    admins = code_git / 'worktrees'
    with Lock(code_git.parent / 'git.lock', exclusive=False, wait=True):
        if admins.is_dir():
            for admin in sorted(admins.iterdir()):
                pointer = admin / 'gitdir'
                if not pointer.is_file(): continue
                value = pointer.read_bytes().decode(errors='surrogateescape')
                value = value[:-1] if value.endswith('\n') else value
                if '\n' in value:
                    raise Conflict(f'registered checkout path contains a newline: {value!r}')
                path = str(Path(value).parent)
                registrations[admin] = path
                head = (admin / 'HEAD').read_text().strip()
                oid = git('--git-dir=' + str(admin), 'rev-parse', '--verify', '--quiet', 'HEAD',
                          cwd=code_git, check=False).strip()
                if not oid:
                    # A missing branch is an unborn HEAD. Malformed registrations,
                    # non-branch symbolic refs and other Git failures remain errors.
                    ref = head[5:] if head.startswith('ref: refs/heads/') else None
                    names = git('--git-dir=' + str(admin), 'for-each-ref', '--format=%(refname)',
                                *([ref] if ref else []), cwd=code_git).splitlines()
                    if ref is None or ref in names:
                        git('--git-dir=' + str(admin), 'rev-parse', '--verify', 'HEAD', cwd=code_git)
                if oid and not head.startswith('ref: ') and not os.path.lexists(path) and snapshots & commits(oid):
                    item = {'path': path, 'locked': (admin / 'locked').exists(), 'index': [], 'reflog': [oid]}
                    removable.append(item); missing[admin] = item
                elif oid:
                    node = add(path, oid, 'checkout', admin)
                    if head.startswith('ref: '):
                        node['target'] = git('--git-dir=' + str(admin), 'symbolic-ref', 'HEAD', cwd=code_git).strip()
    head_text = (code_git / 'HEAD').read_text().strip()
    head = (git('rev-parse', '--verify', '--quiet', 'HEAD', cwd=code_git, check=False).strip()
            if head_text.startswith('ref: ') else head_text)
    if head:
        node = add('code.git/HEAD', head, 'bare', code_git)
        if head_text.startswith('ref: '):
            node['target'] = git('symbolic-ref', 'HEAD', cwd=code_git).strip()

    # The bare repository's index is a GC root too. Gitlinks refer to another
    # repository, so they are not object roots of this repository's indexes.
    index_roots = {}
    for admin, path in [(code_git, 'code.git'), *registrations.items()]:
        if (admin / 'index').is_file():
            entries = git('--git-dir=' + str(admin), 'ls-files', '--stage', '-z', cwd=code_git)
            files = [(entry.split('\t', 1)[1], entry.split('\t', 1)[0].split()[1])
                     for entry in entries.split('\0') if entry and not entry.startswith('160000 ')]
            if admin in missing:
                missing[admin]['index'] = files
            else:
                blobs = {oid for _, oid in files}
                indexes.append((path, blobs)); index_roots[admin] = blobs
    common = {}
    for line in git('for-each-ref', '--format=%(refname) %(objectname) %(symref)', cwd=code_git).splitlines():
        ref, oid, target = line.split(' ', 2)
        common[ref] = oid
        if ref not in own_refs:
            node = add(ref, oid, 'ref', code_git, ref)
            node['target'] = target
    for admin, path in registrations.items():
        for line in git('--git-dir=' + str(admin), 'for-each-ref',
                        '--format=%(refname) %(objectname) %(symref)', cwd=code_git).splitlines():
            ref, oid, target = line.split(' ', 2)
            if common.get(ref) != oid:
                node = add(path + ' ' + ref, oid, 'private', admin, ref)
                node['target'] = target
    for admin in [code_git, *registrations]:
        directory = admin / 'logs'
        if not directory.is_dir(): continue
        for path in sorted(directory.rglob('*')):
            if not path.is_file(): continue
            ref = path.relative_to(directory).as_posix()
            if admin == code_git and ref in own_refs: continue
            pairs = [line.split()[:2] for line in reversed(path.read_text().splitlines())]
            if admin in missing and ref == 'HEAD':
                missing[admin]['reflog'].extend(oid for pair in pairs for oid in pair if oid != ZERO)
                continue
            log = {'admin': admin, 'ref': ref, 'pairs': pairs, 'nodes': []}
            prefix = '' if admin == code_git else registrations[admin] + ' '
            for number, pair in enumerate(pairs):
                for oid in pair:
                    if oid != ZERO:
                        kind = 'private-log' if admin != code_git and ref != 'HEAD' else 'log'
                        log['nodes'].append(add(prefix + ref + '@{' + str(number) + '}', oid, kind, admin, ref))
            logs.append(log)

    # A kept pack cannot be collected by repeating GC with an older cutoff.
    # Detect it before the caller publishes intent or removes any Run ref.
    for keep in sorted((code_git / 'objects/pack').glob('*.keep')):
        pack = keep.with_suffix('.pack')
        if pack.is_file():
            contents = git('verify-pack', '-v', str(keep.with_suffix('.idx')), cwd=code_git)
            if any(line.split()[0] in snapshots for line in contents.splitlines() if line):
                raise Conflict(f'purge blocked by kept pack {pack}; .keep protects its snapshot objects')

    # Git resolves relative and recursive alternates. Probe each with its object
    # directory as the primary store so a local snapshot cannot give a false hit.
    # quotePath makes every quoted path an ASCII C string of filesystem bytes.
    for line in git('-c', 'core.quotePath=true', 'count-objects', '-v', cwd=code_git).splitlines():
        if line.startswith('alternate: '):
            alternate = line[len('alternate: '):]
            if alternate.startswith('"'):
                alternate = ast.literal_eval('b' + alternate).decode('utf-8', 'surrogateescape')
            env = {'GIT_OBJECT_DIRECTORY': alternate, 'GIT_ALTERNATE_OBJECT_DIRECTORIES': ''}
            for oid in snapshots:
                if git('cat-file', '-t', oid, cwd=code_git, env=env, check=False).strip() == 'commit':
                    raise Conflict(f'purge blocked by alternate object store {alternate}; it holds snapshot {oid}')

    visible = union((node for node in nodes if node['kind'] not in ('private', 'private-log')), objects)
    for blobs in index_roots.values(): visible.update(blobs)
    def selected_entries(log, holds):
        pairs = log['pairs']
        newer = {n for n, (_, oid) in enumerate(pairs) if oid != ZERO and holds(oid)}
        selected = set(newer)
        for n, (old, _) in enumerate(pairs):
            if old != ZERO and holds(old) and not (n + 1 in newer and old == pairs[n + 1][1]):
                selected.add(n)
        return selected
    def log_release(chosen):
        group, after, holders, commands = [], [], [], {}
        for log, selected in chosen:
            admin, ref = log['admin'], log['ref']
            group.extend(log['nodes'])
            # --rewrite reconnects every surviving old side to the preceding new
            # side. Count those surviving roots, not the pre-release old values.
            last = ZERO
            for number in reversed(range(len(log['pairs']))):
                if number not in selected:
                    new = log['pairs'][number][1]
                    after.extend(oid for oid in (last, new) if oid != ZERO)
                    last = new
            # Qualified HEAD selectors work on Git 2.25. Private ref selectors
            # require their own admin directory and must stay unqualified.
            local = admin != code_git and ref != 'HEAD'
            command_admin = admin if local else code_git
            qualified = ref if admin == code_git or local else 'worktrees/' + admin.name + '/' + ref
            prefix = '' if admin == code_git else registrations[admin] + ' '
            for number in sorted(selected, reverse=True):
                selector = '@{' + str(number) + '}'
                commands.setdefault(command_admin, []).append(qualified + selector)
                holders.append(prefix + ref + selector)
        printed = [shlex.join(['git', '--git-dir=' + str(admin), 'reflog', 'delete', '--rewrite', *selectors])
                   for admin, selectors in commands.items()]
        label = recovery('reflog entries ' + ', '.join(holders), losses(group, extra=after))
        return label, '\nrelease: '.join(printed)

    snapshot_logs = [(log, selected_entries(log, lambda oid: bool(snapshots & commits(oid)))) for log in logs]
    snapshot_logs = [(log, selected) for log, selected in snapshot_logs if selected]
    snapshot_release = log_release(snapshot_logs) if snapshot_logs else None
    log_releases = {}
    for log in logs:
        if any(log is chosen for chosen, _ in snapshot_logs):
            release = snapshot_release
        elif log['admin'] != code_git and log['ref'] != 'HEAD':
            selected = selected_entries(log, lambda oid: bool(objects(oid) - visible))
            release = log_release([(log, selected)]) if selected else None
        else:
            release = None
        if release:
            for node in log['nodes']: log_releases[node['id']] = release

    for node in nodes:
        label, oid, kind, admin, ref = (node[key] for key in ('label', 'oid', 'kind', 'admin', 'ref'))
        release = None
        if kind not in ('log', 'private-log') and not snapshots & commits(oid):
            if kind == 'private': private.append((label, oid, None, preserve(oid)))
            else: roots.append((label, oid, None))
            continue
        if kind in ('log', 'private-log'):
            if node['id'] in log_releases: label, release = log_releases[node['id']]
        elif kind == 'checkout':
            group = [other for other in nodes if other['admin'] == admin]
            live = [other for other in group if other['kind'] != 'log' and other['kind'] != 'private-log']
            lost = losses(group, candidates=live, remove_indexes=(admin,))
            files = []
            if snapshots & commits(oid) and os.path.isdir(registrations[admin]):
                path = registrations[admin]
                status = git('-C', path, 'status', '--porcelain', '--ignored', '--untracked-files=all',
                             '-z', cwd=code_git, env={'GIT_OPTIONAL_LOCKS': '0'})
                files.extend(repr(entry[3:]) for entry in status.split('\0') if entry)
                for entry in git('-C', path, 'ls-files', '-v', '-z', cwd=code_git).split('\0'):
                    if entry and (entry[0].islower() or entry[0].upper() == 'S') and os.path.lexists(Path(path) / entry[2:]):
                        flags = 'assume-unchanged' if entry[0].islower() else 'skip-worktree'
                        files.append(flags + ' ' + repr(entry[2:]))
            if lost:
                refs = ', '.join(other['label'] for other in live if other['kind'] == 'private' and objects(other['oid']) & lost)
                label += ': release would lose objects ' + ', '.join(sorted(lost)) + (' held by ' + refs if refs else '')
            elif not files:
                label = recovery(label, losses(group, remove_indexes=(admin,)))
                release = shlex.join(['git', '-C', str(code_git), 'worktree', 'remove', registrations[admin]])
            if files:
                label += ': release would lose checkout files ' + ', '.join(files)
                release = None
        else:
            group = [node, *[other for other in nodes if kind != 'bare' and other['kind'].endswith('log')
                             and other['admin'] == admin and other['ref'] == ref]]
            # Deleting a ref also invalidates symbolic HEAD/ref aliases of it;
            # those views are not independent surviving roots. Their reflogs
            # remain independent unless this command removes them too.
            if kind != 'bare':
                dependents = {ref}
                for other in nodes:
                    if other.get('target') in dependents and (other['admin'] == admin or kind == 'ref'):
                        if other not in group: group.append(other)
                        if other['ref']: dependents.add(other['ref'])
            lost = losses(group)
            if lost:
                label += ': release would lose objects ' + ', '.join(sorted(lost))
            elif kind == 'bare':
                release = shlex.join(['git', '-C', str(code_git), 'symbolic-ref', 'HEAD', 'refs/heads/<new-branch>'])
            else:
                release = shlex.join(['git', '--git-dir=' + str(admin), 'update-ref',
                                      *(['--no-deref'] if node.get('target') else []), '-d', ref])
        if kind in ('private', 'private-log'):
            private.append((label, oid, release, release if kind == 'private-log' and release else preserve(oid)))
        else:
            roots.append((label, oid, release))
    return roots, indexes, removable, private
