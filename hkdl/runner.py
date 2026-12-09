"""Own the preparation, execution, and finish of one wrapper Run.

Preparation owns allocation and snapshot cleanup through reference admission.
Signal handlers only record numbers for the current phase to act on; process
creation never unwinds through a handler. Execution owns the CMD handle and exit
status. Root admission protects name resolution through snapshot publication;
Variant locks span preparation through finish and are inherited by CMD. Once the
Run exists, finish isolates recording failures and never waits on HKDL's output
readers, so those failures cannot replace the status of CMD. Preparation opens
the control FIFO before start.json; execution consumes requests and signals its
live CMD handle. Finish publishes stop_requested before closing the FIFO. The
same preparation and finish serve detached supervisors; their session reports
CMD admission and checks parent lifetime, while execution owns direct log output.
Runner resolves selected output roots against CMD's cwd and passes them to
capture for both scans. Concurrent-Run warnings use FIFO readers, never PIDs;
detached admission reports carry these warnings back to the parent.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import ExitStack
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

from . import capture, control, gitstore, lifecycle
from .diagnostics import get_logger
from .errors import Conflict, HkdlError, InvalidInput, NotFound
from .io import format_bytes, notice
from .layout import RUN, Place, Root, RunRef, now, read_json, write_atomic, write_once
from .locks import Lock
from .records import deletion_path

logger = get_logger(__name__)

EXIT_BEFORE_COMMAND = 125
EXIT_NOT_EXECUTABLE = 126
EXIT_NOT_FOUND = 127
# Recognize short references too, so boundary resolution rejects them before CMD.
REFERENCE = re.compile(r"^@((?:[a-z0-9._-]+/){0,2}r[0-9]+):(.+)$")
OUTPUT_DRAIN_SECONDS = 2.0
UNIGNORED_LISTED = 3


def _find_output(root: Root, ref: RunRef, name: str) -> Tuple[Path, str]:
    """Locate a recorded output; a wrong model would look like a valid result."""
    directory = root.run_dir(ref)
    if not (directory / "start.json").is_file():
        raise NotFound(f"no Run: {root.display(ref)}")
    if deletion_path(root, ref).exists():
        raise Conflict(f"{root.display(ref)} is deleted; @ references are refused")
    if not (directory / "end.json").is_file():
        raise InvalidInput(f"{root.display(ref)} has not finished")
    files = read_json(directory / "end.json").get("outputs", {}).get("files", [])
    matches = [item for item in files if name in (item["path"], os.path.basename(item["path"]))]
    if not matches:
        raise NotFound(f"{root.display(ref)} has no output named {name}")
    if len(matches) > 1:
        listed = ", ".join(item["path"] for item in matches)
        raise InvalidInput(f"{name} matches several outputs of {root.display(ref)}: {listed}")
    if not matches[0].get("sha256"):
        raise InvalidInput(f"{root.display(ref)}:{name} has no recorded hash")
    output = matches[0]
    path = root.worktree(ref.experiment, ref.variant) / output["path"]
    if not os.path.lexists(path):
        label = f"{root.display(ref, deleted=True)}:{name}"
        if not os.path.isabs(output["path"]) and (
                root.require_experiment(ref.experiment).get("deleted_at")
                or root.require_variant(ref.experiment, ref.variant).get("deleted_at")):
            variant = root.display(RunRef(ref.experiment, ref.variant))
            raise Conflict(f"{label} is missing because Variant {variant} is deleted")
        raise Conflict(f"{label} is missing at {path}")
    if path.is_file() and capture.sha256(path) == output["sha256"]:
        return path, output["sha256"]
    raise Conflict(f"{root.display(ref, deleted=True)}:{name} no longer matches its recorded hash")


def _reference(argument: str) -> Tuple[str, Optional["re.Match[str]"]]:
    """Split `--opt=@run:file` into its prefix and the match of the reference."""
    prefix, value = "", argument
    if argument.startswith("-") and "=" in argument:
        prefix, value = argument.split("=", 1)
        prefix += "="
    return prefix, REFERENCE.match(value)


def _resolve_references(root: Root, command: Sequence[str], references: dict) -> Tuple[List[str], List[str], List[dict]]:
    """Return the argv to record, the argv to execute, and the Run-to-Run uses."""
    recorded, executed, uses = [], [], []
    for argument in command:
        prefix, match = _reference(argument)
        if match is None:
            recorded.append(argument)
            executed.append(argument)
            continue
        ref = references[match.group(1)]
        path, digest = _find_output(root, ref, match.group(2))
        recorded.append(argument)
        executed.append(f"{prefix}{path}")
        uses.append({"run": root.display(ref), "name": match.group(2), "sha256": digest})
    return recorded, executed, uses


def normalize_arguments(command: Sequence[str], references: dict) -> List[str]:
    """Use keys for fingerprint identity, so that a rename keeps repeats together."""
    normalized = []
    for argument in command:
        prefix, match = _reference(argument)
        if match is None:
            normalized.append(argument)
        else:
            ref = references[match.group(1)]
            normalized.append(f"{prefix}@{ref.full}:{match.group(2)}")
    return normalized


def _allocate(base: Path) -> str:
    """Claim the next Run name; `mkdir` is atomic, so a collision tries the next."""
    base.mkdir(exist_ok=True)
    while True:
        numbers = [int(p.name[1:]) for p in base.iterdir() if re.fullmatch(r"r[0-9]+", p.name)]
        name = f"r{max(numbers, default=0) + 1}"
        try:
            (base / name).mkdir()
        except FileExistsError:
            logger.warning("retry Run allocation name=%s", name)
            continue
        return name


def _remove_failed_start(root: Root, ref: RunRef) -> None:
    try:
        gitstore.git("update-ref", "-d", ref.git_ref, cwd=root.code_git)
    except Exception:
        logger.warning("failed-start ref cleanup failed run=%s", ref.full, exc_info=True)
    shutil.rmtree(root.run_dir(ref), ignore_errors=True)


class _Signals:
    """Keep handlers non-raising, including while Popen has not returned a handle."""

    def __init__(self) -> None:
        self.number: Optional[int] = None
        self.generation = 0
        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) != signal.SIG_IGN:
                signal.signal(number, self.record)

    def record(self, number, _frame) -> None:
        self.number = number
        self.generation += 1

    def check_preparation(self) -> None:
        if self.number is not None:
            raise InvalidInput(f"interrupted during preparation (signal {self.number})")


def _pump(source, sink, log, lock: threading.Lock, errors: List[str]) -> None:
    """Drain CMD even when a terminal or the optional log becomes unavailable."""
    try:
        while True:
            chunk = os.read(source.fileno(), 65536)
            if not chunk:
                return
            try:
                sink.write(chunk)
                sink.flush()
            except (OSError, ValueError):
                pass
            if log is not None:
                with lock:
                    if log.closed:
                        return
                    try:
                        log.write(chunk)
                    except (OSError, ValueError) as error:
                        errors.append(f"log: {error}")
                        log = None
    except Exception as error:
        errors.append(f"stream: {error}")


def _execute(argv: Sequence[str], cwd: Path, env: Dict[str, str], log_path: Path, errors: List[str], signals: _Signals, lock_fds: Sequence[int] = (), channel: Optional[control.Channel] = None, detached=None) -> Tuple[Optional[int], Optional[int]]:
    """Own CMD until reaped; only Popen failures translate to 126 or 127.

    SIGTERM and SIGHUP recorded during Popen are forwarded after the handle is
    assigned. Foreground Ctrl-C already reaches CMD's group; detached signals
    target CMD's separate group. Detached CMD holds the append log directly and
    reports admission before waiting. Foreground reader draining is bounded, and
    closing its unbuffered log never takes a lock held by an HKDL reader.
    """
    log = None
    try:
        log = open(log_path, "ab", buffering=0)
    except Exception as error:
        errors.append(f"log: {error}")
    try:
        if signals.number is not None:
            if detached is not None:
                detached.failed(128 + signals.number, f"interrupted before CMD (signal {signals.number})")
            return None, signals.number
        try:
            if detached is not None:
                process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                                           stdout=log if log is not None else subprocess.DEVNULL,
                                           stderr=log if log is not None else subprocess.DEVNULL,
                                           start_new_session=True, pass_fds=lock_fds)
            else:
                process = subprocess.Popen(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, pass_fds=lock_fds)
        except FileNotFoundError:
            logger.error("CMD not found argv=%r", argv, exc_info=True)
            if detached is not None:
                detached.failed(EXIT_NOT_FOUND, f"command not found: {shlex.join(argv[:1])}")
            notice(f"error: command not found: {shlex.join(argv[:1])}")
            return EXIT_NOT_FOUND, None
        except OSError as error:
            logger.error("CMD could not start argv=%r", argv, exc_info=True)
            if detached is not None:
                detached.failed(EXIT_NOT_EXECUTABLE, f"cannot execute the command: {error}")
            notice(f"error: cannot execute the command: {error}")
            return EXIT_NOT_EXECUTABLE, None

        logger.info("CMD start pid=%s argv=%r cwd=%s", process.pid, argv, cwd)
        if detached is not None:
            detached.started(env["HKDL_RUN_ID"], log_path)
        readers = []
        try:
            lock = threading.Lock()
            for source, sink in (() if detached is not None else ((process.stdout, sys.stdout.buffer), (process.stderr, sys.stderr.buffer))):
                reader = threading.Thread(target=_pump, args=(source, sink, log, lock, errors), daemon=True)
                reader.start()
                readers.append(reader)
        except Exception as error:
            errors.append(f"streams: {error}")
            # A reader could not start. Closing the read ends avoids filling an
            # undrained pipe while we retain and reap the CMD handle below.
            for stream in (process.stdout, process.stderr):
                try:
                    stream.close()
                except Exception as problem:
                    errors.append(f"stream close: {problem}")
        forwarded = 0
        channel_failed = False
        while True:
            if channel is not None and not channel_failed:
                try:
                    if channel.receive():
                        if detached is not None:
                            os.killpg(process.pid, signal.SIGTERM)
                        else:
                            process.send_signal(signal.SIGTERM)
                except OSError as error:
                    errors.append(f"control: {error}")
                    channel_failed = True
            generation = signals.generation
            number = signals.number
            if generation != forwarded and number in (signal.SIGTERM, signal.SIGHUP):
                try:
                    if detached is not None:
                        os.killpg(process.pid, number)
                    else:
                        process.send_signal(number)
                except OSError as error:
                    errors.append(f"signal: {error}")
            forwarded = generation
            try:
                code = process.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                continue
        deadline = time.monotonic() + OUTPUT_DRAIN_SECONDS
        for reader in readers:
            try:
                reader.join(max(0.0, deadline - time.monotonic()))
            except Exception as error:
                errors.append(f"stream drain: {error}")
        return (None, -code) if code < 0 else (code, None)
    finally:
        if log is not None:
            try:
                log.close()
            except Exception as error:
                errors.append(f"log close: {error}")


def _unignored(top: Path, paths: Sequence[str]) -> List[str]:
    listed = gitstore.git("ls-files", "--others", "--exclude-standard", "-z", cwd=top)
    return sorted(set(filter(None, listed.split("\0"))) & set(paths))


def _earlier_runs(root: Root, ref: RunRef) -> Iterator[RunRef]:
    """Find surviving Runs in reverse allocation order, excluding concurrent later starts."""
    runs = root.run_dir(ref).parent
    names = sorted((path.name for path in runs.iterdir() if RUN.fullmatch(path.name)),
                   key=lambda name: int(name[1:]), reverse=True)
    for name in names:
        if int(name[1:]) >= int(ref.run[1:]):
            continue
        candidate = RunRef(ref.experiment, ref.variant, name)
        if (runs / name / "start.json").is_file() and not deletion_path(root, candidate).exists():
            yield candidate


def _overwritten_outputs(root: Root, ref: RunRef, outputs: dict, warnings: List[str], errors: List[str]) -> None:
    rewritten = {item["path"]: item.get("sha256") for item in outputs["files"] if not item.get("created")}
    if not rewritten:
        return
    remaining = UNIGNORED_LISTED
    for earlier in _earlier_runs(root, ref):
        path = root.run_dir(earlier) / "end.json"
        try:
            if not path.is_file():
                continue
            previous = read_json(path).get("outputs", {}).get("files", [])
            recorded = {item["path"]: item["sha256"] for item in previous
                        if "sha256" in item and item["path"] in rewritten}
            for name, digest in list(recorded.items()):
                if rewritten.get(name) == digest:
                    del rewritten[name]
                    del recorded[name]
            changed = sorted(name for name, digest in recorded.items()
                             if name in rewritten and rewritten[name] != digest)[:remaining]
            if changed:
                warnings.append(f"warning: overwrote recorded output of {root.display(earlier)}: {', '.join(changed)}")
                for name in changed:
                    del rewritten[name]
                remaining -= len(changed)
            if not rewritten or not remaining:
                break
        except Exception as error:
            errors.append(f"overwritten outputs {path}: {error}")


def _finish(root: Root, ref: RunRef, directory: Path, top: Path, before: Optional[dict], patterns: Sequence[str], errors: List[str], warnings: List[str], scan_dirs: Sequence[Path]) -> Tuple[dict, List[dict]]:
    """Isolate output, result, summary, and hint failures from one another."""
    outputs: dict = {"count": 0, "bytes": 0, "files": []}
    sources: List[dict] = []
    changed: List[str] = []
    values: dict = {}
    if before is not None:
        try:
            changed = capture.changed_files(before, capture.scan_outputs(top, scan_dirs, errors))
        except Exception as error:
            errors.append(f"scan outputs: {error}")
        try:
            outputs = capture.describe_outputs(top, changed, errors)
            for item in outputs['files']:
                if item['path'] not in before:
                    item['created'] = True
        except Exception as error:
            errors.append(f"outputs: {error}")
    try:
        values, sources, problems = capture.collect_results(top, changed, patterns)
        errors.extend(problems)
    except Exception as error:
        errors.append(f"results: {error}")
    try:
        if values:
            path = directory / "summary.json"
            write_atomic(path, values)
    except Exception as error:
        errors.append(f"summary: {error}")
    try:
        new_local = [path for path in changed if path not in before and not os.path.isabs(path)]
        unignored = _unignored(top, new_local) if new_local else []
        if unignored:
            shown = ", ".join(unignored[:UNIGNORED_LISTED])
            warnings.append(f"warning: {len(unignored)} new files are not in .gitignore ({shown}); the next Run stores them as code")
    except Exception as error:
        errors.append(f"unignored outputs: {error}")
    try:
        _overwritten_outputs(root, ref, outputs, warnings, errors)
    except Exception as error:
        errors.append(f"overwritten outputs: {error}")
    return outputs, sources


def _concurrent_warnings(root: Root, ref: RunRef, top: Path, scan_dirs: Sequence[Path], warnings: List[str], errors: List[str]) -> None:
    """Observe reader liveness only; recorded PIDs never authorize this warning."""
    for other in sorted(root.run_dir(ref).parent.iterdir()):
        try:
            if other.name == ref.run or not (other / "start.json").is_file():
                continue
            descriptor = control.open_writer(other)
            if descriptor is None:
                continue
            os.close(descriptor)
            peer_dirs = read_json(other / "start.json").get("output_dirs", []) if scan_dirs else []
            label = root.display(RunRef(ref.experiment, ref.variant, other.name))
            if not peer_dirs:
                message = f"warning: {label} is running; this Run or that Run has no --output-dir, so outputs and metrics can mix"
            else:
                own_real = [Path(os.path.realpath(selected)) for selected in scan_dirs]
                normalized = [Path(os.path.realpath(top / value)) for value in peer_dirs]
                if not any(a == b or a in b.parents or b in a.parents for a in own_real for b in normalized):
                    continue
                message = f"warning: {label} is running with overlapping --output-dir; outputs and metrics can mix"
            warnings.append(message)
            logger.warning("%s", message)
        except Exception as error:
            errors.append(f"simultaneous Run check {other}: {error}")


def _command_signature(argv: Sequence[str]) -> Tuple[Tuple[str, ...], Dict[str, List[Optional[str]]]]:
    """Separate the command target from named options without assuming CMD's schema."""
    target: List[str] = list(argv[:1])
    options: Dict[str, List[Optional[str]]] = {}
    arguments = argv[1:]
    before_options = True
    tokens = iter(enumerate(arguments))
    for index, token in tokens:
        if token == "--":
            target.extend(["--", *arguments[index + 1:]])
            break
        if token == "-" or not token.startswith("-") or capture.NEGATIVE_NUMBER.fullmatch(token):
            if before_options:
                target.append(token)
            continue
        before_options = False
        name, equals, value = token.partition("=")
        if name in {"-c", "-m"}:
            if not equals:
                _, code = next(tokens, (index, ""))
                value = code
            target.extend([name, value])
            continue
        if not equals:
            following = arguments[index + 1:index + 2]
            value = None
            if following and (not following[0].startswith("-") or capture.NEGATIVE_NUMBER.fullmatch(following[0])):
                value = following[0]
        options.setdefault(name, []).append(value)
    return tuple(target), options


