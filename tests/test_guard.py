import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import date
from pathlib import Path

import jinja2
import pytest
import yaml
from helpers import DBT_ANSWERS, REPO, load_module, render

GUARD = "scripts/scaffold/guard.py"


# S47: the bouncer remedy is the dbt pack's (Task 7 passes it from dbt_gates.py); core guard.py names no pack tool
BOUNCER_REMEDY_TEXT = (
    "run make scaffold-dbt-bouncer-baseline",
    "fix the new dbt-bouncer failure instead of baselining it",
)


def load(proj: Path):
    # M9: helpers.load_module writes no __pycache__ into the rendered project
    return load_module(proj / GUARD, "guard_under_test")


@pytest.fixture(scope="module")
def _rendered(tmp_path_factory):
    return render(tmp_path_factory.mktemp("guard") / "p", sync=True)


@pytest.fixture
def proj(tmp_path, _rendered):
    """A fresh copy of one render per test: the tests change files, and a render costs about a second."""
    p = tmp_path / "p"
    shutil.copytree(_rendered, p)
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    return p


def test_the_scaffold_scripts_pass_the_rendered_projects_own_ruff(_rendered):
    """The shipped scripts must pass the lint gate of the project they ship into: its ruff.toml bans os.environ (TID251)
    and more, a ban this repo's own ruff config does not carry (Task 8 fix round 2)."""
    ruff = yaml.safe_load((REPO / "template/pins.yml").read_text())["ruff_version"][
        "default"
    ]
    scripts = sorted(
        str(p.relative_to(_rendered))
        for p in (_rendered / "scripts/scaffold").glob("*.py")
    )
    assert (
        "scripts/scaffold/guard.py" in scripts
    )  # the scan covers a non-zero set, the guard among it
    r = subprocess.run(
        [
            "uvx",
            f"ruff@{ruff}",
            "check",
            "--no-cache",
            "--config",
            "ruff.toml",
            *scripts,
        ],
        cwd=_rendered,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_a_python_and_dbt_render_passes_its_own_ruff_on_the_scaffold_scripts(tmp_path):
    """J1: with both packs, the python lint gate examines dbt_gates.py, which merges os.environ into the tool env
    (S20). The rendered ruff.toml exempts scripts/scaffold/** from the os.environ ban (TID251)."""
    p = render(tmp_path / "p", sync=True, **{**DBT_ANSWERS, "packs": ["python", "dbt"]})
    ruff = yaml.safe_load((REPO / "template/pins.yml").read_text())["ruff_version"][
        "default"
    ]
    scripts = sorted(
        str(f.relative_to(p)) for f in (p / "scripts/scaffold").glob("*.py")
    )
    assert "scripts/scaffold/dbt_gates.py" in scripts  # the scan covers the dbt script
    # K8: the python lint gate runs both ruff check and ruff format --check
    for command in (["check"], ["format", "--check"]):
        r = subprocess.run(
            [
                "uvx",
                f"ruff@{ruff}",
                *command,
                "--no-cache",
                "--config",
                "ruff.toml",
                *scripts,
            ],
            cwd=p,
            capture_output=True,
            text=True,
            check=False,
        )
        assert r.returncode == 0, (command, r.stdout + r.stderr)


def add_rule(proj: Path, line: str) -> None:
    f = proj / "docs/scaffold/rules.project.md"
    f.write_text(f.read_text().replace("## Rules\n", f"## Rules\n{line}\n", 1))


class FakeRun:
    """Stands in for subprocess.run in check_evidence: records each call and answers with the next (code, stdout,
    stderr), or raises it when the answer is an exception. The last answer repeats."""

    def __init__(self, *answers: tuple[int, str, str] | BaseException):
        self.answers = list(answers) or [(0, "", "")]
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        answer = self.answers[min(len(self.calls), len(self.answers) - 1)]
        self.calls.append((list(argv), kwargs))
        if isinstance(answer, BaseException):
            raise answer
        code, out, err = answer
        return subprocess.CompletedProcess(argv, code, out, err)


def _exits_0(argv, **kwargs):
    return subprocess.CompletedProcess(argv, 0, "", "")


def test_clean_render_passes(proj):  # positive sibling for every negative below
    g = load(proj)
    assert (
        g.check_rules(proj) == []
        and g.check_evidence(proj)[0] == []
        and g.check_suppressions(proj) == []
        and g.check_conflicts(proj) == []
    )
    # M9: loading the guard leaves no bytecode in the project
    assert not list(proj.rglob("__pycache__"))


def test_rule_without_enforcement_fails(proj):
    add_rule(proj, "- **Be nice.** Because.")
    assert any("no 'Enforced by'" in e for e in load(proj).check_rules(proj))


def test_missing_test_path_fails(proj):
    add_rule(proj, "- **X.** Y. Enforced by: test(tests/does_not_exist.py).")
    assert any("does_not_exist" in e for e in load(proj).check_rules(proj))


def test_missing_make_target_fails(proj):
    add_rule(proj, "- **X.** Y. Enforced by: gate(make nope-target).")
    assert any("nope-target" in e for e in load(proj).check_rules(proj))


def test_team_makefile_target_resolves(proj):
    mk = proj / "Makefile"
    mk.write_text(
        "my-check:\n\t@true\n" + mk.read_text()
    )  # team content, outside the scaffold block
    add_rule(proj, "- **X.** Y. Enforced by: gate(make my-check).")
    assert load(proj).check_rules(proj) == []


def test_permission_rule_needs_settings(proj):
    (proj / ".claude/settings.json").write_text(json.dumps({"permissions": {}}))
    assert any("permission" in e for e in load(proj).check_rules(proj))


def test_review_only_count(proj):
    assert load(proj).review_only_count(proj) == 6


def test_evidence_block_may_name_several_tests(proj):
    """Hardening 43 (a): one block per mutation; its heading names the tests that the one break turned red."""
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::test_a, tests/x.py::test_b\nbroken: flipped sign\nred: AssertionError\n"
    )
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == []
    # presence sibling: the check reads this file
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::test_a, tests/x.py::test_b\nbroken: flipped sign\n"
    )
    assert load(proj).check_evidence(proj, run=_exits_0)[0]


def test_malformed_evidence_fails(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken: flipped sign\nI think it is fine\n"
    )
    assert load(proj).check_evidence(proj, run=_exits_0)[0]


def test_free_text_in_complete_block_fails(proj):
    """Isolates the 'no free text' rule: the block has both keys, so only the extra line can fail it."""
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken: flipped sign\nred: AssertionError\nI think it is fine\n"
    )
    errors = load(proj).check_evidence(proj, run=_exits_0)[0]
    assert len(errors) == 1 and "line 4" in errors[0]
    assert "only 'broken:', 'red:' and 'superseded:' lines are allowed" in errors[0]


def test_text_before_first_block_fails(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "preamble\n### test: tests/x.py::t\nbroken: a\nred: b\n"
    )
    assert any("line 1" in e for e in load(proj).check_evidence(proj, run=_exits_0)[0])


def test_wellformed_evidence_passes(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken: flipped sign\nred: AssertionError\n"
    )
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == []


