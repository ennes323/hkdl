# HKDL

HKDL is a local ledger for machine learning research. It records the lineage of
Experiments, Variants, and Runs, and keeps the evidence of each Run: code,
arguments, configuration, environment, log, outputs, and metrics.

You keep your training code as it is. `hkdl run` wraps your command, and the code
does not need to import HKDL.

HKDL 3.0.0 is an MVP. It does not read records from HKDL 2.x. HKDL 2.0.0 stays
available from its GitHub release.

## Install

HKDL needs Python 3.9 or later, git 2.25 or later, and a file system with hard
links, `flock`, and FIFOs. It has no Python dependencies.

```sh
git clone https://github.com/ennes323/hkdl.git ~/src/hkdl
mkdir ~/research && cd ~/research    # this directory becomes the research root
python3 ~/src/hkdl/install.py
source .hkdl/activate
```

The installer creates `.hkdl/`, `AGENTS.md`, and `AGENTS.user.md` in the research
root. `AGENTS.md` holds the usage rules for you and your coding agents. Put your
own rules in `AGENTS.user.md`, because a reinstall replaces `AGENTS.md`.

## Use

```sh
hkdl experiment create det --note "does a higher learning rate help"
hkdl variant create det/baseline --source https://github.com/ultralytics/yolov5.git

cd det/baseline
hkdl run -- python train.py --seed 0
hkdl run --detach -- python train.py --seed 1
hkdl run logs det/baseline/r2 --follow
hkdl run stop det/baseline/r2 --timeout 30
hkdl run --kind eval -- python val.py --weights @det/baseline/r1:best.pt
hkdl status

hkdl variant create det/lr-high --from det/baseline --note "lr0 0.02"
cd ../lr-high
hkdl run -- python train.py --seed 0

hkdl checkout det/baseline/r1
hkdl note det "updated scope"
hkdl conclude det/lr-high "recall improved on the validation split"
```

Use `hkdl note` and `hkdl conclude` with an Experiment or Variant name. Pass
`""` to clear the field. A Variant conclusion records the attempt's verdict.
An Experiment conclusion can evolve as you add Variants and Runs.

Names are always full: `det` is an Experiment, `det/baseline` is a Variant,
and `det/baseline/r1` is a Run. These names work in every directory. Only
`hkdl run` uses the current Variant directory. `hkdl status` without a target
shows all Experiments. Short Run names are rejected, including in `@` references.

Record paths, Run refs, locks, and reference fingerprints use immutable keys.
Worktree directories, branches, and displayed names use current names. Historical
names in records are translated for display; typing an old name reports its
current name. `command.argv` retains the name originally typed.

Rename with `hkdl variant rename det/baseline det/new` or
`hkdl experiment rename det question`. Rename preserves keys, Run evidence, and
checkouts. It rejects an active Run or initialized submodule. A later write
finishes an interrupted rename before proceeding; ambiguous worktree state stops
with repair instructions. Absolute paths and virtual environments inside the moved
directory may need repair.

Use `hkdl variant delete det/baseline` to remove its directory and branch while
keeping Run evidence and reserved names. `--recursive` includes descendants in the
same Experiment. `hkdl experiment delete det` applies to every Variant. Delete
asks on terminal stdin; use `--yes` for noninteractive execution. `hkdl status`
hides deleted objects; `--all` or an explicit target shows them. Retry the same
delete after an interruption. Deleting an already-deleted Variant leaves its old
path untouched. A recursive delete stops if a descendant appeared before its locks
were acquired. A later create uses `create.json` to verify a stopped create's branch
and base, refuses index flags that hide edits, and preserves unproved work with
repair instructions. A branch without an HKDL record directory causes a conflict.

Use `hkdl variant purge det/baseline` to permanently remove a deleted Variant's
records and Run refs, collect objects that only it reaches, and release its names.
`--recursive` includes deleted descendants in the same Experiment; an active
descendant stops the whole command. `hkdl experiment purge det` purges every
Variant of a deleted Experiment, then removes its record and releases its names.
Every member is checked before any change, and one confirmation covers the set.
Use `--yes` without terminal stdin (otherwise exit 3); it never bypasses a stop.

Purge stops with exit 5 while an outside child, a Run's `uses`, a ref, either side
of a reflog entry, a checkout, or a live CMD depends on the snapshots. A CMD can
keep its lock after its wrapper is killed. A missing detached checkout also stops
purge if its index or HEAD reflog holds other unique work, or if its registration
is locked. Preserve that work first; a locked registration prints
`git worktree unlock <path>`. A snapshot inside a pack protected by `.keep`
also stops purge and names the pack. HKDL prints no removal command for it;
you decide whether that pack should remain protected. A snapshot readable from
an alternate object store also stops purge and names that store, without a
release command: purge collects objects only from `code.git`. Registered checkout
paths containing a newline stop with an explicit error.

A release command may remove this purge's history and the reflog recovery history
named in the stop. An object (commit, tree or blob) still reached by another
surviving ref, reflog entry, HEAD or index is retained and is not listed as lost. Ref deletion is withheld
when it would lose an outside object. For a unique private worktree ref, the
printed command instead keeps its commit on `<new-branch>`, or its tree or blob
under `<new-tag>` in `code.git`; replace the placeholder with an unused name.

