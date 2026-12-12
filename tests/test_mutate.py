import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import threading
import time
from pathlib import Path

import pytest
from helpers import DBT_ANSWERS, load_module, render

MUTATE = "scripts/scaffold/mutate.py"


def load(proj: Path):
    # helpers.load_module writes no __pycache__ into the rendered project
    return load_module(proj / MUTATE, "mutate_under_test")


@pytest.fixture(scope="module")
def _rendered(tmp_path_factory):
    return render(tmp_path_factory.mktemp("mutate") / "p", sync=True)


@pytest.fixture
def proj(tmp_path, _rendered):
    """A fresh copy of one render per test: the tests change files, and a render costs about a second."""
    p = tmp_path / "p"
    shutil.copytree(_rendered, p)
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    return p


@pytest.fixture
def mutate(proj):
    return load(proj)


M3 = """### mutation: m3
file: src/demo_proj/calc.py
tests: tests/test_calc.py::test_add, tests/test_calc.py::test_p[a, b]
broken: add subtracts
old:
```
    return a + b
```
new:
````
    return a - b  # ``` inside
````
"""

# The Python pack's runner line, as Task 6 ships it in scripts/scaffold/mutate-runner.lines.
PY_RUNNER = (
    "^[^\\s:-][^\\s:]*\\.py(::|$)"
    '\tuv run --locked pytest -q -rA --tb=no -p no:randomly -m "" -k "" {ids}'
    '\tuv run --locked pytest -q -rA --tb=no -p no:randomly -m "" -k "" --continue-on-collection-errors'
    "\t^(?P<kind>PASSED|FAILED|ERROR) (?P<id>[^\\s\\[]+(?:\\[.*?\\])?)(?: - (?P<message>.*))?$\n"
)


def test_parse_a_mutation(mutate):
    [m], errors = mutate.parse_mutations(M3)
    assert errors == []
    assert (m.name, m.line, m.file) == ("m3", 1, "src/demo_proj/calc.py")
    assert m.tests == [
        "tests/test_calc.py::test_add",
        "tests/test_calc.py::test_p[a, b]",
    ]
    assert m.old == "    return a + b"
    assert m.new == "    return a - b  # ``` inside"


def test_mutation_format_errors_name_line_and_fix(mutate):
    text = M3 + M3.replace("old:\n```\n    return a + b\n```\n", "old:\n```\n```\n")
    _, errors = mutate.parse_mutations(text)
    assert any(
        e.startswith("mutations.md:") and "m3" in e and "duplicate" in e for e in errors
    )
    assert any("empty" in e and "old" in e for e in errors)


def test_a_fence_closes_only_at_the_same_backtick_count(mutate):
    """A four-backtick fence holds a three-backtick fence: the inner ``` lines are text, not the close."""
    text = M3.replace(
        "new:\n````\n    return a - b  # ``` inside\n````\n",
        "new:\n````\n```\n    return a - b\n```\n````\n",
    )
    [m], errors = mutate.parse_mutations(text)
    assert errors == []
    assert m.new == "```\n    return a - b\n```"


def test_an_unclosed_fence_and_an_empty_tests_are_errors(mutate):
    text = M3.replace(
        "tests: tests/test_calc.py::test_add, tests/test_calc.py::test_p[a, b]",
        "tests: , ",
    )
    _, errors = mutate.parse_mutations(text[: text.rindex("````")])
    assert any("tests:" in e and "empty" in e for e in errors), errors
    assert any(
        e.startswith("mutations.md:10:") and "not closed" in e for e in errors
    ), errors


def test_runner_line_errors_name_file_and_line(mutate):
    _, errors = mutate.parse_runner(
        "x\tcmd\t-\t^(?P<kind>X) (?P<id>\\S+)$", "docs/scaffold/mutate-runner.lines"
    )
    assert errors == [
        "docs/scaffold/mutate-runner.lines:1: the named command has no {ids}; add {ids} where the test ids go"
    ]


def test_a_seed_line_wins_over_the_pack_line(mutate, proj):
    (proj / "docs/scaffold/mutate-runner.lines").write_text(
        "\\.py\tseed {ids}\t-\t^(?P<kind>PASSED|FAILED|ERROR) (?P<id>\\S+)$\n"
    )
    lines, errors = mutate.runner_lines(proj)
    assert errors == []
    assert mutate.owner(lines, "tests/t.py::test_a").named == "seed {ids}"
    assert lines[-1].where.startswith(
        "scripts/scaffold/mutate-runner.lines:"
    )  # presence sibling: pack lines read


def test_command_quotes_and_keeps_other_braces(mutate):
    out = mutate.command(
        "run --opt '{\"a\": 1}' {ids} --file {file}", ["t[a, b]", "x"], "m y.sql"
    )
    assert out == "run --opt '{\"a\": 1}' 't[a, b]' x --file 'm y.sql'"


def test_a_mutation_name_with_a_comma_is_an_error(mutate):
    """SCAFFOLD_MUTATE splits names at commas, so a comma in a name could never be run."""
    mutations, errors = mutate.parse_mutations(M3.replace("m3", "a,b", 1))
    assert mutations == []
    assert errors == [
        (
            "mutations.md:1: the mutation name a,b holds a character other than letters, digits, _, - and .;"
            " rename it with only those characters, because SCAFFOLD_MUTATE splits names at commas"
        )
    ]


GOOD_RESULT = "^(?P<kind>X) (?P<id>x)$"


@pytest.mark.parametrize(
    ("line", "error"),
    [
        (
            "x\tc {ids}\t-",
            (
                "expected 4 tab-separated fields, found 3; separate the id pattern, the named command,"
                " the full command and the result regex with one TAB"
            ),
        ),
        (
            f"(\tc {{ids}}\t-\t{GOOD_RESULT}",
            "the id pattern does not compile (missing ), unterminated subpattern at position 0); fix the regex",
        ),
        (
            "x\tc {ids}\t-\t(",
            "the result regex does not compile (missing ), unterminated subpattern at position 0); fix the regex",
        ),
        (
            "x\tc {ids}\t-\t^(?P<kind>X) x$",
            "the result regex has no id group; add (?P<id>...) to the result regex",
        ),
        (
            "x\tc {ids}\t-\t^X (?P<id>x)$",
            "the result regex has no kind group; add (?P<kind>...) to the result regex",
        ),
        (
            f"x\tc {{ids}}\t\t{GOOD_RESULT}",
            "the full command is empty; write - when the line has no full command",
        ),
    ],
    ids=["fields", "pattern", "result", "no_id_group", "no_kind_group", "empty_full"],
)
def test_a_bad_runner_line_is_one_exact_error(mutate, line, error):
    lines, errors = mutate.parse_runner(line, "r.lines")
    assert (lines, errors) == ([], [f"r.lines:1: {error}"])


def test_runner_lines_skip_comments_and_blanks_and_read_a_dash_as_no_full_command(
    mutate,
):
    text = f"# a comment\n\nx\tc {{ids}}\t-\t{GOOD_RESULT}\ny\tc {{ids}}\tall\t{GOOD_RESULT}\n"
    lines, errors = mutate.parse_runner(text, "r.lines")
    assert errors == []
    assert [(ln.where, ln.full) for ln in lines] == [
        ("r.lines:3", None),
        ("r.lines:4", "all"),
    ]  # presence sibling: a real full command is kept as it is


# --- apply and restore (Task 4) ---

CALC = b"def add(a, b):\n    return a + b\n"
LOCK = ".review/mutate.lock"
BACKUP = ".review/mutate-backup/src__calc.py"


def _m(
    mutate,
    old="    return a + b",
    new="    return a - b",
    file="src/calc.py",
    name="m1",
):
    return mutate.Mutation(
        name, 1, file, ["tests/test_calc.py::test_add"], "add subtracts", old, new
    )


def _write(proj: Path, rel: str, data: bytes, mode: int = 0o644) -> Path:
    f = proj / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(data)
    f.chmod(mode)
    return f


def _files(folder: Path) -> dict[str, bytes]:
    """Every file under the folder with its bytes: an empty dict when the folder does not exist."""
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


