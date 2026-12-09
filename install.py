#!/usr/bin/env python3
"""Install HKDL into the current directory, which becomes the research root.

A new directory gets the full layout. An installation with the same format keeps
its records and gets new code. Any other state is refused without a change.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

FORMAT = 1
VERSION = "3.0.1"
MIN_PYTHON = (3, 9)
MIN_GIT = (2, 25)
SOURCE = Path(__file__).resolve().parent
MARK = "<!-- HKDL-owned: reinstalling replaces this file. Put your own rules in AGENTS.user.md. -->"
CONFIG = {
    "capture": {"max_text_mib": 10, "input_copy_max_kib": 1024},
    "fingerprint": {"ignore_args": ["--seed"]},
    "results": {"files": ["results.csv", "results.json", "metrics.json"]},
}
GUIDE = MARK + """
# HKDL research root

Follow `AGENTS.user.md` too. It holds the user's own rules.

## Rules

- In non-interactive shells where activation does not persist across commands,
  invoke `<root>/.hkdl/bin/hkdl` directly.
- Pass the training environment's Python binary directly after `--`, for example
  `hkdl run -- /path/to/env/bin/python train.py ...`. Launchers such as
  `conda run`, `poetry run`, and `uv run` hide the actual training packages.
- Use `--detach` for long Runs that can exceed tool timeouts. After CMD starts,
  HKDL prints the full Run name and log path. Inspect finished warnings with
  `hkdl status <run>` or `hkdl status -o json`.
- Open a new Experiment when results are no longer directly comparable (different research question, dataset, or codebase). Use Variants for attempts on the same question.
- Keep shared scripts or notes in `<root>/<experiment>/`. Rename moves them, and Experiment delete keeps the directory when it is non-empty.
  Run snapshots cover Variant directories. A non-Variant directory in the Experiment directory reserves its name against Variant creation.
  Run official evidence evaluations inside a Variant with `hkdl run --kind eval`.
- List training outputs in `.gitignore`. A small output that is not ignored counts
  as code at the next Run. HKDL prints such files when a Run ends.
- A binary or a large new file is not stored unless you `git add` it.
- Add output and device arguments to `fingerprint.ignore_args` in
  `.hkdl/config.json`. Otherwise repeats get different fingerprints.
- Write metrics to `results.csv`, `results.json`, or `metrics.json`.
  View recorded metrics with
  `hkdl status <experiment>/<variant>/r<N>`.
- Write the resolved settings of each Run (the final arguments or config) to a
  file in its output directory.
- `hkdl run` records each model file's path and hash. Deleting a Variant removes
  its local model files. Put files that must survive outside its directory.

## Workflow

```sh
hkdl experiment create <experiment> --note "research question"
hkdl variant create <experiment>/<variant> --source <git url or repository>
hkdl variant create <experiment>/<variant> --from <experiment>/<variant> --note "hypothesis"
cd <experiment>/<variant>
hkdl run -- python train.py --seed 0
hkdl run --detach -- python train.py --seed 1
hkdl run logs <experiment>/<variant>/r<N> --follow
hkdl run stop <experiment>/<variant>/r<N> --timeout 30
hkdl run --kind eval -- python val.py --weights @<experiment>/<variant>/r1:best.pt
hkdl status
hkdl checkout <experiment>/<variant>/r1
hkdl note <experiment>[/<variant>] "updated scope"
hkdl conclude <experiment>[/<variant>] "result so far"
hkdl variant rename <experiment>/<variant> <experiment>/<new>
hkdl experiment rename <experiment> <new>
hkdl variant delete <experiment>/<variant> --recursive
hkdl variant purge <experiment>/<variant> --recursive
hkdl experiment delete <experiment>
hkdl experiment purge <experiment>
```

- Pass `""` to clear a note or conclusion. A Variant conclusion records the
  attempt's verdict. An Experiment conclusion is a living synthesis as further
  Variants and Runs are added.
- Delete removes working files and branches but retains all records and names.
  It asks on terminal stdin; use `--yes` without a terminal. `status --all` shows
  deleted objects. Retry the same delete after an interruption; already-deleted
  working paths are left alone. Recursive delete stops if a new descendant appeared.