def _argument_notice(root: Root, earlier: RunRef, previous: dict, code: dict, cwd: str, inputs: Sequence[dict], fingerprint: str, argv: Sequence[str], ignored: Sequence[str]) -> Optional[str]:
    command = previous.get("command", {})
    if (previous.get("code", {}).get("tree") != code["tree"] or command.get("cwd") != cwd
            or previous.get("fingerprint") == fingerprint):
        return None
    previous_inputs = sorted([item["path"], item["sha256"]] for item in previous["inputs"] if "sha256" in item)
    if previous_inputs != sorted([item["path"], item["sha256"]] for item in inputs if "sha256" in item):
        return None
    references = {}
    for argument in command["argv"]:
        match = _reference(argument)[1]
        if match is not None and match.group(1) not in references:
            references[match.group(1)] = root.resolve(match.group(1), stored=True, expected=3)
    normalized = normalize_arguments(command["argv"], references)
    before_target, before = _command_signature(capture.without_ignored(normalized, command.get("ignore_args", ignored)))
    after_target, after = _command_signature(argv)
    if before_target != after_target:
        return None
    changed = sorted(name for name in before.keys() | after.keys() if before.get(name) != after.get(name))
    if changed:
        return (f"note: fingerprint differs from {root.display(earlier)} only in arguments ({', '.join(changed)}); "
                "add non-behavioral flags to fingerprint.ignore_args")
    return None


