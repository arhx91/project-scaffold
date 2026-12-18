# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Constitution, evidence, suppression (with its baseline and ratchet) and conflict-marker guard. Stdlib only."""

from __future__ import annotations

import argparse
import calendar
import hashlib
import importlib
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
# the sibling import below must not leave a __pycache__ in scripts/scaffold/ (S21)
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
inputs = importlib.import_module("inputs")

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
EVIDENCE_FILE = Path("scripts/scaffold/guard-evidence.lines")
EVIDENCE = Path(".review/evidence.md")
# The mutation helper writes this lock before it breaks a file and removes it after the restore. While it exists, the
# break can still be in the code, so the guard fails.
MUTATE_LOCK = Path(".review/mutate.lock")
RESTORE = "make scaffold-mutate-restore"
SLIM_FILE = Path("docs/scaffold/slim-paths.lines")
TEST_PATHS_FILE = Path("scripts/scaffold/guard-test-paths.lines")
# These variables change how git reads a pathspec: GIT_LITERAL_PATHSPECS=1 turns the :(glob) magic off without a word.
PATHSPEC_VARS = ("GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_LITERAL_PATHSPECS", "GIT_ICASE_PATHSPECS")
ID_TIMEOUT = 300  # seconds for one call of a pack's id checker
HOW_TO_COPY = "copy ids exactly as the test runner prints them"
# Hardening 18: an until: value that starts with a date expires. The shape is loose on purpose, so that 2026-12-1 or
# 2026-13 reaches the strict parse and fails as "not a date". A day-first date (31-12-2026) or a longer number
# (2026-12-011) does not match, so it stays an event.
UNTIL_DATE = re.compile(r"until:\s*(\d{4}-\d{1,2}(?:-\d{1,2})?)(?![\d-])")
STRICT_DATE = re.compile(r"(\d{4})-(\d{2})(?:-(\d{2}))?")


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


@dataclass(frozen=True)
class IdCheck:
    """One line of the evidence lines file (Hardening 43 e). A pack contributes it, so the core names no test runner.
    An empty `argv` means the ids are accepted but not checked."""

    pattern: re.Pattern[str]
    argv: tuple[str, ...]
    missing: frozenset[int]
    missing_text: re.Pattern[str] | None


@dataclass
class Block:
    """One `### test:` block of the evidence file: the line it starts on, its ids, and its keys."""

    start: int
    ids: list[str]
    keys: set[str] = field(default_factory=set)


def id_checks(root: Path) -> list[IdCheck]:
    checks = []
    for ln in _data_lines(root, EVIDENCE_FILE):
        fields = ln.split("\t")
        if len(fields) != 4:
            raise SystemExit(
                f"guard: {EVIDENCE_FILE}: expected 4 tab-separated fields"
                f" (id pattern, command, missing exit codes, missing text), got {ln!r}"
            )
        pattern, command, codes, text = fields
        if command == "-" and (codes, text) != ("-", "-"):
            raise SystemExit(f"guard: {EVIDENCE_FILE}: a line without a command has - in its last two fields: {ln!r}")
        if command != "-" and "-" in (codes, text):
            raise SystemExit(f"guard: {EVIDENCE_FILE}: a command needs its missing exit codes and missing text: {ln!r}")
        try:
            missing = frozenset(int(c) for c in codes.split(",")) if codes != "-" else frozenset()
        except ValueError:
            raise SystemExit(f"guard: {EVIDENCE_FILE}: an exit code is no integer: {ln!r}") from None
        try:
            pattern_rx, text_rx = re.compile(pattern), None if text == "-" else re.compile(text)
        except re.error as e:
            raise SystemExit(f"guard: {EVIDENCE_FILE}: bad regex: {e}: {ln!r}") from None
        argv = () if command == "-" else tuple(shlex.split(command))
        checks.append(IdCheck(pattern_rx, argv, missing, text_rx))
    return checks


def split_ids(text: str) -> list[str]:
    """The ids of a `### test:` header: comma-separated, but a comma inside `[...]` belongs to the id (a test
    parameter such as `t[a, b]`)."""
    ids, part, depth = [], "", 0
    for ch in text:
        if ch == "," and depth == 0:
            ids.append(part)
            part = ""
            continue
        if ch == "[":
            depth += 1
        elif ch == "]" and depth:
            depth -= 1
        part += ch
    ids.append(part)
    return [i.strip() for i in ids if i.strip()]


