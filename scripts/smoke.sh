#!/bin/sh
set -eu

die() {
    echo "smoke: $*" >&2
    exit 1
}

if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
    echo "usage: sh scripts/smoke.sh SOURCE [PREVIOUS]" >&2
    exit 2
fi

source=$(CDPATH= cd -- "$1" && pwd -P)
expected=$(sed -n 's/^__version__ = "\(.*\)"$/\1/p' "$source/hkdl/__init__.py")
[ -n "$expected" ] || die "missing source version"
python=$(command -v python3)

temp_dir=$(mktemp -d "${TMPDIR:-/tmp}/hkdl-smoke.XXXXXX")
trap 'rm -rf -- "$temp_dir"' EXIT
trap 'exit 1' HUP INT TERM
work=$(CDPATH= cd -- "$temp_dir" && pwd -P)

unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE PYTHONPATH HKDL_LOG_LEVEL HKDL_RUN_ID
export GIT_CEILING_DIRECTORIES="$work" PYTHONDONTWRITEBYTECODE=1
export GIT_AUTHOR_NAME="HKDL Smoke" GIT_AUTHOR_EMAIL=smoke@example.invalid
export GIT_COMMITTER_NAME="$GIT_AUTHOR_NAME" GIT_COMMITTER_EMAIL="$GIT_AUTHOR_EMAIL"

upstream=$work/upstream
mkdir "$upstream"
cat >"$upstream/train.py" <<'PY'
from pathlib import Path

out = Path("out")
out.mkdir(exist_ok=True)
(out / "metrics.json").write_text('{"loss": 0.5}')
PY
printf 'out/\n' >"$upstream/.gitignore"
git -C "$upstream" init -q
git -C "$upstream" add .gitignore train.py
git -C "$upstream" -c commit.gpgsign=false commit -qm "Add smoke trainer"

hk() {
    "$root/.hkdl/bin/hkdl" "$@" </dev/null
}

check_version() {
    installed=$(hk --version)
    [ "$installed" = "hkdl $expected" ] ||
        die "installed version is '$installed', expected hkdl $expected"
}

root=$work/fresh
mkdir "$root"
(
    cd "$root"
    "$python" "$source/install.py"
    check_version
    hk experiment create smoke --note smoke
    hk variant create smoke/base --source "$upstream"
    (cd "$root/smoke/base" && hk run -- "$python" train.py)
    hk status
    hk status smoke/base/r1 -o json >"$work/run.json"
    "$python" - "$work/run.json" <<'PY'
import json
import sys
from pathlib import Path

run = json.loads(Path(sys.argv[1]).read_text())
if run["start"]["command"]["argv"][-1] != "train.py":
    sys.exit("smoke: Run did not record train.py as the final argument")
if not any(Path(result["path"]).name == "metrics.json" for result in run["end"]["results"]):
    sys.exit("smoke: Run did not record metrics.json as a result")
PY
    hk checkout smoke/base/r1 "$work/restored"
    cmp -s "$upstream/train.py" "$work/restored/train.py" || die "restored trainer differs"
    rm -rf -- "$work/restored"
    hk variant delete smoke/base --yes
    # Purge only prunes objects older than its start time minus one second.
    sleep 2
    hk variant purge smoke/base --yes
    hk variant create smoke/base --source "$upstream"
)

if [ "$#" -eq 2 ]; then
    previous=$(CDPATH= cd -- "$2" && pwd -P)
    old=$(sed -n 's/^FORMAT = \([0-9][0-9]*\)$/\1/p' "$previous/install.py")
    new=$(sed -n 's/^FORMAT = \([0-9][0-9]*\)$/\1/p' "$source/install.py")
    [ -n "$old" ] && [ -n "$new" ] || die "missing installer format"

    root=$work/upgrade
    mkdir "$root"
    (
        cd "$root"
        "$python" "$previous/install.py"
        hk experiment create up
        hk variant create up/base --source "$upstream"
        (cd "$root/up/base" && hk run -- "$python" train.py)
        printf 'user rule\n' >AGENTS.user.md
        : >.hkdl/lib/hkdl/smoke_stale.py
        printf '\n' >>.hkdl/config.json
        cp AGENTS.user.md "$work/AGENTS.user.md"
        cp .hkdl/config.json "$work/config.json"
        cp .hkdl/install.json "$work/install.json"

        if [ "$old" = "$new" ]; then
            "$python" "$source/install.py"
            check_version
            [ ! -e .hkdl/lib/hkdl/smoke_stale.py ] || die "upgrade left stale installed code"
            cmp -s .hkdl/config.json "$work/config.json" || die "upgrade changed config.json"
            cmp -s AGENTS.user.md "$work/AGENTS.user.md" || die "upgrade changed AGENTS.user.md"
            hk status up/base/r1 -o json >/dev/null
            (cd "$root/up/base" && hk run -- "$python" train.py)
            hk status up/base/r2 -o json >/dev/null
            echo "smoke: upgrade within format $new passed"
        else
            if "$python" "$source/install.py" 2>"$work/upgrade.err"; then
                die "install over format $old unexpectedly succeeded"
            fi
            cat "$work/upgrade.err" >&2
            grep -Fq "has another format; nothing changed" "$work/upgrade.err" ||
                die "installer failed without refusing format $old"
            cmp -s .hkdl/install.json "$work/install.json" || die "refused upgrade changed install.json"
            echo "smoke: install over format $old refused as expected"
        fi
    )
fi

echo "smoke passed: hkdl $expected"