For reflog holders, purge prints `git reflog delete --rewrite` and names each
outside object that only the released entries reach. Running the command removes
that recovery history, such as a merge you undid with `git reset`. Commands for
private reflogs run against their own worktree administration directory; a stop
can print several commands. Execute each printed command, then repeat the purge.

Checkout removal is offered without `--force` only when no modified, untracked
or ignored file is present. Existing files marked `assume-unchanged` or
`skip-worktree` also withhold removal, because status hides them. The stop names
those files. Removing a checkout also removes its private refs and reflogs: an
outside object held only by a private ref withholds the command; objects held
only by its reflogs or HEAD reflog are named as recovery history the command
removes. Preserve any such recovery history you need before running it. The HEAD
of `code.git` also counts as a snapshot holder.

Shared content stays and is reported by its keeping ref or index, including
`code.git/index`. The report
lists content the purged Variants added in every own commit and snapshot, even
if later removed; unchanged inherited content is not listed. A Variant without a
Run or with already collected own history contributes no paths, unless an
earlier attempt of the same purge found them. Other Variants' Run refs, old
reflogs and unrelated worktree registrations stay unless you release the named
holders yourself; a missing detached checkout that the purge may remove loses
its reflogs with its registration. Copies outside HKDL stay too. Replace a
leaked secret in any case.

Retry the same purge after an interruption. A recent unreferenced object can
keep a snapshot temporarily; purge asks to repeat instead of releasing the names.
Purge ignores replacement views while checking and collecting stored objects;
replacement refs still count as holders. Its GC overrides `gc.bigPackThreshold`
so repository size settings cannot keep a pack indefinitely.
If a purge process dies during Git GC, the GC still holds the locks until it ends.
Once records have moved to trash, their names are free. Repeating that same name
finishes its cleanup without another question and leaves a replacement Variant
alone. A missing name without matching trash exits 4 without changes. Other
leftover trash is cleaned only after a purge passes its own confirmation.

Each Variant is a directory with its own copy of the code. Edit the code there.
Each Run stores the code as it was at the start, and finished Runs never change.

A successful `--detach` prints the full Run name and its log path.
The Run continues after terminal loss. `run logs` prints captured output;
`--follow` follows new output. `run stop` requests SIGTERM and waits for completion
(default 30 seconds). It returns 6 if CMD still runs at the timeout; it never
sends SIGKILL.

Commands never wait for the root lock or a Variant lock. A conflict exits with
code 5, or 125 for a Run, and names the lock file so `lsof` can show the holder.
Git administration steps, including purge GC, may wait for `git.lock` and print
a notice when they do.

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
that stayed. Existing consumers keep their records, and `hkdl run delete` of the source
leaves the file while the consumer Run and its Variant are not deleted.

Use repeatable `--output-dir DIR` to scan only those directories, including paths
outside the Variant. Relative paths use CMD's working directory; directories may
be created by CMD. For simultaneous Runs, use separate output directories from
two terminals:

```sh
hkdl run --output-dir runs/train/s0 -- python train.py --name s0 --seed 0 --device 0
hkdl run --output-dir runs/train/s1 -- python train.py --name s1 --seed 1 --device 1
```

`--output-dir` does not change the fingerprint. These Runs are repeats only when
`--name` and `--device` are in `fingerprint.ignore_args`. HKDL warns when another
Run in the Variant is active and either Run has no `--output-dir` or the selected
directories overlap.

Metrics come from `results.csv`, `results.json`, or `metrics.json` in the Run's
outputs. Write the resolved settings of each Run (the final arguments or config)
to a file in its output directory.

For an unexpected failure, check `.hkdl/log/hkdl-<date>.log`. Set
`HKDL_LOG_LEVEL=debug` for more detail (default: `info`; also `warning`, `error`).

## Limits

- Simultaneous Runs in one Variant can mix their outputs and metrics when their
  selected output directories overlap or either Run has no `--output-dir`.
- Files outside the Variant are not detected without `--output-dir`.
- `hkdl run` records model paths and hashes. Variant deletion removes model files
  inside its directory. External outputs can remain available for references.
- Eval Cases are not in the MVP.
- A killed detached supervisor leaves CMD running and the Run `incomplete`.
  CMD keeps writing its log and holding its Variant locks. A log write failure
  reaches CMD; descendants can append output after the Run ends.
- Detached stop reaches CMD's process group. A process in another session escapes
  it, and CMD that ignores SIGTERM keeps running. Stop works on the Run's host.
- Descendants that inherit lock descriptors keep locks after the Run ends.
  CMD that closes all its descriptors loses its locks.
- Tested on macOS with Python 3.9 and git 2.54, and in containers on Ubuntu 20.04
  with Python 3.9 and git 2.25 and on Ubuntu 24.04 with Python 3.12 and git 2.43.
  NVIDIA GPUs are not tested yet.

## License

[MIT](LICENSE)