def _lock(proj: Path, original: bytes, mutated: bytes, *, backup: bool) -> None:
    """The lock and the backup as apply writes them, written by hand: a kill after the lock or after the backup."""
    data = {
        "file": "src/calc.py",
        "mutation": "m1",
        "backup": BACKUP,
        "original_sha256": hashlib.sha256(original).hexdigest(),
        "mutated_sha256": hashlib.sha256(mutated).hexdigest(),
    }
    _write(proj, LOCK, json.dumps(data).encode())
    if backup:
        _write(proj, BACKUP, original)


def test_apply_then_restore_gives_the_same_bytes_and_mode(mutate, proj):
    f = _write(proj, "src/calc.py", CALC, mode=0o755)
    mutate.apply(proj, _m(mutate))
    assert f.read_bytes() == b"def add(a, b):\n    return a - b\n"
    assert (proj / LOCK).is_file()
    assert stat.S_IMODE(f.stat().st_mode) == 0o755  # the break keeps the mode too
    mutate.restore(proj)
    assert f.read_bytes() == CALC
    assert stat.S_IMODE(f.stat().st_mode) == 0o755
    assert not (proj / LOCK).exists()
    assert _files(proj / ".review/mutate-backup") == {}


def test_break_at_end_of_file_without_newline_restores_bytes(mutate, proj):
    original = b"def add(a, b):\n    return a + b"
    f = _write(proj, "src/calc.py", original)
    mutate.apply(proj, _m(mutate))
    assert f.read_bytes() == b"def add(a, b):\n    return a - b"
    mutate.restore(proj)
    assert f.read_bytes() == original


def test_crlf_file_matches_and_restores_bytes(mutate, proj):
    """The mutation file is LF text; the old text spans a line break, so it matches only as CRLF."""
    original = b"def add(a, b):\r\n    x = 1\r\n    return a + b\r\n"
    f = _write(proj, "src/calc.py", original)
    mutate.apply(
        proj,
        _m(
            mutate, old="    x = 1\n    return a + b", new="    x = 2\n    return a - b"
        ),
    )
    assert f.read_bytes() == b"def add(a, b):\r\n    x = 2\r\n    return a - b\r\n"
    mutate.restore(proj)
    assert f.read_bytes() == original


def test_old_text_twice_or_absent_is_refused_and_nothing_is_written(mutate, proj):
    original = CALC + b"def add2(a, b):\n    return a + b\n"
    f = _write(proj, "src/calc.py", original)
    review = _files(proj / ".review")
    with pytest.raises(mutate.MutateError, match="more than once"):
        mutate.apply(proj, _m(mutate))
    assert (f.read_bytes(), _files(proj / ".review")) == (original, review)
    with pytest.raises(mutate.MutateError, match="does not occur"):
        mutate.apply(proj, _m(mutate, old="    return a * b"))
    assert (f.read_bytes(), _files(proj / ".review")) == (original, review)


def test_apply_counts_an_old_text_that_overlaps_itself_twice(mutate, proj):
    """bytes.count does not count overlaps: in `aaa` it finds `aa` once, but the old text matches two places."""
    f = _write(proj, "src/calc.py", b"aaa\n")
    with pytest.raises(mutate.MutateError, match="more than once"):
        mutate.apply(proj, _m(mutate, old="aa", new="b"))
    assert f.read_bytes() == b"aaa\n"


def test_a_still_mutated_file_points_to_restore(mutate, proj):
    _write(proj, "src/calc.py", CALC)
    mutate.apply(proj, _m(mutate))
    with pytest.raises(mutate.MutateError, match="make scaffold-mutate-restore"):
        mutate.apply(proj, _m(mutate))
    # without the lock, the refusal points to the backup and a restore by hand
    (proj / LOCK).unlink()
    with pytest.raises(mutate.MutateError, match=f"by hand from {BACKUP}"):
        mutate.apply(proj, _m(mutate))


def test_refused_targets(mutate, proj):
    old = "    return a + b"
    outside = _write(proj.parent, "x.py", CALC)
    _write(proj, "src/calc.py", CALC)
    (proj / "src/link.py").symlink_to("calc.py")
    _write(proj, ".review/evidence.md", CALC)
    _write(proj, "scripts/scaffold/mutate-runner.lines", CALC)
    _write(proj, "docs/scaffold/mutate-runner.lines", CALC)
    before = _files(proj)
    cases = {
        "../x.py": "outside the repository",
        ".review/evidence.md": ".review/",
        "scripts/scaffold/mutate.py": "the mutation helper",
        "scripts/scaffold/guard.py": "the mutation helper",
        "scripts/scaffold/inputs.py": "the mutation helper",
        "scripts/scaffold/mutate-runner.lines": "the mutation helper",
        "docs/scaffold/mutate-runner.lines": "the mutation helper",
        "src/link.py": "symlink",
        "src/missing.py": "does not exist",
    }
    for rel, problem in cases.items():
        with pytest.raises(mutate.MutateError, match=problem):
            mutate.apply(proj, _m(mutate, old=old, file=rel))
    assert _files(proj) == before  # no lock, no backup, no target changed
    assert outside.read_bytes() == CALC


def test_restore_after_a_kill_before_the_break(mutate, proj):
    f = _write(proj, "src/calc.py", CALC)
    _lock(proj, CALC, b"mutated", backup=True)
    line = mutate.restore(proj)
    assert "original bytes" in line
    assert "temp file" not in line  # the count shows only when a temp file was removed
    assert f.read_bytes() == CALC
    assert not (proj / LOCK).exists()
    assert not (proj / BACKUP).exists()


def test_restore_refuses_an_edited_file_and_drop_clears_the_lock(mutate, proj):
    f = _write(proj, "src/calc.py", CALC)
    mutate.apply(proj, _m(mutate))
    edited = f.read_bytes() + b"# my edit\n"
    f.write_bytes(edited)
    with pytest.raises(mutate.MutateError) as refused:
        mutate.restore(proj)
    assert f"diff {BACKUP} src/calc.py" in str(refused.value)
    assert "make scaffold-mutate-restore SCAFFOLD_MUTATE_DROP=1" in str(refused.value)
    assert f.read_bytes() == edited
    assert (proj / LOCK).exists()
    mutate.restore(proj, drop=True)
    assert f.read_bytes() == edited
    assert not (proj / LOCK).exists()
    assert not (proj / BACKUP).exists()


def test_two_mutations_on_one_file_run_in_order(mutate, proj):
    original = b"def add(a, b):\n    x = 1\n    return a + b\n"
    f = _write(proj, "src/calc.py", original)
    mutate.apply(proj, _m(mutate))
    mutate.restore(proj)
    mutate.apply(proj, _m(mutate, old="    x = 1", new="    x = 2", name="m2"))
    assert f.read_bytes() == b"def add(a, b):\n    x = 2\n    return a + b\n"
    mutate.restore(proj)
    assert f.read_bytes() == original


def test_restore_with_a_lock_and_no_backup_removes_the_lock(mutate, proj):
    f = _write(proj, "src/calc.py", CALC)
    _lock(proj, CALC, b"mutated", backup=False)
    mutate.restore(proj)
    assert f.read_bytes() == CALC
    assert not (proj / LOCK).exists()


def test_restore_refuses_a_lock_that_is_not_json_and_drop_removes_it(mutate, proj):
    _write(proj, LOCK, b"{not json")
    with pytest.raises(mutate.MutateError) as refused:
        mutate.restore(proj)
    assert LOCK in str(refused.value)
    assert "make scaffold-mutate-restore SCAFFOLD_MUTATE_DROP=1" in str(refused.value)
    assert (proj / LOCK).exists()
    mutate.restore(proj, drop=True)
    assert not (proj / LOCK).exists()


def test_restore_refuses_a_lock_with_no_file_and_drop_removes_it(mutate, proj):
    _write(proj, LOCK, json.dumps({"mutation": "m1"}).encode())
    with pytest.raises(mutate.MutateError) as refused:
        mutate.restore(proj)
    assert LOCK in str(refused.value)
    assert "make scaffold-mutate-restore SCAFFOLD_MUTATE_DROP=1" in str(refused.value)
    mutate.restore(proj, drop=True)
    assert not (proj / LOCK).exists()


