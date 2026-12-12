# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Mutation helper: apply one plan-named break, run the tests it names, restore the file, and write the evidence block.
Stdlib only."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any

HERE = Path(__file__).resolve().parent
# the sibling import below must not leave a __pycache__ in scripts/scaffold/ (S21)
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
guard = importlib.import_module("guard")
inputs = importlib.import_module("inputs")

MUTATIONS = Path(".review/mutations.md")
# The seed is the team's file and the owned file is the scaffold's. A seed line comes first, so it wins over a pack line
# for the ids that both patterns match.
SEED_RUNNER = Path("docs/scaffold/mutate-runner.lines")
OWNED_RUNNER = Path("scripts/scaffold/mutate-runner.lines")
# A break never goes into the helper's own files: a broken helper cannot restore itself. guard.py and inputs.py count
# as the helper's: mutate.py imports guard, and guard imports inputs. A break that a kill leaves in either one stops the
# restore at import, or switches off the guard check that flags a forgotten break.
OWN_FILES = (
    Path("scripts/scaffold/mutate.py"),
    Path("scripts/scaffold/guard.py"),
    Path("scripts/scaffold/inputs.py"),
    OWNED_RUNNER,
    SEED_RUNNER,
)
REVIEW = Path(".review")
BACKUPS = REVIEW / "mutate-backup"
DROP = f"{guard.RESTORE} SCAFFOLD_MUTATE_DROP=1"
# atomic_write's temp file is .<name>.scaffold-mutate-<8 characters of mkstemp>.tmp. The marker lets restore remove
# the temp file of a killed write and nothing else: a user's .calc.py.notes.tmp or the temp file of a sibling
# calc.py.x never matches. If Python changes the 8 characters, restore misses a temp file; it never deletes a wrong one.
TEMP_MARK = "scaffold-mutate-"
TEMP_RANDOM = r"[a-z0-9_]{8}"

HEADER = re.compile(r"^### mutation:(?P<name>.*)$")
# SCAFFOLD_MUTATE splits names at commas, so a name holds only these characters
NAME = re.compile(r"[A-Za-z0-9_.-]+")
KEY = re.compile(r"^(?P<key>file|tests|broken):(?P<value>.*)$")
BLOCK_KEY = re.compile(r"^(?P<key>old|new):\s*$")
# An opening fence can carry an info string such as ```sql. A closing fence is backticks alone.
OPEN_FENCE = re.compile(r"^(?P<ticks>`{3,})[^`]*$")
CLOSE_FENCE = re.compile(r"^(?P<ticks>`{3,})\s*$")
KEYS = ("file", "tests", "broken", "old", "new")
KEY_FIX = {
    "file": "add file: <path from the repository root>",
    "tests": "add tests: <the test ids the break turns red, comma-separated>",
    "broken": "add broken: <what the break does, for the evidence block>",
    "old": "add old: and a fenced block with the text to break",
    "new": "add new: and a fenced block with the broken text",
}
# The two tokens of a runner command. They are replaced in one pass, so an id that holds `{file}` stays as it is.
TOKENS = re.compile(r"\{ids\}|\{file\}")


@dataclass(frozen=True)
class Mutation:
    """One `### mutation:` section of the mutation file. `line` is the line of its header."""

    name: str
    line: int
    file: str
    tests: list[str]
    broken: str
    old: str
    new: str


@dataclass(frozen=True)
class RunnerLine:
    """One runner line: which ids it owns, how to run them, and how to read the result. `where` is `<file>:<line>`.
    `full` is None when the line has no full command (`-`)."""

    where: str
    pattern: re.Pattern[str]
    named: str
    full: str | None
    result: re.Pattern[str]


def parse_mutations(text: str) -> tuple[list[Mutation], list[str]]:
    """The mutations of the mutation file and its format errors. Each error is `mutations.md:<line>: <problem>; <fix>`.
    The whole file is read, so one run reports every error."""
    lines = text.replace("\r\n", "\n").split("\n")
    mutations: list[Mutation] = []
    errors: list[str] = []
    names: set[str] = set()
    # the open section: its name, its header line, its keys with their values, and the error count at its start
    name, start, before = "", 0, 0
    values: dict[str, str] = {}

    def error(n: int, problem: str, fix: str) -> None:
        errors.append(f"{MUTATIONS.name}:{n}: {problem}; {fix}")

    def close_section() -> None:
        if not start:
            return
        for key in KEYS:
            if key not in values:
                error(start, f"mutation {name} has no {key}:", KEY_FIX[key])
        names.add(name)
        if len(errors) > before:  # a section with an error gives no mutation
            return
        tests = guard.split_ids(values["tests"])
        mutations.append(Mutation(name, start, values["file"], tests, values["broken"], values["old"], values["new"]))

    i = 0
    while i < len(lines):
        n, line = i + 1, lines[i]
        i += 1
        if not line.strip():
            continue
        if header := HEADER.match(line):
            close_section()
            name, start, before, values = header["name"].strip(), n, len(errors), {}
            if not name:
                error(n, "a mutation has no name", "write ### mutation: <name>")
            elif not NAME.fullmatch(name):
                error(
                    n,
                    f"the mutation name {name} holds a character other than letters, digits, _, - and .",
                    "rename it with only those characters, because SCAFFOLD_MUTATE splits names at commas",
                )
            elif name in names:
                error(n, f"duplicate mutation name {name}", "give each mutation its own name")
            continue
        if not start:
            fix = "start each mutation with ### mutation: <name>"
            # an indented copy of a mutation, for example from a list item: every line is in the file, one column late
            text = line.strip()
            if line[0].isspace() and (
                text.startswith("### mutation:") or KEY.match(text) or BLOCK_KEY.match(text) or OPEN_FENCE.match(text)
            ):
                fix += "; start the line in column 0"
            error(n, "text before the first mutation", fix)
            continue
        if key := KEY.match(line):
            k, value = key["key"], key["value"].strip()
            if k in values:
                error(n, f"repeated {k}: in mutation {name}", f"keep one {k}: line")
                continue
            if not value or (k == "tests" and not guard.split_ids(value)):
                error(n, f"empty {k}: in mutation {name}", KEY_FIX[k])
            values[k] = value
            continue
        if block := BLOCK_KEY.match(line):
            k = block["key"]
            # the fenced block starts on the next line that is not blank
            while i < len(lines) and not lines[i].strip():
                i += 1
            fence = OPEN_FENCE.match(lines[i]) if i < len(lines) else None
            if not fence:
                error(n, f"{k}: in mutation {name} has no fenced block", f"put a line of ``` after {k}:")
                continue
            ticks, opened = fence["ticks"], i + 1
            body: list[str] = []
            i += 1
            while i < len(lines):
                close = CLOSE_FENCE.match(lines[i])
                if close and close["ticks"] == ticks:
                    break
                body.append(lines[i])
                i += 1
            else:
                error(opened, f"the fence of {k}: in mutation {name} is not closed", f"close it with a line of {ticks}")
                continue
            i += 1  # past the closing fence
            content = "\n".join(body)
            if k in values:
                error(n, f"repeated {k}: in mutation {name}", f"keep one {k}: block")
                continue
            if k == "old" and not content:
                error(n, f"empty old: in mutation {name}", "put the text to break between the fences")
            values[k] = content
            continue
        error(n, f"an unknown line in mutation {name}", "use file:, tests:, broken:, old: or new:")
    close_section()
    # a missing key is found when its section closes, so sort the errors back into line order
    errors.sort(key=lambda e: int(e.split(":", 2)[1]))
    return mutations, errors