def _pre_command_warnings(
    root: Root, ref: RunRef, code: dict, tree_paths: set[str], top: Path,
    scan_dirs: Sequence[Path], launcher: Optional[str], references: Dict[str, RunRef],
    place: Place, inputs: Sequence[dict], print_id: str, identity_argv: Sequence[str],
    ignored: Sequence[str], run_warnings: List[str], errors: List[str],
) -> None:
    """Append diagnostics to the Run lists so a later failure preserves earlier findings."""
    if launcher is not None:
        run_warnings.append(f"warning: python environment was not recorded behind launcher {launcher}; "
                            "invoke the training environment's python binary directly after --")
    try:
        configs = [path for path in tree_paths if Path(path).name == "pyvenv.cfg"]
        if configs:
            venvs = {f"under {path.split('/', 1)[0]}" if "/" in path else "at the Variant root"
                     for path in _unignored(top, configs)}
            for location in sorted(venvs):
                run_warnings.append(f"warning: snapshot contains untracked virtualenv files {location}; add them to .gitignore")
    except Exception as error:
        errors.append(f"snapshot virtualenv check: {error}")
    previous = None
    try:
        earlier = next(_earlier_runs(root, ref), None)
        if earlier is not None:
            previous = read_json(root.run_dir(earlier) / "start.json")
    except Exception as error:
        errors.append(f"preceding Run check: {error}")
    if previous is not None:
        try:
            prev_stored = previous.get("code", {}).get("stored", 0)
            if prev_stored > 0 and code["stored"] >= max(200, 2 * prev_stored):
                run_warnings.append(f"warning: snapshot file count rose from {prev_stored} to {code['stored']}; "
                                    "add generated files to .gitignore")
        except Exception as error:
            errors.append(f"snapshot file count check: {error}")
        try:
            hint = _argument_notice(root, earlier, previous, code, place.relative, inputs, print_id, identity_argv, ignored)
            if hint:
                run_warnings.append(hint)
        except Exception as error:
            errors.append(f"fingerprint arguments check: {error}")
    for source in dict.fromkeys(references.values()):
        try:
            src_tree = read_json(root.run_dir(source) / "start.json")["code"]["tree"]
            if src_tree != code["tree"]:
                run_warnings.append(f"note: code tree differs from referenced {root.display(source)} ({src_tree[:7]} -> {code['tree'][:7]})")
        except Exception as error:
            errors.append(f"referenced code tree check {source.full}: {error}")
    # Each Run publishes start.json before it looks for peers, so of two Runs
    # that start together the later check sees the earlier one. The check
    # only warns; its failure is a recording problem.
    try:
        _concurrent_warnings(root, ref, top, scan_dirs, run_warnings, errors)
    except Exception as error:
        errors.append(f"simultaneous Run check: {error}")


