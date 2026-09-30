# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Constitution, evidence, suppression and conflict-marker guard. Stdlib only (runs offline via uv run --script)."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

RULE_FILES = ("docs/scaffold/constitution.md", "docs/scaffold/rules.project.md")
REF = re.compile(
    r"Enforced by: (test\((?P<test>[^)]+)\)|gate\(make (?P<gate>[\w.-]+)\)"
    r"|permission\((?P<perm>.+)\)|(?P<review>review))\.?\s*$"
)
TARGET_TMPL = r"^{}:(?!=)"
EXEMPT_PREFIXES = ("tests/canary/",)
_MARKERS = ("no" + "qa", "type: " + "ignore", "ty: " + "ignore", "eslint-" + "disable")
SUPPRESSION = re.compile(r"(#|//|--)\s*(" + "|".join(re.escape(m) for m in _MARKERS) + r")")
# spec §1.6: copier exits 0 with these left in files. `=======` is excluded on purpose: it is also a
# Markdown heading underline. Built from parts so this file never matches its own scan.
CONFLICT_PATTERN = "^(" + "<" * 7 + " before updating|" + ">" * 7 + " after updating)"


def _rule_lines(root: Path) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for rel in RULE_FILES:
        f = root / rel
        if not f.exists():
            continue
        section = f.read_text().split("## Rules", 1)
        if len(section) < 2:
            continue
        body = section[1].split("\n## ", 1)[0]
        out += [(rel, ln) for ln in body.splitlines() if ln.startswith("- **")]
    return out


def _make_text(root: Path) -> str:
    text = (root / "Makefile").read_text() if (root / "Makefile").exists() else ""
    for mk in sorted(root.glob("*.mk")):
        text += "\n" + mk.read_text()
    return text


def _permission_lists(root: Path) -> list[str]:
    f = root / ".claude/settings.json"
    if not f.exists():
        return []
    perms = json.loads(f.read_text()).get("permissions", {})
    return [*perms.get("deny", []), *perms.get("ask", [])]


def check_rules(root: Path) -> list[str]:
    errors: list[str] = []
    make_text = _make_text(root)
    perms = _permission_lists(root)
    for rel, line in _rule_lines(root):
        m = REF.search(line)
        if not m:
            errors.append(f"{rel}: rule has no 'Enforced by': {line[:80]}")
        elif m["test"] and not (root / m["test"]).exists():
            errors.append(f"{rel}: test path missing: {m['test']}")
        elif m["gate"] and not re.search(TARGET_TMPL.format(re.escape(m["gate"])), make_text, re.MULTILINE):
            errors.append(f"{rel}: make target missing: {m['gate']}")
        elif m["perm"] and m["perm"] not in perms:
            errors.append(f"{rel}: permission rule not in .claude/settings.json deny/ask: {m['perm']}")
    return errors


def review_only_count(root: Path) -> int:
    return sum(1 for _, ln in _rule_lines(root) if (m := REF.search(ln)) and m["review"])


def check_evidence(root: Path) -> list[str]:
    """Validate .review/evidence.md: blocks of `### test: <id>` followed by exactly `broken:` and `red:` lines."""
    f = root / ".review/evidence.md"
    if not f.exists():
        return []
    required = {"broken", "red"}
    errors: list[str] = []
    seen: set[str] | None = None  # None = no block started yet
    start = 0

    def close_block() -> None:
        if seen is not None and seen != required:
            missing = ", ".join(sorted(required - seen))
            errors.append(f"evidence block at line {start}: missing {missing}")

    for n, raw in enumerate(f.read_text().splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("### test:"):
            close_block()
            seen, start = set(), n
            if not line.removeprefix("### test:").strip():
                errors.append(f"evidence line {n}: '### test:' needs an id")
            continue
        key, _, value = line.partition(":")
        if seen is not None and key in required and value.strip():
            seen.add(key)
        elif seen is not None and key in required:
            errors.append(f"evidence line {n}: empty value for '{key}'")
        else:
            errors.append(f"evidence line {n}: only 'broken:' and 'red:' lines are allowed: {line[:60]}")
    close_block()
    return errors


def check_suppressions(root: Path) -> list[str]:
    # tracked plus untracked-but-not-ignored: a suppression must not escape the guard until `git add`
    files = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    errors = []
    for rel in filter(None, files):
        if rel.startswith(EXEMPT_PREFIXES):
            continue
        try:
            text = (root / rel).read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError, PermissionError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if SUPPRESSION.search(line) and not ("why:" in line and "until:" in line):
                errors.append(f"{rel}:{n}: suppression without why:/until:")
    return errors


def check_conflicts(root: Path) -> list[str]:
    grep = subprocess.run(
        ["git", "grep", "--untracked", "-nIE", CONFLICT_PATTERN],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if grep.returncode > 1:
        return [f"conflict-marker scan failed: {grep.stderr.strip()}"]
    errors = []
    for line in grep.stdout.splitlines():
        path, n, _ = line.split(":", 2)
        errors.append(f"{path}:{n}: conflict marker left by a template update")
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"], cwd=root, capture_output=True, text=True, check=False
    )
    if diff.returncode != 0:
        return [*errors, f"conflict-marker scan failed: {diff.stderr.strip()}"]
    return errors + [f"{p}: unmerged (git status UU) — resolve it, then git add" for p in diff.stdout.splitlines()]


def main() -> int:
    root = Path.cwd()
    errors = check_rules(root) + check_evidence(root) + check_suppressions(root) + check_conflicts(root)
    for e in errors:
        print(f"GUARD: {e}")
    print(f"review-only rules: {review_only_count(root)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