def parse_runner(text: str, rel: str) -> tuple[list[RunnerLine], list[str]]:
    """The runner lines of one file and their errors, each as `<rel>:<line>: <problem>; <fix>`. Blank lines and
    comment lines (`#`) are skipped."""
    lines: list[RunnerLine] = []
    errors: list[str] = []
    for n, raw in enumerate(text.splitlines(), start=1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        where = f"{rel}:{n}"
        fields = raw.split("\t")
        if len(fields) != 4:
            errors.append(
                f"{where}: expected 4 tab-separated fields, found {len(fields)};"
                " separate the id pattern, the named command, the full command and the result regex with one TAB"
            )
            continue
        pattern, named, full, result = fields
        line_errors: list[str] = []
        try:
            pattern_rx = re.compile(pattern)
        except re.error as e:
            line_errors.append(f"{where}: the id pattern does not compile ({e}); fix the regex")
        try:
            result_rx = re.compile(result)
        except re.error as e:
            line_errors.append(f"{where}: the result regex does not compile ({e}); fix the regex")
        else:
            for group in ("kind", "id"):
                if group not in result_rx.groupindex:
                    line_errors.append(
                        f"{where}: the result regex has no {group} group; add (?P<{group}>...) to the result regex"
                    )
        if "{ids}" not in named:
            line_errors.append(f"{where}: the named command has no {{ids}}; add {{ids}} where the test ids go")
        if not full.strip():
            line_errors.append(f"{where}: the full command is empty; write - when the line has no full command")
        if line_errors:
            errors += line_errors
            continue
        lines.append(RunnerLine(where, pattern_rx, named, None if full == "-" else full, result_rx))
    return lines, errors


def runner_lines(root: Path) -> tuple[list[RunnerLine], list[str]]:
    """The seed lines first, then the owned lines, so a seed line wins. A file that does not exist adds no line.
    A seed line with the same id pattern as a pack line replaces that pack line whole. Full mode runs every line's full
    command, so the replacement lets a seed line whose full command is - stop the pack's second full suite."""
    lines: list[RunnerLine] = []
    errors: list[str] = []
    for rel in (SEED_RUNNER, OWNED_RUNNER):
        f = root / rel
        if f.is_file():
            more, problems = parse_runner(f.read_text(encoding="utf-8"), rel.as_posix())
            if rel == OWNED_RUNNER:
                seeded = {ln.pattern.pattern for ln in lines}
                more = [ln for ln in more if ln.pattern.pattern not in seeded]
            lines += more
            errors += problems
    return lines, errors


def owner(lines: list[RunnerLine], test_id: str) -> RunnerLine | None:
    """The first line whose id pattern matches the id, or None when no line owns it."""
    return next((ln for ln in lines if ln.pattern.search(test_id)), None)


def command(template: str, ids: list[str], file: str) -> str:
    """The template with `{ids}` and `{file}` replaced, each value quoted for the shell. Other braces stay as they are,
    for example a JSON option."""
    values = {"{ids}": " ".join(shlex.quote(i) for i in ids), "{file}": shlex.quote(file)}
    return TOKENS.sub(lambda m: values[m.group()], template)


class MutateError(Exception):
    """A refusal. The message is one line that names the problem and its fix."""


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _backup_of(rel: str) -> Path:
    """The backup path of a file, from the repository root: src/calc.py backs up to src__calc.py."""
    return BACKUPS / rel.replace("/", "__")


def _same(a: Path, b: Path) -> bool:
    """Whether two paths are the same file or folder. samefile also catches another spelling of a name on a file
    system that ignores case (macOS)."""
    try:
        return a == b or os.path.samefile(a, b)
    except OSError:  # one of the two does not exist
        return False


def _target(root: Path, rel: str) -> tuple[Path, str]:
    """The file a mutation breaks, and its path from the root. Refuses a path outside the root, under .review/, one of
    the helper's own files, a symlink, and a file that does not exist."""
    top = root.resolve()
    path = (top / rel).resolve()
    if not path.is_relative_to(top):
        raise MutateError(f"{rel} is outside the repository; write file: as a path from the repository root")
    # .review/ holds the lock, the backups and the evidence: a break there destroys the way back
    if any(_same(p, top / REVIEW) for p in (path, *path.parents)):
        raise MutateError(f"{rel} is under {REVIEW}/; break a file of the project, not a review file")
    if any(_same(path, top / own) for own in OWN_FILES):
        raise MutateError(f"{rel} is a file of the mutation helper; break a file of the project")
    # os.replace on a symlink puts a regular file in place of the link, and the file it points to stays unbroken
    if (top / rel).is_symlink():
        raise MutateError(f"{rel} is a symlink; write file: as the path of the file it points to")
    if not path.is_file():
        raise MutateError(f"{rel} does not exist or is not a file; write file: as the path of an existing file")
    return path, path.relative_to(top).as_posix()


def _present(path: Path) -> bool:
    """Whether a path exists, a dangling symlink included: the lock and a backup are never written over."""
    return path.exists() or path.is_symlink()


def _create(path: Path, data: bytes) -> None:
    """Write a new file, and fail if it exists: the lock and a backup are never overwritten. fsync puts the bytes on
    disk before the next step trusts them."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def atomic_write(path: Path, data: bytes) -> None:
    """Replace the bytes of an existing file in one step. A kill during the write leaves either the old or the new
    bytes: the new bytes go into a temp file in the same folder (os.replace cannot move across file systems), which
    takes the mode of the old file and then replaces it."""
    mode = stat.S_IMODE(path.stat().st_mode)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.{TEMP_MARK}", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)  # mkstemp creates the file with mode 0o600
        os.replace(tmp, path)
    except BaseException:  # Ctrl-C too: the temp file must not stay behind
        Path(tmp).unlink(missing_ok=True)
        raise


def _one_place(data: bytes, text: bytes) -> int | None:
    """Where the text starts, when it occurs in exactly one place. The search goes on from one byte after the first
    match, so an overlap counts: in `aaa`, `aa` occurs in two places. bytes.count would find one."""
    first = data.find(text)
    if first < 0 or data.find(text, first + 1) >= 0:
        return None
    return first


def apply(root: Path, m: Mutation) -> None:
    """Write the break of one mutation. The order covers a kill at any point: the lock first, then the backup of the
    original bytes, then the mutated bytes. restore reads the lock and puts the file back."""
    path, rel = _target(root, m.file)
    data = path.read_bytes()
    # the mutation file is LF text; in a file saved with CRLF the old and new text match and go in as CRLF
    eol = "\r\n" if b"\r\n" in data else "\n"
    old = m.old.replace("\n", eol).encode("utf-8")
    new = m.new.replace("\n", eol).encode("utf-8")
    lock, backup = root / guard.MUTATE_LOCK, root / _backup_of(rel)
    at = _one_place(data, old)
    if at is None and data.find(old) >= 0:
        raise MutateError(
            f"the old text of {m.name} occurs more than once in {rel}; make old: longer to match one place"
        )
    if at is None:
        if new and _one_place(data, new) is not None:
            if _present(lock):
                fix = f"run {guard.RESTORE}"
            elif _present(backup):
                fix = f"restore it by hand from {_backup_of(rel)}, then delete the backup"
            else:
                fix = "put the old text back by hand"
            raise MutateError(f"{rel} holds the new text of {m.name}, not the old: it is likely still mutated; {fix}")
        raise MutateError(f"the old text of {m.name} does not occur in {rel}; copy old: exactly from the file")
    if _present(lock):
        raise MutateError(f"{guard.MUTATE_LOCK} exists: a mutation is likely still applied; run {guard.RESTORE}")
    if _present(backup):
        raise MutateError(
            f"a backup of {rel} from an earlier run exists at {_backup_of(rel)}; compare it with the file"
            f" (diff {_backup_of(rel)} {rel}), then delete it"
        )
    mutated = data[:at] + new + data[at + len(old) :]
    record = {
        "file": rel,
        "mutation": m.name,
        "backup": _backup_of(rel).as_posix(),
        "original_sha256": _sha256(data),
        "mutated_sha256": _sha256(mutated),
    }
    _create(lock, (json.dumps(record, indent=2) + "\n").encode("utf-8"))
    _create(backup, data)
    atomic_write(path, mutated)


def _stray_backups(root: Path) -> list[str]:
    folder = root / BACKUPS
    return sorted((BACKUPS / p.name).as_posix() for p in folder.iterdir()) if folder.is_dir() else []


def _read_lock(root: Path) -> tuple[str, Path, str, str] | str:
    """The lock's file, backup, original hash and mutated hash. A lock that restore cannot use gives the reason as a
    string instead: restore then writes nothing, because it cannot tell which bytes are the user's."""
    try:
        data = json.loads((root / guard.MUTATE_LOCK).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # ValueError covers bad JSON and bytes that are not UTF-8
        return f"cannot read {guard.MUTATE_LOCK} ({type(e).__name__})"
    if not isinstance(data, dict):
        return f"{guard.MUTATE_LOCK} is not a JSON object"
    values = [data.get(k) for k in ("file", "backup", "original_sha256", "mutated_sha256")]
    if not all(isinstance(v, str) and v for v in values):
        return f"{guard.MUTATE_LOCK} lacks file, backup or a hash"
    file, backup, original, mutated = values
    try:
        _, rel = _target(root, file)
    except MutateError as e:  # the problem only: the fix of a mutation file does not apply to the lock
        return f"{guard.MUTATE_LOCK} names a file that restore cannot write ({str(e).split('; ')[0]})"
    # restore deletes the backup: a lock that names any other path must not make it delete a project file
    if backup != _backup_of(rel).as_posix():
        return f"{guard.MUTATE_LOCK} names the backup {backup}, not {_backup_of(rel)}"
    return rel, root / backup, original, mutated


def _remove(*paths: Path) -> None:
    for p in paths:
        p.unlink(missing_ok=True)


def _settled(path: Path, line: str) -> str:
    """Remove the temp files that a killed atomic_write left beside the file, and add their count to the line. The
    names match the mkstemp call of atomic_write exactly (TEMP_MARK). Other files stay."""
    name = re.compile(re.escape(f".{path.name}.{TEMP_MARK}") + TEMP_RANDOM + r"\.tmp")
    temps = [p for p in path.parent.iterdir() if name.fullmatch(p.name) and p.is_file() and not p.is_symlink()]
    _remove(*temps)
    if not temps:
        return line
    return f"{line}; removed {len(temps)} temp file{'s' if len(temps) > 1 else ''} that a killed write left"


def restore(root: Path, drop: bool = False) -> str:
    """Put back a break that is still applied, and return the line to print. The file's hash decides: the original
    bytes mean the break never went in or is already out, the mutated bytes mean the backup goes back. Anything else
    is someone's edit, so restore writes nothing and raises. With drop, it removes the lock and the backup and leaves
    the file as it is, once the user has decided what the file holds. Drop refuses while the file holds the break and
    the backup holds the original: a plain restore puts that file back."""
    lock = root / guard.MUTATE_LOCK
    if not _present(lock):
        stray = _stray_backups(root)
        if not stray:
            return "no mutation is applied"
        return (
            f"no mutation is applied; a backup with no lock is left: {', '.join(stray)}"
            " (compare it with its file, then delete it)"
        )
    read = _read_lock(root)
    if isinstance(read, str):
        if drop:
            _remove(lock)
            stray = _stray_backups(root)
            left = f"; check and delete the backups by hand: {', '.join(stray)}" if stray else ""
            return f"removed {guard.MUTATE_LOCK}, which restore cannot use{left}"
        raise MutateError(
            f"{read}, so restore writes nothing; compare each backup in {BACKUPS}/ with its file by hand, then"
            f" remove the lock with {DROP}"
        )
    rel, backup, original, mutated = read
    path = root / rel
    shown = backup.relative_to(root).as_posix()
    current = _sha256(path.read_bytes())
    # an unreadable backup is not usable, but drop and the original branch need no backup, so they still go on
    problem, unreadable = "", False
    try:
        saved: bytes | None = backup.read_bytes()
    except FileNotFoundError:
        saved, problem = None, "is missing"
    except OSError as e:
        saved, problem, unreadable = None, f"cannot be read ({type(e).__name__})", True
    if saved is not None and _sha256(saved) != original:
        problem = "does not hold the original bytes"
    good = not problem
    if drop:
        # drop deletes the backup: while the file holds the break and the backup holds the original, the backup is the
        # only copy of the original, and a plain restore puts it back
        if current == mutated and good:
            raise MutateError(
                f"{rel} still holds the break and its backup {shown} holds the original, so drop removes nothing;"
                f" run {guard.RESTORE} without SCAFFOLD_MUTATE_DROP"
            )
        _remove(backup, lock)
        return _settled(path, f"removed the lock and the backup; {rel} stays as it is")
    if current == original:
        _remove(backup, lock)
        return _settled(path, f"{rel} holds its original bytes; removed the lock and the backup")
    if current == mutated:
        if saved is None or not good:
            # an unreadable backup can still be intact, and then it is the only copy of the original: drop deletes
            # it, so the fix is to make it readable and restore again
            fix = (
                f"make the backup readable (for example chmod u+r {shown}), then run {guard.RESTORE} again"
                if unreadable
                else f"put the old text back by hand, then run {DROP}"
            )
            raise MutateError(
                f"{rel} is still mutated and its backup {shown} {problem}, so restore writes nothing; {fix}"
            )
        atomic_write(path, saved)
        _remove(backup, lock)
        return _settled(path, f"restored {rel} from the backup; removed the lock and the backup")
    raise MutateError(
        f"{rel} holds neither its original nor its mutated bytes, so restore writes nothing; compare it with the"
        f" backup (diff {shown} {rel}), and once you have decided what the file holds, run {DROP}"
    )


# --- the run loop: break, run red, restore, run green, decide, write the block ---

# A runner gets the command, the folder it runs in, the env and the timeout in seconds. It gives the exit code and the
# output, stdout and stderr joined. The helper never reads the exit code for its verdict: only result lines count.
Runner = Callable[[str, Path, dict[str, str], int], tuple[int, str]]
RED = ("FAILED", "ERROR")
# When one id has several result lines, the higher rank wins: a red line beats PASSED, and FAILED beats ERROR. The
# test runner prints its summary grouped as PASSED, then ERROR, then FAILED, so a test whose teardown errors after its
# body passed has a PASSED and an ERROR line, and one whose body fails and whose teardown errors has an ERROR and a
# FAILED line. The FAILED message is the assertion, which the red: line needs.
RANK = {"PASSED": 0, "ERROR": 1, "FAILED": 2}
KINDS = tuple(RANK)
TAIL_LINES = 15
# with COLUMNS=10000 a separator line of a test runner is 10,000 characters long
TAIL_WIDTH = 300
# a runner's line that names a command for the user: _tail prints it whole, wherever it is in the output
HINT = "hint:"
# A line number goes stale with the next edit of the file, so the red: line drops it: calc.py:42:7 becomes calc.py,
# and "File x.py, line 42 in add" becomes "File x.py in add".
FILE_LINE = re.compile(r"(\.[A-Za-z0-9]+):\d+(?::\d+)?")
LINE_WORD = re.compile(r",? line \d+")


@dataclass(frozen=True)
class Outcome:
    """One test's result as a result line gives it: PASSED, FAILED or ERROR, and the message (empty when none)."""

    kind: str
    message: str


def runner_env() -> dict[str, str]:
    """The env of every runner command. VIRTUAL_ENV goes, so uv uses the project's own environment (as the guard does).
    No bytecode, because stale bytecode once gave a false pass. A wide terminal, because a test runner cuts or drops
    the message of a result line to fit the width, which is 80 in a subprocess."""
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    env.update(PYTHONDONTWRITEBYTECODE="1", COLUMNS="10000")
    return env


class Timeout(MutateError):
    """A command ran past the timeout and was stopped. `output` holds what it printed before that."""

    def __init__(self, message: str, output: str) -> None:
        super().__init__(message)
        self.output = output


class Terminated(KeyboardInterrupt):
    """SIGTERM or SIGHUP, raised as a Ctrl-C. An agent's tool timeout sends SIGTERM, and a closed terminal sends SIGHUP.
    As a Ctrl-C, the signal reaches the code that kills the test command and restores the file. `signum` sets the exit
    code: 128 plus the signal number."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


# The signals that stop the helper as a Ctrl-C does. main sets their handlers, and the restore ignores them too.
STOP_SIGNALS = (signal.SIGTERM, signal.SIGHUP)
# a handler as the signal module takes and returns it: a function, or SIG_DFL or SIG_IGN
Handler = Callable[[int, FrameType | None], Any] | int
OldHandlers = dict[int, Handler | None]


def _terminated(signum: int, frame: FrameType | None) -> None:
    raise Terminated(signum)


def _set_handlers(handler: Handler, signals: tuple[int, ...]) -> OldHandlers | None:
    """Set the handler of each signal, and return the old handlers. None: not the main thread, where Python sets no
    handler, so nothing changed."""
    old: OldHandlers = {}
    try:
        for s in signals:
            old[s] = signal.signal(s, handler)
    except ValueError:
        _put_back(old)
        return None
    return old


def _put_back(old: OldHandlers | None) -> None:
    """Put the old handlers back. A handler that Python did not set reads as None: SIGINT then gets Python's own
    Ctrl-C handler, and another signal its default action."""
    for s, h in (old or {}).items():
        if h is None:
            h = signal.default_int_handler if s == signal.SIGINT else signal.SIG_DFL
        signal.signal(s, h)


def _stop(proc: subprocess.Popen[str]) -> str:
    """Kill the command and every child it started: they share the process group that start_new_session made. Returns
    the output the command printed up to the kill."""
    # ProcessLookupError: the group has exited. PermissionError: on macOS, a group that holds only zombies gives EPERM.
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(proc.pid, signal.SIGKILL)
    try:
        output, _ = proc.communicate(timeout=5)
    except subprocess.TimeoutExpired as e:  # a child that left the group still holds the pipe open
        # e.output holds what was read so far, as bytes even in text mode
        partial = e.output or b""
        output = partial if isinstance(partial, str) else partial.decode("utf-8", "replace")
        proc.wait()
    finally:
        if proc.stdout:
            proc.stdout.close()
    return output or ""


def shell(command: str, cwd: Path, env: dict[str, str], timeout: int) -> tuple[int, str]:
    """The real runner: /bin/sh -c, so a command such as `VAR=1 cmd` works. start_new_session puts the command in a
    process group of its own, so the terminal's Ctrl-C reaches only the helper. On a timeout or a Ctrl-C, shell kills
    the group itself: otherwise a test run goes on after the helper has restored the file."""
    proc = subprocess.Popen(
        ["/bin/sh", "-c", command],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        output, _ = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        partial = _stop(proc)
        raise Timeout(
            f"the command timed out after {timeout}s and was stopped: {command}; raise SCAFFOLD_MUTATE_TIMEOUT"
            " (seconds) or name fewer tests",
            partial,
        ) from None
    except BaseException:  # Ctrl-C too: the group does not get it from the terminal
        _stop(proc)
        raise
    return proc.returncode, output


def read_results(output: str, rx: re.Pattern[str]) -> dict[str, Outcome]:
    """Each test's outcome in the output, from the lines the result regex matches. Per id, the line of the highest
    RANK wins, and of two lines of the same rank, the first."""
    results: dict[str, Outcome] = {}
    for line in output.splitlines():
        hit = rx.search(line)
        if hit and hit["kind"] in KINDS and hit["id"]:
            message = hit.groupdict().get("message") or ""
            _put(results, hit["id"], Outcome(hit["kind"], message.strip()))
    return results


def _put(results: dict[str, Outcome], test_id: str, outcome: Outcome) -> None:
    old = results.get(test_id)
    if old is None or RANK[outcome.kind] > RANK[old.kind]:
        results[test_id] = outcome


def _covering(results: dict[str, Outcome], test_id: str) -> Outcome | None:
    """An ERROR of a file or a class that holds the id: `ERROR tests/a.py` covers `tests/a.py::test_a`, because a
    collection error stops every test in the file."""
    return next((o for k, o in results.items() if o.kind == "ERROR" and test_id.startswith(f"{k}::")), None)


def _status(results: dict[str, Outcome], test_id: str) -> Outcome | None:
    """The outcome of one id: its own result line, else an ERROR that covers it, else the results of the tests it
    holds. A FAILED or an ERROR among those makes the id red. With none, one PASSED makes it pass: the file id
    `tests/a.py` passes when its tests pass. None means the output does not tell."""
    if test_id in results:
        return results[test_id]
    if covered := _covering(results, test_id):
        return covered
    inside = [o for k, o in results.items() if k.startswith(f"{test_id}::")]
    return next((o for o in inside if o.kind in RED), None) or next((o for o in inside if o.kind == "PASSED"), None)


def _kind(results: dict[str, Outcome], test_id: str) -> str:
    o = _status(results, test_id)
    return o.kind if o else "no result line"


def _green(after: dict[str, Outcome], red: dict[str, Outcome], test_id: str) -> str:
    """`PASSED` when the id passed after the restore, else what it read. A file or class id passes only when every
    test inside it that was red with the break reads PASSED again: a red test that is now silent or skipped does not
    count as green."""
    kind = _kind(after, test_id)
    if kind != "PASSED":
        return kind
    for k, o in red.items():
        if o.kind in RED and k.startswith(f"{test_id}::") and (inner := _kind(after, k)) != "PASSED":
            return f"{k}: {inner}"
    return kind


def _merge(into: dict[str, Outcome], more: dict[str, Outcome]) -> None:
    for k, v in more.items():
        _put(into, k, v)


def _tail(output: str) -> list[str]:
    """The last output lines, indented, each cut to a width a terminal can show. A line that starts with `hint:` holds
    a command for the user to copy, so it is never cut, and a hint line before the last lines prints before them, so
    every hint keeps its order."""
    lines = output.rstrip().splitlines()
    last = [f"  {ln}" if ln.startswith(HINT) else f"  {ln[:TAIL_WIDTH]}" for ln in lines[-TAIL_LINES:]]
    earlier = [f"  {ln}" for ln in lines[:-TAIL_LINES] if ln.startswith(HINT)]
    return [*earlier, *last] or ["  (no output)"]


def red_line(m: Mutation, red: dict[str, Outcome]) -> str:
    """The red: value: the message of the first named test that went red, in the order of tests:, without line
    numbers. `error: ` marks an error, so a block shows a break that only stopped a test from running. An empty
    message gives `failed: <id>` or `error: <id>`."""
    for test_id in m.tests:
        o = _status(red, test_id)
        if o is None or o.kind not in RED:
            continue
        word = "error" if o.kind == "ERROR" else "failed"
        message = LINE_WORD.sub("", FILE_LINE.sub(r"\1", o.message)).strip()
        if not message:
            return f"{word}: {test_id}"
        return f"error: {message}" if o.kind == "ERROR" else message
    return ""


def _block(ids: list[str], broken: str, red: str) -> str:
    return f"### test: {', '.join(ids)}\nbroken: {broken}\nred: {red}\n"


def _guard_errors(e: str) -> str:
    """A guard error without its `evidence block at line N: ` or `evidence line N: ` prefix: the line is that of the
    trial block, not of the evidence file."""
    return re.sub(r"^evidence (?:block at )?line \d+: ", "", e)


@dataclass
class _Loop:
    """What every command of one mutation's run shares. `outputs` holds the output of each runner line's last
    command, and `shown` the lines whose last output is already printed."""

    root: Path
    m: Mutation
    lines: list[RunnerLine]
    env: dict[str, str]
    timeout: int
    run: Runner
    say: Callable[[str], None]
    outputs: dict[str, str] = field(default_factory=dict)
    shown: set[str] = field(default_factory=set)

    def mine(self, line: RunnerLine, ids: list[str]) -> list[str]:
        return [i for i in ids if owner(self.lines, i) is line]

    def execute(self, phase: str, line: RunnerLine, template: str, ids: list[str]) -> dict[str, Outcome]:
        cmd = command(template, ids, self.m.file)
        self.say(f"{self.m.name}: {phase} run: {cmd}")
        code, output = self.run(cmd, self.root, self.env, self.timeout)
        self.outputs[line.where] = output
        self.shown.discard(line.where)
        results = read_results(output, line.result)
        if code and not results:
            # a crashed command must not go silent, also when it owns no named id
            self.say(f"{line.where}: the command exited {code} and printed no result line; its last output lines:")
            self.show(line.where)
        return results

    def run_line(
        self, phase: str, line: RunnerLine, template: str, ids: list[str], wanted: list[str]
    ) -> dict[str, Outcome]:
        """Run one command of a runner line. When an ERROR covers some of the wanted ids and others are missing, the
        error stopped the run before them (a collection error does that): the named command runs once more with only
        the missing ids, and the results merge."""
        results = self.execute(phase, line, template, ids)
        missing = [i for i in wanted if _status(results, i) is None]
        if missing and any(_covering(results, i) for i in wanted):
            _merge(results, self.execute(phase, line, line.named, missing))
        return results

    def show(self, where: str) -> None:
        if where not in self.shown:
            self.shown.add(where)
            for ln in _tail(self.outputs.get(where, "")):
                self.say(ln)

    def show_owners(self, ids: list[str]) -> None:
        """The last output lines of each runner line that owns one of the ids, in runner line order."""
        for line in self.lines:
            if self.mine(line, ids) and line.where not in self.shown:
                self.say(f"{line.where}: its last output lines:")
                self.show(line.where)

    def red_run(self, full: bool) -> dict[str, Outcome]:
        """Named mode runs each line's named command with the named ids it owns. Full mode runs every full command;
        a line without one (`-`) runs its named command for the named ids it owns."""
        results: dict[str, Outcome] = {}
        for line in self.lines:
            wanted = self.mine(line, self.m.tests)
            if full and line.full is not None:
                _merge(results, self.run_line("red", line, line.full, [], wanted))
            elif wanted:
                _merge(results, self.run_line("red", line, line.named, wanted, wanted))
        return results

    def green_run(self, ids: list[str]) -> dict[str, Outcome]:
        """The named commands only, also in full mode: a full run can take many minutes."""
        results: dict[str, Outcome] = {}
        for line in self.lines:
            if wanted := self.mine(line, ids):
                _merge(results, self.run_line("green", line, line.named, wanted, wanted))
        return results


def _restore(root: Path) -> tuple[str, bool]:
    """Restore after a run: the line to print, and whether the restore worked. SIGINT, SIGTERM and SIGHUP are ignored
    while it runs, so a second Ctrl-C or a kill cannot cut it in half; the lock covers SIGKILL. Off the main thread no
    handler can be set, and the restore runs anyway."""
    previous = _set_handlers(signal.SIG_IGN, (signal.SIGINT, *STOP_SIGNALS))
    try:
        return restore(root), True
    except MutateError as e:
        return f"the restore refused: {e}", False
    finally:
        _put_back(previous)


def _drift(root: Path, m: Mutation, original: bytes) -> str:
    """Why the file does not hold the bytes it had before the break, or an empty string when it does. A runner that
    deleted the lock makes restore answer "no mutation is applied" and leaves the break in the file."""
    try:
        rel = _target(root, m.file)[1]
        same, why = (root / rel).read_bytes() == original, ""
    except MutateError as e:  # a runner deleted the file, or put a symlink in its place
        rel, same, why = m.file, False, f" ({str(e).split('; ')[0]})"
    except OSError as e:
        rel, same, why = m.file, False, f" (cannot read it: {type(e).__name__})"
    if same:
        return ""
    backup = _backup_of(rel)
    if _present(root / backup):
        fix = f"compare it with the backup (diff {backup} {rel}), put the original back by hand, then delete the backup"
    else:
        fix = f"compare it with git (git diff -- {rel}) and put the old text of {m.name} back by hand"
    return f"after the restore, {rel} does not hold the bytes it had before the break{why}; {fix}"


def _append(root: Path, m: Mutation, block: str, say: Callable[[str], None]) -> None:
    """Append the block to the evidence file, one blank line after the last block. Older blocks stay as they are: a
    fix round decides which one is stale."""
    f = root / guard.EVIDENCE
    old = f.read_text(encoding="utf-8", errors="replace") if f.exists() else ""
    for line in old.splitlines():
        key, _, value = line.strip().partition(":")
        if key == "broken" and value.strip() == m.broken.strip():
            say(
                f"{m.name}: an older block in {guard.EVIDENCE} has the same broken: text; if the new block replaces"
                " it, add superseded: <why> to the older block"
            )
            break
    gap = "" if not old or old.endswith("\n\n") else "\n" if old.endswith("\n") else "\n\n"
    f.parent.mkdir(parents=True, exist_ok=True)
    with f.open("a", encoding="utf-8") as out:
        out.write(gap + block)


def _say_partial(m: Mutation, partial: str, say: Callable[[str], None]) -> None:
    """The tail of what a stopped command printed before the stop, so the reason it hung shows."""
    if partial:
        say(f"{m.name}: the last output lines before the stop:")
        for ln in _tail(partial):
            say(ln)


def _unowned(m: Mutation, lines: list[RunnerLine]) -> str:
    """Why the mutation cannot run, when a named id has no runner line that owns it, or an empty string."""
    unowned = [i for i in m.tests if owner(lines, i) is None]
    if not unowned:
        return ""
    return (
        f"no runner line in {SEED_RUNNER} or {OWNED_RUNNER} owns {', '.join(unowned)}, so nothing ran; add a line"
        f" whose id pattern matches it to {SEED_RUNNER}"
    )


def run_one(
    root: Path,
    m: Mutation,
    lines: list[RunnerLine],
    *,
    full: bool,
    base: str | None,
    base_branch: str | None,
    timeout: int,
    run: Runner = shell,
    check_run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> tuple[bool, list[str]]:
    """Steps 2 to 7 for one mutation: break, run red, restore, run green, decide, write the block. Returns whether a
    block was written, and the lines it printed. `check_run` is the runner of the guard's id checks."""
    printed: list[str] = []

    def say(line: str) -> None:
        printed.append(line)
        print(line, flush=True)

    def stop(reason: str) -> tuple[bool, list[str]]:
        say(f"{m.name}: {reason}")
        return False, printed

    if unowned := _unowned(m, lines):
        return stop(unowned)
    loop = _Loop(root, m, lines, runner_env(), timeout, run, say)
    n = len(m.tests)
    # The bytes before the break: after the restore the file must hold them again, whatever restore reports.
    try:
        original = (root / m.file).read_bytes()
    except OSError:
        original = None  # apply refuses this file below, before any write
    # apply raises MutateError only before its first write, so nothing needs a restore. Any other error can come after
    # the lock and the backup exist, so the restore runs.
    try:
        apply(root, m)
    except MutateError as e:
        return stop(str(e))
    except BaseException:
        say(f"{m.name}: {_restore(root)[0]}")
        raise
    red: dict[str, Outcome] = {}
    problem, partial = "", ""
    try:
        say(f"{m.name}: broke {m.file}: {m.broken}")
        red = loop.red_run(full)
    except MutateError as e:  # a timeout; shell has stopped the command
        problem, partial = str(e), getattr(e, "output", "")
    finally:
        # a timeout, an error and a Ctrl-C restore too
        line, restored = _restore(root)
        say(f"{m.name}: {line}")
        drift = _drift(root, m, original) if restored and original is not None else ""
        if drift:
            say(f"{m.name}: {drift}")
    if not restored:
        return stop("no block written, because the restore refused (above)")
    if drift:
        return stop("no block written, because the file differs from its bytes before the break (above)")
    if problem:
        _say_partial(m, partial, say)
        return stop(f"no block written, cannot tell: {problem}")

    status = {i: _status(red, i) for i in m.tests}
    reds = [i for i, o in status.items() if o and o.kind in RED]
    if missing := [i for i, o in status.items() if o is None]:
        loop.show_owners(missing)
        return stop(
            f"no block written, cannot tell: {', '.join(missing)} not in the output; check that tests: holds the"
            " ids as the runner prints them (a skipped or deselected test prints no result line)"
        )
    if green := [i for i, o in status.items() if o and o.kind == "PASSED"]:
        return stop(
            f"red {len(reds)} of {n} named, no block written; stayed green with the break: {', '.join(green)};"
            " make the break reach these tests, or take them out of tests:"
        )

    candidates: list[str] = []
    if full:
        for i, o in red.items():
            if o.kind not in RED or i in m.tests:
                continue
            if owner(lines, i) is None:
                say(f"{m.name}: {i} went red, but no runner line owns it, so it cannot run again; left out")
            else:
                candidates.append(i)
    try:
        after = loop.green_run([*m.tests, *candidates])
    except MutateError as e:  # a timeout; shell has stopped the command
        _say_partial(m, getattr(e, "output", ""), say)
        return stop(f"no block written, cannot tell after the restore: {e}")
    if failing := [i for i in m.tests if _green(after, red, i) != "PASSED"]:
        loop.show_owners(failing)
        which = ", ".join(f"{i} ({_green(after, red, i)})" for i in failing)
        return stop(
            f"red {len(reds)} of {n} named, no block written: {which} did not pass after the restore; the code holds"
            " its original bytes, so fix these tests first"
        )

    red_text = red_line(m, red)
    ids = list(m.tests)
    errors, _ = guard.check_evidence(
        root, base, check_run, base_branch=base_branch, text=_block(ids, m.broken, red_text)
    )
    if errors:
        for e in errors:
            say(f"  {_guard_errors(e)}")
        return stop(
            f"red {len(reds)} of {n} named, green after restore, no block written: the guard rejects the block;"
            " fix what it names above"
        )
    passing: list[str] = []
    for c in candidates:
        kind = _green(after, red, c)
        if _kind(after, c) in RED:
            say(f"{m.name}: {c} is red before the break (red with the break and after the restore); left out")
        elif kind != "PASSED":
            say(f"{m.name}: {c} went red with the break and did not pass after the restore ({kind}); left out")
        else:
            passing.append(c)
    # One guard trial with every candidate first: each trial runs the pack's id check. Only when the guard rejects
    # that block does each candidate get a trial of its own, so the message names the candidate it rejects.
    together = _block([*ids, *passing], m.broken, red_text)
    if passing and guard.check_evidence(root, base, check_run, base_branch=base_branch, text=together)[0]:
        for c in passing:
            errors, _ = guard.check_evidence(
                root, base, check_run, base_branch=base_branch, text=_block([*ids, c], m.broken, red_text)
            )
            if errors:
                say(f"{m.name}: {c} also red, not recorded: {'; '.join(_guard_errors(e) for e in errors)}")
            else:
                ids.append(c)
    else:
        ids += passing
    _append(root, m, _block(ids, m.broken, red_text), say)
    say(f"{m.name}: red {len(reds)} of {n} named, green after restore, block written")
    return True, printed


# --- the command: make scaffold-mutate and make scaffold-mutate-restore ---

USAGE = 2  # a usage error: nothing was broken, so nothing needs a restore
DEFAULT_TIMEOUT = 1800


class UsageError(Exception):
    """A problem with the command or its input files. The message names the problem and its fix."""


def _flag(value: str, variable: str) -> bool:
    """A make variable that turns a mode on: 1 is on, empty or 0 is off. Any other value is a typo, and a typo must not
    silently pick a mode."""
    if value in ("", "0"):
        return False
    if value == "1":
        return True
    raise UsageError(f"{variable}={value} is not 1, 0 or empty; write {variable}=1 to turn it on, or leave it out")


def _timeout(value: str) -> int:
    """Seconds per command: empty means the default, else a whole number above 0."""
    if not value:
        return DEFAULT_TIMEOUT
    # isascii: isdigit also accepts digits such as ², which int() refuses
    if not (value.isascii() and value.isdigit()) or int(value) < 1:
        raise UsageError(
            f"SCAFFOLD_MUTATE_TIMEOUT={value} is not a whole number of seconds above 0; write for example"
            f" SCAFFOLD_MUTATE_TIMEOUT={DEFAULT_TIMEOUT * 2}, or leave it out for {DEFAULT_TIMEOUT}"
        )
    return int(value)


def _selected(root: Path, names: list[str]) -> tuple[list[Mutation], list[RunnerLine]]:
    """The named mutations in the order given, and the runner lines. Every check that needs no break runs first, so
    a usage error never leaves a break behind: the lock, the mutation file, the runner files, the names, and a runner
    line for every named id."""
    if not names:
        raise UsageError(
            f"no mutation named; run make scaffold-mutate SCAFFOLD_MUTATE=<name>, with names from {MUTATIONS}"
            " (separate several with commas)"
        )
    if locked := guard.check_mutation_lock(root):
        raise UsageError(f"{locked[0]}; the run starts only without a lock")
    f = root / MUTATIONS
    if not f.is_file():
        raise UsageError(f"no {MUTATIONS}; copy the breaks of the plan into it (docs/scaffold/testing.md)")
    mutations, errors = parse_mutations(f.read_text(encoding="utf-8"))
    lines, runner_errors = runner_lines(root)
    if errors or runner_errors:
        raise UsageError("\n".join([*(f"{REVIEW}/{e}" for e in errors), *runner_errors]))
    known = {m.name: m for m in mutations}
    if unknown := [n for n in names if n not in known]:
        listed = ", ".join(known) or f"none, {MUTATIONS} holds no mutation"
        raise UsageError(
            f"no mutation named {', '.join(unknown)} in {MUTATIONS}; the names there: {listed};"
            " write SCAFFOLD_MUTATE=<name> with one of them"
        )
    chosen = [known[n] for n in names]
    if problems := [f"{m.name}: {why}" for m in chosen if (why := _unowned(m, lines))]:
        raise UsageError("\n".join(problems))
    return chosen, lines


def _run(
    args: argparse.Namespace, root: Path, run: Runner, check_run: Callable[..., subprocess.CompletedProcess]
) -> int:
    full = _flag(args.full, "SCAFFOLD_MUTATE_FULL")
    timeout = _timeout(args.timeout)
    names = [n.strip() for n in args.names.split(",") if n.strip()]
    chosen, lines = _selected(root, names)
    # as in the guard: a base branch that does not resolve leaves the diff unchecked
    base = inputs.resolve_base(root, args.base_branch) if args.base_branch else None
    for i, m in enumerate(chosen):
        wrote, _ = run_one(
            root,
            m,
            lines,
            full=full,
            base=base,
            base_branch=args.base_branch or None,
            timeout=timeout,
            run=run,
            check_run=check_run,
        )
        if not wrote:
            if rest := [n.name for n in chosen[i + 1 :]]:
                print(f"mutate: stopped at {m.name}; not run: {', '.join(rest)}", flush=True)
            return 1
    return 0


def _restore_command(args: argparse.Namespace, root: Path) -> int:
    drop = _flag(args.drop, "SCAFFOLD_MUTATE_DROP")
    try:
        print(restore(root, drop=drop), flush=True)
    except MutateError as e:
        print(f"mutate: {e}", flush=True)
        return 1
    return 0


def main(
    argv: list[str] | None = None,
    *,
    run: Runner = shell,
    check_run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> int:
    """`run` applies the named breaks one by one and writes their evidence blocks; `restore` puts back a break that is
    still applied. Exit 0: done. Exit 1: a mutation wrote no block, or the restore refused. Exit 2: a usage error,
    found before any break. Exit 143 or 129: SIGTERM or SIGHUP stopped the run, after the restore."""
    ap = argparse.ArgumentParser(prog="mutate.py", description=__doc__)
    sub = ap.add_subparsers(dest="command", required=True)
    p_run = sub.add_parser("run", help="run the named breaks (make scaffold-mutate)")
    p_run.add_argument("--names", default="", help="SCAFFOLD_MUTATE: the mutation names, comma-separated")
    p_run.add_argument("--full", default="", help="SCAFFOLD_MUTATE_FULL: 1 runs every full command")
    p_run.add_argument("--timeout", default="", help="SCAFFOLD_MUTATE_TIMEOUT: seconds per command")
    p_run.add_argument("--base-branch", default="", help="the branch the guard's diff check compares with")
    p_restore = sub.add_parser("restore", help="put back a break that is still applied (make scaffold-mutate-restore)")
    p_restore.add_argument("--drop", default="", help="SCAFFOLD_MUTATE_DROP: 1 removes the lock and the backup only")
    args = ap.parse_args(argv)
    root = Path.cwd()
    # Without these handlers, SIGTERM and SIGHUP end the helper at once: the break, the lock and the backup stay, and
    # the test command runs on in its own process group. As a Ctrl-C, shell kills the group and run_one restores.
    # A signal the parent ignores stays ignored: nohup ignores SIGHUP so that the run goes on after the terminal closes.
    caught = tuple(s for s in STOP_SIGNALS if signal.getsignal(s) != signal.SIG_IGN)
    previous = _set_handlers(_terminated, caught)
    try:
        if args.command == "run":
            return _run(args, root, run, check_run)
        return _restore_command(args, root)
    except UsageError as e:
        for line in str(e).splitlines():
            print(f"mutate: {line}", flush=True)
        return USAGE
    except Terminated as e:  # run_one has restored the file and printed how
        return 128 + e.signum
    finally:
        _put_back(previous)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:  # run_one has restored the file and printed how; no traceback
        sys.exit(130)