- Use `variant purge` or `experiment purge` to remove deleted records and their
  exclusive snapshot objects. `--yes` skips the question only.
  A blocking holder causes exit 5. HKDL names the holder and prints a safe
  release command when available. Retry after resolving each reported blocker.
  Names become free after the records move to trash.
  See `hkdl variant purge --help` and `hkdl experiment purge --help` for holder
  and recovery rules.
- Removing a stopped create's branch requires its branch/base intent. Removing
  its worktree also requires a clean, unmasked owned worktree. A branch without
  an HKDL record directory is preserved and reported as a conflict.
- Edit code in the Variant directory. Each Run stores the code as it was at start.
- A new idea gets a new Variant, not a new Run in the same Variant.
- Always use full names: `<experiment>`, `<experiment>/<variant>`, or
  `<experiment>/<variant>/r<N>`. The part count gives the kind in every directory,
  including in `--from` and `@` references. Short Run names are rejected.
- Only `hkdl run` uses the current Variant directory. `hkdl status` without a
  target shows all Experiments.
- Detached Runs continue after terminal loss. `run logs` prints captured output,
  and `--follow` follows new output. `run stop` requests SIGTERM and waits up to
  `--timeout` seconds (default 30). Exit 6 means CMD still runs.
- Commands never wait for the root lock or a Variant lock. A conflict exits with
  code 5, or 125 for a Run. The message names the lock file so `lsof` can show
  the holder. Git administration steps, including purge GC, may wait for
  `git.lock` and print a notice.
- Finished Runs never change.
- A rename keeps every Run record and fingerprint. An old name stops with exit
  code 4 and names the current name. A rename stops with exit code 5 while a Run
  of that Variant is active. Absolute paths inside the moved directory, such as a
  virtual environment, may break.

Use `hkdl run delete EXP/VAR/r<N> [--yes]` to mark a Run deleted and remove
only unchanged recorded outputs created by that Run that no surviving Run claims
or uses through `@`. Files that CMD only touched or rewrote stay. Outputs of older
Runs without a created mark stay. Empty directories unrelated to removed files
stay too. The preview groups leaves by reason and shows up to three example paths.
Records, logs, code snapshots and Run numbers stay. Status hides deleted Runs;
`--all` and an explicit Run show them. Retry the command after an interruption.
Use `--output-dir` so a later Run delete can remove outputs. Check the preview
and remove other outputs yourself. Files in code snapshots and outputs outside
the permitted scopes stay; `--output-dir .` removes nothing.

Give each Run its own `--output-dir` and put nothing else there. A file put there
by anything while the Run is running is recorded as created, even when CMD never
wrote it; a later delete removes it if unchanged and otherwise eligible.
A Run with an absolute output path inside the research root, including another
Variant's directory, claims every path and blocks output removal for every Run.
The preview names it; delete that Run to allow output removal.
A checkpoint that a resumed Run rewrote stays after both Runs are deleted;
check the preview and remove it yourself.
An `@` reference to a deleted Run stops before CMD with exit 125, even for a file
that stayed. Existing consumers keep their records and their recorded uses keep
the file.

Use repeatable `--output-dir DIR` to scan only those directories, including paths
outside the Variant. Relative paths use CMD's working directory; CMD may create
the directories. For simultaneous Runs, use separate directories in two terminals:

```sh
hkdl run --output-dir runs/train/s0 -- python train.py --name s0 --seed 0 --device 0
hkdl run --output-dir runs/train/s1 -- python train.py --name s1 --seed 1 --device 1
```

`--output-dir` does not change the fingerprint. These Runs are repeats only when
`--name` and `--device` are in `fingerprint.ignore_args`. HKDL warns when another
Run in the Variant is active and either Run has no `--output-dir` or the
selected directories overlap.