def test_test_header_without_id_fails(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text("### test:\nbroken: a\nred: b\n")
    errors = load(proj).check_evidence(proj, run=_exits_0)[0]
    assert errors == ["evidence line 1: '### test:' needs an id"]


def test_empty_value_is_reported_as_empty(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken:\nred: AssertionError\n"
    )
    errors = load(proj).check_evidence(proj, run=_exits_0)[0]
    assert "evidence line 2: empty value for 'broken'" in errors
    assert not any("only 'broken:', 'red:' and 'superseded:'" in e for e in errors)


def test_duplicate_broken_in_one_block_fails(proj):
    """Hardening 18: broken: once per block and superseded: at most once, so a second line cannot hide in a set.
    red: can repeat (Hardening 56)."""
    (proj / ".review").mkdir()
    f = proj / ".review/evidence.md"
    block = "### test: tests/x.py::t\nbroken: a\nred: b\n"
    f.write_text(f"{block}broken: d\n")
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == [
        "evidence block at line 1: duplicate 'broken:'"
    ]
    f.write_text(f"{block}superseded: c\nsuperseded: d\n")
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == [
        "evidence block at line 1: duplicate 'superseded:'"
    ]
    # presence sibling: one superseded: is allowed
    f.write_text(f"{block}superseded: c\n")
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == []


def test_red_can_repeat_in_one_block(proj):
    """Hardening 56: red output of several lines has a red: prefix on each line. broken: stays unique, so a block
    still holds one mutation."""
    (proj / ".review").mkdir()
    f = proj / ".review/evidence.md"
    block = "### test: tests/x.py::t\nbroken: a\nred: b\nred: c\n"
    f.write_text(block)
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == []
    f.write_text(f"{block}superseded: d\n")
    errors, status = load(proj).check_evidence(proj, run=_exits_0)
    assert errors == [] and "1 blocks (1 superseded)" in status
    f.write_text(f"{block}broken: d\nred: e\n")
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == [
        "evidence block at line 1: duplicate 'broken:'"
    ]
    f.write_text(f"{block}red:\n")
    assert load(proj).check_evidence(proj, run=_exits_0)[0] == [
        "evidence line 5: empty value for 'red'"
    ]


EVIDENCE_LINES = Path("scripts/scaffold/guard-evidence.lines")


def _pack_evidence_lines(*packs: str) -> str:
    """The packs' evidence lines as a render with exactly these packs gives them (a fragment can hold Jinja)."""
    return "".join(
        jinja2.Template(
            (REPO / "template/packs" / p / "guard-evidence.lines").read_text()
        ).render(packs=list(packs))
        + "\n"
        for p in packs
    )


def _data_lines(text: str) -> list[str]:
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


def _evidence(proj: Path, text: str, *packs: str) -> None:
    """Write .review/evidence.md. With `packs`, the evidence lines file holds those packs' lines only."""
    (proj / ".review").mkdir(exist_ok=True)
    (proj / ".review/evidence.md").write_text(text)
    if packs:
        (proj / EVIDENCE_LINES).write_text(_pack_evidence_lines(*packs))


BLOCK = "broken: flipped sign\nred: AssertionError\n"
HOW = "(copy ids exactly as the test runner prints them, escapes included)"


def test_no_evidence_file_says_not_checked(proj):
    """Hardening 43 (d, e): the evidence file is local, so CI has none, and the guard says it checked nothing."""
    assert load(proj).check_evidence(proj) == (
        [],
        "evidence: not checked (no .review/evidence.md)",
    )


def test_check_evidence_checks_given_text_not_the_file(proj):
    """The mutation helper checks one block before it writes it, so the given text is checked in place of the file."""
    g = load(proj)
    _evidence(
        proj, "### test: tests/a.py::t\nbroken: x\n", "python"
    )  # the file has a format error
    errors, _ = g.check_evidence(
        proj, run=_exits_0, text=f"### test: tests/a.py::t\n{BLOCK}"
    )
    assert errors == []
    errors, _ = g.check_evidence(
        proj, run=_exits_0
    )  # presence sibling: the file itself still fails
    assert errors == ["evidence block at line 1: missing red"]


def test_given_text_is_checked_when_no_evidence_file_exists(proj):
    """The first block a project ever writes goes through this path: no evidence file yet, and the text still counts."""
    g = load(proj)
    assert not (proj / ".review/evidence.md").exists()
    errors, _ = g.check_evidence(
        proj, run=_exits_0, text="### test: tests/a.py::t\nbroken: x\n"
    )
    assert errors == ["evidence block at line 1: missing red"]


def test_split_ids_respects_brackets(proj):
    ids = "tests/a.py::t[a, b], tests/a.py::u, tests/a.py::v[[br]]"
    assert load(proj).split_ids(ids) == [
        "tests/a.py::t[a, b]",
        "tests/a.py::u",
        "tests/a.py::v[[br]]",
    ]


def test_all_ids_go_in_one_call_and_pass_on_exit_0(proj):
    _evidence(proj, f"### test: tests/a.py::t, tests/b.py::u[x, y]\n{BLOCK}", "python")
    run = FakeRun((0, "2 tests collected", ""))
    errors, status = load(proj).check_evidence(proj, run=run)
    assert errors == []
    assert len(run.calls) == 1
    argv, kwargs = run.calls[0]
    assert argv[-2:] == ["tests/a.py::t", "tests/b.py::u[x, y]"]
    command = _data_lines(_pack_evidence_lines("python"))[0].split("\t")[1]
    assert argv[:-2] == shlex.split(command)
    assert kwargs["cwd"] == proj and kwargs["timeout"] == 300
    assert kwargs["capture_output"] and kwargs["text"] and kwargs["check"] is False
    assert status.startswith("evidence: 1 blocks (0 superseded), 2 ids checked")


def test_missing_id_is_named_on_the_missing_exit(proj):
    _evidence(proj, f"### test: tests/a.py::t, tests/a.py::u\n{BLOCK}", "python")
    run = FakeRun(
        (4, "", "ERROR: not found: tests/a.py::u\n"),
        (0, "1 test collected", ""),
        (
            4,
            "",
            "ERROR: not found: tests/a.py::u\n(no match in any of [<Module a.py>])\n",
        ),
    )
    errors, _ = load(proj).check_evidence(proj, run=run)
    assert errors == [
        f"evidence block at line 1: test id not found: tests/a.py::u {HOW}"
    ]
    assert [argv[-1] for argv, _ in run.calls[1:]] == ["tests/a.py::t", "tests/a.py::u"]


def test_collection_error_is_one_cannot_check_error(proj):
    _evidence(proj, f"### test: tests/a.py::t, tests/a.py::u\n{BLOCK}", "python")
    run = FakeRun(
        (
            2,
            "",
            "E   ImportError: no module\nInterrupted: 1 error during collection\n\n",
        )
    )
    errors, _ = load(proj).check_evidence(proj, run=run)
    assert len(errors) == 1 and errors[0].startswith("evidence ids: cannot check:")
    assert errors[0].endswith(
        "exited 2: Interrupted: 1 error during collection"
    )  # a batch call names no id
    assert len(run.calls) == 1


def test_usage_error_exit_4_is_one_cannot_check_error(proj):
    """Exit 4 is also pytest's usage error: without the missing text, no id is reported missing."""
    _evidence(proj, f"### test: tests/a.py::t, tests/a.py::u\n{BLOCK}", "python")
    run = FakeRun(
        (4, "", "ImportError while loading conftest '/p/tests/conftest.py'.\n")
    )
    errors, _ = load(proj).check_evidence(proj, run=run)
    assert len(errors) == 1 and errors[0].startswith("evidence ids: cannot check:")
    assert "not found" not in errors[0]
    # the failing call checked one id alone, so the error names it
    assert errors[0].endswith(
        "exited 4: ImportError while loading conftest '/p/tests/conftest.py'. (id: tests/a.py::t)"
    )


def test_a_per_id_call_that_times_out_is_one_cannot_check_error_naming_the_id(proj):
    _evidence(proj, f"### test: tests/a.py::t, tests/a.py::u\n{BLOCK}", "python")
    run = FakeRun(
        (4, "", "ImportError while loading conftest '/p/tests/conftest.py'.\n"),
        subprocess.TimeoutExpired(["uv"], 300),
    )
    errors, _ = load(proj).check_evidence(proj, run=run)
    assert len(errors) == 1 and errors[0].startswith("evidence ids: cannot check:")
    assert errors[0].endswith("timed out after 300s (id: tests/a.py::t)")
    assert len(run.calls) == 2  # the batch, then the first id alone


def test_ids_no_pack_checks_are_listed_not_failed(proj):
    _evidence(
        proj,
        f"### test: order_status::test_size_big_and_small\n{BLOCK}",
        "python",
        "dbt",
    )
    run = FakeRun()
    errors, status = load(proj).check_evidence(proj, run=run)
    assert errors == [] and run.calls == []
    assert "1 not checked" in status


def test_bare_name_in_a_python_project_is_an_error(proj):
    _evidence(proj, f"### test: test_a\n{BLOCK}", "python")
    run = FakeRun()
    errors, _ = load(proj).check_evidence(proj, run=run)
    assert errors == [
        (
            "evidence block at line 1: test_a is not a test id this project's packs know"
            " (copy ids exactly as the test runner prints them)"
        )
    ]
    assert run.calls == []


def test_an_option_shaped_id_is_no_test_id(proj):
    """An id that starts with `-` would reach the checker as an option, so no Python line owns it."""
    _evidence(proj, f"### test: -ktest_a.py\n{BLOCK}", "python")
    run = FakeRun()
    errors, _ = load(proj).check_evidence(proj, run=run)
    assert errors == [
        (
            "evidence block at line 1: -ktest_a.py is not a test id this project's packs know"
            " (copy ids exactly as the test runner prints them)"
        )
    ]
    assert run.calls == []
    # presence sibling: the same name as a path is a test id
    _evidence(proj, f"### test: tests/test_a.py\n{BLOCK}")
    assert load(proj).check_evidence(proj, run=run)[0] == [] and len(run.calls) == 1


def test_the_status_says_whether_the_base_branch_was_given_or_not_found(
    proj, monkeypatch, capsys
):
    _evidence(proj, f"### test: order_status::t\n{BLOCK}", "dbt")
    g = load(proj)
    assert g.check_evidence(proj)[1].endswith("diff not checked (no base branch)")
    assert g.check_evidence(proj, base_branch="main")[1].endswith(
        "diff not checked (base branch not found)"
    )
    # the CLI: the repository has no commits, so main resolves to no base
    monkeypatch.chdir(proj)
    g.main(["--base-branch", "main"])
    assert "diff not checked (base branch not found)" in capsys.readouterr().out
    g.main([])
    assert "diff not checked (no base branch)" in capsys.readouterr().out


def test_a_project_without_evidence_lines_checks_no_ids(proj):
    """A core-only project: no pack knows test ids, so a bare name passes and the status says ids went unchecked."""
    _evidence(proj, f"### test: test_a\n{BLOCK}")
    (proj / EVIDENCE_LINES).write_text("# no pack\n")
    run = FakeRun()
    errors, status = load(proj).check_evidence(proj, run=run)
    assert errors == [] and run.calls == []
    assert "ids not checked" in status


def test_block_outside_the_diff_fails_and_superseded_retires_it(proj):
    (proj / "tests/a.py").write_text("def test_t():\n    pass\n")
    _commit(proj, "base")
    base = _head(proj)
    (proj / "tests/b.py").write_text("def test_u():\n    pass\n")
    g = load(proj)
    _evidence(proj, f"### test: tests/a.py::t\n{BLOCK}", "python")
    errors, status = g.check_evidence(proj, base, run=_exits_0)
    assert errors == [
        (
            "evidence block at line 1: names no test from a file this change touches; replace the block,"
            " or add superseded: <why> if a fix round made it stale"
        )
    ]
    assert status.endswith("diff checked")
    # presence sibling: a block that names a test of the changed file passes
    _evidence(proj, f"### test: tests/a.py::t, tests/b.py::test_u\n{BLOCK}")
    assert g.check_evidence(proj, base, run=_exits_0)[0] == []
    run = FakeRun()
    _evidence(
        proj, f"### test: tests/a.py::t\n{BLOCK}superseded: fix round 2 replaced it\n"
    )
    errors, status = g.check_evidence(proj, base, run=run)
    assert errors == [] and run.calls == []
    assert "(1 superseded)" in status
    # every block is superseded, so no block was compared with the diff
    assert status.endswith("diff not checked (no checked ids)")


def test_the_diff_is_not_checked_when_no_block_names_a_checked_id(proj):
    _commit(proj, "base")
    base = _head(proj)
    _evidence(proj, f"### test: order_status::t\n{BLOCK}", "dbt")
    errors, status = load(proj).check_evidence(proj, base, run=_exits_0)
    assert errors == []
    assert status.endswith(
        "1 not checked (no pack checks them), diff not checked (no checked ids)"
    )


def _evidence_render(tmp_path: Path, packs: list[str]) -> Path:
    p = render(tmp_path / "p", sync=True, **{**DBT_ANSWERS, "packs": packs})
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    return p


def test_a_dbt_only_render_accepts_a_pytest_id_unchecked(tmp_path):
    """A dbt-only project has no pytest checker, but a pytest id is still a test id there."""
    p = _evidence_render(tmp_path, ["dbt"])
    _evidence(p, f"### test: tests/test_a.py::t\n{BLOCK}")
    run = FakeRun()
    errors, status = load(p).check_evidence(p, run=run)
    assert errors == [] and run.calls == []
    assert "0 ids checked, 1 not checked (no pack checks them)" in status


def test_a_python_and_dbt_render_sends_pytest_ids_to_pytest(tmp_path):
    p = _evidence_render(tmp_path, ["python", "dbt"])
    # one line owns pytest ids, the Python pack's checker: the dbt fragment adds its unchecked line only without it
    py_lines = [
        ln
        for ln in (p / EVIDENCE_LINES).read_text().splitlines()
        if ln.startswith(r"^[^\s:-][^\s:]*\.py(::|$)" + "\t")
    ]
    assert len(py_lines) == 1 and "pytest --collect-only" in py_lines[0]
    _evidence(p, f"### test: tests/test_a.py::t, order_status::t\n{BLOCK}")
    run = FakeRun()
    errors, status = load(p).check_evidence(p, run=run)
    assert errors == [] and len(run.calls) == 1
    assert run.calls[0][0][-1] == "tests/test_a.py::t" and "pytest" in run.calls[0][0]
    assert "1 ids checked, 1 not checked" in status


def test_no_base_leaves_the_diff_unchecked(proj):
    _evidence(proj, f"### test: tests/a.py::t\n{BLOCK}", "python")
    errors, status = load(proj).check_evidence(proj, run=_exits_0)
    assert errors == [] and "diff not checked" in status


def test_virtual_env_is_dropped_from_the_checker_env(proj, monkeypatch):
    monkeypatch.setenv("VIRTUAL_ENV", "/somewhere/.venv")
    _evidence(proj, f"### test: tests/a.py::t\n{BLOCK}", "python")
    run = FakeRun()
    load(proj).check_evidence(proj, run=run)
    env = run.calls[0][1]["env"]
    assert "VIRTUAL_ENV" not in env
    assert (
        env["PATH"] == os.environ["PATH"]
    )  # presence sibling: the rest of the environment passes through


def test_evidence_line_with_three_fields_raises(proj):
    _evidence(proj, f"### test: tests/a.py::t\n{BLOCK}")
    (proj / EVIDENCE_LINES).write_text("^x\tcheck\t4\n")
    with pytest.raises(
        SystemExit, match=r"guard-evidence\.lines: expected 4 tab-separated fields"
    ):
        load(proj).check_evidence(proj, run=_exits_0)


def test_evidence_line_with_a_command_and_no_missing_text_raises(proj):
    _evidence(proj, f"### test: tests/a.py::t\n{BLOCK}")
    (proj / EVIDENCE_LINES).write_text("^x\tcheck --ids\t4\t-\n")
    with pytest.raises(SystemExit, match=r"guard-evidence\.lines: .*a command needs"):
        load(proj).check_evidence(proj, run=_exits_0)


def test_evidence_line_with_a_bad_exit_code_or_regex_raises(proj):
    _evidence(proj, f"### test: tests/a.py::t\n{BLOCK}")
    for line, why in (
        ("^x\tcheck\tfour\tmissing", "exit code"),
        ("^(x\tcheck\t4\tmissing", "bad regex"),
    ):
        (proj / EVIDENCE_LINES).write_text(line + "\n")
        with pytest.raises(SystemExit, match=why):
            load(proj).check_evidence(proj, run=_exits_0)


def test_core_guard_names_no_pack_tool():
    """S47: packs reach the core guard and the mutation helper through lines files, so neither source names a pack
    tool."""
    scaffold = REPO / "template/project/scripts/scaffold"
    sources = {
        "guard.py": "def check_evidence",
        "mutate.py": "def parse_mutations",
    }
    for script, marker in sources.items():
        source = (scaffold / script).read_text()
        assert marker in source, script  # presence: this is the script
        for tool in ("pytest", "sqlfluff", "dbt ", "ruff"):
            assert tool not in source, (script, tool)


def _noqa() -> str:
    return "# no" + "qa"  # built so this test file does not trip the guard's own scan


def test_guard_itself_is_scanned(proj):
    f = proj / GUARD
    f.write_text(f.read_text() + f"\nx = 1  {_noqa()}\n")
    subprocess.run(["git", "add", str(f)], cwd=proj, check=True)
    assert any("guard.py" in e for e in load(proj).check_suppressions(proj))


def test_path_with_space_is_scanned(proj):
    f = proj / "scripts/my extra.py"
    f.write_text(f"x = 1  {_noqa()}\n")
    subprocess.run(["git", "add", str(f)], cwd=proj, check=True)
    assert any("my extra.py" in e for e in load(proj).check_suppressions(proj))


def test_suppression_without_until_fails(proj):
    f = proj / "scripts/extra.py"
    f.write_text(f"x = 1  {_noqa()}: E501 why: long url\n")
    subprocess.run(["git", "add", str(f)], cwd=proj, check=True)
    assert any("extra.py" in e for e in load(proj).check_suppressions(proj))


def test_suppression_with_why_and_until_passes(proj):
    f = proj / "scripts/extra.py"
    f.write_text(f"x = 1  {_noqa()}: E501 why: long url until: 2099-12\n")
    subprocess.run(["git", "add", str(f)], cwd=proj, check=True)
    assert load(proj).check_suppressions(proj) == []


# Hardening 18: a dated until: expires. The tests pass `today`, so they do not depend on the day they run.
TODAY = date(2026, 12, 2)


def _until_errors(proj, *lines: str, name: str = "x.py") -> list[str]:
    (proj / name).write_text("".join(f"{ln}\n" for ln in lines))
    return load(proj).check_suppressions(proj, today=TODAY)


def test_expired_until_names_the_file_line_and_date(proj):
    errors = _until_errors(
        proj, "a = 1", "b = 2", f"y = 1  {_noqa()}: E501 why: legacy until: 2026-12-01"
    )
    assert len(errors) == 1
    assert "x.py:3" in errors[0] and "2026-12-01" in errors[0]


def test_until_today_and_future_stay_valid(proj):
    assert _until_errors(proj, f"y = 1  {_noqa()}: E501 why: a until: 2026-12-02") == []
    assert _until_errors(proj, f"y = 1  {_noqa()}: E501 why: a until: 2099-12-31") == []
    # presence sibling: the same line with yesterday's date fails
    assert _until_errors(proj, f"y = 1  {_noqa()}: E501 why: a until: 2026-12-01")


def test_event_until_with_a_date_inside_stays_valid(proj):
    """The doctrine's TRY400 stopgap (Hardening 40 c) names an event, so it must stay green while Hardening 44 waits."""
    doctrine = (REPO / "template/packs/python/doctrine.md.jinja").read_text()
    stopgap = re.search(r"`([^`]*no" + r"qa: TRY400[^`]*)`", doctrine)
    assert stopgap and "until:" in stopgap[1]
    assert _until_errors(proj, stopgap[1]) == []
    assert (
        _until_errors(
            proj, f"y = 1  {_noqa()}: E501 why: a until: the release after 2020-01-01"
        )
        == []
    )


@pytest.mark.parametrize("value", ["2026-02-30", "2026-12-1", "2026-13"])
def test_impossible_until_date_is_an_error(proj, value):
    errors = _until_errors(proj, f"y = 1  {_noqa()}: E501 why: a until: {value}")
    assert len(errors) == 1 and "not a date" in errors[0] and value in errors[0]


def test_event_until_after_the_marker_ignores_a_string_before_it(proj):
    line = f's = "until: 2020-01-01"  {_noqa()}: E501 why: a until: next release'
    assert _until_errors(proj, line) == []


def test_month_only_until_expires_after_the_month(proj):
    errors = _until_errors(proj, f"y = 1  {_noqa()}: E501 why: a until: 2026-11")
    assert len(errors) == 1 and "until: 2026-11 is past" in errors[0]
    assert _until_errors(proj, f"y = 1  {_noqa()}: E501 why: a until: 2026-12") == []


def test_until_in_a_string_before_the_marker_is_ignored(proj):
    line = f's = "until: 2020-01-01"  {_noqa()}: E501 why: a until: 2099-12-31'
    assert _until_errors(proj, line) == []


def test_sql_block_comment_until_expires(proj):
    """A SQL suppression carries why: and until: before the marker, so the date sits before the match hit."""
    _with_dbt_rules(proj)
    (proj / "models").mkdir()
    sql = "select 1 /* why: x until: 2026-01-01 */ -- noqa: LT05"
    (proj / "models/m.sql").write_text(sql + "\n")
    g = load(proj)
    assert [v.rule for v in g.suppression_violations(proj, today=TODAY)] == [
        "until-date"
    ]
    # presence sibling: a future date in the same place passes
    (proj / "models/m.sql").write_text(sql.replace("2026-01-01", "2099-12-31") + "\n")
    assert g.suppression_violations(proj, today=TODAY) == []


def test_baseline_accepts_an_expired_until_on_adoption_day(proj):
    """Adoption-day debt stays accepted: write_baseline records an expired until: like a bare marker."""
    line = f"y = 1  {_noqa()}: E501 why: legacy until: 2026-12-01"
    assert _until_errors(proj, line)  # the line fails without a baseline
    g = load(proj)
    assert g.write_baseline(proj) == 1
    assert g.check_suppressions(proj, today=TODAY) == []


def test_the_python_pack_exempts_its_canary(proj):
    g = load(proj)
    assert g.exempt_prefixes(proj) == ("tests/canary/",)
    (proj / "tests/canary/extra.py").write_text(f"x = 1  {_noqa()}\n")
    assert not any("tests/canary/" in e for e in g.check_suppressions(proj))


def test_a_core_only_render_exempts_nothing(tmp_path):
    """Spec §2.3 "Pack exemptions" (R13: the core-only render stands in for dbt-only)."""
    core = render(tmp_path / "core", sync=True, packs=[])
    subprocess.run(["git", "init", "-q"], cwd=core, check=True)
    g = load(core)
    assert g.exempt_prefixes(core) == ()
    (core / "tests/canary").mkdir(parents=True)
    (core / "tests/canary/extra.py").write_text(f"x = 1  {_noqa()}\n")
    assert g.check_suppressions(core) == [
        "tests/canary/extra.py:1: suppression without why:/until:"
    ]


SQL_RULE = "\t".join(
    [
        "sql-noqa",
        ".sql",
        r"--\s*no" + "qa",
        r"/\*\s*why:.*until:.*\*/\s*--\s*no" + "qa",
        "SQL noqa needs /* why: ... until: ... */ before it",
    ]
)


def test_a_pack_rule_replaces_the_core_rule_for_its_extensions(proj):
    """Spec §2.1 row j, §2.3 "SQL suppression" (R13: a synthetic pack rule; the dbt rule ships in v0.3.0)."""
    rules = proj / "scripts/scaffold/guard-suppressions.lines"
    rules.write_text(rules.read_text() + "\n" + SQL_RULE + "\n")
    (proj / "models").mkdir()
    (proj / "models/trailing.sql").write_text(
        f"select 1 --{_noqa()[1:]}: CP01 why: x until: y\n"
    )
    (proj / "models/block.sql").write_text(
        f"select 1 /* why: x until: y */ --{_noqa()[1:]}: CP01\n"
    )
    (proj / "scripts/core_rule.py").write_text(
        f"x = 1  {_noqa()}: E1 why: a until: b\n"
    )
    # the core rule flags this bare marker, the pack rule does not match it: replace gives 1 violation, add gives 2
    (proj / "models/core_only.sql").write_text("select 1 -- type: " + "ignore\n")
    g = load(proj)
    assert [(v.path, v.rule) for v in g.suppression_violations(proj)] == [
        ("models/trailing.sql", "sql-noqa")
    ]
    assert g.check_suppressions(proj) == [
        "models/trailing.sql:1: SQL noqa needs /* why: ... until: ... */ before it"
    ]


def test_a_bad_regex_in_a_rule_line_fails_cleanly(proj):
    rules = proj / "scripts/scaffold/guard-suppressions.lines"
    rules.write_text(rules.read_text() + "\nbad-rx\t.sql\t(unclosed\t-\tmsg\n")
    with pytest.raises(
        SystemExit, match=r"guard-suppressions\.lines: rule 'bad-rx': bad regex"
    ):
        load(proj).check_suppressions(proj)


def test_a_malformed_rule_line_fails_loudly(proj):
    rules = proj / "scripts/scaffold/guard-suppressions.lines"
    rules.write_text(rules.read_text() + "\nsql-noqa\t.sql\tonly-three-fields\n")
    with pytest.raises(SystemExit, match="5 tab-separated fields"):
        load(proj).check_suppressions(proj)


def test_cli_exit_codes(proj):
    ok = subprocess.run(
        ["uv", "run", "--script", GUARD, "--base-branch", "main"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0 and "review-only rules:" in ok.stdout
    assert "evidence: not checked (no .review/evidence.md)\n" in ok.stdout
    add_rule(proj, "- **Be nice.** Because.")
    bad = subprocess.run(
        ["uv", "run", "--script", GUARD, "--base-branch", "main"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1 and "GUARD:" in bad.stdout
    # the evidence status line comes before the errors
    assert bad.stdout.index("evidence: not checked") < bad.stdout.index("GUARD:")


def test_untracked_file_is_scanned(proj):
    f = proj / "scripts/untracked_extra.py"
    f.write_text(f"x = 1  {_noqa()}\n")  # deliberately never `git add`ed
    assert any("untracked_extra.py" in e for e in load(proj).check_suppressions(proj))


def test_gitignored_untracked_file_is_not_scanned(
    proj,
):  # sibling: .gitignore still honoured
    (proj / ".gitignore").write_text("ignored_extra.py\n")
    (proj / "ignored_extra.py").write_text(f"x = 1  {_noqa()}\n")
    assert not any("ignored_extra.py" in e for e in load(proj).check_suppressions(proj))


def test_directory_entry_is_skipped(proj):
    # a submodule gitlink is listed by git ls-files but is a directory on disk
    sub = proj / "vendored"
    sub.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
            cwd=sub,
            check=True,
        )
    subprocess.run(
        ["git", "add", "vendored"], cwd=proj, check=True, capture_output=True
    )
    listed = subprocess.run(
        ["git", "ls-files"], cwd=proj, capture_output=True, text=True, check=True
    ).stdout
    assert "vendored" in listed.splitlines()  # precondition: git lists the directory
    assert load(proj).check_suppressions(proj) == []


def test_rules_resolve_without_a_team_ci_target(proj):
    """C4: an adopted repo has no `ci:` target of its own; every core rule cites a scaffold-* gate."""
    (proj / "Makefile").write_text(
        "build:\n\t@true\n\n# >>> scaffold:core >>>\n-include scaffold.mk\n# <<< scaffold:core <<<\n"
    )
    assert load(proj).check_rules(proj) == []


def test_a_target_in_a_makefile_nothing_includes_does_not_resolve(proj):
    """P-d: make cannot reach a root *.mk that the Makefile does not include, so the guard must not count it."""
    (proj / "orphan.mk").write_text("orphan-check:\n\t@true\n")
    add_rule(proj, "- **X.** Y. Enforced by: gate(make orphan-check).")
    assert "docs/scaffold/rules.project.md: make target missing: orphan-check" in load(
        proj
    ).check_rules(proj)


def test_the_scaffold_targets_need_the_makefile_block(proj):
    """P-d: a team deleted the scaffold:core block; make scaffold-ci now fails, so the guard fails too."""
    (proj / "Makefile").write_text("build:\n\t@true\n")
    assert "docs/scaffold/constitution.md: make target missing: scaffold-ci" in load(
        proj
    ).check_rules(proj)


def test_a_multi_target_line_in_an_included_makefile_resolves(proj):
    """Spec §2.3: a rule citing a team target defined as `lint test:` in an included makefile resolves."""
    (proj / "team.mk").write_text("lint test:\n\t@true\n")
    mk = proj / "Makefile"
    mk.write_text("-include team.mk\n" + mk.read_text())
    add_rule(proj, "- **X.** Y. Enforced by: gate(make test).")
    assert load(proj).check_rules(proj) == []


@pytest.mark.parametrize(
    ("line", "names"),
    [
        ("lint test:", {"lint", "test"}),
        ("scaffold-ci: scaffold-lint ## Everything CI runs", {"scaffold-ci"}),
        ("both:: dep", {"both"}),
        ("VAR := value", set()),
        ("VAR ::= value", set()),
        ("VAR :::= value", set()),
        ("OTHER = a:b", set()),
        (".PHONY: ghost", set()),
        ("\t@echo recipe: line", set()),
        ("# comment: here", set()),
    ],
)
def test_target_line(proj, line, names):
    m = load(proj).TARGET_LINE.match(line)
    assert (set(m["names"].split()) if m else set()) == names


def test_a_posix_simple_assignment_defines_no_target(proj):
    """Task 4 review (a): `VAR ::= v` is a POSIX simple assignment, not a double-colon rule named VAR."""
    mk = proj / "Makefile"
    mk.write_text("fake-gate ::= value\n" + mk.read_text())
    add_rule(proj, "- **X.** Y. Enforced by: gate(make fake-gate).")
    assert "docs/scaffold/rules.project.md: make target missing: fake-gate" in load(
        proj
    ).check_rules(proj)


def test_an_absolute_glob_include_does_not_crash(proj):
    """Task 4 review (b): Path.glob rejects an absolute pattern; the guard globs it through the filesystem root."""
    (proj / "abs-team").mkdir()
    (proj / "abs-team/team.mk").write_text("abs-check:\n\t@true\n")
    mk = proj / "Makefile"
    mk.write_text(
        f"-include {proj / 'abs-team'}/*.mk\n-include /no-such-dir-xyz/*.mk\n"
        + mk.read_text()
    )
    add_rule(proj, "- **X.** Y. Enforced by: gate(make abs-check).")
    assert load(proj).check_rules(proj) == []


def _marker_file(proj, rel="docs/notes.md"):
    f = proj / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(
        "intro\n"
        + "<" * 7
        + " before updating\nmine\n"
        + "=" * 7
        + "\ntheirs\n"
        + ">" * 7
        + " after updating\n"
    )
    return f


def test_planted_conflict_marker_fails_scaffold_guard(proj):
    subprocess.run(["git", "add", str(_marker_file(proj))], cwd=proj, check=True)
    assert load(proj).check_conflicts(proj) == [
        "docs/notes.md:2: conflict marker left by a template update",
        "docs/notes.md:6: conflict marker left by a template update",
    ]
    r = subprocess.run(
        ["make", "scaffold-guard"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode != 0 and "conflict marker" in r.stdout


def test_untracked_file_with_marker_is_found(proj):
    _marker_file(
        proj, "new_untracked.md"
    )  # never git-added, like a file copier just created
    assert any(
        e.startswith("new_untracked.md:2:") for e in load(proj).check_conflicts(proj)
    )


def test_a_path_with_a_colon_is_reported_whole(proj):
    _marker_file(proj, "docs/we:ird.md")
    assert load(proj).check_conflicts(proj) == [
        "docs/we:ird.md:2: conflict marker left by a template update",
        "docs/we:ird.md:6: conflict marker left by a template update",
    ]


def test_setext_underline_is_not_a_conflict(
    proj,
):  # sibling: `=======` alone is Markdown, not a marker
    (proj / "docs/title.md").write_text("Title\n" + "=" * 7 + "\n")
    subprocess.run(["git", "add", "docs/title.md"], cwd=proj, check=True)
    assert load(proj).check_conflicts(proj) == []


def test_unmerged_path_is_reported(proj):
    g = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run([*g, "commit", "-qm", "base"], cwd=proj, check=True)
    subprocess.run([*g, "switch", "-qc", "side"], cwd=proj, check=True)
    (proj / "README.md").write_text("side\n")
    subprocess.run([*g, "commit", "-qam", "side"], cwd=proj, check=True)
    subprocess.run([*g, "switch", "-q", "-"], cwd=proj, check=True)
    (proj / "README.md").write_text("main\n")
    subprocess.run([*g, "commit", "-qam", "main"], cwd=proj, check=True)
    subprocess.run(
        [*g, "merge", "-q", "side"], cwd=proj, check=False, capture_output=True
    )
    assert "README.md: unmerged (git status UU) — resolve it, then git add" in load(
        proj
    ).check_conflicts(proj)


G = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]


def _commit(proj, msg="c"):
    subprocess.run([*G, "add", "-A"], cwd=proj, check=True)
    subprocess.run([*G, "commit", "-qm", msg, "--allow-empty"], cwd=proj, check=True)


def _head(proj) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_write_baseline_records_each_bare_suppression_once_with_a_count(proj):
    same = f"x = 1  {_noqa()}"
    (proj / "scripts/a.py").write_text(f"{same}\n{same}\n")
    (proj / "scripts/b.py").write_text(f"y = 2  {_noqa()}\n")
    g = load(proj)
    assert g.write_baseline(proj) == 3
    lines = (proj / ".scaffold/guard.baseline").read_text().splitlines()
    assert lines[0].startswith("# guard baseline")
    h = hashlib.sha256(same.strip().encode()).hexdigest()[:12]
    assert f"scripts/a.py\tsuppression\t{h}\t2" in lines
    assert len(lines) == 3  # the header, then one line per (path, rule, hash)
    assert g.check_suppressions(proj) == []  # all of it is baselined


def test_an_empty_baseline_is_still_written(proj):
    """Spec: adopt always writes the baseline, even when it is empty."""
    assert load(proj).write_baseline(proj) == 0
    assert (
        (proj / ".scaffold/guard.baseline").read_text().startswith("# guard baseline")
    )


def test_write_baseline_refuses_an_existing_file(proj):
    g = load(proj)
    g.write_baseline(proj)
    with pytest.raises(SystemExit, match="created once"):
        g.write_baseline(proj)


def test_a_fourth_suppression_fails_above_the_baseline(proj):
    same = f"x = 1  {_noqa()}"
    f = proj / "scripts/a.py"
    f.write_text(f"{same}\n" * 3)
    g = load(proj)
    g.write_baseline(proj)
    f.write_text(f"{same}\n" * 4)
    assert g.check_suppressions(proj) == [
        "scripts/a.py:4: suppression without why:/until:"
    ]


def test_fixed_debt_is_stale_until_pruned(proj):
    same = f"x = 1  {_noqa()}"
    f = proj / "scripts/a.py"
    f.write_text(f"{same}\n" * 2)
    g = load(proj)
    g.write_baseline(proj)
    f.write_text(f"{same}\n")
    errors = g.check_suppressions(proj)
    assert len(errors) == 1 and errors[0].startswith(
        "scripts/a.py: stale baseline entry"
    )
    assert "make scaffold-guard-prune" in errors[0]
    assert g.prune_baseline(proj) == 1
    assert g.check_suppressions(proj) == []
    f.write_text(f"{same}\n" * 2)  # a prune leaves no room to grow back
    assert g.check_suppressions(proj) == [
        "scripts/a.py:2: suppression without why:/until:"
    ]


def test_an_edit_elsewhere_in_the_file_keeps_the_baseline(proj):
    f = proj / "scripts/a.py"
    f.write_text(f"x = 1  {_noqa()}\n")
    g = load(proj)
    g.write_baseline(proj)
    f.write_text("import os\n\n" + f.read_text() + "later = 2\n")
    assert g.check_suppressions(proj) == []


def test_reindenting_baselined_debt_keeps_the_baseline(proj):
    """The key hashes the stripped line: wrapping debt in a block does not turn it into new debt."""
    f = proj / "scripts/a.py"
    f.write_text(f"x = 1  {_noqa()}\n")
    g = load(proj)
    g.write_baseline(proj)
    f.write_text(f"if True:\n    x = 1  {_noqa()}\n")
    assert g.check_suppressions(proj) == []


def test_a_renamed_file_with_baselined_debt_fails_with_a_way_out(proj):
    """Review Focus 3: the path is part of the key, so moved debt is new at the new path and stale at the old."""
    (proj / "scripts/a.py").write_text(f"x = 1  {_noqa()}\n")
    g = load(proj)
    g.write_baseline(proj)
    subprocess.run(["git", "add", "-A"], cwd=proj, check=True)
    subprocess.run(["git", "mv", "scripts/a.py", "scripts/c.py"], cwd=proj, check=True)
    errors = g.check_suppressions(proj)
    assert errors[0] == "scripts/c.py:1: suppression without why:/until:"
    assert (
        errors[1].startswith("scripts/a.py: stale baseline entry")
        and "fixed or moved" in errors[1]
    )
    (proj / "scripts/c.py").write_text(
        f"x = 1  {_noqa()} why: moved from a.py until: 2099-12\n"
    )
    g.prune_baseline(proj)
    assert g.check_suppressions(proj) == []


def _repo_with_base(proj, baseline_at_base: bool, entries: int = 0):
    """`main` holds one commit (with a baseline of `entries` suppressions on request); HEAD is one commit ahead on
    `feature`."""
    if entries:
        (proj / "scripts/debt.py").write_text(
            "".join(f"x{i} = 1  {_noqa()}\n" for i in range(entries))
        )
    if baseline_at_base:
        load(proj).write_baseline(proj)
    # the fixture's `git init` left HEAD unborn on the default branch; name it main whatever init.defaultBranch says
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=proj, check=True
    )
    _commit(proj, "base")
    subprocess.run([*G, "checkout", "-qb", "feature"], cwd=proj, check=True)
    _commit(proj, "feature")


def test_ratchet_case_1_skips_a_repo_without_commits(proj):
    ok, msg = load(proj).ratchet(proj, "main")
    assert ok and "no commits yet" in msg


def test_ratchet_cannot_verify_an_unresolvable_base(proj):
    """Case 2; Review Focus 4: the message names the fix for a renamed default branch."""
    _repo_with_base(proj, baseline_at_base=True)
    ok, msg = load(proj).ratchet(proj, "trunk")
    assert not ok and "cannot verify" in msg and "--base-branch" in msg
    fix = (
        "copier update --vcs-ref=:current: -a .copier-answers.scaffold.yml --trust --defaults"
        " -d base_branch=<name>"
    )
    # I1: the plugin-less fix; Hardening 12: it keeps the template version
    assert fix in msg


def test_ratchet_case_3_passes_when_base_is_head(proj):
    _repo_with_base(proj, baseline_at_base=False)
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    ok, msg = load(proj).ratchet(
        proj, "main"
    )  # no baseline anywhere: case 3 wins over case 5
    assert ok and "pull requests and pushes only" in msg


def test_ratchet_case_4_passes_the_change_that_adds_the_baseline(proj):
    _repo_with_base(proj, baseline_at_base=False)
    load(proj).write_baseline(proj)  # in the working tree only: R3
    ok, msg = load(proj).ratchet(proj, "main")
    assert ok and "added by this change" in msg


def test_ratchet_case_5_fails_without_any_baseline(proj):
    _repo_with_base(proj, baseline_at_base=False)
    ok, msg = load(proj).ratchet(proj, "main")
    assert not ok and "no baseline: run make scaffold-guard-baseline" in msg


def test_ratchet_case_6_fails_on_a_deleted_baseline(proj):
    _repo_with_base(proj, baseline_at_base=True)
    (proj / ".scaffold/guard.baseline").unlink()
    ok, msg = load(proj).ratchet(proj, "main")
    assert not ok and "was deleted" in msg


def test_ratchet_case_7_fails_when_the_baseline_grows(proj):
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    f = proj / ".scaffold/guard.baseline"
    f.write_text(f.read_text() + "scripts/new.py\tsuppression\tabcdef012345\t1\n")
    ok, msg = load(proj).ratchet(proj, "main")
    assert not ok and "grew from 1 to 2" in msg


def test_ratchet_case_7_passes_an_equal_baseline(proj):  # sibling of the growth case
    _repo_with_base(proj, baseline_at_base=True, entries=2)
    ok, msg = load(proj).ratchet(proj, "main")
    assert ok and "2 baselined suppressions (base: 2)" in msg


def test_ratchet_resolves_the_remote_tracking_base_on_a_detached_head(proj):
    """Review Focus 1: a pull_request run checks out a detached merge commit, and only origin/<base> exists."""
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    subprocess.run(
        [*G, "update-ref", "refs/remotes/origin/main", "main"], cwd=proj, check=True
    )
    subprocess.run([*G, "checkout", "-q", "--detach"], cwd=proj, check=True)
    subprocess.run(
        [*G, "branch", "-D", "main", "feature"],
        cwd=proj,
        check=True,
        capture_output=True,
    )
    ok, msg = load(proj).ratchet(proj, "main")
    assert ok and "1 baselined suppressions (base: 1)" in msg


def test_an_all_zero_before_falls_back_to_the_base_branch(proj):
    """Review Focus 2: the first push of a branch carries before = 000...0."""
    _repo_with_base(proj, baseline_at_base=True)
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    ok, msg = load(proj).ratchet(proj, "main", before="0" * 40)
    assert ok and "pull requests and pushes only" in msg


def test_a_usable_before_is_the_base_on_a_push(proj):
    """R4: on a push to main, before is the previous tip. Growth shows against it, not against main (== HEAD)."""
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    before = _head(proj)
    f = proj / ".scaffold/guard.baseline"
    f.write_text(f.read_text() + "scripts/new.py\tsuppression\tabcdef012345\t1\n")
    _commit(proj, "grow on main")
    ok, msg = load(proj).ratchet(proj, "main", before=before)
    assert not ok and "grew from 1 to 2" in msg


def _grow(baseline: Path, *paths: str) -> None:
    baseline.write_text(
        baseline.read_text()
        + "".join(f"{p}\tsuppression\tabcdef012345\t1\n" for p in paths)
    )


def test_the_remote_tracking_base_wins_over_a_stale_local_branch(proj):
    """R4 order: origin/<base> (1 entry) is the truth; a local <base> that drifted (3 entries) must not hide growth."""
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    subprocess.run(
        [*G, "update-ref", "refs/remotes/origin/main", "main"], cwd=proj, check=True
    )
    f = proj / ".scaffold/guard.baseline"
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    _grow(f, "scripts/x.py", "scripts/y.py")
    _commit(proj, "local main drifts to 3")
    subprocess.run([*G, "checkout", "-q", "feature"], cwd=proj, check=True)
    _grow(
        f, "scripts/new.py"
    )  # 2: growth against origin/main (1), not against local main (3)
    ok, msg = load(proj).ratchet(proj, "main")
    assert not ok and "grew from 1 to 2" in msg


def test_make_scaffold_guard_passes_before_from_the_environment(proj):
    """R4 wiring, end to end: CI sets SCAFFOLD_GUARD_BEFORE on a push, and the scaffold-guard recipe hands it to the
    guard as --before (the guard reads no environment: the project's ruff bans os.environ)."""
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    before = _head(proj)
    _grow(proj / ".scaffold/guard.baseline", "scripts/new.py")
    _commit(proj, "grow on main")
    env = {k: v for k, v in os.environ.items() if k != "SCAFFOLD_GUARD_BEFORE"}

    def guard(**extra):
        return subprocess.run(
            ["make", "scaffold-guard"],
            cwd=proj,
            capture_output=True,
            text=True,
            check=False,
            env={**env, **extra},
        )

    pushed = guard(SCAFFOLD_GUARD_BEFORE=before)
    # without `before` the base is main == HEAD (case 3, a pass); with it, the growth since `before` shows
    assert (
        "GUARD: ratchet: .scaffold/guard.baseline grew from 1 to 2" in pushed.stdout
    ), pushed.stdout + pushed.stderr
    unset = guard()  # a pull request or a local run: the variable is unset, the argument empty, and nothing errors
    assert "ratchet: base and HEAD are the same commit" in unset.stdout, (
        unset.stdout + unset.stderr
    )
    assert "error:" not in unset.stderr


def test_cli_baseline_and_prune_commands(proj):
    def run(*args):
        return subprocess.run(
            ["uv", "run", "--script", GUARD, *args],
            cwd=proj,
            capture_output=True,
            text=True,
            check=False,
        )

    (proj / "scripts/a.py").write_text(f"x = 1  {_noqa()}\n")
    first = run("--write-baseline")
    assert first.returncode == 0 and "1 baselined suppression(s)" in first.stdout
    again = run("--write-baseline")
    assert again.returncode == 1 and "created once" in again.stderr
    (proj / "scripts/a.py").write_text("x = 1\n")
    pruned = run("--prune")
    assert pruned.returncode == 0 and "pruned 1" in pruned.stdout
    check = run("--base-branch", "main")
    assert check.returncode == 0 and "ratchet: skipped" in check.stdout


@pytest.mark.parametrize(
    "before, with_origin, want_ref",
    [
        (None, True, "origin/main"),
        ("0" * 40, True, "origin/main"),
        ("HEAD", True, "HEAD"),
        ("no-such-ref", True, "origin/main"),
        (None, False, "main"),
    ],
)
def test_inputs_and_guard_resolve_the_same_base(proj, before, with_origin, want_ref):
    """origin/main, main and HEAD are three distinct commits, so each case has one right answer."""
    _repo_with_base(proj, baseline_at_base=True)
    if with_origin:
        tip = subprocess.run(
            [*G, "commit-tree", "HEAD^{tree}", "-p", "main", "-m", "origin"],
            cwd=proj,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "update-ref", "refs/remotes/origin/main", tip], cwd=proj, check=True
        )
    guard = load(proj)
    shas = {r: guard._commit_of(proj, r) for r in ("origin/main", "main", "HEAD")}
    assert len({shas["main"], shas["HEAD"], shas["origin/main"]} - {None}) == (
        3 if with_origin else 2
    )
    inputs = load_module(proj / "scripts/scaffold/inputs.py", "inputs_parity")
    assert inputs.resolve_base(proj, "main", before) == guard._commit_of(proj, want_ref)


DBT_RULES = (REPO / "template/packs/dbt/guard-suppressions.lines").read_text()


def _with_dbt_rules(proj):
    (proj / "scripts/scaffold/guard-suppressions.lines").write_text(DBT_RULES)


def _add_pack_on_feature(proj, pack: str) -> None:
    """S5: case 4b reads `packs` from the answers file at HEAD (the working tree) and at the base."""
    f = proj / ".copier-answers.scaffold.yml"
    assert (
        "packs:\n- python\n" in f.read_text()
    )  # the render's answers file, committed on main
    f.write_text(f.read_text().replace("packs:\n", f"packs:\n- {pack}\n", 1))


@pytest.mark.parametrize(
    ("line", "rule"),
    [
        ("select 1 -- noqa: CP01 why: x until: y", "sql-noqa-trailing"),
        ("select 1 -- noqa", "sql-noqa"),
        ("select 1 -- noqa: CP01", "sql-noqa"),
        ("select 1 {# noqa #}", "sql-jinja-noqa"),
    ],
)
def test_dbt_rules_reject(proj, line, rule):
    _with_dbt_rules(proj)
    (proj / "models").mkdir()
    (proj / "models/m.sql").write_text(line + "\n")
    assert [v.rule for v in load(proj).suppression_violations(proj)] == [rule]


@pytest.mark.parametrize(
    "line",
    [
        "select 1 /* why: x until: y */ -- noqa: CP01",
        "select 1 /* why: x until: y */ -- noqa: disable=CP01",
        "select 1 -- noqa: enable=all",
        "select 1 /* why: x until: y */ -- noqa: CP01, LT01",
    ],
)
def test_dbt_rules_accept(proj, line):  # presence sibling of the rejects
    _with_dbt_rules(proj)
    (proj / "models").mkdir()
    (proj / "models/m.sql").write_text(line + "\n")
    assert load(proj).suppression_violations(proj) == []


def test_rebaseline_pack_moves_sql_debt_to_the_pack_rule_and_the_ratchet_passes(proj):
    (proj / "models").mkdir()
    (proj / "models/m.sql").write_text(
        "select 1 -- noqa\nselect 2 -- noqa: CP01 why: a until: b\n"
    )
    _repo_with_base(
        proj, baseline_at_base=True
    )  # core rule: one bare noqa baselined, the why/until line passes
    _with_dbt_rules(proj)
    _add_pack_on_feature(proj, "dbt")
    g = load(proj)
    assert (
        g.rebaseline_pack(proj, "dbt") == 2
    )  # the trailing-text line is new debt under the dbt rule
    assert g.check_suppressions(proj) == []
    ok, msg = g.ratchet(proj, "main")
    assert ok and "re-baselined for pack dbt by this change" in msg


@pytest.mark.parametrize("pack", ["python", "x"])
def test_a_rebaselined_line_for_a_pack_not_added_by_this_change_does_not_pass_growth(
    proj, pack
):
    """S5: `python` is in `packs` at the base and at HEAD, `x` in neither: case 4b skips both, case 7 fails."""
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    f = proj / ".scaffold/guard.baseline"
    f.write_text(f.read_text() + f"# rebaselined for pack {pack}\n")
    _grow(f, "scripts/new.py")
    ok, msg = load(proj).ratchet(proj, "main")
    assert not ok and "grew from 1 to 2 baselined suppressions" in msg


def test_prune_and_a_second_rebaseline_keep_the_rebaselined_line(proj):
    """S8: format_baseline carries the `# rebaselined for pack` lines over, once each."""
    (proj / "models").mkdir()
    (proj / "models/m.sql").write_text("select 1 -- noqa\nselect 2 -- noqa\n")
    load(proj).write_baseline(proj)
    _with_dbt_rules(proj)
    g = load(proj)
    assert g.rebaseline_pack(proj, "dbt") == 2
    (proj / "models/m.sql").write_text("select 1 -- noqa\n")
    assert g.prune_baseline(proj) == 1
    assert g.rebaseline_pack(proj, "dbt") == 1
    lines = (proj / ".scaffold/guard.baseline").read_text().splitlines()
    assert lines[0].startswith("# guard baseline")
    assert lines.count("# rebaselined for pack dbt") == 1
    assert g.check_suppressions(proj) == []


def test_rebaseline_pack_refuses_without_a_baseline(proj):
    with pytest.raises(SystemExit, match="run make scaffold-guard-baseline"):
        load(proj).rebaseline_pack(proj, "dbt")


def test_cli_rebaseline_pack(proj, monkeypatch, capsys):
    (proj / "models").mkdir()
    (proj / "models/m.sql").write_text("select 1 -- noqa\n")
    g = load(proj)
    g.write_baseline(proj)
    _with_dbt_rules(proj)
    monkeypatch.chdir(proj)
    assert g.main(["--rebaseline-pack", "dbt"]) == 0
    assert "for pack dbt: 1 baselined suppression(s)" in capsys.readouterr().out


def test_ratchet_on_a_bouncer_baseline(proj):
    f = proj / "jaffle/.dbt-bouncer-baseline.json"
    f.parent.mkdir()
    f.write_text(json.dumps({"version": 1, "failures": [{"fingerprint": "a::m.x"}]}))
    _repo_with_base(proj, baseline_at_base=False)
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    _commit(proj, "bouncer baseline on main")
    subprocess.run([*G, "checkout", "-q", "feature"], cwd=proj, check=True)
    subprocess.run([*G, "merge", "-q", "main"], cwd=proj, check=True)
    f.write_text(
        json.dumps(
            {
                "version": 1,
                "failures": [{"fingerprint": "a::m.x"}, {"fingerprint": "b::m.y"}],
            }
        )
    )
    g = load(proj)
    ok, msg = g.ratchet(
        proj,
        "main",
        path=Path("jaffle/.dbt-bouncer-baseline.json"),
        total=g.bouncer_total,
        noun="baselined bouncer failures",
        remedy=g.Remedy(*BOUNCER_REMEDY_TEXT),
    )
    assert not ok and "grew from 1 to 2 baselined bouncer failures" in msg
    assert "why: and until:" not in msg  # S6: no guard advice for a bouncer baseline


@pytest.mark.parametrize(
    ("setup", "ok_want", "text"),
    [
        ("add_on_feature", True, "added by this change"),
        ("delete_on_feature", False, "was deleted"),
        ("unresolvable_base", False, "cannot verify"),
        ("missing_everywhere", False, "make scaffold-dbt-bouncer-baseline"),
    ],
)
def test_bouncer_ratchet_adoption_deleted_and_unresolvable(proj, setup, ok_want, text):
    """Spec §2.3 "Bouncer ratchet": the seven cases per dbt project, at least growth, adoption, deleted, unresolvable."""
    rel = Path("jaffle/.dbt-bouncer-baseline.json")
    body = json.dumps({"version": 1, "failures": []})
    if setup not in ("add_on_feature", "missing_everywhere"):
        (proj / rel).parent.mkdir()
        (proj / rel).write_text(body)
    _repo_with_base(proj, baseline_at_base=False)
    if setup == "add_on_feature":
        (proj / rel).parent.mkdir()
        (proj / rel).write_text(body)
    if setup == "delete_on_feature":
        (proj / rel).unlink()
    g = load(proj)
    base = "trunk" if setup == "unresolvable_base" else "main"
    ok, msg = g.ratchet(
        proj,
        base,
        path=rel,
        total=g.bouncer_total,
        noun="baselined bouncer failures",
        remedy=g.Remedy(*BOUNCER_REMEDY_TEXT),
    )
    assert ok is ok_want and text in msg


def test_the_pack_adding_change_still_fails_growth_outside_the_pack_files(proj):
    """G1: case 4b exempts only the pack-covered entries; a new bare .py noqa in the same change goes through case 7."""
    (proj / "models").mkdir()
    (proj / "models/m.sql").write_text(
        "select 1 -- noqa\nselect 2 -- noqa: CP01 why: a until: b\n"
    )
    _repo_with_base(proj, baseline_at_base=True)
    _with_dbt_rules(proj)
    _add_pack_on_feature(proj, "dbt")
    (proj / "scripts/new.py").write_text(f"x = 1  {_noqa()}\n")
    g = load(proj)
    g.rebaseline_pack(proj, "dbt")
    _grow(proj / ".scaffold/guard.baseline", "scripts/new.py")
    ok, msg = g.ratchet(proj, "main")
    assert not ok and "grew from 0 to 1 baselined suppressions" in msg
    # fix re-review 1 Minor 2: the counts are partial totals, and the message says which part
    assert "(outside the files of pack dbt)" in msg


def test_rebaseline_pack_refuses_without_a_pack_rule(proj, monkeypatch):
    """G2: the python pack ships no rule, so nothing moves and no marker is written."""
    g = load(proj)
    g.write_baseline(proj)
    before = (proj / ".scaffold/guard.baseline").read_text()
    with pytest.raises(SystemExit, match="no pack rule"):
        g.rebaseline_pack(proj, "python")
    monkeypatch.chdir(proj)
    with pytest.raises(SystemExit) as cli:
        g.main(["--rebaseline-pack", "python"])
    assert cli.value.code not in (0, None)  # a string code: the interpreter exits 1
    assert (proj / ".scaffold/guard.baseline").read_text() == before


@pytest.mark.parametrize("body", ["not json", '{"version": 1}', "[1]"])
def test_an_unreadable_bouncer_baseline_is_a_red_ratchet_message(proj, body):
    """G3: a malformed bouncer baseline fails the ratchet with a message naming the file, not a traceback."""
    rel = Path("jaffle/.dbt-bouncer-baseline.json")
    (proj / rel).parent.mkdir()
    (proj / rel).write_text(json.dumps({"version": 1, "failures": []}))
    _repo_with_base(proj, baseline_at_base=False)
    (proj / rel).write_text(body)
    g = load(proj)
    ok, msg = g.ratchet(
        proj,
        "main",
        path=rel,
        total=g.bouncer_total,
        noun="baselined bouncer failures",
        remedy=g.Remedy(*BOUNCER_REMEDY_TEXT),
    )
    assert not ok and f"ratchet: cannot read {rel}" in msg


def test_a_marker_already_at_the_base_does_not_pass_growth(proj):
    """G4: the marker must be new in this change; one the base already has leaves the growth to case 7."""
    _repo_with_base(proj, baseline_at_base=True, entries=1)
    f = proj / ".scaffold/guard.baseline"
    subprocess.run([*G, "checkout", "-q", "main"], cwd=proj, check=True)
    f.write_text(f.read_text() + "# rebaselined for pack dbt\n")
    _commit(proj, "marker on main")
    subprocess.run([*G, "checkout", "-q", "feature"], cwd=proj, check=True)
    subprocess.run([*G, "merge", "-q", "main"], cwd=proj, check=True)
    _with_dbt_rules(proj)
    _add_pack_on_feature(proj, "dbt")
    _grow(f, "models/new.sql")
    ok, msg = load(proj).ratchet(proj, "main")
    assert not ok and "grew from 1 to 2 baselined suppressions" in msg
    assert (
        "outside the files" not in msg
    )  # no exemption: the full totals, the default message


# v0.5.0 Task 5 fix round 1: the scaffold's own Python must pass the guard's core suppression rule, in every
# render. A template script renders into scripts/scaffold/, and the guard scans it there (no exemption).
JINJA_IF = re.compile(r"\{%[^%]*%\}")


def _rendered_path(src: Path) -> str:
    """The path a template file renders to: the Jinja conditions in its name drop out, and so does .jinja."""
    rel = JINJA_IF.sub("", src.relative_to(REPO / "template/project").as_posix())
    return rel.removesuffix(".jinja")


def _pack_exemptions() -> tuple[str, ...]:
    """Every pack's guard-exempt prefixes: the guard skips them in a project with that pack."""
    lines = (
        ln.strip()
        for f in (REPO / "template/packs").glob("*/guard-exempt.lines")
        for ln in f.read_text().splitlines()
    )
    return tuple(ln for ln in lines if ln and not ln.startswith("#"))


def test_template_python_carries_no_suppression_without_why_and_until():
    guard = load_module(REPO / "template/project" / GUARD, "guard_source")
    rule, exempt = guard.CORE_RULE, _pack_exemptions()
    files = [
        (src, rel)
        for src in sorted((REPO / "template/project").rglob("*"))
        if src.is_file()
        and (rel := _rendered_path(src)).endswith((".py", ".pyi"))
        and "__pycache__" not in rel
    ]
    assert len(files) >= 10  # the zero-input rule: the scan saw the template scripts
    assert any(rel == "scripts/scaffold/dbt_warehouse.py" for _, rel in files)
    assert not "scripts/scaffold/dbt_warehouse.py".startswith(
        exempt
    )  # scanned, and not skipped
    hits = [
        f"{rel}:{n}: {line.strip()}"
        for src, rel in files
        if not rel.startswith(exempt)
        for n, line in enumerate(src.read_text().splitlines(), 1)
        if rule.match.search(line) and not (rule.unless and rule.unless.search(line))
    ]
    assert hits == []


# Slim paths (v0.9.0 Task 1): the guard reads docs/scaffold/slim-paths.lines and prints the tier of the change.
SLIM = Path("docs/scaffold/slim-paths.lines")


def _slim(proj: Path, text: str) -> None:
    (proj / SLIM).write_text(text)


def _on_feature(proj: Path) -> str:
    """Commit the working tree as `main` and check out `feature` at the same commit. Returns the base commit."""
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=proj, check=True
    )
    _commit(proj, "base")
    subprocess.run([*G, "checkout", "-qb", "feature"], cwd=proj, check=True)
    return _head(proj)


def _write(proj: Path, *rels: str) -> None:
    for rel in rels:
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text("x = 1\n")


def _tier(proj: Path, base: str | None) -> tuple[list[str], list[str]]:
    return load(proj).tier_status(proj, base, "main")


def test_parse_slim_reads_pattern_and_reason(proj):
    entries, errors = load(proj).parse_slim("# c\n\ndocs/**   why: prose\n")
    assert errors == [] and [(e.line, e.pattern, e.why) for e in entries] == [
        (3, "docs/**", "prose")
    ]


def test_slim_line_without_why_is_an_error(proj):
    _, errors = load(proj).parse_slim("docs/**\n")
    assert errors == ["slim-paths.lines:1: add why: <reason> after the pattern"]


def test_slim_pattern_with_a_space_names_the_cause(proj):
    # the split at the first whitespace cuts "My Docs/**" in two, so the why: sits later in the line
    entries, errors = load(proj).parse_slim("My Docs/**  why: prose\n")
    assert entries == []
    assert errors == [
        "slim-paths.lines:1: a pattern cannot hold a space; write ? for it, for example My?Docs/**"
    ]


def test_slim_line_with_empty_why_is_an_error(proj):
    _, errors = load(proj).parse_slim("docs/**  why:\n")
    assert errors == [
        "slim-paths.lines:1: the why: is empty; say why this code is low-risk"
    ]


def test_slim_file_with_crlf_parses(proj):
    entries, errors = load(proj).parse_slim("docs/**  why: prose  \r\n")
    assert errors == [] and entries[0].why == "prose"


def test_slim_pattern_with_magic_is_an_error(proj):
    # a leading ':' is pathspec magic: under :(glob) it matches nothing and git exits 0 (probe 2026-12-11)
    _slim(proj, ":(icase)DOCS/**  why: x\n")
    errors, _ = load(proj).tier_status(proj, None, None)
    assert errors == [
        "slim-paths.lines:1: a pattern cannot start with ':' (git pathspec magic)"
    ]


def test_slim_pattern_matching_every_file_is_an_error(proj):
    _slim(proj, "**  why: everything\n")
    errors, _ = load(proj).tier_status(proj, None, None)
    assert (
        "slim-paths.lines:1: ** matches every file; list the low-risk folders instead"
        in errors
    )


def test_slim_folder_pattern_covers_its_files(proj):
    _slim(proj, "docs/  why: prose\n")
    base = _on_feature(proj)
    _write(proj, "docs/scaffold/x.md")
    errors, lines = _tier(proj, base)
    assert errors == [] and lines[0] == "tier: 1 slim, 0 full, 0 test"


def test_a_literal_pathspecs_variable_keeps_the_slim_globs_on(proj, monkeypatch):
    """Hardening 57 (f): GIT_LITERAL_PATHSPECS=1 turns :(glob) off without a word, so glob_files drops it."""
    _slim(proj, "docs/**  why: prose\n")
    base = _on_feature(proj)
    _write(proj, "docs/a.md")
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    errors, lines = _tier(proj, base)
    assert errors == [] and lines[0] == "tier: 1 slim, 0 full, 0 test"


def test_tier_counts_slim_test_and_full(proj):
    # the base holds the entry: a change that adds it would also move the existing docs to slim (a move note)
    _slim(proj, "docs/**  why: prose\n")
    base = _on_feature(proj)
    _write(proj, "docs/a.md", "tests/test_a.py", "src/x.py")
    errors, lines = _tier(proj, base)
    assert errors == [] and lines[0] == "tier: 1 slim, 1 full, 1 test"


def test_a_test_path_listed_as_slim_counts_as_test(proj):
    _slim(proj, "tests/**  why: tests are the evidence\n")
    base = _on_feature(proj)
    _write(proj, "tests/test_a.py")
    assert _tier(proj, base)[1][0] == "tier: 0 slim, 0 full, 1 test"


def test_missing_slim_file_gives_all_full(proj):
    (proj / SLIM).unlink(missing_ok=True)
    base = _on_feature(proj)
    _write(proj, "docs/a.md", "src/x.py")
    errors, lines = _tier(proj, base)
    assert errors == [] and lines[0] == "tier: 0 slim, 2 full, 0 test"


def test_tier_without_base(proj):
    g = load(proj)
    assert (
        g.tier_status(proj, None, None)[1][0] == "tier: not computed (no base branch)"
    )
    assert (
        g.tier_status(proj, None, "main")[1][0]
        == "tier: not computed (base branch not found)"
    )


def test_tier_without_merge_base(proj):
    _on_feature(proj)
    tree = subprocess.run(
        ["git", "rev-parse", "HEAD^{tree}"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    # a root commit that shares no history with HEAD
    unrelated = subprocess.run(
        [*G, "commit-tree", tree, "-m", "unrelated"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    assert (
        _tier(proj, unrelated)[1][0]
        == "tier: not computed (no merge base with the base branch)"
    )


def test_entry_matching_no_file_gives_a_note(proj):
    _slim(proj, "src/charts/**  why: plotting only\n")
    base = _on_feature(proj)
    errors, lines = _tier(proj, base)
    assert errors == []
    assert "tier note: slim-paths.lines:1 matches no file yet" in lines


def test_new_entry_for_new_files_gives_no_move_note(proj):
    _slim(proj, "# slim paths\n")
    base = _on_feature(proj)
    _slim(proj, "# slim paths\nsrc/charts/**  why: plotting only\n")
    _write(proj, "src/charts/a.py")
    errors, lines = _tier(proj, base)
    # the slim file itself is full; the new chart file is slim, and it moves nothing that existed
    assert errors == [] and lines[0] == "tier: 1 slim, 1 full, 0 test"


@pytest.mark.parametrize(
    ("files", "words"),
    [(["a.py"], "1 existing file"), (["a.py", "b.py"], "2 existing files")],
    ids=["one", "two"],
)
def test_new_entry_over_existing_files_gives_a_move_note(proj, files, words):
    _slim(proj, "# slim paths\n")
    _write(proj, *(f"src/charts/{f}" for f in files))
    base = _on_feature(proj)
    _slim(proj, "# slim paths\nsrc/charts/**  why: plotting only\n")
    errors, lines = _tier(proj, base)
    assert errors == []
    assert lines[0].endswith(f"; slim-paths.lines moves {words} to slim")


def test_tier_classifies_a_path_with_a_space(proj):
    _slim(proj, "docs/**  why: prose\n")
    base = _on_feature(proj)
    _write(proj, "docs/a b.md")
    assert _tier(proj, base)[1][0] == "tier: 1 slim, 0 full, 0 test"


def test_empty_slim_file_keeps_guard_result(proj, monkeypatch, capsys):
    # the plain guard run on a clean render passes as in v0.8.0, and prints the tier line after the evidence line
    _slim(proj, "")
    _on_feature(proj)
    monkeypatch.chdir(proj)
    assert load(proj).main(["--base-branch", "main"]) == 0
    out = capsys.readouterr().out
    assert "tier: 0 slim, 0 full, 0 test\n" in out
    assert out.index("evidence: not checked") < out.index("tier:")


def test_tier_mode_prints_only_the_tier(proj, monkeypatch, capsys):
    _slim(proj, "docs/**  why: prose\n")
    _on_feature(proj)
    _write(proj, "docs/a.md")
    monkeypatch.chdir(proj)
    assert load(proj).main(["--tier", "--base-branch", "main"]) == 0
    assert capsys.readouterr().out == "tier: 1 slim, 0 full, 0 test\n"


def test_tier_mode_exits_0_with_a_file_error(proj, monkeypatch, capsys):
    _slim(proj, "docs/**\n")
    monkeypatch.chdir(proj)
    assert load(proj).main(["--tier", "--base-branch", "main"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "tier: not computed (base branch not found)",
        "GUARD: slim-paths.lines:1: add why: <reason> after the pattern",
    ]


def test_plain_guard_fails_on_a_slim_file_error(proj, monkeypatch, capsys):
    _slim(proj, "docs/**\n")
    monkeypatch.chdir(proj)
    assert load(proj).main([]) == 1
    assert (
        "GUARD: slim-paths.lines:1: add why: <reason> after the pattern"
        in capsys.readouterr().out
    )


def test_pattern_outside_the_repository_is_an_error(proj):
    # '../x  why: y': git exits 128 (probe 2026-12-11)
    _slim(proj, "../x  why: y\n")
    errors, _ = load(proj).tier_status(proj, None, None)
    assert errors[0].startswith("slim-paths.lines:1: git refuses the pattern ../x:")
    assert errors[0].endswith("; write a path inside the repository")


def _lock(proj: Path, text: str) -> None:
    (proj / ".review").mkdir(exist_ok=True)
    (proj / ".review/mutate.lock").write_text(text)


def test_a_mutation_lock_fails_the_guard(proj):
    g = load(proj)
    assert g.check_mutation_lock(proj) == []
    _lock(proj, '{"file": "src/x.py"}')
    assert g.check_mutation_lock(proj) == [
        "a mutation is still applied in src/x.py (make scaffold-mutate-restore)"
    ]


def test_an_unreadable_lock_still_fails_the_guard(proj):
    # a lock the guard cannot read likely still means a break is in the code, so it fails and names the lock
    _lock(proj, "not json")
    errors = load(proj).check_mutation_lock(proj)
    assert len(errors) == 1 and ".review/mutate.lock" in errors[0]


def test_a_lock_that_names_no_file_still_fails_the_guard(proj):
    # fail closed: a lock without a usable file still means a break is likely in the code
    g = load(proj)
    for text in ("{}", '{"file": ""}'):
        _lock(proj, text)
        errors = g.check_mutation_lock(proj)
        assert len(errors) == 1 and ".review/mutate.lock" in errors[0], text


def test_the_guard_cli_fails_while_a_lock_exists(proj, monkeypatch, capsys):
    g = load(proj)
    monkeypatch.chdir(proj)
    g.main(
        []
    )  # presence sibling: no lock, so no GUARD line about the lock or a mutation
    guard_lines = [
        ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("GUARD:")
    ]
    assert not [ln for ln in guard_lines if "mutate.lock" in ln or "mutation" in ln]
    _lock(proj, '{"file": "src/x.py"}')
    assert g.main([]) == 1
    assert (
        "GUARD: a mutation is still applied in src/x.py (make scaffold-mutate-restore)"
        in capsys.readouterr().out
    )
