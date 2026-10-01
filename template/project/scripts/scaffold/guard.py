# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Constitution, evidence, suppression (with its baseline and ratchet) and conflict-marker guard. Stdlib only."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

RULE_FILES = ("docs/scaffold/constitution.md", "docs/scaffold/rules.project.md")
REF = re.compile(
    r"Enforced by: (test\((?P<test>[^)]+)\)|gate\(make (?P<gate>[\w.-]+)\)"
    r"|permission\((?P<perm>.+)\)|(?P<review>review))\.?\s*$"
)
# A rule line in a makefile: one or more target names before `:` or `::`, not an assignment (`:=`, `::=`,
# `:::=`). A special target such as .PHONY starts with a dot and defines nothing; a recipe line starts with a
# TAB (spec §2.1: `lint test:`).
TARGET_LINE = re.compile(r"^(?P<names>[^\s.:#=][^:#=]*?)\s*::?(?![:=])")
INCLUDE_LINE = re.compile(r"^\s*(?:-include|sinclude|include)\s+(?P<paths>[^#\n]+)")
_MARKERS = ("no" + "qa", "type: " + "ignore", "ty: " + "ignore", "eslint-" + "disable")
SUPPRESSION = re.compile(r"(#|//|--)\s*(" + "|".join(re.escape(m) for m in _MARKERS) + r")")
# spec §1.6: copier exits 0 with these left in files. `=======` is excluded on purpose: it is also a
# Markdown heading underline. Built from parts so this file never matches its own scan.
CONFLICT_PATTERN = "^(" + "<" * 7 + " before updating|" + ">" * 7 + " after updating)"
EXEMPT_FILE = Path("scripts/scaffold/guard-exempt.lines")
RULES_FILE = Path("scripts/scaffold/guard-suppressions.lines")


@dataclass(frozen=True)
class Rule:
    """One suppression rule. The core rule covers every file; a pack rule replaces it for its extensions."""

    id: str
    extensions: tuple[str, ...]
    match: re.Pattern[str]
    unless: re.Pattern[str] | None
    message: str


# language-blind: a suppression marker needs why: and until: on its line
CORE_RULE = Rule(
    "suppression",
    (),
    SUPPRESSION,
    re.compile(r"^(?=.*why:)(?=.*until:)"),
    "suppression without why:/until:",
)


@dataclass(frozen=True)
class Violation:
    path: str
    line: int
    rule: str
    message: str
    text: str  # the stripped line; the baseline stores only its hash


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


def _glob(root: Path, pattern: str) -> list[Path]:
    """Path.glob takes only relative patterns: an absolute one (`-include /abs/*.mk`) globs from its anchor."""
    p = Path(pattern)
    if p.is_absolute():
        return sorted(Path(p.anchor).glob(str(p.relative_to(p.anchor))))
    return sorted(root.glob(pattern))


def _includes(root: Path, makefile: Path) -> list[Path]:
    found: list[Path] = []
    for line in makefile.read_text().splitlines():
        m = INCLUDE_LINE.match(line)
        if not m:
            continue
        for word in m["paths"].split():
            if "$" in word:  # a make variable: a static reader cannot expand it
                continue
            found += _glob(root, word) if any(c in word for c in "*?[") else [root / word]
    return [p.resolve() for p in found if p.is_file()]


def make_files(root: Path) -> list[Path]:
    """What make reads from the root Makefile (spec §2.1, plan R2): the Makefile, every file it includes, and the
    files scaffold.mk includes once the Makefile reached it. A *.mk file that nothing includes defines nothing."""
    top = root / "Makefile"
    if not top.is_file():
        return []
    files = [top.resolve()]
    scaffold_mk = (root / "scaffold.mk").resolve()
    for mk in _includes(root, top):
        if mk in files:
            continue
        files.append(mk)
        if mk == scaffold_mk:
            files += [p for p in _includes(root, mk) if p not in files]
    return files


def make_targets(root: Path) -> set[str]:
    names: set[str] = set()
    for mk in make_files(root):
        for line in mk.read_text().splitlines():
            if m := TARGET_LINE.match(line):
                names.update(m["names"].split())
    return names


def _permission_lists(root: Path) -> list[str]:
    f = root / ".claude/settings.json"
    if not f.exists():
        return []
    perms = json.loads(f.read_text()).get("permissions", {})
    return [*perms.get("deny", []), *perms.get("ask", [])]


def check_rules(root: Path) -> list[str]:
    errors: list[str] = []
    targets = make_targets(root)
    perms = _permission_lists(root)
    for rel, line in _rule_lines(root):
        m = REF.search(line)
        if not m:
            errors.append(f"{rel}: rule has no 'Enforced by': {line[:80]}")
        elif m["test"] and not (root / m["test"]).exists():
            errors.append(f"{rel}: test path missing: {m['test']}")
        elif m["gate"] and m["gate"] not in targets:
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