def _evidence_blocks(text: str) -> tuple[list[Block], list[str]]:
    """The blocks of the evidence file and its format errors: each block has `broken:` once, `red:` once or more (one
    per line of output), and `superseded:` at most once."""
    required = {"broken", "red"}
    allowed = required | {"superseded"}
    blocks: list[Block] = []
    errors: list[str] = []
    seen: set[str] = set()  # the keys of the open block that have a value

    def close_block() -> None:
        if blocks and not required <= seen:
            missing = ", ".join(sorted(required - seen))
            errors.append(f"evidence block at line {blocks[-1].start}: missing {missing}")

    for n, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if line.startswith("### test:"):
            close_block()
            ids = split_ids(line.removeprefix("### test:"))
            blocks.append(Block(n, ids))
            seen = set()
            if not ids:
                errors.append(f"evidence line {n}: '### test:' needs an id")
            continue
        key, _, value = line.partition(":")
        if not blocks or key not in allowed:
            errors.append(f"evidence line {n}: only 'broken:', 'red:' and 'superseded:' lines are allowed: {line[:60]}")
            continue
        block = blocks[-1]
        # counted with or without a value: a second one is a duplicate, except for red:
        if key in block.keys and key != "red":
            errors.append(f"evidence block at line {block.start}: duplicate '{key}:'")
        elif value.strip():
            seen.add(key)
        else:
            errors.append(f"evidence line {n}: empty value for '{key}'")
        block.keys.add(key)
    close_block()
    return blocks, errors


def _last_line(r: subprocess.CompletedProcess) -> str:
    """The last non-empty stderr line, else the last non-empty stdout line."""
    for stream in (r.stderr, r.stdout):
        lines = [ln.strip() for ln in (stream or "").splitlines() if ln.strip()]
        if lines:
            return lines[-1]
    return ""