For an unexpected failure, check `.hkdl/log/hkdl-<date>.log`. Set
`HKDL_LOG_LEVEL=debug` for more detail (default: `info`; also `warning`, `error`).
"""


def stop(text: str) -> None:
    print(f"error: {text}", file=sys.stderr)
    raise SystemExit(1)


def check_requirements(root: Path) -> None:
    """Probe required filesystem primitives in the destination before changing it."""
    if sys.version_info[:2] < MIN_PYTHON:
        stop("Python 3.9 or later is required")
    try:
        output = subprocess.run(["git", "--version"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        stop("git is required")
    match = re.search(r"(\d+)\.(\d+)", output)
    if match is None or tuple(map(int, match.groups())) < MIN_GIT:
        stop(f"git 2.25 or later is required: {output.strip()}")
    with tempfile.TemporaryDirectory(dir=root, prefix=".hkdl-link-") as scratch:
        probe = Path(scratch) / "file"
        probe.touch()
        try:
            os.link(probe, Path(scratch) / "link")
        except OSError:
            stop("this file system does not support hard links")
        try:
            with open(probe, "r+") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            stop("this file system does not support flock")
        try:
            os.mkfifo(Path(scratch) / "fifo")
        except OSError:
            stop("this file system does not support mkfifo")


def install_code(hkdl: Path) -> None:
    lib = hkdl / "lib"
    shutil.rmtree(lib, ignore_errors=True)
    shutil.copytree(SOURCE / "hkdl", lib / "hkdl", ignore=shutil.ignore_patterns("__pycache__"))
    bin_directory = hkdl / "bin"
    bin_directory.mkdir(exist_ok=True)
    launcher = bin_directory / "hkdl"
    launcher.write_text(
        f"#!{sys.executable}\n"
        "import os\nimport sys\nfrom pathlib import Path\n\n"
        "hkdl = Path(os.path.realpath(__file__)).parents[1]\n"
        "sys.path.insert(0, str(hkdl / 'lib'))\n\n"
        "from hkdl.cli import main\n\n"
        "sys.exit(main(hkdl.parent))\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    quoted = "'" + str(bin_directory).replace("'", "'\"'\"'") + "'"
    (hkdl / "activate").write_text(
        f'export PATH={quoted}:"$PATH"\n',
        encoding="utf-8",
    )


def install_guide(root: Path, hkdl: Path) -> None:
    target = root / "AGENTS.md"
    owned = not target.exists() or target.read_text(encoding="utf-8").startswith(MARK)
    if not owned:
        target = hkdl / "AGENTS.md"
        print(f"kept your AGENTS.md; the HKDL guide is at {target}")
    target.write_text(GUIDE, encoding="utf-8")
    (root / "AGENTS.user.md").touch()


def write_install_record(hkdl: Path) -> None:
    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=SOURCE, capture_output=True, text=True)
    (hkdl / "install.json").write_text(json.dumps({
        "format": FORMAT,
        "version": VERSION,
        "source_commit": commit.stdout.strip() or None,
        "python": sys.executable,
        "installed_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }, indent=2) + "\n", encoding="utf-8")


def create(root: Path, hkdl: Path) -> None:
    hkdl.mkdir()
    (hkdl / "experiments").mkdir()
    (hkdl / "config.json").write_text(json.dumps(CONFIG, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", "--bare", str(hkdl / "code.git")], check=True)
    exclude = hkdl / "code.git" / "info" / "exclude"
    exclude.parent.mkdir(exist_ok=True)
    with open(exclude, "a", encoding="utf-8") as stream:
        stream.write("/AGENTS.md\n")


def main() -> None:
    root = Path(os.path.realpath(os.getcwd()))
    hkdl = root / ".hkdl"
    check_requirements(root)
    if hkdl.exists():
        record = hkdl / "install.json"
        if not record.is_file() or json.loads(record.read_text(encoding="utf-8")).get("format") != FORMAT:
            stop(f"{hkdl} has another format; nothing changed")
    else:
        create(root, hkdl)
    install_code(hkdl)
    install_guide(root, hkdl)
    write_install_record(hkdl)
    print(f"HKDL {VERSION} installed in {root}")
    print("next: source .hkdl/activate")


if __name__ == "__main__":
    main()