def test_restore_refuses_a_lock_whose_backup_is_another_file(mutate, proj):
    """The restore deletes the backup it names: a lock that names a source file there must not delete it."""
    f = _write(proj, "src/calc.py", CALC)
    _lock(proj, CALC, b"mutated", backup=False)
    data = json.loads((proj / LOCK).read_text())
    _write(proj, LOCK, json.dumps({**data, "backup": "src/calc.py"}).encode())
    with pytest.raises(mutate.MutateError, match="SCAFFOLD_MUTATE_DROP=1"):
        mutate.restore(proj)
    mutate.restore(proj, drop=True)
    assert f.read_bytes() == CALC
    assert not (proj / LOCK).exists()


def test_restore_refuses_a_backup_that_does_not_hold_the_original_bytes(mutate, proj):
    mutated = b"def add(a, b):\n    return a - b\n"
    f = _write(proj, "src/calc.py", mutated)
    _lock(proj, CALC, mutated, backup=True)
    _write(proj, BACKUP, b"def add(a, b):\n")  # cut short
    with pytest.raises(mutate.MutateError, match="backup"):
        mutate.restore(proj)
    assert f.read_bytes() == mutated
    assert (proj / BACKUP).read_bytes() == b"def add(a, b):\n"


def test_restore_without_a_lock_names_a_stray_backup(mutate, proj):
    assert mutate.restore(proj) == "no mutation is applied"
    _write(proj, BACKUP, CALC)
    line = mutate.restore(proj)
    assert line.startswith("no mutation is applied") and BACKUP in line
    assert (
        proj / BACKUP
    ).read_bytes() == CALC  # presence sibling: the stray backup stays


def test_apply_refuses_a_backup_from_an_earlier_run(mutate, proj):
    """A kill can leave a backup with no lock. It is the only copy of the original, so apply never writes over it."""
    f = _write(proj, "src/calc.py", b"def add(a, b):\n    x = 1\n    return a + b\n")
    mutate.apply(proj, _m(mutate))
    (proj / LOCK).unlink()
    before, review = f.read_bytes(), _files(proj / ".review")
    with pytest.raises(mutate.MutateError, match="from an earlier run"):
        mutate.apply(proj, _m(mutate, old="    x = 1", new="    x = 2", name="m2"))
    assert (f.read_bytes(), _files(proj / ".review")) == (before, review)


def test_apply_refuses_another_file_while_a_lock_exists(mutate, proj):
    _write(proj, "src/calc.py", CALC)
    other = _write(proj, "src/other.py", b"x = 1\n")
    mutate.apply(proj, _m(mutate))
    review = _files(proj / ".review")
    with pytest.raises(mutate.MutateError, match="mutate.lock exists"):
        mutate.apply(
            proj, _m(mutate, old="x = 1", new="x = 2", file="src/other.py", name="m2")
        )
    assert (other.read_bytes(), _files(proj / ".review")) == (b"x = 1\n", review)


def test_restore_drop_refuses_a_break_that_a_plain_restore_puts_back(mutate, proj):
    f = _write(proj, "src/calc.py", CALC)
    mutate.apply(proj, _m(mutate))
    mutated, review = f.read_bytes(), _files(proj / ".review")
    with pytest.raises(mutate.MutateError, match="without SCAFFOLD_MUTATE_DROP"):
        mutate.restore(proj, drop=True)
    assert (f.read_bytes(), _files(proj / ".review")) == (mutated, review)
    mutate.restore(proj)
    assert f.read_bytes() == CALC
    assert not (proj / LOCK).exists()


# names that look like a temp file of calc.py but are not atomic_write's: the restore keeps each one
NOT_OUR_TEMPS = (
    ".calc.py.notes.tmp",  # a user's file
    ".calc.py.scaffold-mutate-notes.tmp",  # the marker, but not mkstemp's 8 characters
    ".calc.py.x.scaffold-mutate-abcd1234.tmp",  # the temp file of a sibling calc.py.x
    ".other.tmp",
)


def test_restore_removes_the_temp_files_of_a_killed_write(mutate, proj):
    f = _write(proj, "src/calc.py", CALC)
    mutate.apply(proj, _m(mutate))
    ours = _write(proj, "src/.calc.py.scaffold-mutate-k2j4x9ab.tmp", b"half")
    for name in NOT_OUR_TEMPS:
        _write(proj, f"src/{name}", b"keep")
    line = mutate.restore(proj)
    assert "removed 1 temp file" in line
    assert f.read_bytes() == CALC
    assert not ours.exists()
    assert {n: (proj / "src" / n).read_bytes() for n in NOT_OUR_TEMPS} == dict.fromkeys(
        NOT_OUR_TEMPS, b"keep"
    )


def test_restore_temp_pattern_matches_the_name_atomic_write_uses(
    mutate, proj, monkeypatch
):
    """The pattern and atomic_write's mkstemp call must agree, or restore never finds a killed write's temp file."""
    f = _write(proj, "src/calc.py", CALC)
    names = []
    real = mutate.tempfile.mkstemp

    def recording(*args, **kwargs):
        fd, name = real(*args, **kwargs)
        names.append(Path(name).name)
        return fd, name

    monkeypatch.setattr(mutate.tempfile, "mkstemp", recording)
    mutate.atomic_write(f, b"new\n")
    pattern = re.escape(".calc.py." + mutate.TEMP_MARK) + mutate.TEMP_RANDOM + r"\.tmp"
    assert len(names) == 1 and re.fullmatch(pattern, names[0]), names


def test_restore_with_an_unreadable_backup_refuses_or_drops_without_a_traceback(
    mutate, proj
):
    if os.geteuid() == 0:
        pytest.skip("root reads a file with mode 000")
    f = _write(proj, "src/calc.py", CALC)
    mutate.apply(proj, _m(mutate))
    mutated = f.read_bytes()
    (proj / BACKUP).chmod(0)
    with pytest.raises(mutate.MutateError, match="cannot be read") as refused:
        mutate.restore(proj)
    # an intact backup is the only copy of the original: the fix makes it readable, and DROP would delete it
    assert f"chmod u+r {BACKUP}" in str(refused.value)
    assert "SCAFFOLD_MUTATE_DROP" not in str(refused.value)
    assert f.read_bytes() == mutated and (proj / LOCK).exists()
    mutate.restore(proj, drop=True)
    assert f.read_bytes() == mutated
    assert not (proj / LOCK).exists() and not (proj / BACKUP).exists()
    # the file holds its original bytes: the restore needs no backup, so an unreadable one does not stop it
    _lock(proj, mutated, b"mutated", backup=True)
    (proj / BACKUP).chmod(0)
    assert "original bytes" in mutate.restore(proj)
    assert not (proj / LOCK).exists() and not (proj / BACKUP).exists()


# --- the run loop (Task 5) ---

PY_ID = r"^[^\s:-][^\s:]*\.py(::|$)"
DBT_ID = r"^(?!.*\.py(::|$))\S+$"
RESULT = r"^(?P<kind>PASSED|FAILED|ERROR) (?P<id>[^\s\[]+(?:\[.*?\])?)(?: - (?P<message>.*))?$"
EVIDENCE = ".review/evidence.md"
BROKEN = b"def add(a, b):\n    return a - b\n"


def _seed(proj: Path, *lines: str) -> None:
    """Stopgap until Tasks 6 and 7 ship the pack runner lines (ruling R3): the runner lines go into the seed file of
    the render copy, and a seed line wins."""
    _write(
        proj, "docs/scaffold/mutate-runner.lines", ("\n".join(lines) + "\n").encode()
    )


def _py_line(named: str = "named {ids}", full: str = "full") -> str:
    return f"{PY_ID}\t{named}\t{full}\t{RESULT}"


class Fake:
    """A runner that answers each command from a queue per first word of the command. An answer is the output, or
    (exit code, output). It records the command, the env and the bytes of src/calc.py at the time of each call."""

    def __init__(self, proj: Path, answers: dict[str, list]):
        self.proj, self.answers, self.calls = proj, answers, []

    def __call__(self, command, cwd, env, timeout):
        self.calls.append((command, env, (self.proj / "src/calc.py").read_bytes()))
        answer = self.answers[command.split()[0]].pop(0)
        if isinstance(answer, tuple):
            return answer
        return (
            1 if re.search(r"^(FAILED|ERROR) ", answer, re.MULTILINE) else 0
        ), answer