def _run_ids(
    check: IdCheck, ids: list[str], root: Path, run: Callable[..., subprocess.CompletedProcess]
) -> subprocess.CompletedProcess | str:
    """One call of the pack's checker. Returns the result, or the reason it gave none."""
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}  # the checker uses the project's own env
    try:
        return run(
            [*check.argv, *ids],
            cwd=root,
            env=env,
            capture_output=True,
            text=True,
            timeout=ID_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"timed out after {ID_TIMEOUT}s"
    except OSError as e:
        return f"could not start: {e}"


def _cannot_check(check: IdCheck, result: subprocess.CompletedProcess | str, test_id: str | None = None) -> str:
    """One "cannot check" error. `test_id` names the id when the failing call checked that id alone."""
    command = shlex.join(check.argv)
    which = f" (id: {test_id})" if test_id else ""
    if isinstance(result, str):
        return f"evidence ids: cannot check: {command} {result}{which}"
    return f"evidence ids: cannot check: {command} exited {result.returncode}: {_last_line(result)}{which}"


def _missing_ids(
    check: IdCheck, ids: list[str], root: Path, run: Callable[..., subprocess.CompletedProcess]
) -> tuple[list[str], str | None]:
    """The ids the pack's checker reports missing, and one "cannot check" error when it could not answer. All ids go
    in one call. Only when that call exits with a missing code does each id get its own call. An id is missing only
    when its call exits with a missing code and prints the missing text: the same code can also mean a usage error."""
    batch = _run_ids(check, ids, root, run)
    if isinstance(batch, str):
        return [], _cannot_check(check, batch)
    if batch.returncode == 0:
        return [], None
    if batch.returncode not in check.missing:
        return [], _cannot_check(check, batch)
    missing: list[str] = []
    for i in ids:
        r = _run_ids(check, [i], root, run)
        if isinstance(r, str):
            return missing, _cannot_check(check, r, i)
        if r.returncode == 0:
            continue
        says_missing = check.missing_text is not None and check.missing_text.search(f"{r.stdout}\n{r.stderr}")
        if r.returncode not in check.missing or not says_missing:
            # a usage error, or a failure the checker does not explain: stop at the first one
            return missing, _cannot_check(check, r, i)
        missing.append(i)
    if not missing:  # every id exists on its own, so the batch failed for another reason
        return [], _cannot_check(check, batch)
    return missing, None


def _owner(checks: list[IdCheck], test_id: str) -> IdCheck | None:
    return next((c for c in checks if c.pattern.search(test_id)), None)


def _changed(root: Path, base: str | None, base_branch: str | None, blocks: int) -> tuple[set[str] | None, str]:
    """The files this change touches, and the diff part of the status line. None when the diff cannot be read, or
    when no block names an id that a command checks (`blocks` is that number), so there is nothing to compare."""
    if base is None:
        return None, f"diff not checked ({'base branch not found' if base_branch else 'no base branch'})"
    if not blocks:
        return None, "diff not checked (no checked ids)"
    try:
        return set(inputs.changed(root, [], base)), "diff checked"
    except SystemExit:
        return None, "diff not checked (no merge base with the base branch)"


def check_evidence(
    root: Path,
    base: str | None = None,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    *,
    base_branch: str | None = None,
    text: str | None = None,
) -> tuple[list[str], str]:
    """Validate .review/evidence.md (Hardening 18, 43 d and e): the block format, then each id against the pack line
    that owns it, then the diff. A block with `superseded:` is checked for its keys only. Returns the errors and one
    status line. `base` is the commit the change is diffed against. None leaves the diff unchecked. `base_branch` is
    the branch `base` was resolved from: with a branch but no base, the status says the branch was not found. `text`
    is checked in place of the file, so the mutation helper can check one block before it writes it. The file need
    not exist then: the first block a project writes has no file yet."""
    if text is None:
        f = root / EVIDENCE
        if not f.exists():
            return [], f"evidence: not checked (no {EVIDENCE})"
        text = f.read_text()
    blocks, errors = _evidence_blocks(text)
    live = [b for b in blocks if "superseded" not in b.keys]
    head = f"evidence: {len(blocks)} blocks ({len(blocks) - len(live)} superseded)"
    checks = id_checks(root)
    if not checks:
        return errors, f"{head}, ids not checked (no pack knows test ids), diff not checked"
    owned: dict[int, list[str]] = {}  # index of the owning check -> its ids, in order and once each
    unchecked: set[str] = set()
    commanded: dict[int, list[str]] = {}  # block start -> its ids that a command checks
    where: dict[str, list[int]] = {}  # id -> the start lines of the live blocks that name it
    for b in live:
        for i in b.ids:
            owner = _owner(checks, i)
            if owner is None:
                errors.append(
                    f"evidence block at line {b.start}: {i} is not a test id this project's packs know ({HOW_TO_COPY})"
                )
            elif not owner.argv:
                unchecked.add(i)
            else:
                ids = owned.setdefault(checks.index(owner), [])
                if i not in ids:
                    ids.append(i)
                commanded.setdefault(b.start, []).append(i)
                where.setdefault(i, []).append(b.start)
    for index, ids in owned.items():
        missing, failure = _missing_ids(checks[index], ids, root, run)
        for i in missing:
            for start in where[i]:
                errors.append(
                    f"evidence block at line {start}: test id not found: {i} ({HOW_TO_COPY}, escapes included)"
                )
        if failure:
            errors.append(failure)
    changed, diff = _changed(root, base, base_branch, len(commanded))
    if changed is not None:
        for start, ids in commanded.items():
            if not {i.split("::", 1)[0] for i in ids} & changed:
                errors.append(
                    f"evidence block at line {start}: names no test from a file this change touches; replace the"
                    " block, or add superseded: <why> if a fix round made it stale"
                )
    checked = sum(len(ids) for ids in owned.values())
    status = f"{head}, {checked} ids checked"
    if unchecked:
        status += f", {len(unchecked)} not checked (no pack checks them)"
    return errors, f"{status}, {diff}"


@dataclass(frozen=True)
class SlimEntry:
    """One entry of the slim paths file: a git glob pathspec, and why the code it matches is low-risk."""

    line: int
    pattern: str
    why: str


def parse_slim(text: str) -> tuple[list[SlimEntry], list[str]]:
    """The entries of the slim paths file and its format errors. An entry is a pattern, whitespace, then
    `why: <reason>`. A `#` line is a comment, and blank lines are skipped. The strip also drops a CRLF ending."""
    name = SLIM_FILE.name
    entries: list[SlimEntry] = []
    errors: list[str] = []
    for n, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        pattern, *rest_part = line.split(None, 1)  # at the first run of whitespace: a pattern holds no space
        rest = rest_part[0] if rest_part else ""
        if not rest.startswith("why:") and "why:" in rest:
            # the why: comes later, so a space cut the pattern. A ? matches a space in a git glob (probe 2026-12-12)
            errors.append(f"{name}:{n}: a pattern cannot hold a space; write ? for it, for example My?Docs/**")
        elif not rest.startswith("why:"):
            errors.append(f"{name}:{n}: add why: <reason> after the pattern")
        elif not (why := rest.removeprefix("why:").lstrip()):
            errors.append(f"{name}:{n}: the why: is empty; say why this code is low-risk")
        else:
            entries.append(SlimEntry(n, pattern, why))
    return entries, errors


def glob_files(root: Path, pattern: str) -> set[str] | str:
    """The files that git sees and that the pattern matches as a glob pathspec: tracked files, and untracked files
    that git does not ignore. On a git error, the last line git printed (a str, never an empty set)."""
    env = {k: v for k, v in os.environ.items() if k not in PATHSPEC_VARS}
    r = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", f":(glob){pattern}"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if r.returncode:
        return _last_line(r) or f"git exited {r.returncode}"
    # --cached also lists a tracked file that was deleted in the working tree: it is no file
    return {p for p in r.stdout.split("\0") if p and (root / p).is_file()}


def _git_lines(root: Path, *args: str) -> set[str]:
    """The NUL-separated paths of one git call, or no paths when git fails."""
    r = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False)
    return set(filter(None, r.stdout.split("\0"))) if r.returncode == 0 else set()