def _data_lines(root: Path, rel: Path) -> list[str]:
    f = root / rel
    if not f.is_file():
        return []
    return [ln for ln in f.read_text().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]


def exempt_prefixes(root: Path) -> tuple[str, ...]:
    """Pack-contributed (spec §2.1 row i): the python pack exempts its type canary; the core exempts nothing."""
    return tuple(ln.strip() for ln in _data_lines(root, EXEMPT_FILE))


def pack_rules(root: Path) -> list[Rule]:
    rules = []
    for ln in _data_lines(root, RULES_FILE):
        fields = ln.split("\t")
        if len(fields) != 5:
            raise SystemExit(
                f"guard: {RULES_FILE}: expected 5 tab-separated fields (id, extensions, match, unless, message),"
                f" got {ln!r}"
            )
        rid, exts, match, unless, message = fields
        try:
            match_rx, unless_rx = re.compile(match), None if unless == "-" else re.compile(unless)
        except re.error as e:
            raise SystemExit(f"guard: {RULES_FILE}: rule {rid!r}: bad regex: {e}") from None
        rules.append(Rule(rid, tuple(e.strip() for e in exts.split(",") if e.strip()), match_rx, unless_rx, message))
    return rules


def rules_for(rel: str, rules: list[Rule]) -> list[Rule]:
    """A pack rule replaces the core rule for its extensions (spec §2.1 row j); every other file gets the core rule."""
    own = [r for r in rules if r.extensions and rel.endswith(r.extensions)]
    return own or [CORE_RULE]


def suppression_violations(root: Path) -> list[Violation]:
    # tracked plus untracked-but-not-ignored: a suppression must not escape the guard until `git add`
    files = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split("\0")
    exempt, rules = exempt_prefixes(root), pack_rules(root)
    found: list[Violation] = []
    for rel in filter(None, files):
        if exempt and rel.startswith(exempt):
            continue
        try:
            text = (root / rel).read_text()
        except (UnicodeDecodeError, FileNotFoundError, IsADirectoryError, PermissionError):
            continue
        applicable = rules_for(rel, rules)
        for n, line in enumerate(text.splitlines(), 1):
            for r in applicable:
                if r.match.search(line) and not (r.unless and r.unless.search(line)):
                    found.append(Violation(rel, n, r.id, r.message, line.strip()))
    return found


BASELINE = Path(".scaffold/guard.baseline")
BASELINE_HEADER = (
    "# guard baseline (spec §2.2): path<TAB>rule<TAB>sha256(stripped line)[:12]<TAB>count."
    " Created once; only make scaffold-guard-prune shrinks it."
)
Key = tuple[str, str, str]
ZERO_SHA = re.compile(r"0+")


def digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()[:12]


def tally(violations: list[Violation]) -> dict[Key, int]:
    counts: dict[Key, int] = {}
    for v in violations:
        key = (v.path, v.rule, digest(v.text))
        counts[key] = counts.get(key, 0) + 1
    return counts


def parse_baseline(text: str) -> dict[Key, int]:
    counts: dict[Key, int] = {}
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        fields = line.split("\t")
        if len(fields) != 4 or not fields[3].isdigit():
            raise SystemExit(f"guard: {BASELINE}:{n}: expected path<TAB>rule<TAB>hash<TAB>count, got {line!r}")
        counts[(fields[0], fields[1], fields[2])] = int(fields[3])
    return counts


def format_baseline(counts: dict[Key, int]) -> str:
    rows = [f"{p}\t{r}\t{h}\t{c}" for (p, r, h), c in sorted(counts.items())]
    return "\n".join([BASELINE_HEADER, *rows]) + "\n"


def read_baseline(root: Path) -> dict[Key, int] | None:
    f = root / BASELINE
    return parse_baseline(f.read_text()) if f.is_file() else None


def check_suppressions(root: Path) -> list[str]:
    """A violation fails above its baseline count; a baseline entry above the current count is stale (spec §2.2)."""
    found = suppression_violations(root)
    allowed = read_baseline(root) or {}
    current = tally(found)
    errors: list[str] = []
    seen: dict[Key, int] = {}
    for v in found:
        key = (v.path, v.rule, digest(v.text))
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > allowed.get(key, 0):
            errors.append(f"{v.path}:{v.line}: {v.message}")
    for (path, rule, h), n in sorted(allowed.items()):
        now = current.get((path, rule, h), 0)
        if n > now:
            errors.append(
                f"{path}: stale baseline entry ({rule}, {n} baselined, {now} found): the debt was fixed or moved;"
                " run make scaffold-guard-prune"
            )
    return errors


def write_baseline(root: Path) -> int:
    f = root / BASELINE
    if f.exists():
        raise SystemExit(f"guard: {BASELINE} exists: it is created once. To shrink it, run make scaffold-guard-prune")
    counts = tally(suppression_violations(root))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(format_baseline(counts))
    return sum(counts.values())