def _ids_exist(*args, **kwargs):
    """A fake id checker for guard.check_evidence: every id exists, and no pytest starts."""
    return subprocess.CompletedProcess(args, 0, "", "")


def _run(
    mutate,
    proj,
    fake,
    tests=("tests/t.py::test_a",),
    *,
    full=False,
    base=None,
    timeout=60,
    broken="add subtracts",
):
    if not (proj / "src/calc.py").exists():
        _write(proj, "src/calc.py", CALC)
    lines, errors = mutate.runner_lines(proj)
    assert errors == [] and lines
    m = mutate.Mutation(
        "m3",
        1,
        "src/calc.py",
        list(tests),
        broken,
        "    return a + b",
        "    return a - b",
    )
    return mutate.run_one(
        proj,
        m,
        lines,
        full=full,
        base=base,
        base_branch=None,
        timeout=timeout,
        run=fake,
        check_run=_ids_exist,
    )


def _restored(proj: Path) -> bool:
    """The file holds its original bytes, and the lock and the backup are gone."""
    return (
        (proj / "src/calc.py").read_bytes() == CALC
        and not (proj / LOCK).exists()
        and not _files(proj / ".review/mutate-backup")
    )


def test_named_red_then_green_writes_one_block(mutate, proj):
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\n",
                "PASSED tests/t.py::test_a\n",
            ]
        },
    )
    wrote, printed = _run(mutate, proj, fake)
    assert wrote
    assert (
        (proj / EVIDENCE)
        .read_text()
        .endswith(
            "### test: tests/t.py::test_a\nbroken: add subtracts\nred: assert 3 == 2\n"
        )
    )
    assert printed[-1] == "m3: red 1 of 1 named, green after restore, block written"
    # the red run saw the break, the green run the original bytes
    assert [(c[0], c[2]) for c in fake.calls] == [
        ("named tests/t.py::test_a", BROKEN),
        ("named tests/t.py::test_a", CALC),
    ]
    assert _restored(proj)


def test_parametrized_id_with_space_and_bracket_message(mutate, proj):
    rx = re.compile(RESULT)
    out = "FAILED tests/t.py::test_p[a, b] - assert [1] == [2]\n"
    assert mutate.read_results(out, rx) == {
        "tests/t.py::test_p[a, b]": mutate.Outcome("FAILED", "assert [1] == [2]")
    }
    _seed(proj, _py_line())
    fake = Fake(proj, {"named": [out, "PASSED tests/t.py::test_p[a, b]\n"]})
    wrote, _ = _run(mutate, proj, fake, tests=["tests/t.py::test_p[a, b]"])
    assert wrote
    assert fake.calls[0][0] == "named 'tests/t.py::test_p[a, b]'"
    assert (
        (proj / EVIDENCE)
        .read_text()
        .endswith(
            "### test: tests/t.py::test_p[a, b]\nbroken: add subtracts\nred: assert [1] == [2]\n"
        )
    )


def test_a_named_test_that_stays_green_writes_no_block(mutate, proj):
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\nPASSED tests/t.py::test_b\n"
            ]
        },
    )
    wrote, printed = _run(
        mutate, proj, fake, tests=["tests/t.py::test_a", "tests/t.py::test_b"]
    )
    assert not wrote
    assert "tests/t.py::test_b" in printed[-1] and "stayed green" in printed[-1]
    assert (
        "tests/t.py::test_a" not in printed[-1]
    )  # presence sibling: only the green id is named
    assert not (proj / EVIDENCE).exists()
    assert len(fake.calls) == 1 and _restored(proj)


def test_a_missing_named_id_is_cannot_tell(mutate, proj):
    _seed(proj, _py_line())
    noise = [f"noise {n}" for n in range(1, 21)]
    out = "\n".join([*noise[:-1], "=" * 10_000, noise[-1]]) + "\n"
    fake = Fake(proj, {"named": [(4, out)]})
    wrote, printed = _run(mutate, proj, fake)
    assert not wrote
    assert any("cannot tell" in p and "tests/t.py::test_a" in p for p in printed)
    # the last 15 output lines, each cut to 300 characters
    assert any(p.endswith("noise 20") for p in printed) and any(
        p.endswith("noise 7") for p in printed
    )
    assert not any(p.endswith("noise 6") for p in printed)
    assert any(p.endswith("=" * 300) for p in printed) and not any(
        "=" * 301 in p for p in printed
    )
    assert not (proj / EVIDENCE).exists() and _restored(proj)


def test_red_line_strips_line_numbers(mutate):
    m = mutate.Mutation("m", 1, "f", ["t.py::a"], "b", "o", "n")
    red = mutate.red_line
    O = mutate.Outcome
    assert (
        red(m, {"t.py::a": O("FAILED", "AssertionError at calc.py:42:7")})
        == "AssertionError at calc.py"
    )
    assert (
        red(m, {"t.py::a": O("FAILED", "File x.py, line 42 in add")})
        == "File x.py in add"
    )
    assert red(m, {"t.py::a": O("ERROR", "boom in x.py:3")}) == "error: boom in x.py"
    assert red(m, {"t.py::a": O("FAILED", "")}) == "failed: t.py::a"


def test_a_file_level_error_covers_its_tests_and_reruns_the_others(mutate, proj):
    _seed(proj, _py_line())
    tests = ["tests/a.py::test_a", "tests/b.py::test_b"]
    fake = Fake(
        proj,
        {
            "named": [
                (4, "ERROR tests/a.py\n"),
                "FAILED tests/b.py::test_b - assert 1 == 2\n",
                "PASSED tests/a.py::test_a\nPASSED tests/b.py::test_b\n",
            ]
        },
    )
    wrote, _ = _run(mutate, proj, fake, tests=tests)
    assert wrote
    assert [c[0] for c in fake.calls] == [
        "named tests/a.py::test_a tests/b.py::test_b",
        "named tests/b.py::test_b",  # only the missing id that the error does not cover
        "named tests/a.py::test_a tests/b.py::test_b",
    ]
    assert (
        (proj / EVIDENCE)
        .read_text()
        .endswith(
            "### test: tests/a.py::test_a, tests/b.py::test_b\nbroken: add subtracts\nred: error: tests/a.py::test_a\n"
        )
    )


def test_full_mode_keeps_only_ids_the_break_turned_red(mutate, proj):
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "full": [
                "FAILED tests/t.py::test_x\nFAILED tests/t.py::test_y\nFAILED tests/u.py::test_z\nFAILED stray::t\n"
            ],
            "named": [
                "PASSED tests/t.py::test_x\nPASSED tests/t.py::test_y\nFAILED tests/u.py::test_z\n"
            ],
        },
    )
    wrote, printed = _run(mutate, proj, fake, tests=["tests/t.py::test_x"], full=True)
    assert wrote
    assert [c[0] for c in fake.calls] == [
        "full",
        "named tests/t.py::test_x tests/t.py::test_y tests/u.py::test_z",
    ]
    assert (
        (proj / EVIDENCE)
        .read_text()
        .endswith(
            "### test: tests/t.py::test_x, tests/t.py::test_y\nbroken: add subtracts\nred: failed: tests/t.py::test_x\n"
        )
    )
    assert any(
        "tests/u.py::test_z" in p and "red before the break" in p for p in printed
    )
    assert any("stray::t" in p and "no runner line owns it" in p for p in printed)