def _moved_to_slim(root: Path, base: str, slim: set[str]) -> int:
    """How many files that existed before this change become slim because the change edits the slim paths file. Files
    the change adds are not counted: an entry written for new code moves nothing."""
    r = subprocess.run(["git", "merge-base", base, "HEAD"], cwd=root, capture_output=True, text=True, check=False)
    if r.returncode:
        return 0
    fork = r.stdout.strip()
    old_entries, _ = parse_slim(_baseline_at(root, fork, SLIM_FILE) or "")
    before: set[str] = set()
    for e in old_entries:
        if not e.pattern.startswith(":") and isinstance(found := glob_files(root, e.pattern), set):
            before |= found
    added = _git_lines(root, "diff", "--name-only", "-z", "--diff-filter=A", fork) | _git_lines(
        root, "ls-files", "-z", "--others", "--exclude-standard"
    )
    return len(slim - before - added)


def tier_status(root: Path, base: str | None, base_branch: str | None) -> tuple[list[str], list[str]]:
    """The tier of this change: each changed file is a test (by the packs' test paths), else slim (by the slim paths
    file), else full. Returns the errors of the slim paths file, then the output lines: the `tier:` line first, then
    the notes. The file is checked first, so its errors show even without a base."""
    name = SLIM_FILE.name
    entries, errors = parse_slim(_text_or_none(root / SLIM_FILE) or "")
    every: set[str] | str | None = None  # every file git sees, read only when an entry needs it
    slim: set[str] = set()
    notes: list[str] = []
    for e in entries:
        if e.pattern.startswith(":"):
            # under :(glob) a magic pattern matches nothing and git exits 0, so it would fail without a word
            errors.append(f"{name}:{e.line}: a pattern cannot start with ':' (git pathspec magic)")
            continue
        found = glob_files(root, e.pattern)
        if isinstance(found, str):
            errors.append(
                f"{name}:{e.line}: git refuses the pattern {e.pattern}: {found}; write a path inside the repository"
            )
            continue
        if not found:
            notes.append(f"tier note: {name}:{e.line} matches no file yet")
            continue
        if every is None:
            every = glob_files(root, "**")
        if found == every:
            errors.append(f"{name}:{e.line}: {e.pattern} matches every file; list the low-risk folders instead")
            continue
        slim |= found
    if base is None:
        why = "base branch not found" if base_branch else "no base branch"
        return errors, [f"tier: not computed ({why})", *notes]
    try:
        changed = set(inputs.changed(root, [], base))
    except SystemExit:
        return errors, ["tier: not computed (no merge base with the base branch)", *notes]
    tests: set[str] = set()
    for pattern in (ln.strip() for ln in _data_lines(root, TEST_PATHS_FILE)):
        found = glob_files(root, pattern)
        if isinstance(found, str):
            errors.append(f"{TEST_PATHS_FILE}: git refuses the pattern {pattern}: {found}")
        else:
            tests |= found
    n_test = len(changed & tests)
    n_slim = len((changed - tests) & slim)
    line = f"tier: {n_slim} slim, {len(changed) - n_test - n_slim} full, {n_test} test"
    if SLIM_FILE.as_posix() in changed and (moved := _moved_to_slim(root, base, slim)):
        line += f"; {name} moves {moved} existing file{'' if moved == 1 else 's'} to slim"
    return errors, [line, *notes]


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