def prune_baseline(root: Path) -> int:
    """The only command that shrinks the baseline: every entry drops to its current count, and never grows."""
    old = read_baseline(root)
    if old is None:
        raise SystemExit(f"guard: no {BASELINE}: run make scaffold-guard-baseline")
    current = tally(suppression_violations(root))
    new = {k: min(n, current.get(k, 0)) for k, n in old.items() if min(n, current.get(k, 0)) > 0}
    (root / BASELINE).write_text(format_baseline(new))
    return sum(old.values()) - sum(new.values())


def _commit_of(root: Path, ref: str) -> str | None:
    r = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() if r.returncode == 0 else None


def _baseline_at(root: Path, commit: str) -> str | None:
    r = subprocess.run(
        ["git", "show", f"{commit}:{BASELINE.as_posix()}"], cwd=root, capture_output=True, text=True, check=False
    )
    return r.stdout if r.returncode == 0 else None


def ratchet(root: Path, base_branch: str, before: str | None = None) -> tuple[bool, str]:
    """The growth check (spec §2.2 practice 2): seven cases, in order, and the first match wins. The HEAD side is
    the working-tree baseline, which is HEAD itself in CI (plan R3). The base: a usable push `before`, else
    origin/<base_branch>, else <base_branch> (plan R4)."""
    head = _commit_of(root, "HEAD")
    if head is None:
        return True, "ratchet: skipped, the repository has no commits yet"
    base = _commit_of(root, before) if before and not ZERO_SHA.fullmatch(before) else None
    base = base or _commit_of(root, f"origin/{base_branch}") or _commit_of(root, base_branch)
    if base is None:
        return False, (
            f"ratchet: cannot verify: the base branch {base_branch!r} resolves neither as origin/{base_branch} nor"
            f" as {base_branch}. Fetch it (git fetch origin {base_branch}); for a renamed default branch, run the"
            " scaffold update with --base-branch <name>, or"
            " copier update -a .copier-answers.scaffold.yml --trust --defaults -d base_branch=<name>"
        )
    if base == head:
        return True, "ratchet: base and HEAD are the same commit; ratchet enforced on pull requests and pushes only"
    at_base, here = _baseline_at(root, base), root / BASELINE
    if at_base is None and here.is_file():
        return True, f"ratchet: {BASELINE} is added by this change (the adoption)"
    if at_base is None:
        return False, "ratchet: no baseline: run make scaffold-guard-baseline"
    if not here.is_file():
        return False, f"ratchet: {BASELINE} was deleted; restore it: git checkout {base[:12]} -- {BASELINE}"
    was, now = sum(parse_baseline(at_base).values()), sum(parse_baseline(here.read_text()).values())
    if now > was:
        return False, (
            f"ratchet: {BASELINE} grew from {was} to {now} baselined suppressions; give the new suppression"
            " why: and until: instead"
        )
    return True, f"ratchet: {now} baselined suppressions (base: {was})"


def check_conflicts(root: Path) -> list[str]:
    grep = subprocess.run(
        ["git", "grep", "--untracked", "-z", "-nIE", CONFLICT_PATTERN],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if grep.returncode > 1:
        return [f"conflict-marker scan failed: {grep.stderr.strip()}"]
    errors = []
    # -z: path NUL line NUL text, so a ':' in a path stays part of the path (decision 0003 P4)
    for record in filter(None, grep.stdout.split("\n")):
        path, n, _ = record.split("\0", 2)
        errors.append(f"{path}:{n}: conflict marker left by a template update")
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"], cwd=root, capture_output=True, text=True, check=False
    )
    if diff.returncode != 0:
        return [*errors, f"conflict-marker scan failed: {diff.stderr.strip()}"]
    return errors + [f"{p}: unmerged (git status UU) — resolve it, then git add" for p in diff.stdout.splitlines()]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="guard.py", description=__doc__)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--write-baseline", action="store_true", help=f"create {BASELINE} once")
    mode.add_argument("--prune", action="store_true", help=f"remove fixed debt from {BASELINE}")
    ap.add_argument("--base-branch", help="the branch the ratchet compares with")
    ap.add_argument("--before", default="", help="the previous tip of a push (CI passes it); empty means none")
    args = ap.parse_args(argv)
    root = Path.cwd()
    if args.write_baseline:
        print(f"guard: wrote {BASELINE} with {write_baseline(root)} baselined suppression(s)")
        return 0
    if args.prune:
        print(f"guard: pruned {prune_baseline(root)} fixed suppression(s) from {BASELINE}")
        return 0
    errors = check_rules(root) + check_evidence(root) + check_suppressions(root) + check_conflicts(root)
    if args.base_branch:
        ok, message = ratchet(root, args.base_branch, args.before or None)
        if ok:
            print(message)
        else:
            errors.append(message)
    else:
        print("ratchet: not checked (no --base-branch)")
    for e in errors:
        print(f"GUARD: {e}")
    print(f"review-only rules: {review_only_count(root)}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