def test_the_tail_keeps_a_hint_line_whole_and_in_view(mutate):
    """A runner's hint: line holds a command to copy. The tail never cuts it, and shows it before the last lines when
    more lines follow it, so hints keep their order: one before the last lines prints before a hint inside them. Any
    other long line is still cut."""
    hint = "hint: " + "x" * 394
    long = "y" * 400
    late_hint = "hint: " + "z" * 394
    out = "\n".join([hint, *[f"line {i}" for i in range(20)], long, late_hint])
    tail = mutate._tail(out)
    assert len(hint) == len(long) == 400 > mutate.TAIL_WIDTH
    assert tail[0] == f"  {hint}"  # outside the last lines: printed before them
    assert tail[-1] == f"  {late_hint}"  # inside the last lines: whole
    assert tail.index(f"  {hint}") < tail.index(
        f"  {late_hint}"
    )  # a before b, as the runner printed them
    assert f"  {long[: mutate.TAIL_WIDTH]}" in tail and f"  {long}" not in tail
    assert len(tail) == mutate.TAIL_LINES + 1


def test_full_mode_prints_the_tail_of_a_command_with_no_result_line(mutate, proj):
    """A crashed full command must not go silent, also when it owns no named id."""
    _seed(proj, _py_line(), f"{DBT_ID}\tother {{ids}}\tcrash\t{RESULT}")
    fake = Fake(
        proj,
        {
            "full": ["FAILED tests/t.py::test_a - assert 3 == 2\n"],
            "crash": [
                (2, "Traceback (most recent call last):\nRuntimeError: no profile\n")
            ],
            "named": ["PASSED tests/t.py::test_a\n"],
        },
    )
    wrote, printed = _run(mutate, proj, fake, full=True)
    assert wrote
    assert any("exited 2" in p and "no result line" in p for p in printed)
    assert any(p.endswith("RuntimeError: no profile") for p in printed)


def test_full_mode_leaves_out_an_id_the_guard_would_fail(tmp_path):
    p = render(tmp_path / "p", sync=True, **{**DBT_ANSWERS, "packs": ["python", "dbt"]})
    git = [
        "git",
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    _write(p, "src/calc.py", CALC)
    subprocess.run([*git, "add", "-A"], cwd=p, check=True)
    subprocess.run([*git, "commit", "-qm", "base"], cwd=p, check=True)
    base = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=p, capture_output=True, text=True, check=True
    )
    _seed(
        p,
        f"{DBT_ID}\tdbt-named {{ids}}\tdbt-full\t{RESULT}",
        _py_line("py-named {ids}", "py-full"),
    )
    fake = Fake(
        p,
        {
            "dbt-full": ["FAILED order_status::t - expected 1, got 2\n"],
            "py-full": ["FAILED tests/test_other.py::test_q - assert 0\n"],
            "dbt-named": ["PASSED order_status::t\n"],
            "py-named": ["PASSED tests/test_other.py::test_q\n"],
        },
    )
    wrote, printed = _run(
        load(p), p, fake, tests=["order_status::t"], full=True, base=base.stdout.strip()
    )
    assert wrote
    assert (
        (p / EVIDENCE).read_text()
        == "### test: order_status::t\nbroken: add subtracts\nred: expected 1, got 2\n"
    )
    assert any(
        "tests/test_other.py::test_q" in line
        and "also red, not recorded" in line
        and "names no test from a file this change touches" in line
        and "evidence block at line"
        not in line  # the trial block's line number is left out
        for line in printed
    )


def test_a_stale_older_block_does_not_stop_the_write(mutate, proj):
    stale = "### test: tests/gone.py::t\nbroken: an older break\n"  # no red:, so the guard rejects it
    _write(proj, EVIDENCE, stale.encode())
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\n",
                "PASSED tests/t.py::test_a\n",
            ]
        },
    )
    wrote, _ = _run(mutate, proj, fake)
    assert wrote
    assert (proj / EVIDENCE).read_text() == (
        f"{stale}\n### test: tests/t.py::test_a\nbroken: add subtracts\nred: assert 3 == 2\n"
    )


def test_a_green_run_failure_writes_no_block_and_restores(mutate, proj):
    _seed(proj, _py_line())
    green = "FAILED tests/t.py::test_a - assert 3 == 2\nhint: build the parents first\n"
    fake = Fake(proj, {"named": ["FAILED tests/t.py::test_a - assert 3 == 2\n", green]})
    wrote, printed = _run(mutate, proj, fake)
    assert not wrote
    assert any(
        "did not pass after the restore" in p and "tests/t.py::test_a" in p
        for p in printed
    )
    assert any(p.endswith("hint: build the parents first") for p in printed)
    assert not (proj / EVIDENCE).exists()
    assert (proj / "src/calc.py").read_bytes() == CALC and _restored(proj)


def test_same_broken_text_prints_the_superseded_note(mutate, proj):
    older = "### test: tests/t.py::test_a\nbroken: add subtracts\nred: an older run\n"
    _write(proj, EVIDENCE, older.encode())
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\n",
                "PASSED tests/t.py::test_a\n",
            ]
        },
    )
    wrote, printed = _run(mutate, proj, fake)
    assert wrote
    assert any("superseded: <why>" in p for p in printed)
    assert (proj / EVIDENCE).read_text().count("broken: add subtracts") == 2


def test_the_env_drops_virtual_env_and_sets_columns(mutate, proj, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/somewhere/.venv")
    monkeypatch.setenv("COLUMNS", "80")
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\n",
                "PASSED tests/t.py::test_a\n",
            ]
        },
    )
    assert _run(mutate, proj, fake)[0]
    for _, env, _ in fake.calls:
        assert "VIRTUAL_ENV" not in env
        assert (env["COLUMNS"], env["PYTHONDONTWRITEBYTECODE"]) == ("10000", "1")
        assert (
            env["PATH"] == os.environ["PATH"]
        )  # presence sibling: the rest of the environment passes through


def test_timeout_kills_the_group_and_restores(mutate, proj):
    _seed(
        proj,
        _py_line(
            named="echo started; echo $$ > pid; sleep 30 & sleep 30; wait {ids}",
            full="-",
        ),
    )
    started = time.monotonic()
    wrote, printed = _run(mutate, proj, mutate.shell, timeout=1)
    assert not wrote and time.monotonic() - started < 20
    assert any(
        "timed out after 1s" in p and "SCAFFOLD_MUTATE_TIMEOUT" in p for p in printed
    )
    assert "  started" in printed  # the output before the stop is printed
    assert _restored(proj)
    _wait_until_the_group_is_gone(int((proj / "pid").read_text()))


def _wait_until_the_group_is_gone(pgid: int) -> None:
    """With start_new_session, the group id is the shell's pid. The reaping of orphans is asynchronous, and on macOS
    a group that holds only zombies answers EPERM, so poll for up to 5 seconds until the group is gone."""
    deadline = time.monotonic() + 5
    while True:
        try:
            os.killpg(pgid, 0)
        except ProcessLookupError:
            return
        except PermissionError:
            pass  # zombies only: not reaped yet
        assert time.monotonic() < deadline, "the process group still runs"
        time.sleep(0.1)


def test_ctrl_c_restores_and_reraises(mutate, proj):
    _seed(proj, _py_line())
    before = signal.getsignal(signal.SIGINT)

    def interrupt(command, cwd, env, timeout):
        assert (proj / "src/calc.py").read_bytes() == BROKEN
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _run(mutate, proj, interrupt)
    assert _restored(proj)
    assert (
        signal.getsignal(signal.SIGINT) is before
    )  # the restore put the old Ctrl-C handler back


# --- fix round 1 ---


def test_a_red_line_beats_passed_and_failed_beats_error(mutate):
    """Ruling R16: the test runner prints its summary grouped PASSED, then ERROR, then FAILED (probed)."""
    out = (
        "PASSED tests/test_t.py::test_body_passes\n"
        "ERROR tests/test_t.py::test_body_passes - RuntimeError: teardown boom\n"
        "ERROR tests/test_t.py::test_body_fails - RuntimeError: teardown boom\n"
        "FAILED tests/test_t.py::test_body_fails - assert 3 == 2\n"
    )
    assert mutate.read_results(out, re.compile(RESULT)) == {
        "tests/test_t.py::test_body_passes": mutate.Outcome(
            "ERROR", "RuntimeError: teardown boom"
        ),
        "tests/test_t.py::test_body_fails": mutate.Outcome("FAILED", "assert 3 == 2"),
    }