def until_day(value: str) -> date | None:
    """The last day a dated `until:` covers: the day itself, or the last day of a `YYYY-MM` month. None when the value
    is no real date (`2026-02-30`, `2026-13`, or a one-digit month or day such as `2026-12-1`)."""
    m = STRICT_DATE.fullmatch(value)
    if not m:
        return None
    year, month = int(m[1]), int(m[2])
    try:
        if m[3]:
            return date(year, month, int(m[3]))
        date(year, month, 1)  # raises for a month or year that does not exist
        return date(year, month, calendar.monthrange(year, month)[1])
    except ValueError:
        return None


def until_violation(rel: str, n: int, line: str, hit: re.Match[str], today: date) -> Violation | None:
    """The date check of a compliant suppression (Hardening 18). `hit` is the rule's match on the line. The date is read
    after the marker, so a string literal earlier on the line cannot supply it. Only when no `until:` follows the
    marker does the search start at the last `why:` before it, because a SQL suppression puts its `why:` and `until:`
    in a block comment before the marker. A value that does not start with a date names an event, and review checks
    it."""
    region = line[hit.end() :]
    if "until:" not in region:
        why = line.rfind("why:", 0, hit.start())
        if why < 0:
            return None
        region = line[why:]
    m = UNTIL_DATE.search(region)
    if not m:
        return None
    value = m[1]
    last = until_day(value)
    if last is None:
        return Violation(rel, n, "until-date", f"until: {value} is not a date (YYYY-MM-DD or YYYY-MM)", line.strip())
    if last < today:
        message = f"suppression expired: until: {value} is past (UTC); fix the debt or set a new until:"
        return Violation(rel, n, "until-date", message, line.strip())
    return None


def suppression_violations(root: Path, today: date | None = None) -> list[Violation]:
    """`today` is the UTC date that dated `until:` values are compared with. None means the current UTC date."""
    today = today or datetime.now(UTC).date()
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
            dated: Violation | None = None
            for r in applicable:
                if not (hit := r.match.search(line)):
                    continue
                if not (r.unless and r.unless.search(line)):
                    found.append(Violation(rel, n, r.id, r.message, line.strip()))
                elif dated is None:  # a compliant suppression: its until: date is checked, once per line
                    dated = until_violation(rel, n, line, hit, today)
            if dated:
                found.append(dated)
    return found


BASELINE = Path(".scaffold/guard.baseline")
BASELINE_HEADER = (
    "# guard baseline (spec §2.2): path<TAB>rule<TAB>sha256(stripped line)[:12]<TAB>count."
    " Created once; only make scaffold-guard-prune shrinks it."
)
Key = tuple[str, str, str]
ZERO_SHA = re.compile(r"0+")
# written by --rebaseline-pack (spec §3.5): the header that lets ratchet case 4b pass the change that adds a pack
REBASELINED = re.compile(r"^# rebaselined for pack (\S+)$", re.MULTILINE)
ANSWERS_FILE = Path(".copier-answers.scaffold.yml")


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


def format_baseline(counts: dict[Key, int], previous: str = "") -> str:
    """`previous`: the file this replaces. Its `# rebaselined for pack` lines carry over, once each (S8)."""
    notes = [f"# rebaselined for pack {p}" for p in dict.fromkeys(REBASELINED.findall(previous))]
    rows = [f"{p}\t{r}\t{h}\t{c}" for (p, r, h), c in sorted(counts.items())]
    return "\n".join([BASELINE_HEADER, *notes, *rows]) + "\n"


