# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Zero-input rule (spec §2.1a, plan R14): a gate counts its input set, not the diff, and fails on an empty set.

Usage: inputs.py <label> <pathspec>... It counts the files git sees that match the pathspecs: tracked files, and
untracked files that git does not ignore. It prints `<label>: N files` and exits 1 at zero, because a gate that
checked nothing is not green. Exit 2: a usage error, or git could not answer. Stdlib only."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path


def count(root: Path, pathspecs: list[str]) -> int:
    r = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *pathspecs],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode:
        print(f"inputs: git ls-files failed: {r.stderr.strip()}", file=sys.stderr)
        raise SystemExit(2)
    # --cached also lists a tracked file that was deleted in the working tree: it is no input
    return len({p for p in r.stdout.split("\0") if p and (root / p).is_file()})


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) < 2:
        print("usage: inputs.py <label> <pathspec>...", file=sys.stderr)
        return 2
    label, pathspecs = args[0], args[1:]
    n = count(Path.cwd(), pathspecs)
    if n == 0:
        print(f"{label}: 0 files — nothing matched {' '.join(pathspecs)}; a gate that checks nothing is not green")
        return 1
    print(f"{label}: {n} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