def test_a_group_of_zombies_does_not_escape_shell(mutate, tmp_path, monkeypatch):
    """On macOS, killpg on a group that holds only zombies raises PermissionError. shell still stops the command and
    raises its timeout refusal."""
    real = os.killpg

    def zombies(pgid, sig):
        real(pgid, sig)
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(mutate.os, "killpg", zombies)
    with pytest.raises(mutate.MutateError, match="timed out after 1s") as caught:
        mutate.shell(
            "echo started; echo $$ > pid; sleep 30", tmp_path, dict(os.environ), 1
        )
    monkeypatch.undo()
    assert "started" in caught.value.output
    _wait_until_the_group_is_gone(int((tmp_path / "pid").read_text()))


def test_ctrl_c_in_shell_kills_the_group(mutate, tmp_path):
    def ctrl_c(signum, frame):
        """The timer ticks every 0.1 seconds, and Ctrl-C comes only once the shell has written its pid: a slow
        process start must not make the test read a pid file that does not exist yet."""
        if (tmp_path / "pid").exists():
            raise KeyboardInterrupt

    old = signal.signal(signal.SIGALRM, ctrl_c)
    signal.setitimer(signal.ITIMER_REAL, 0.1, 0.1)
    try:
        with pytest.raises(KeyboardInterrupt):
            mutate.shell(
                "echo $$ > pid; sleep 30 & sleep 30; wait",
                tmp_path,
                dict(os.environ),
                60,
            )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
    _wait_until_the_group_is_gone(int((tmp_path / "pid").read_text()))


def test_a_file_id_is_not_green_while_a_red_test_inside_is_silent(mutate, proj):
    """Ruling R17: every test that was red with the break must read PASSED after the restore."""
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/a.py::test_x - assert 3 == 2\nPASSED tests/a.py::test_y\n",
                "PASSED tests/a.py::test_y\n",
            ]
        },
    )
    wrote, printed = _run(mutate, proj, fake, tests=["tests/a.py"])
    assert not wrote
    assert "tests/a.py (tests/a.py::test_x: no result line) did not pass" in printed[-1]
    assert not (proj / EVIDENCE).exists() and _restored(proj)


def test_a_runner_that_deletes_the_lock_leaves_no_block(mutate, proj):
    """Ruling R18: restore answers "no mutation is applied", but the file still holds the break."""
    _seed(proj, _py_line())

    def deletes_the_lock(command, cwd, env, timeout):
        """The red run deletes the lock; a green run, if one comes, passes."""
        if (proj / LOCK).exists():
            (proj / LOCK).unlink()
            return 1, "FAILED tests/t.py::test_a - assert 3 == 2\n"
        return 0, "PASSED tests/t.py::test_a\n"

    wrote, printed = _run(mutate, proj, deletes_the_lock)
    assert not wrote
    assert (proj / "src/calc.py").read_bytes() == BROKEN  # no write to the file
    assert any(
        "does not hold the bytes it had before the break" in p
        and f"diff {BACKUP} src/calc.py" in p
        for p in printed
    )
    assert "no block written" in printed[-1]
    assert not (proj / EVIDENCE).exists()


def test_an_id_no_runner_line_owns_names_both_runner_files(mutate, proj):
    _seed(proj, _py_line())
    wrote, printed = _run(mutate, proj, Fake(proj, {}), tests=["order_status::t"])
    assert not wrote
    assert (
        "docs/scaffold/mutate-runner.lines or scripts/scaffold/mutate-runner.lines"
        in printed[-1]
    )
    assert "order_status::t" in printed[-1]
    assert (proj / "src/calc.py").read_bytes() == CALC and not (proj / LOCK).exists()


def test_the_restore_runs_off_the_main_thread(mutate, proj):
    """A handler can be set only in the main thread: the restore runs without the Ctrl-C guard there."""
    _write(proj, "src/calc.py", CALC)
    mutate.apply(proj, _m(mutate))
    got = []
    t = threading.Thread(target=lambda: got.append(mutate._restore(proj)))
    t.start()
    t.join()
    assert got and got[0][1] is True
    assert (proj / "src/calc.py").read_bytes() == CALC


# --- fix round 2 ---


def test_a_green_run_timeout_prints_the_output_before_the_stop(mutate, proj):
    _seed(proj, _py_line())
    answers = ["FAILED tests/t.py::test_a - assert 3 == 2\n"]

    def hangs_after_the_restore(command, cwd, env, timeout):
        if answers:
            return 1, answers.pop()
        raise mutate.Timeout(
            "the command timed out after 60s and was stopped: x; raise SCAFFOLD_MUTATE_TIMEOUT",
            "waiting for the lock",
        )

    wrote, printed = _run(mutate, proj, hangs_after_the_restore)
    assert not wrote
    assert "  waiting for the lock" in printed
    assert "cannot tell after the restore" in printed[-1]


def test_guard_errors_on_the_named_block_lose_their_line_prefixes(mutate, proj):
    """An empty broken: gives one guard error of each prefix: `evidence line 2:` and `evidence block at line 1:`."""
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\n",
                "PASSED tests/t.py::test_a\n",
            ]
        },
    )
    wrote, printed = _run(mutate, proj, fake, broken="")
    assert not wrote
    assert "  empty value for 'broken'" in printed
    assert "  missing broken" in printed
    assert not any(p.lstrip().startswith("evidence") for p in printed)


# --- the command and the shipped runner line (Task 6) ---

PY_NAMED = 'uv run --locked pytest -q -rA --tb=no -p no:randomly -m "" -k "" {ids}'
PY_FULL = 'uv run --locked pytest -q -rA --tb=no -p no:randomly -m "" -k "" --continue-on-collection-errors'


def test_the_python_render_has_one_runner_line_that_owns_pytest_ids(mutate, proj):
    owned = "scripts/scaffold/mutate-runner.lines"
    text = (proj / owned).read_text()
    lines, errors = mutate.parse_runner(text, owned)
    assert errors == [] and len(lines) == 1
    line = mutate.owner(lines, "tests/t.py::test_a")
    assert (line.named, line.full) == (PY_NAMED, PY_FULL)
    # the literal of the parametrized-id test (Review Focus 3), so that test pins the shipped line
    assert line.result.pattern == RESULT
    assert PY_RUNNER.rstrip("\n") in text.splitlines()
    assert (
        mutate.owner(lines, "order_status::t") is None
    )  # absence sibling: a dbt id is not a pytest id


def test_a_seed_line_with_the_pack_pattern_shadows_the_whole_pack_line(mutate, proj):
    """A seed line with the same id pattern replaces the pack line, full command included, so a seed whose full
    command is - stops a second full suite."""
    _seed(proj, _py_line("mine {ids}", "-"))
    lines, errors = mutate.runner_lines(proj)
    assert errors == []
    assert [(ln.where, ln.full) for ln in lines] == [
        ("docs/scaffold/mutate-runner.lines:1", None)
    ]


def _mutations(proj: Path, *names: str) -> None:
    """The mutation file with one break of src/calc.py per name, each named test tests/t.py::test_a."""
    _write(proj, "src/calc.py", CALC)
    text = "\n".join(
        f"### mutation: {n}\nfile: src/calc.py\ntests: tests/t.py::test_a\nbroken: add subtracts\n"
        "old:\n```\n    return a + b\n```\nnew:\n```\n    return a - b\n```\n"
        for n in names
    )
    _write(proj, ".review/mutations.md", text.encode())


def _main(mutate, proj, monkeypatch, *argv, **kwargs) -> int:
    monkeypatch.chdir(proj)
    return mutate.main(list(argv), **kwargs)


def _cmd(names="m1", full="", timeout="", base_branch="main") -> list[str]:
    return [
        "run",
        "--names",
        names,
        "--full",
        full,
        "--timeout",
        timeout,
        "--base-branch",
        base_branch,
    ]


class Calls:
    """A stand-in for run_one: it records each mutation name and its keyword arguments. The names in `fail` write
    no block."""

    def __init__(self, fail=()):
        self.fail, self.names, self.kwargs = set(fail), [], []

    def __call__(self, root, m, lines, **kwargs):
        self.names.append(m.name)
        self.kwargs.append(kwargs)
        return m.name not in self.fail, []