def read_baseline(root: Path) -> dict[Key, int] | None:
    f = root / BASELINE
    return parse_baseline(f.read_text()) if f.is_file() else None


def check_suppressions(root: Path, today: date | None = None) -> list[str]:
    """A violation fails above its baseline count; a baseline entry above the current count is stale (spec §2.2).
    `today`: as in `suppression_violations`."""
    found = suppression_violations(root, today)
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
    (root / BASELINE).write_text(format_baseline(new, (root / BASELINE).read_text()))
    return sum(old.values()) - sum(new.values())


def rebaseline_pack(root: Path, pack: str) -> int:
    """A new pack's rules replace the core rule for its extensions (spec §3.5): the debt in those files moves to the
    pack rules. Drop their entries, add their current tally, and mark the file for ratchet case 4b."""
    f = root / BASELINE
    if not f.is_file():
        raise SystemExit(f"guard: no {BASELINE}: run make scaffold-guard-baseline")
    text = f.read_text()
    exts = tuple(e for r in pack_rules(root) for e in r.extensions)
    if not exts:
        raise SystemExit(f"guard: no pack rule in {RULES_FILE} covers an extension: nothing to rebaseline for {pack}")
    kept = {k: n for k, n in parse_baseline(text).items() if not k[0].endswith(exts)}
    moved = tally([v for v in suppression_violations(root) if v.path.endswith(exts)])
    f.write_text(format_baseline({**kept, **moved}, f"{text}\n# rebaselined for pack {pack}\n"))
    return sum(moved.values())


