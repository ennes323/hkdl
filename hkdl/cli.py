"""Command syntax and the boundary from failures to exit codes.

The parser owns syntax and each module owns its command. This boundary resolves
public names to keys and holds declaration/checkout admission through publication.
Runner owns Run admission and resolves cwd and references under its root lock.
`hkdl run` splits its arguments at the first `--` here, so nothing in CMD reaches
argparse. Run logs and stop dispatch to the FIFO protocol, which never signals a
stored PID. The hidden launcher entry routes to the supervisor; public detach
syntax only starts the reporting parent, while the supervisor admits and owns the
Run.
"""

from __future__ import annotations

import argparse
import math
import os
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import List, Optional, Sequence

from . import diagnostics, __version__, control, declare, lifecycle, report, runner, supervisor, run_delete
from .diagnostics import get_logger
from .errors import HkdlError, InvalidInput, Conflict, NotFound
from .layout import Root, RunRef, validate_name


logger = get_logger(__name__)


def _examples(*commands: str) -> str:
    return "examples:\n" + "\n".join(f"  {command}" for command in commands)


def _add_format(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("-o", "--output", choices=("text", "json"), default="text", help="Output format")


def _timeout(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError("timeout must be a finite, nonnegative number")
    return value


def build_parser() -> argparse.ArgumentParser:
    formatter = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        prog="hkdl", formatter_class=formatter,
        description="Record research lineage and run evidence. Use full names: EXPERIMENT, EXPERIMENT/VARIANT, or EXPERIMENT/VARIANT/r<N>.",
        epilog=_examples("hkdl experiment create det", "hkdl variant create det/base --source ~/yolov5", "hkdl status det -o json"),
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    nouns = parser.add_subparsers(title="commands", dest="noun", required=True)
    purge_description = ("Purge stops with exit 5 for blocking holders such as Runs, refs, reflogs, or checkouts. "
                         "It names the blocker and prints a release command when safe. Retry after resolving the blocker. "
                         "If interrupted, repeat the same purge. Names become available after the records move to trash.")

    experiment = nouns.add_parser(
        "experiment", aliases=["exp"], help="Declare research questions", formatter_class=formatter,
        epilog=_examples('hkdl experiment create det --note "improve recall"', "hkdl experiment rename det recall"),
    )
    experiment_verbs = experiment.add_subparsers(dest="verb", required=True)
    experiment_create = experiment_verbs.add_parser(
        "create",
        help="Declare a research question",
        epilog=_examples('hkdl experiment create small-object-recall --note "improve recall"'),
        formatter_class=formatter,
    )
    experiment_create.add_argument("experiment", metavar="EXPERIMENT")
    experiment_create.add_argument("--note")

    experiment_rename = experiment_verbs.add_parser("rename", help="Rename an Experiment")
    experiment_rename.add_argument("target", metavar="EXPERIMENT")
    experiment_rename.add_argument("destination", metavar="NEW")

    experiment_delete = experiment_verbs.add_parser("delete", help="Remove working space; retain records")
    experiment_delete.add_argument("target", metavar="EXPERIMENT")
    experiment_delete.add_argument("--yes", action="store_true", help="Skip confirmation")

    experiment_purge = experiment_verbs.add_parser(
        "purge", help="Remove a deleted Experiment's records and exclusive objects",
        description=purge_description, epilog=_examples("hkdl experiment purge det --yes"), formatter_class=formatter,
    )
    experiment_purge.add_argument("target", metavar="EXPERIMENT")
    experiment_purge.add_argument("--yes", action="store_true", help="Skip confirmation")

    variant = nouns.add_parser(
        "variant", help="Declare attempts", formatter_class=formatter,
        epilog=_examples("hkdl variant create det/base --source ~/yolov5", "hkdl variant create det/retry --from det/base/r1"),
    )
    variant_verbs = variant.add_subparsers(dest="verb", required=True)
    variant_create = variant_verbs.add_parser(
        "create",
        help="Declare an attempt and create its directory",
        epilog=_examples(
            "hkdl variant create det/baseline --source ~/yolov5",
            'hkdl variant create det/anchor-small --from det/baseline --note "smaller anchors"',
            "hkdl variant create det/retry --from det/baseline/r3",
        ),
        formatter_class=formatter,
    )
    variant_create.add_argument("target", metavar="EXPERIMENT/VARIANT")
    origin = variant_create.add_mutually_exclusive_group()
    origin.add_argument("--source", help="Git URL or local git repository")
    origin.add_argument("--from", dest="origin", metavar="EXPERIMENT/VARIANT[/r<N>]")
    variant_create.add_argument("--ref", help="Ref to fetch from --source")
    variant_create.add_argument("--note")

    variant_rename = variant_verbs.add_parser("rename", help="Rename a Variant")
    variant_rename.add_argument("target", metavar="EXPERIMENT/VARIANT")
    variant_rename.add_argument("destination", metavar="EXPERIMENT/NEW")

    variant_delete = variant_verbs.add_parser("delete", help="Remove working space; retain records")
    variant_delete.add_argument("target", metavar="EXPERIMENT/VARIANT")
    variant_delete.add_argument("--recursive", action="store_true", help="Include descendants in this Experiment")
    variant_delete.add_argument("--yes", action="store_true", help="Skip confirmation")

    variant_purge = variant_verbs.add_parser(
        "purge", help="Remove a deleted Variant's records and exclusive objects",
        description=purge_description, epilog=_examples("hkdl variant purge det/base --recursive --yes"), formatter_class=formatter,
    )
    variant_purge.add_argument("target", metavar="EXPERIMENT/VARIANT")
    variant_purge.add_argument("--recursive", action="store_true", help="Include deleted descendants in this Experiment")
    variant_purge.add_argument("--yes", action="store_true", help="Skip confirmation")

    for name, field, example in (("note", "note", 'det "narrow the dataset"'),
                                 ("conclude", "conclusion", 'det/base "recall improved"')):
        annotation = nouns.add_parser(
            name, help=f"Replace or clear the {field} of an Experiment or Variant", formatter_class=formatter,
            epilog=_examples(f"hkdl {name} {example}", f'hkdl {name} det/base ""'),
        )
        annotation.add_argument("target", metavar="EXPERIMENT[/VARIANT]")
        annotation.add_argument("text", metavar="TEXT")

    run = nouns.add_parser(
        "run",
        help="Run a command in the current Variant and record it",
        usage="hkdl run [--detach] [--output-dir DIR] [--kind LABEL] [--note TEXT] -- CMD... | hkdl run {logs,stop,delete} RUN ...",
        epilog=_examples(
            "hkdl run -- python train.py --seed 0",
            "hkdl run --kind eval -- python val.py --weights @det/baseline/r1:best.pt",
        ),
        formatter_class=formatter,
    )
    run.add_argument("--detach", action="store_true", help="Print the full Run name and log path after detached CMD starts")
    run.add_argument("--output-dir", action="append", default=[], metavar="DIR", help="Scan outputs only in DIR (repeatable; relative to CMD cwd)")
    run.add_argument("--kind", default="train", help="Free-form label (default: train)")
    run.add_argument("--note", help="Reason for this Run")
    run_verbs = run.add_subparsers(dest="run_verb")
    run_logs = run_verbs.add_parser("logs", help="Print captured output")
    run_logs.add_argument("run", metavar="EXPERIMENT/VARIANT/r<N>")
    run_logs.add_argument("--follow", action="store_true")
    run_stop = run_verbs.add_parser("stop", help="Request CMD to stop")
    run_stop.add_argument("run", metavar="EXPERIMENT/VARIANT/r<N>")
    run_stop.add_argument("--timeout", type=_timeout, default=30, metavar="SECONDS")

    run_delete_parser = run_verbs.add_parser("delete", help="Remove exclusive unchanged outputs; retain records")
    run_delete_parser.add_argument("run", metavar="EXPERIMENT/VARIANT/r<N>")
    run_delete_parser.add_argument("--yes", action="store_true", help="Skip confirmation")

    status = nouns.add_parser(
        "status",
        help="Show all Experiments, or one target by its full name",
        epilog=_examples("hkdl status", "hkdl status det/baseline", "hkdl status det/baseline/r1 -o json"),
        formatter_class=formatter,
    )
    status.add_argument("target", nargs="?", metavar="EXPERIMENT[/VARIANT[/r<N>]]")
    status.add_argument("--all", action="store_true", help="Include deleted objects")
    _add_format(status)

    checkout = nouns.add_parser(
        "checkout",
        help="Restore the code of a Run",
        epilog=_examples("hkdl checkout det/baseline/r1"),
        formatter_class=formatter,
    )
    checkout.add_argument("run", metavar="EXPERIMENT/VARIANT/r<N>")
    checkout.add_argument("directory", nargs="?", metavar="DIR")
    return parser


def _other_root(own: Path) -> Optional[Path]:
    """Find a different research root that holds the current directory."""
    current = Path(os.path.realpath(os.getcwd()))
    for candidate in (current, *current.parents):
        if (candidate / ".hkdl" / "install.json").is_file():
            return None if candidate == own else candidate
    return None


def _write_experiments(root: Root, args: argparse.Namespace):
    """Find affected keys before recovery; dispatch repeats public resolution."""
    if args.noun in ("experiment", "exp") and args.verb == "delete":
        return {root.resolve(args.target, stored=True).experiment}
    if args.noun == "variant" and args.verb == "delete":
        return {root.resolve(args.target, stored=True).experiment}
    if args.noun in ("experiment", "exp"):
        return {key for key in root.experiments() if args.experiment in {
            key, root.require_experiment(key)["name"], root.require_experiment(key).get("pending_rename")}}
    if args.noun == "checkout":
        return {root.resolve(args.run, stored=True, expected=3).experiment}
    if len(args.target.split("/")) != 2:
        raise InvalidInput("use <experiment>/<variant>")
    found = {root.resolve(args.target.split("/")[0], stored=True).experiment}
    if args.origin:
        if len(args.origin.split("/")) not in (2, 3):
            raise InvalidInput("use <experiment>/<variant> or <experiment>/<variant>/r<N>")
        found.add(root.resolve(args.origin, stored=True).experiment)
    return found


def _create_leftover(root: Root, args: argparse.Namespace):
    if args.noun != "variant" or args.verb != "create":
        return None
    parts = args.target.split("/")
    if len(parts) != 2:
        raise InvalidInput("use <experiment>/<variant>")
    validate_name("Variant", parts[1])
    experiment = root.resolve(parts[0]).experiment
    return lifecycle.create_leftover(root, RunRef(experiment, parts[1]))


def _dispatch(root: Root, args: argparse.Namespace, command: Sequence[str]) -> int:
    if args.noun in ("note", "conclude"):
        lifecycle.annotate(root, args.target, "note" if args.noun == "note" else "conclusion", args.text)
        return 0
    if args.noun == "variant" and args.verb == "create" and args.ref is not None and not args.source:
        raise InvalidInput("--ref requires --source")
    if args.noun in ("experiment", "exp", "variant") and args.verb == "rename":
        lifecycle.rename(root, args.target, args.destination, experiment=args.noun != "variant")
        return 0
    if args.noun in ("experiment", "exp", "variant") and args.verb == "purge":
        import time
        from .locks import Lock
        started = time.time()
        expected = 2 if args.noun == 'variant' else 1
        if len(args.target.split('/')) != expected:
            raise InvalidInput('use <experiment>/<variant>' if expected == 2 else 'use <experiment>')
        # Purge bypasses writer recovery: a stop must leave pending intents intact.
        with Lock(root.hkdl / 'lock', exclusive=True) as root_lock:
            if lifecycle.purge_trash(root, args.target):
                print(f'Finished purge cleanup for {args.target}')
                return 0
            ref = root.resolve(args.target)
            if not args.yes and not sys.stdin.isatty():
                raise InvalidInput('purge needs a terminal on stdin or --yes')
            lifecycle.purge(root, ref, args.yes, started, root_fd=root_lock.fd, recursive=getattr(args, 'recursive', False))
        return 0
    if args.noun == "run" and args.run_verb == "delete":
        return run_delete.delete(root, args.run, args.yes)
    deleting = args.noun in ("experiment", "exp", "variant") and args.verb == "delete"
    if deleting and not args.yes and not sys.stdin.isatty():
        raise InvalidInput("delete needs a terminal on stdin or --yes")
    # Admission stabilizes names through publication and upgrades recovery first.
    writing = args.noun in ("experiment", "exp", "variant", "checkout")
    with lifecycle.admission(root, lambda: _write_experiments(root, args),
                             exclusive=deleting and args.noun != "variant",
                             leftovers=lambda: _create_leftover(root, args)) if writing else nullcontext():
        if deleting:
            expected = 2 if args.noun == "variant" else 1
            if len(args.target.split("/")) != expected:
                raise InvalidInput("use <experiment>/<variant>" if expected == 2 else "use <experiment>")
            ref = root.resolve(args.target)
            lifecycle.delete(root, ref, getattr(args, "recursive", False), args.yes)
            return 0
        if args.noun == "variant":
            parts = args.target.split("/")
            if len(parts) != 2:
                raise InvalidInput("use <experiment>/<variant>")
            experiment = root.resolve(parts[0]).experiment
            validate_name("Variant", parts[1])
            args.target = RunRef(experiment, parts[1])
            if args.origin:
                if len(args.origin.split("/")) not in (2, 3):
                    raise InvalidInput("use <experiment>/<variant> or <experiment>/<variant>/r<N>")
                args.origin = root.resolve(args.origin)
                if args.origin.run is None and root.require_variant(args.origin.experiment, args.origin.variant).get("deleted_at"):
                    raise Conflict("a deleted Variant has no working state; use one of its Runs")
        elif args.noun == "status" and args.target:
            args.target = root.resolve(args.target)
        elif args.noun == "checkout" or (args.noun == "run" and args.run_verb):
            args.run = root.resolve(args.run, expected=3)
        return _dispatch_keys(root, args, command)


def _dispatch_keys(root: Root, args: argparse.Namespace, command: Sequence[str]) -> int:
    if args.noun == "run":
        if args.run_verb == "logs":
            return control.logs(root, args.run, args.follow)
        if args.run_verb == "stop":
            return control.stop(root, args.run, args.timeout)
        if args.detach:
            return supervisor.launch(root, command, args.kind, args.note, args.output_dir)
        return runner.run(root, command, args.kind, args.note, output_dirs=args.output_dir)
    if args.noun in ("experiment", "exp"):
        declare.create_experiment(root, args.experiment, args.note)
    elif args.noun == "variant":
        declare.create_variant(root, args.target, args.source, args.ref, args.origin, args.note)
    elif args.noun == "status":
        report.status(root, args.target, args.output == "json", args.all)
    elif args.noun == "checkout":
        report.checkout(root, args.run, args.directory)
    return 0


def _main(root_path: Path, arguments: List[str]) -> int:
    parser = build_parser()
    command: List[str] = []
    if arguments[:1] == ["run"] and "--" in arguments:
        split = arguments.index("--")
        arguments, command = arguments[:split], arguments[split + 1:]
        if not command:
            parser.error("hkdl run needs a command after --")
    args = parser.parse_args(arguments)
    if args.noun == "run" and args.run_verb and command:
        parser.error("CMD follows hkdl run --; logs and stop do not accept CMD")
    if args.noun == "run" and not args.run_verb and not command:
        parser.error("hkdl run needs a command after --, for example: hkdl run -- python train.py")
    root = Root(Path(os.path.realpath(root_path)))
    other = _other_root(root.path)
    if other is not None:
        _error(f"this directory belongs to the research root {other}")
        return 5
    return _dispatch(root, args, command)


def _null_descriptor(number: int) -> None:
    """Reserve a standard descriptor so later opens cannot accidentally take it."""
    descriptor = os.open(os.devnull, os.O_RDONLY if number == 0 else os.O_WRONLY)
    try:
        if descriptor != number:
            os.dup2(descriptor, number)
        os.set_inheritable(number, True)
    finally:
        if descriptor != number:
            os.close(descriptor)


def _standard_streams() -> None:
    """Normalize closed streams and encode diagnostic surrogates at the boundary."""
    for number, name in enumerate(("stdin", "stdout", "stderr")):
        stream = getattr(sys, name)
        try:
            os.fstat(number)
            valid = stream is not None and not stream.closed
        except (OSError, ValueError):
            valid = False
        if not valid:
            _null_descriptor(number)
            if stream is None or stream.closed:
                stream = os.fdopen(number, "r" if number == 0 else "w", encoding="utf-8", closefd=False)
                setattr(sys, name, stream)
        if number:
            try:
                stream.reconfigure(errors="backslashreplace")
            except (OSError, ValueError):
                _null_descriptor(number)
                stream.reconfigure(errors="backslashreplace")


def _error(message: str) -> None:
    try:
        print(f"error: {message}", file=sys.stderr)
    except (OSError, ValueError):
        pass


def main(root_path: Path, argv: Optional[List[str]] = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    exit_code, failure = 0, None
    try:
        _standard_streams()
        diagnostics.configure(root_path)
        logger.info("command argv=%r", arguments)
        if arguments[:1] == [supervisor.ENTRY]:
            exit_code = supervisor.serve(Root(Path(os.path.realpath(root_path))), arguments[1:])
            return exit_code
        exit_code = _main(root_path, arguments)
        return exit_code
    except BrokenPipeError:
        return 0
    except HkdlError as error:
        exit_code, failure = error.exit_code, sys.exc_info()
        _error(str(error))
        return error.exit_code
    except (OSError, ValueError, KeyError) as error:
        exit_code = runner.EXIT_BEFORE_COMMAND if arguments[:1] == ["run"] and "--" in arguments else 6
        failure = sys.exc_info()
        _error(str(error))
        return runner.EXIT_BEFORE_COMMAND if arguments[:1] == ["run"] and "--" in arguments else 6
    except KeyboardInterrupt:
        exit_code, failure = 130, sys.exc_info()
        _error("interrupted")
        return 130
    except SystemExit as error:
        exit_code, failure = error.code, sys.exc_info()
        raise
    finally:
        diagnostics.command_finished(logger, exit_code, failure)
        # This also runs after argparse's SystemExit. Replacing a failed output
        # descriptor prevents Python's shutdown flush from changing the code to 120.
        for number, stream in ((1, sys.stdout), (2, sys.stderr)):
            if stream is not None:
                try:
                    stream.flush()
                except (OSError, ValueError):
                    _null_descriptor(number)