def test_main_with_no_names_is_a_usage_error(mutate, proj, monkeypatch, capsys):
    _mutations(proj, "m1")
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd(names=" , ")) == 2
    assert "SCAFFOLD_MUTATE=" in capsys.readouterr().out
    assert calls.names == []


def test_main_with_an_unknown_name_lists_the_known_names(
    mutate, proj, monkeypatch, capsys
):
    _mutations(proj, "m1", "m2")
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd(names="m1,m9")) == 2
    out = capsys.readouterr().out
    assert "m9" in out and "m1, m2" in out and "SCAFFOLD_MUTATE=" in out
    assert calls.names == []  # a bad name stops the run before the first break


def test_main_refuses_to_start_while_a_lock_exists(mutate, proj, monkeypatch, capsys):
    _mutations(proj, "m1")
    _lock(proj, CALC, BROKEN, backup=True)
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd()) == 2
    assert "make scaffold-mutate-restore" in capsys.readouterr().out
    assert calls.names == [] and (proj / LOCK).exists()


def test_main_runs_the_names_in_order_and_stops_at_the_first_failure(
    mutate, proj, monkeypatch, capsys
):
    _mutations(proj, "m1", "m2", "m3")
    calls = Calls(fail={"m2"})
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd(names="m1,m2,m3")) == 1
    assert calls.names == ["m1", "m2"]
    assert "not run: m3" in capsys.readouterr().out.splitlines()[-1]
    # presence sibling: with no failure every name runs, in the order given
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd(names="m3,m1")) == 0
    assert calls.names == ["m3", "m1"]


@pytest.mark.parametrize(
    ("value", "full"), [("", False), ("0", False), ("1", True), ("yes", None)]
)
def test_main_full_flag_reads_empty_and_0_as_off_and_1_as_on(
    mutate, proj, monkeypatch, capsys, value, full
):
    _mutations(proj, "m1")
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    code = _main(mutate, proj, monkeypatch, *_cmd(full=value))
    if full is None:
        assert code == 2 and calls.names == []
        assert "SCAFFOLD_MUTATE_FULL=1" in capsys.readouterr().out
    else:
        assert code == 0 and calls.kwargs[0]["full"] is full


@pytest.mark.parametrize(("value", "code"), [("", 1), ("0", 1), ("1", 0), ("yes", 2)])
def test_main_restore_drop_flag_reads_empty_and_0_as_off_and_1_as_on(
    mutate, proj, monkeypatch, capsys, value, code
):
    """An edited file: a plain restore refuses (exit 1), and drop removes the lock and leaves the file."""
    edited = CALC + b"# my edit\n"
    _write(proj, "src/calc.py", edited)
    _lock(proj, CALC, BROKEN, backup=True)
    assert _main(mutate, proj, monkeypatch, "restore", "--drop", value) == code
    out = capsys.readouterr().out
    assert (proj / LOCK).exists() == (code != 0)
    assert (proj / "src/calc.py").read_bytes() == edited
    if code == 2:
        assert "SCAFFOLD_MUTATE_DROP=1" in out
    if code == 1:
        assert "holds neither its original nor its mutated bytes" in out


def test_main_restore_drop_refuses_a_break_a_plain_restore_puts_back(
    mutate, proj, monkeypatch, capsys
):
    """R13 through the command: the file holds the break and the backup is good, so drop exits 1 and keeps both."""
    _write(proj, "src/calc.py", BROKEN)
    _lock(proj, CALC, BROKEN, backup=True)
    assert _main(mutate, proj, monkeypatch, "restore", "--drop", "1") == 1
    assert "without SCAFFOLD_MUTATE_DROP" in capsys.readouterr().out
    assert (proj / LOCK).exists() and (proj / BACKUP).read_bytes() == CALC
    assert (proj / "src/calc.py").read_bytes() == BROKEN


def test_main_restore_with_nothing_to_do_exits_0(mutate, proj, monkeypatch, capsys):
    assert _main(mutate, proj, monkeypatch, "restore", "--drop", "") == 0
    assert capsys.readouterr().out.strip() == "no mutation is applied"


@pytest.mark.parametrize(
    ("value", "seconds"),
    [("", 1800), ("60", 60), ("0", None), ("1.5", None), ("\u00b2", None)],
)
def test_main_timeout_defaults_to_1800_and_must_be_a_positive_integer(
    mutate, proj, monkeypatch, capsys, value, seconds
):
    _mutations(proj, "m1")
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    code = _main(mutate, proj, monkeypatch, *_cmd(timeout=value))
    if seconds is None:
        assert code == 2 and calls.names == []
        assert "SCAFFOLD_MUTATE_TIMEOUT=" in capsys.readouterr().out
    else:
        assert code == 0 and calls.kwargs[0]["timeout"] == seconds


@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("no mutation file", "no .review/mutations.md"),
        ("format error", "mutations.md:1:"),
        ("bad runner line", "docs/scaffold/mutate-runner.lines:1:"),
        ("unowned id", "owns order_status::t"),
    ],
)
def test_main_usage_errors_exit_2_before_any_break(
    mutate, proj, monkeypatch, capsys, case, error
):
    _mutations(proj, "m1")
    mutations = proj / ".review/mutations.md"
    if case == "no mutation file":
        mutations.unlink()
    elif case == "format error":
        mutations.write_text(
            mutations.read_text().replace("### mutation: m1", "### mutation: a b")
        )
    elif case == "bad runner line":
        _seed(proj, "x\tno ids\t-\t" + RESULT)
    else:
        mutations.write_text(
            mutations.read_text().replace("tests/t.py::test_a", "order_status::t")
        )
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd()) == 2
    assert error in capsys.readouterr().out
    assert calls.names == [] and (proj / "src/calc.py").read_bytes() == CALC