# Flow: install recording-only handlers -> prepare (clean up on failure/signal)
#       -> open FIFO and check detached parent -> publish start.json
#       -> check pre-CMD guardrails -> execute and reap CMD -> finish and check outputs
#       -> publish end.json best-effort -> exit with CMD's status.
def run(root: Root, command: Sequence[str], kind: str, note: Optional[str], detached=None, output_dirs: Sequence[str] = ()) -> int:
    # ExitStack releases every admitted lock on preparation failure and retains
    # Variant locks through finish. CMD independently retains inherited copies.
    logger.info("Run admission argv=%r", command)
    with ExitStack() as held:
        return _run(root, command, kind, note, held, detached, output_dirs)


def _admission_experiments(root: Root, command: Sequence[str]):
    keys = {root.place().experiment}
    for argument in command:
        match = _reference(argument)[1]
        if match:
            keys.add(root.resolve(match.group(1), stored=True, expected=3).experiment)
    return keys


def _run(root: Root, command: Sequence[str], kind: str, note: Optional[str], held: ExitStack, detached=None, output_dirs: Sequence[str] = ()) -> int:
    started = time.monotonic()
    ref: Optional[RunRef] = None
    errors: List[str] = []
    run_warnings: List[str] = []
    channel: Optional[control.Channel] = None
    try:
        signals = _Signals()
        root_lock = held.enter_context(lifecycle.admission(root, lambda: _admission_experiments(root, command)))
        place = root.place()
        signals.check_preparation()
        if place.in_checkout:
            raise InvalidInput("a checkout is not a Variant; use hkdl variant create <experiment>/<name> --from <experiment>/<variant>/<run>")
        if place.variant is None:
            raise InvalidInput("run inside a Variant directory")
        experiment, variant = place.experiment, place.variant
        config = root.config()
        max_text = config["capture"]["max_text_mib"] << 20
        copy_max = config["capture"]["input_copy_max_kib"] << 10
        ignored, patterns = config["fingerprint"]["ignore_args"], config["results"]["files"]
        for setting in (ignored, patterns):
            if not isinstance(setting, list) or any(not isinstance(value, str) for value in setting):
                raise InvalidInput("ignore_args and results.files must be lists of strings")
        top = root.worktree(experiment, variant)
        cwd = top / place.relative
        scan_dirs = list(dict.fromkeys(Path(os.path.abspath(cwd / value)) for value in output_dirs))
        shown_dirs = [capture.display_path(str(selected), top) for selected in scan_dirs]
        signals.check_preparation()
        # Parse references before touching their records or output paths. The
        # root lock stabilizes these names until all snapshot refs are published.
        variants = {(experiment, variant)}
        references = {}
        for argument in command:
            match = _reference(argument)[1]
            if match:
                name = match.group(1)
                if name not in references:
                    references[name] = root.resolve(name, expected=3)
                source = references[name]
                variants.add((source.experiment, source.variant))
        variant_locks = []
        for source_experiment, source_variant in sorted(variants):
            root.require_variant(source_experiment, source_variant)
            variant_locks.append(held.enter_context(Lock(root.variant_dir(source_experiment, source_variant) / "lock")))
        recorded, executed, uses = _resolve_references(root, command, references)
        identity_argv = capture.without_ignored(normalize_arguments(recorded, references), ignored)
        signals.check_preparation()
        ref = RunRef(experiment, variant, _allocate(root.variant_dir(experiment, variant) / "runs"))
        directory = root.run_dir(ref)
        display_name = root.display(ref)
        signals.check_preparation()
        logger.info("Run snapshot run=%s", ref.full)
        code = gitstore.snapshot(top, root.code_git, max_text, ref.git_ref, f"hkdl run {display_name}")
        root_lock.close()
        signals.check_preparation()
        tree_paths = {path for _, _, path in gitstore.tree_entries(root.code_git, code["tree"])}
        signals.check_preparation()
        inputs = capture.capture_inputs(identity_argv, cwd, top, tree_paths, directory, copy_max, errors)
        signals.check_preparation()
        environment, problems, launcher = capture.capture_environment(executed, cwd)
        errors.extend(problems)
        signals.check_preparation()
        print_id = capture.fingerprint(code["tree"], place.relative, identity_argv, inputs)
        signals.check_preparation()
        # Without a baseline every file would look new, so a failed scan records
        # no outputs. A partial scan stays: both scans miss the same unreadable
        # directory, and its problem is recorded.
        before = None
        try:
            before = capture.scan_outputs(top, scan_dirs, errors)
        except Exception as error:
            errors.append(f"before scan: {error}")
        signals.check_preparation()
        env = {
            **os.environ,
            "HKDL_ROOT": str(root.path),
            "HKDL_RUN_ID": display_name,
            "HKDL_RUN_DIR": str(directory),
        }
        env.setdefault("PYTHONUNBUFFERED", "1")
        channel = control.Channel(directory)
        channel.create()
        signals.check_preparation()
        if detached is not None:
            detached.check_parent()
        write_once(directory / "start.json", {
            "id": ref.run, "experiment": root.require_experiment(experiment)["name"], "variant": root.require_variant(experiment, variant)["name"],
            "kind": kind, "note": note, "mode": "detached" if detached is not None else "wrapper", "started_at": now(),
            "host": socket.gethostname(), "pid": os.getpid(),
            "command": {"argv": recorded, "cwd": place.relative, "ignore_args": list(ignored)},
            "code": code, "inputs": inputs, "uses": uses, "env": environment,
            "fingerprint": print_id, "output_dirs": shown_dirs,
        })
        # Publish uses before checking again: delete either observes this use,
        # or this Run observes its marker and takes the preparation cleanup path.
        for source in references.values():
            if deletion_path(root, source).exists():
                raise Conflict(f"{root.display(source)} is deleted; @ references are refused")
        logger.info("Run start.json run=%s", ref.full)
    except Exception as error:
        logger.error("Run preparation failed", exc_info=True)
        if channel is not None:
            try:
                channel.close()
            except OSError as problem:
                logger.warning("control FIFO cleanup failed", exc_info=True)
                notice(f"error: cannot close control FIFO: {problem}")
        if ref is not None:
            _remove_failed_start(root, ref)
        notice(f"error: {error}")
        if detached is not None:
            detached.failed(EXIT_BEFORE_COMMAND, str(error))
        return EXIT_BEFORE_COMMAND

    exit_code, stopped_by = EXIT_BEFORE_COMMAND, None
    try:
        notice(f"{display_name}  {kind}  fp {print_id[:7]}")
        skipped = code["skipped"]
        detail = f", skipped {skipped['count']} ({format_bytes(skipped['bytes'])})" if skipped["count"] else ""
        notice(f"code saved: {code['stored']} files{detail}")
        _pre_command_warnings(
            root, ref, code, tree_paths, top, scan_dirs, launcher, references,
            place, inputs, print_id, identity_argv, ignored, run_warnings, errors,
        )
        for warning in run_warnings:
            notice(warning)
            if detached is not None:
                detached.warnings.append(warning)
        exit_code, stopped_by = _execute(executed, cwd, env, directory / "output.log", errors, signals, tuple(lock.fd for lock in variant_locks), channel, detached)
    except Exception as error:
        logger.error("Run execution failed", exc_info=True)
        errors.append(f"execution: {error}")
        if detached is not None:
            detached.failed(EXIT_BEFORE_COMMAND, str(error))
    finally:
        pre_cmd_warnings = len(run_warnings)
        outputs, sources = _finish(root, ref, directory, top, before, patterns, errors, run_warnings, scan_dirs)
        try:
            channel.receive()
        except OSError as error:
            errors.append(f"control: {error}")
        status = "interrupted" if stopped_by else ("succeeded" if exit_code == 0 else "failed")
        try:
            if status == "succeeded" and outputs["count"] > 0 and not sources and patterns:
                run_warnings.append("note: Run succeeded with outputs but no result file matched results.files")
        except Exception as error:
            errors.append(f"matched result check: {error}")
        for warning in run_warnings[pre_cmd_warnings:]:
            notice(warning)
        try:
            write_once(directory / "end.json", {
                "ended_at": now(), "exit_code": exit_code, "signal": stopped_by,
                "status": status, "stop_requested": channel.stop_requested,
                "outputs": outputs, "results": sources,
                "recording_errors": errors, "warnings": run_warnings,
            })
            logger.info("Run end.json run=%s status=%s exit_code=%s signal=%s", ref.full, status, exit_code, stopped_by)
        except Exception as error:
            logger.warning("end.json publication failed", exc_info=True)
            notice(f"error: cannot write end.json: {error}")
        finally:
            try:
                channel.close()
            except OSError as error:
                logger.warning("control FIFO cleanup failed", exc_info=True)
                notice(f"error: cannot remove control FIFO: {error}")

    _print_completion(display_name, status, started, outputs, sources, errors)
    return 128 + stopped_by if stopped_by else exit_code


def _print_completion(
    display_name: str, status: str, started: float, outputs: dict,
    sources: Sequence[dict], errors: Sequence[str],
) -> None:
    """Report the CMD outcome after the end record and FIFO cleanup attempts."""
    notice(f"{display_name} {status} in {_duration(time.monotonic() - started)}")
    if outputs["count"]:
        notice(f"outputs: {outputs['count']} files, {format_bytes(outputs['bytes'])}")
    for source in sources:
        notice(f"metrics: {source['keys']} values from {source['path']}")
    for problem in errors:
        logger.warning("recording problem: %s", problem)
        notice(f"recording problem: {problem}")


def _duration(seconds: float) -> str:
    whole = int(seconds)
    if whole < 60:
        return f"{whole}s"
    minutes, whole = divmod(whole, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m{whole:02d}s"
