"""What a Run records around its command: inputs, environment, outputs, results.

Runner resolves the output scope against CMD's cwd. scan_outputs merges those
roots using Variant-relative or external absolute paths; description and result
collection consume that same path map without widening the selected scope.
"""

from __future__ import annotations

import csv
import fnmatch
import hashlib
import io
import json
import math
import os
import platform
import re
import shutil
import stat
import subprocess
from pathlib import Path
from typing import BinaryIO, Dict, List, Optional, Sequence, Tuple

OUTPUTS_LISTED = 1000
SKIPPED_DIRECTORIES = {".git", "__pycache__"}
MULTI_ENV_LAUNCHERS = {"conda", "mamba", "micromamba", "poetry", "pipenv", "pdm", "hatch", "uv", "pipx", "tox", "nox"}
NEGATIVE_NUMBER = re.compile(r"-(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
PYTHON_PROBE = (
    "import importlib.metadata as m, json, platform\n"
    "packages = {d.metadata['Name']: d.version for d in m.distributions() if d.metadata['Name']}\n"
    "print(json.dumps({'version': platform.python_version(), 'packages': packages}))\n"
)


def _open_regular(path: Path, nofollow: bool = False) -> Tuple[Optional[BinaryIO], os.stat_result]:
    """Open a path and return a stream only when fstat reports a regular file."""
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    if nofollow:
        flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
    except BaseException:
        os.close(descriptor)
        raise
    if not stat.S_ISREG(info.st_mode):
        os.close(descriptor)
        return None, info
    try:
        return os.fdopen(descriptor, "rb"), info
    except BaseException:
        os.close(descriptor)
        raise


def _hash_stream(stream: BinaryIO, size: int) -> str:
    digest = hashlib.sha256()
    remaining = max(0, size)
    while remaining:
        chunk = stream.read(min(1 << 20, remaining))
        if not chunk:
            break
        digest.update(chunk)
        remaining -= len(chunk)
    return digest.hexdigest()


def sha256(path: Path) -> str:
    stream, info = _open_regular(path)
    if stream is None:
        raise ValueError(f"not a regular file: {path}")
    with stream:
        return _hash_stream(stream, info.st_size)


def fingerprint(tree: str, cwd: str, argv: Sequence[str], inputs: Sequence[dict]) -> str:
    hashed = sorted([item["path"], item["sha256"]] for item in inputs if "sha256" in item)
    document = {"tree": tree, "cwd": cwd, "argv": list(argv), "inputs": hashed}
    return hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def without_ignored(argv: Sequence[str], ignored: Sequence[str]) -> List[str]:
    """Drop ignored flags and their values, preserving adjacent options."""
    kept, skip = list(argv[:1]), False
    for argument in argv[1:]:
        if skip and (not argument.startswith("-") or NEGATIVE_NUMBER.fullmatch(argument)):
            skip = False
            continue
        skip = argument in ignored
        if not skip and argument.split("=", 1)[0] not in ignored:
            kept.append(argument)
    return kept


def display_path(path: str, variant_dir: Path) -> str:
    try:
        return Path(path).relative_to(variant_dir).as_posix()
    except ValueError:
        return path


def _copy_name(directory: Path, name: str) -> Path:
    target, number = directory / name, 1
    while target.exists():
        number += 1
        target = directory / f"{number}-{name}"
    return target


def capture_inputs(
    argv: Sequence[str],
    cwd: Path,
    variant_dir: Path,
    tree_paths: set,
    run_dir: Path,
    copy_max_bytes: int,
    errors: Optional[List[str]] = None,
) -> List[dict]:
    """Record files named by arguments that the code snapshot does not cover."""
    inputs, seen = [], set()
    for argument in argv[1:]:
        value = argument.split("=", 1)[1] if argument.startswith("-") and "=" in argument else argument
        candidate = os.path.join(cwd, value)
        if not value or not os.path.lexists(candidate):
            continue
        real = os.path.realpath(candidate)
        shown = display_path(real, variant_dir)
        if shown in seen or shown in tree_paths:
            continue
        seen.add(shown)
        try:
            stream, info = _open_regular(Path(real))
        except OSError as error:
            if errors is not None:
                errors.append(f"input copy {shown}: {error}")
            inputs.append({"path": shown})
            continue
        if stream is None:
            inputs.append({"path": shown})
            continue
        with stream:
            if info.st_size > copy_max_bytes:
                inputs.append({"path": shown, "size": info.st_size, "mtime": info.st_mtime})
                continue
            directory = run_dir / "inputs"
            copy = None
            try:
                directory.mkdir(exist_ok=True)
                copy = _copy_name(directory, os.path.basename(real))
                digest = hashlib.sha256()
                remaining = info.st_size
                with open(copy, "wb") as output:
                    while remaining:
                        chunk = stream.read(min(1 << 20, remaining))
                        if not chunk:
                            break
                        output.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
            except OSError as error:
                if errors is not None:
                    errors.append(f"input copy {shown}: {error}")
                if copy is not None:
                    try:
                        copy.unlink()
                    except OSError:
                        pass
                inputs.append({"path": shown})
                continue
            inputs.append({
                "path": shown,
                "size": info.st_size,
                "sha256": digest.hexdigest(),
                "copy": copy.relative_to(run_dir).as_posix(),
            })
    return inputs


def _interpreter(argv: Sequence[str], cwd: Path) -> Tuple[Optional[str], Optional[str]]:
    """Identify a direct or shebang Python, or the launcher that hides it."""
    program = str(cwd / argv[0]) if os.path.dirname(argv[0]) else shutil.which(argv[0]) or str(cwd / argv[0])
    for launcher in (os.path.basename(argv[0]), os.path.basename(program)):
        if launcher in MULTI_ENV_LAUNCHERS:
            return None, launcher
    if not os.path.isfile(program):
        return None, None
    if re.match(r"python[0-9.]*$", os.path.basename(program)):
        return program, None
    try:
        with open(program, "rb") as stream:
            first = stream.readline(256).decode("utf-8", "replace")
    except OSError:
        return None, None
    words = first[2:].split() if first.startswith("#!") else []
    if words and os.path.basename(words[0]) == "env":
        command = 1
        search_path = os.environ.get("PATH")
        while command < len(words):
            token = words[command]
            if token in {"-u", "-C"}:
                command += 2
            elif token == "-P":
                if command + 1 < len(words):
                    search_path = words[command + 1]
                command += 2
            elif (token in {"-S", "--split-string", "-i", "--ignore-environment", "-0", "--null", "-v", "--debug"}
                  or (token.startswith("-") and not token.startswith("--") and len(token) > 1
                      and set(token[1:]) <= {"S", "i", "v", "0"})
                  or "=" in token):
                command += 1
            else:
                break
        words = words[command:]
        if words and "python" in os.path.basename(words[0]):
            return shutil.which(words[0], path=search_path), None
        return None, None
    if words and "python" in os.path.basename(words[0]):
        return shutil.which(words[0]), None
    return None, None


def _python(executable: str, errors: List[str]) -> Optional[dict]:
    # Run outside the Variant: a local json.py must not shadow the probe's imports.
    done = subprocess.run(
        [executable, "-c", PYTHON_PROBE], cwd="/", capture_output=True, text=True, timeout=60
    )
    if done.returncode != 0:
        errors.append(f"python environment: probe exited with {done.returncode}")
        return None
    return {"executable": executable, **json.loads(done.stdout)}


def _accelerators(errors: List[str]) -> List[dict]:
    if shutil.which("nvidia-smi") is None:
        return []
    done = subprocess.run(
        ["nvidia-smi", "--query-gpu=name,driver_version", "--format=csv,noheader"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if done.returncode != 0:
        errors.append(f"accelerators: nvidia-smi exited with {done.returncode}")
        return []
    rows = [line.rsplit(",", 1) for line in done.stdout.splitlines() if "," in line]
    return [{"name": name.strip(), "driver": driver.strip()} for name, driver in rows]


def capture_environment(argv: Sequence[str], cwd: Path) -> Tuple[dict, List[str], Optional[str]]:
    errors: List[str] = []
    python = accelerators = None
    launcher = None
    try:
        executable, launcher = _interpreter(argv, cwd)
        if executable is not None:
            python = _python(executable, errors)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        errors.append(f"python environment: {error}")
    try:
        accelerators = _accelerators(errors)
    except (OSError, subprocess.SubprocessError) as error:
        errors.append(f"accelerators: {error}")
    return {
        "python": python,
        "accelerators": accelerators,
        "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
        "platform": platform.platform(),
    }, errors, launcher


def scan(top: Path, errors: List[str]) -> Dict[str, Tuple[int, int]]:
    """List files with their modification time and size."""
    found = {}

    def onerror(error: OSError) -> None:
        if isinstance(error, FileNotFoundError):
            return
        errors.append(f"scan {error.filename or top}: {error}")

    for base, directories, files in os.walk(top, onerror=onerror):
        directories[:] = [name for name in directories if name not in SKIPPED_DIRECTORIES]
        # os.walk lists a symlink to a directory with the directories and does
        # not descend into it; it is still one output path.
        links = [name for name in directories if os.path.islink(os.path.join(base, name))]
        for name in files + links:
            if name == ".git":
                continue
            path = os.path.join(base, name)
            try:
                info = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(f"scan {path}: {error}")
                continue
            found[os.path.relpath(path, top)] = (info.st_mtime_ns, info.st_size)
    return found


def _link_on_path(top: Path, directory: Path) -> Optional[Path]:
    """Return the first symlink from the Variant directory down to `directory`.

    Outside the Variant only `directory` itself is checked: the user named that
    absolute path, including any links above it such as /tmp on macOS.
    """
    try:
        parts = directory.relative_to(top).parts
    except ValueError:
        return directory if directory.is_symlink() else None
    current = top
    for part in parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def scan_outputs(top: Path, directories: Sequence[Path], errors: List[str]) -> Dict[str, Tuple[int, int]]:
    """Scan selected roots once per path; an empty selection scans the Variant."""
    if not directories:
        return scan(top, errors)
    found = {}
    for directory in directories:
        # os.walk would follow a symlink supplied as its root, and a path below a
        # link in the Variant would label outside files as Variant files. Record
        # that link itself, as the ordinary scanner does for links it meets.
        link = _link_on_path(top, directory)
        if link is not None:
            try:
                info = link.lstat()
            except FileNotFoundError:
                continue
            except OSError as error:
                errors.append(f"scan {link}: {error}")
                continue
            found[display_path(str(link), top)] = (info.st_mtime_ns, info.st_size)
        else:
            for path, state in scan(directory, errors).items():
                found[display_path(str(directory / path), top)] = state
    return found


def changed_files(before: Dict[str, Tuple[int, int]], after: Dict[str, Tuple[int, int]]) -> List[str]:
    return sorted(path for path, state in after.items() if before.get(path) != state)


def _output_entry(top: Path, path: str, size: int, mode: int, errors: List[str]) -> Optional[dict]:
    """Describe one output; only a regular file that HKDL can read gets a hash."""
    entry = {"path": path, "size": size}
    try:
        stream, opened = _open_regular(top / path, nofollow=True)
    except FileNotFoundError:
        return None
    except OSError as error:
        # A symlink (ELOOP) and a socket (ENXIO) cannot open by design.
        if stat.S_ISREG(mode):
            errors.append(f"outputs {path}: {error}")
        return entry
    if stream is None:
        return entry
    with stream:
        try:
            entry["sha256"] = _hash_stream(stream, opened.st_size)
        except OSError as error:
            errors.append(f"outputs {path}: {error}")
    return entry


def describe_outputs(top: Path, paths: Sequence[str], errors: List[str]) -> dict:
    """Record hashes for the largest outputs, which include any model file."""
    sized = []
    for path in paths:
        try:
            info = os.lstat(top / path)
        except FileNotFoundError:
            continue
        except OSError as error:
            errors.append(f"outputs {path}: {error}")
            continue
        sized.append((info.st_size, path, info.st_mode))
    sized.sort(reverse=True)
    entries = (_output_entry(top, path, size, mode, errors) for size, path, mode in sized[:OUTPUTS_LISTED])
    return {
        "count": len(sized),
        "bytes": sum(item[0] for item in sized),
        "files": [entry for entry in entries if entry is not None],
    }


def _number(value: object) -> Optional[float]:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _flatten(document: dict, prefix: str = "") -> Dict[str, float]:
    values: Dict[str, float] = {}
    for key, value in document.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            values.update(_flatten(value, f"{name}/"))
        elif not isinstance(value, bool) and _number(value) is not None:
            values[name] = _number(value)  # type: ignore[assignment]
    return values


def _read_results(path: Path) -> Dict[str, float]:
    stream, info = _open_regular(path, nofollow=True)
    if stream is None:
        raise ValueError(f"not a regular file: {path}")
    with stream:
        text = stream.read(info.st_size).decode("utf-8")
    if path.suffix == ".json":
        document = json.loads(text)
        return _flatten(document) if isinstance(document, dict) else {}
    rows = list(csv.DictReader(io.StringIO(text, newline=""), skipinitialspace=True))
    if not rows:
        return {}
    last = {str(key).strip(): _number(value) for key, value in rows[-1].items() if key}
    return {key: value for key, value in last.items() if value is not None}


def collect_results(top: Path, outputs: Sequence[str], patterns: Sequence[str]) -> Tuple[Dict[str, float], List[dict], List[str]]:
    """Read known result files among this Run's outputs."""
    values: Dict[str, float] = {}
    sources: List[dict] = []
    errors: List[str] = []
    for pattern in patterns:
        field = (lambda path: path) if "/" in pattern else os.path.basename
        matches = [path for path in outputs if fnmatch.fnmatch(field(path), pattern)]
        if len(matches) > 1:
            errors.append(f"results {pattern}: {len(matches)} files match, none read")
        elif matches:
            try:
                found = _read_results(top / matches[0])
            except Exception as error:
                errors.append(f"results {matches[0]}: {error}")
                continue
            sources.append({"path": matches[0], "keys": len(found)})
            for key, value in found.items():
                values.setdefault(key, value)
    return values, sources, errors