def test_main_resolves_the_base_from_the_base_branch(mutate, proj, monkeypatch):
    git = [
        "git",
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "commit", "-qm", "base"], cwd=proj, check=True)
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    branch = subprocess.run(
        ["git", "symbolic-ref", "--short", "HEAD"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    _mutations(proj, "m1")
    calls = Calls()
    monkeypatch.setattr(mutate, "run_one", calls)
    assert _main(mutate, proj, monkeypatch, *_cmd(base_branch=branch)) == 0
    assert (calls.kwargs[0]["base"], calls.kwargs[0]["base_branch"]) == (head, branch)
    # absence sibling: a branch that does not exist leaves the diff unchecked, as in the guard
    assert _main(mutate, proj, monkeypatch, *_cmd(base_branch="nope")) == 0
    assert (calls.kwargs[1]["base"], calls.kwargs[1]["base_branch"]) == (None, "nope")


def test_main_runs_a_mutation_through_to_its_block(mutate, proj, monkeypatch, capsys):
    """The real run_one behind main: red, restore, green, block written, exit 0."""
    _mutations(proj, "m1")
    _seed(proj, _py_line())
    fake = Fake(
        proj,
        {
            "named": [
                "FAILED tests/t.py::test_a - assert 3 == 2\n",
                "PASSED tests/t.py::test_a\n",
            ]
        },
    )
    code = _main(mutate, proj, monkeypatch, *_cmd(), run=fake, check_run=_ids_exist)
    assert code == 0
    assert (proj / EVIDENCE).read_text() == (
        "### test: tests/t.py::test_a\nbroken: add subtracts\nred: assert 3 == 2\n"
    )
    assert capsys.readouterr().out.splitlines()[-1] == (
        "m1: red 1 of 1 named, green after restore, block written"
    )
    assert _restored(proj)


# --- final review fixes (rulings R24 to R26) ---


def test_sigterm_in_shell_kills_the_group(mutate, tmp_path):
    """Ruling R24: main turns SIGTERM into a Ctrl-C, so shell kills the group as it does on a Ctrl-C."""
    sent = []

    def kill(signum, frame):
        """As in the Ctrl-C test: SIGTERM comes once, after the shell has written its pid."""
        if (tmp_path / "pid").exists() and not sent:
            sent.append(True)
            os.kill(os.getpid(), signal.SIGTERM)

    handlers = mutate._set_handlers(mutate._terminated, mutate.STOP_SIGNALS)
    old = signal.signal(signal.SIGALRM, kill)
    signal.setitimer(signal.ITIMER_REAL, 0.1, 0.1)
    try:
        with pytest.raises(mutate.Terminated) as caught:
            mutate.shell(
                "echo $$ > pid; sleep 30 & sleep 30; wait",
                tmp_path,
                dict(os.environ),
                60,
            )
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)
        mutate._put_back(handlers)
    assert caught.value.signum == signal.SIGTERM
    _wait_until_the_group_is_gone(int((tmp_path / "pid").read_text()))


class _ReachedTheTest(Exception):
    """The signal reached the test's own handler: the helper set none."""


@pytest.mark.parametrize(
    ("signum", "code"), [(signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_sigterm_and_sighup_restore_the_break_and_exit_128_plus_the_signal(
    mutate, proj, monkeypatch, signum, code
):
    """Ruling R24: an agent's tool timeout sends SIGTERM, and a closed terminal sends SIGHUP. Before main sets its
    handlers, the test's own handler stands in for the default action, which ends the process with the break in it."""
    _mutations(proj, "m1")
    _seed(proj, _py_line())

    def killed(command, cwd, env, timeout):
        assert (proj / "src/calc.py").read_bytes() == BROKEN
        os.kill(os.getpid(), signum)
        time.sleep(5)  # the handler raises before the sleep ends
        return 1, "FAILED tests/t.py::test_a - assert 3 == 2\n"

    def reached(s, frame):
        raise _ReachedTheTest(s)

    before = {s: signal.signal(s, reached) for s in (signal.SIGTERM, signal.SIGHUP)}
    try:
        got = _main(
            mutate, proj, monkeypatch, *_cmd(), run=killed, check_run=_ids_exist
        )
        # main put the old handlers back
        assert all(signal.getsignal(s) is reached for s in before)
    finally:
        for s, h in before.items():
            signal.signal(s, h)
    assert got == code
    assert _restored(proj)  # the original bytes, no lock, no backup
    assert not (proj / EVIDENCE).exists()


def test_the_restore_ignores_ctrl_c_sigterm_and_sighup(mutate, proj, monkeypatch):
    """Ruling R24: no signal cuts the restore write in half, and each handler comes back after it."""
    stops = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
    before = {s: signal.getsignal(s) for s in stops}
    during = {}

    def restore(root, drop=False):
        during.update({s: signal.getsignal(s) for s in stops})
        return "restored"

    monkeypatch.setattr(mutate, "restore", restore)
    assert mutate._restore(proj) == ("restored", True)
    assert during == dict.fromkeys(stops, signal.SIG_IGN)
    assert {s: signal.getsignal(s) for s in stops} == before


class _IdCheck:
    """A fake id checker for the guard: it records the ids of each call, and reports the ids in `bad` as missing, as
    the Python pack's checker does (exit 4 and `ERROR: not found:`)."""

    def __init__(self, bad=()):
        self.bad, self.calls = set(bad), []

    def __call__(self, argv, **kwargs):
        ids = [a for a in argv if "::" in a]
        self.calls.append(ids)
        if missing := [i for i in ids if i in self.bad]:
            return subprocess.CompletedProcess(
                argv, 4, f"ERROR: not found: {missing[0]}\n", ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")


def _three_candidates(mutate, proj, check):
    """A full run: the named test and three more go red with the break, and all four pass after the restore."""
    _seed(proj, _py_line())
    ids = [
        "tests/t.py::test_a",
        "tests/t.py::test_b",
        "tests/t.py::test_c",
        "tests/t.py::test_d",
    ]
    fake = Fake(
        proj,
        {
            "full": ["".join(f"FAILED {i} - assert 0\n" for i in ids)],
            "named": ["".join(f"PASSED {i}\n" for i in ids)],
        },
    )
    if not (proj / "src/calc.py").exists():
        _write(proj, "src/calc.py", CALC)
    lines, _ = mutate.runner_lines(proj)
    m = mutate.Mutation(
        "m3",
        1,
        "src/calc.py",
        [ids[0]],
        "add subtracts",
        "    return a + b",
        "    return a - b",
    )
    return mutate.run_one(
        proj,
        m,
        lines,
        full=True,
        base=None,
        base_branch=None,
        timeout=60,
        run=fake,
        check_run=check,
    )


def test_full_mode_tries_every_candidate_in_one_guard_trial(mutate, proj):
    """Ruling R26: one id check for the named block and one for all the candidates, not one per candidate."""
    check = _IdCheck()
    wrote, _ = _three_candidates(mutate, proj, check)
    assert wrote
    assert check.calls == [
        ["tests/t.py::test_a"],
        [
            "tests/t.py::test_a",
            "tests/t.py::test_b",
            "tests/t.py::test_c",
            "tests/t.py::test_d",
        ],
    ]
    assert (
        (proj / EVIDENCE)
        .read_text()
        .startswith(
            "### test: tests/t.py::test_a, tests/t.py::test_b, tests/t.py::test_c, tests/t.py::test_d\n"
        )
    )


def test_a_rejected_candidate_falls_back_to_one_trial_each(mutate, proj):
    """Ruling R26: when the guard rejects the block with every candidate, each candidate gets its own trial. The
    rejected one is named with its reason, and the others stay in the block."""
    check = _IdCheck(bad={"tests/t.py::test_c"})
    wrote, printed = _three_candidates(mutate, proj, check)
    assert wrote
    assert (
        (proj / EVIDENCE)
        .read_text()
        .startswith(
            "### test: tests/t.py::test_a, tests/t.py::test_b, tests/t.py::test_d\n"
        )
    )
    assert any(
        p.startswith(
            "m3: tests/t.py::test_c also red, not recorded: test id not found: tests/t.py::test_c"
        )
        for p in printed
    ), printed
    assert not any("test_b also red" in p or "test_d also red" in p for p in printed)


def test_an_indented_mutation_says_start_the_line_in_column_0(mutate):
    """Minor 3: a copy of an indented example gives one error per line; each one that is a mutation line names the
    fix. Plain text before the first mutation does not."""
    indented = "\n".join(f"  {ln}" if ln else ln for ln in M3.splitlines())
    _, errors = mutate.parse_mutations("a note\n" + indented)
    assert errors[0] == (
        "mutations.md:1: text before the first mutation; start each mutation with ### mutation: <name>"
    )  # absence sibling: a plain note gets no column hint
    assert errors[1] == (
        "mutations.md:2: text before the first mutation; start each mutation with ### mutation: <name>;"
        " start the line in column 0"
    )
    hinted = [e for e in errors if e.endswith("; start the line in column 0")]
    # header, file:, tests:, broken:, old:, two fences, new:, two fences; the two text lines inside the fences get none
    assert len(hinted) == 10 and len(errors) == 13


def test_an_ignored_sighup_stays_ignored_so_nohup_still_protects_a_run(
    mutate, proj, monkeypatch
):
    """Re-review Minor 1: under nohup the parent ignores SIGHUP. main leaves that SIG_IGN in place for the whole run
    and sets its handler only for SIGTERM, which it then puts back."""
    _mutations(proj, "m1")
    _seed(proj, _py_line())
    during = []
    answers = [
        "FAILED tests/t.py::test_a - assert 3 == 2\n",
        "PASSED tests/t.py::test_a\n",
    ]

    def reads_the_handlers(command, cwd, env, timeout):
        during.append(
            (signal.getsignal(signal.SIGHUP), signal.getsignal(signal.SIGTERM))
        )
        answer = answers.pop(0)
        return (1 if answer.startswith("FAILED") else 0), answer

    before = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        code = _main(
            mutate,
            proj,
            monkeypatch,
            *_cmd(),
            run=reads_the_handlers,
            check_run=_ids_exist,
        )
        after = signal.getsignal(signal.SIGHUP)
    finally:
        for s, h in before.items():
            signal.signal(s, h)
    assert code == 0 and len(during) == 2
    assert all(hup == signal.SIG_IGN for hup, _ in during)
    assert after == signal.SIG_IGN
    # presence sibling: SIGTERM, not ignored, gets the helper's handler during the run
    assert all(term is mutate._terminated for _, term in during)
