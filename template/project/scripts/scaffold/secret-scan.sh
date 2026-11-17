#!/bin/bash
# Secret scan of the working tree: the gitleaks-tree pre-commit hook runs it (make scaffold-audit).
# It scans every file of the working tree, also the files that git ignores, such as .env. It skips .git/ and the
# untracked files under the folders of the skip list (scripts/scaffold/secret-scan-skip.lines). Tools generate these
# folders, and third-party files in them give false positives (the test files of a dbt package in dbt_packages/).
# A file that git tracks is always scanned, also under a skip folder.
# Skip list: one folder per line. A name without a leading / matches at any depth (`.venv/`). A leading / anchors
# the folder at the repository root (`/dbt_packages/`, `/models/core/target/`). `#` starts a comment.
# `gitleaks dir` has no option to skip a folder, so this script copies the other files to a temp folder and runs
# `gitleaks dir . --redact` inside it. gitleaks then reads the team's .gitleaks.toml (from the target path) and
# .gitleaksignore (from the current folder) from the copy, and reports the same relative paths as a scan of the
# repository root.
# Usage: secret-scan.sh [--skip-list <file, relative to the repository root>] [gitleaks arguments].
# Exit code: the exit code of gitleaks (1 on a leak). 2 when the scan cannot run: a usage error, no git work tree,
# no gitleaks on PATH, a missing skip list, a bad skip entry, or a file that cannot be listed or copied.
set -euo pipefail
# These variables change how git reads a pathspec. GIT_LITERAL_PATHSPECS=1 turns the :(glob) magic below off, so
# the tracked files under the skip folders drop out of the scan without a message. The script sets its own magic.
unset GIT_LITERAL_PATHSPECS GIT_GLOB_PATHSPECS GIT_NOGLOB_PATHSPECS GIT_ICASE_PATHSPECS

fail() {
  echo "secret-scan: $*" >&2
  exit 2
}

skip_list=scripts/scaffold/secret-scan-skip.lines
if [ "${1:-}" = "--skip-list" ]; then
  [ $# -ge 2 ] || fail "--skip-list needs a file"
  skip_list=$2
  shift 2
fi
root=$(git rev-parse --show-toplevel) || fail "not inside a git work tree"
cd "$root"
command -v gitleaks >/dev/null || fail "gitleaks is not on PATH (run it through pre-commit: make scaffold-audit)"
# no silent fall-back to a scan without skips: run the scaffold update to render the file
[ -f "$skip_list" ] || fail "the skip list $skip_list is missing (run the scaffold update to render it)"

# find prunes .git (a folder, or the file of a submodule) and each skip folder. git lists the tracked files under the
# skip folders, which are added back.
prune=(-name .git)
tracked_specs=()
while IFS= read -r line || [ -n "$line" ]; do
  entry=${line%%#*}
  entry=${entry#"${entry%%[![:space:]]*}"}
  entry=${entry%"${entry##*[![:space:]]}"}
  [ -n "$entry" ] || continue
  anchored=0
  case $entry in /*) anchored=1 entry=${entry#/} ;; esac
  entry=${entry%/}
  case /$entry/ in
    // | *//* | */./* | */../* | *'*'* | *'?'* | *'['* | *\\*)
      fail "$skip_list: '$line' is not a plain folder path"
      ;;
  esac
  if [ "$anchored" = 1 ]; then
    prune+=(-o -type d -path "./$entry")
    tracked_specs+=(":(glob)$entry/**")
  else
    prune+=(-o -type d -path "*/$entry")
    tracked_specs+=(":(glob)**/$entry/**")
  fi
done <"$skip_list"

tmp=$(mktemp -d "${TMPDIR:-/tmp}/scaffold-secret-scan.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# Regular files and symlinks. A symlink is copied as a symlink, and gitleaks skips it, as it does in the repository.
find . \( "${prune[@]}" \) -prune -o \( -type f -o -type l \) -print0 >"$tmp/files" ||
  fail "find could not list the working tree (a folder that cannot be read?)"
if [ ${#tracked_specs[@]} -gt 0 ]; then
  git ls-files -z --cached -- "${tracked_specs[@]}" >"$tmp/tracked" || fail "git ls-files failed"
  # --cached also lists a tracked file that was deleted in the working tree, and a submodule (a folder): skip both
  while IFS= read -r -d '' f; do
    if [ -f "$f" ] || [ -L "$f" ]; then printf './%s\0' "$f"; fi
  done <"$tmp/tracked" >>"$tmp/files"
fi

# tar keeps the relative paths. --null reads the NUL-separated list verbatim (paths with spaces or a leading dash).
mkdir "$tmp/tree"
tar -cf - --null --no-recursion -T "$tmp/files" | tar -xf - -C "$tmp/tree" ||
  fail "could not copy the files to the temp folder (a file that cannot be read?)"

cd "$tmp/tree"
rc=0
gitleaks dir . --redact "$@" || rc=$?
exit "$rc"