def _commit_of(root: Path, ref: str) -> str | None:
    r = subprocess.run(
        ["git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    return r.stdout.strip() if r.returncode == 0 else None


def _baseline_at(root: Path, commit: str, path: Path = BASELINE) -> str | None:
    r = subprocess.run(
        ["git", "show", f"{commit}:{path.as_posix()}"], cwd=root, capture_output=True, text=True, check=False
    )
    return r.stdout if r.returncode == 0 else None


def guard_total(text: str) -> int:
    return sum(parse_baseline(text).values())


def bouncer_total(text: str) -> int:
    return len(json.loads(text)["failures"])


@dataclass(frozen=True)
class Remedy:
    """The fix a failing ratchet names (S6): `missing` for case 5 (no baseline anywhere), `grown` for case 7. Case 6
    names its own fix, a checkout of `path` from the base."""

    missing: str
    grown: str


GUARD_REMEDY = Remedy("run make scaffold-guard-baseline", "give the new suppression why: and until: instead")


def _text_or_none(f: Path) -> str | None:
    return f.read_text() if f.is_file() else None


def _without_paths(text: str, exts: tuple[str, ...]) -> str:
    """The baseline text without the entries whose path ends with one of `exts` (comment lines stay)."""
    if not exts:
        return text
    keep = [ln for ln in text.splitlines() if ln.startswith("#") or not ln.split("\t", 1)[0].endswith(exts)]
    return "\n".join(keep) + "\n"


def _answer_packs(text: str | None) -> set[str]:
    """`packs` from a copier answers file, which copier writes as a block list. Stdlib only: no YAML parser."""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("packs:"):
            continue
        flow = line.removeprefix("packs:").strip()
        if flow.startswith("["):
            return {p.strip().strip("'\"") for p in flow.strip("[]").split(",") if p.strip()}
        items = []
        for item in lines[i + 1 :]:
            if not item.lstrip().startswith("- "):
                break
            items.append(item.lstrip()[2:].strip().strip("'\""))
        return set(items)
    return set()


def ratchet(
    root: Path,
    base_branch: str,
    before: str | None = None,
    *,
    path: Path = BASELINE,
    total: Callable[[str], int] = guard_total,
    noun: str = "baselined suppressions",
    remedy: Remedy = GUARD_REMEDY,
) -> tuple[bool, str]:
    """The growth check (spec §2.2 practice 2) on any baseline file: seven cases in order, and the first match wins.
    In a change that adds a pack (4b), case 7 sees only the entries that no pack rule covers, and its counts say so.
    A baseline that `total` cannot read is red ("cannot read", G3). The HEAD side is the working-tree file, which is
    HEAD itself in CI (plan R3). The base: a usable push `before`, else origin/<base_branch>, else <base_branch>
    (plan R4)."""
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
            " copier update --vcs-ref=:current: -a .copier-answers.scaffold.yml --trust --defaults"
            " -d base_branch=<name> (--vcs-ref=:current: keeps the template version)"
        )
    if base == head:
        return True, "ratchet: base and HEAD are the same commit; ratchet enforced on pull requests and pushes only"
    at_base, here = _baseline_at(root, base, path), root / path
    if at_base is None and here.is_file():
        return True, f"ratchet: {path} is added by this change (the adoption)"
    if at_base is None:
        return False, f"ratchet: no baseline: {remedy.missing}"
    if not here.is_file():
        return False, f"ratchet: {path} was deleted; restore it: git checkout {base[:12]} -- {path}"
    here_text = here.read_text()
    # 4b (S5, G1): a re-baseline for a pack that this change adds to the answers file exempts the pack-covered
    # entries; the rest still goes through case 7. Residual: the pack-adding change still absorbs new debt in
    # pack-covered files, so add a pack in a change that does nothing else.
    arrived = _answer_packs(_text_or_none(root / ANSWERS_FILE)) - _answer_packs(_baseline_at(root, base, ANSWERS_FILE))
    marked = set(REBASELINED.findall(here_text)) - set(REBASELINED.findall(at_base))
    new_packs = sorted(marked & arrived)
    exempt = tuple(e for r in pack_rules(root) for e in r.extensions) if new_packs else ()
    totals: list[int] = []
    for side, text in ((f"{path} at {base[:12]}", at_base), (str(path), here_text)):
        try:
            totals.append(total(_without_paths(text, exempt)))
        except (json.JSONDecodeError, KeyError, TypeError) as e:
            return False, f"ratchet: cannot read {side}: {type(e).__name__}: {e}"
    was, now = totals
    if now > was:
        part = f" (outside the files of pack {', '.join(new_packs)})" if exempt else ""
        return False, f"ratchet: {path} grew from {was} to {now} {noun}{part}; {remedy.grown}"
    if new_packs:
        return True, f"ratchet: {path} re-baselined for pack {new_packs[0]} by this change"
    return True, f"ratchet: {now} {noun} (base: {was})"


def check_mutation_lock(root: Path) -> list[str]:
    """One error while the mutation lock exists: a break that was never restored must not pass the guard. The lock
    names the broken file. A lock the guard cannot read still fails, and the error names the lock."""
    try:
        data = json.loads((root / MUTATE_LOCK).read_text())
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:  # ValueError covers bad JSON and bytes that are not UTF-8
        return [f"cannot read {MUTATE_LOCK} ({type(e).__name__}); a mutation is likely still applied ({RESTORE})"]
    file = data.get("file") if isinstance(data, dict) else None
    if not isinstance(file, str) or not file:
        return [f"{MUTATE_LOCK} names no file; a mutation is likely still applied ({RESTORE})"]
    return [f"a mutation is still applied in {file} ({RESTORE})"]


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
    mode.add_argument("--rebaseline-pack", metavar="PACK", help=f"move the debt a new pack's rules cover in {BASELINE}")
    mode.add_argument(
        "--tier", action="store_true", help=f"print only the tier of the change and the errors of {SLIM_FILE}; exit 0"
    )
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
    if args.rebaseline_pack:
        n = rebaseline_pack(root, args.rebaseline_pack)
        print(
            f"guard: rebaselined {BASELINE} for pack {args.rebaseline_pack}: {n} baselined suppression(s) in its files"
        )
        return 0
    base = inputs.resolve_base(root, args.base_branch, args.before or None) if args.base_branch else None
    tier_errors, tier_lines = tier_status(root, base, args.base_branch)
    if args.tier:
        # exit 0 even with errors: only a crash exits non-zero, so a caller can tell "the guard failed" apart
        for line in [*tier_lines, *(f"GUARD: {e}" for e in tier_errors)]:
            print(line)
        return 0
    evidence_errors, evidence_status = check_evidence(root, base, base_branch=args.base_branch)
    print(evidence_status)
    for line in tier_lines:
        print(line)
    errors = (
        check_rules(root)
        + evidence_errors
        + tier_errors
        + check_suppressions(root)
        + check_conflicts(root)
        + check_mutation_lock(root)
    )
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
