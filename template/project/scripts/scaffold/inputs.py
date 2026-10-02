# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Zero-input rule (spec §2.1a, plan R14): a gate counts its input set, not the diff, and fails on an empty set.

Usage: inputs.py <label> <pathspec>... It counts the files git sees that match the pathspecs: tracked files, and
untracked files that git does not ignore. It prints `<label>: N files` and exits 1 at zero, because a gate that
checked nothing is not green. Exit 2: a usage error, or git could not answer. Stdlib only.

Usage: inputs.py <label> --changed --base-branch <b> [--before <sha>] [--list <file>] <pathspec>... It also counts
the files of that set that differ from the merge base of the base branch and HEAD (committed, staged, unstaged and
untracked), and prints `<label>: N changed of M files`. It exits 1 at M = 0 or when the base does not resolve;
N = 0 passes. --list writes the changed paths to the file, one per line."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

ZERO_SHA = re.compile(r"0+")


def _git(root: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)


def _git_out(root: Path, *args: str) -> str:
    """git's stdout, or exit 2: a git that could not answer must not read as an empty set."""
    r = _git(root, *args)
    if r.returncode:
        print(f"inputs: git {args[0]} failed: {r.stderr.strip()}", file=sys.stderr)
        raise SystemExit(2)
    return r.stdout


def files(root: Path, pathspecs: list[str]) -> list[str]:
    out = _git_out(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *pathspecs)
    # --cached also lists a tracked file that was deleted in the working tree: it is no input
    return sorted({p for p in out.split("\0") if p and (root / p).is_file()})


def count(root: Path, pathspecs: list[str]) -> int:
    return len(files(root, pathspecs))


def resolve_base(root: Path, base_branch: str, before: str | None = None) -> str | None:
    """The ratchet's base rule (plan R4), shared with the pack gate scripts: a usable push `before`, else
    origin/<base>, else <base>. A parity test in tests/test_guard.py keeps it equal to guard.ratchet."""
    refs = [before] if before and not ZERO_SHA.fullmatch(before) else []
    for ref in [*refs, f"origin/{base_branch}", base_branch]:
        r = _git(root, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}")
        if r.returncode == 0:
            return r.stdout.strip()
    return None


def changed(root: Path, pathspecs: list[str], base: str) -> list[str]:
    """Files that differ from the merge base: committed, staged, unstaged and untracked. Deleted files are no input."""
    r = _git(root, "merge-base", base, "HEAD")
    if r.returncode:
        # no fall-back to the base tip: it would count every change on the base branch as ours
        hint = "fetch more history: git fetch --deepen, or fetch-depth: 0"
        print(f"inputs: no merge base with '{base}' ({hint})", file=sys.stderr)
        raise SystemExit(2)
    fork = r.stdout.strip()
    names: set[str] = set()
    # the diff of the fork against the working tree covers committed, staged and unstaged changes in one call
    for args in (
        ["diff", "--name-only", "-z", "--diff-filter=d", fork, "--", *pathspecs],
        ["ls-files", "-z", "--others", "--exclude-standard", "--", *pathspecs],
    ):
        names |= set(filter(None, _git_out(root, *args).split("\0")))
    return sorted(names)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="inputs.py")
    p.add_argument("label")
    p.add_argument("pathspecs", nargs="*")
    p.add_argument("--changed", action="store_true")
    p.add_argument("--base-branch")
    p.add_argument("--before")
    p.add_argument("--list", type=Path)
    a = p.parse_intermixed_args(sys.argv[1:] if argv is None else argv)
    options = (a.base_branch, a.before, a.list)
    if not a.pathspecs or (a.changed and not a.base_branch) or (not a.changed and any(options)):
        p.print_usage(sys.stderr)
        return 2
    root = Path.cwd()
    m = count(root, a.pathspecs)
    if m == 0:
        print(f"{a.label}: 0 files — nothing matched {' '.join(a.pathspecs)}; a gate that checks nothing is not green")
        return 1
    if not a.changed:
        print(f"{a.label}: {m} files")
        return 0
    base = resolve_base(root, a.base_branch, a.before)
    if base is None:
        print(
            f"{a.label}: cannot resolve the base branch '{a.base_branch}' (fetch it: git fetch origin {a.base_branch})"
        )
        return 1
    names = changed(root, a.pathspecs, base)
    print(f"{a.label}: {len(names)} changed of {m} files")
    if a.list:
        a.list.write_text("".join(f"{n}\n" for n in names))
    return 0


if __name__ == "__main__":
    sys.exit(main())
