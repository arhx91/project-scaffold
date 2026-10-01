import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from helpers import REPO, load_module, render

GUARD = "scripts/scaffold/guard.py"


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


def add_rule(proj: Path, line: str) -> None:
    f = proj / "docs/scaffold/rules.project.md"
    f.write_text(f.read_text().replace("## Rules\n", f"## Rules\n{line}\n", 1))


def test_clean_render_passes(proj):  # positive sibling for every negative below
    g = load(proj)
    assert (
        g.check_rules(proj) == []
        and g.check_evidence(proj) == []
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
    assert load(proj).review_only_count(proj) == 5


def test_malformed_evidence_fails(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken: flipped sign\nI think it is fine\n"
    )
    assert load(proj).check_evidence(proj)


def test_free_text_in_complete_block_fails(proj):
    """Isolates the 'no free text' rule: the block has both keys, so only the extra line can fail it."""
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken: flipped sign\nred: AssertionError\nI think it is fine\n"
    )
    errors = load(proj).check_evidence(proj)
    assert len(errors) == 1 and "line 4" in errors[0]


def test_text_before_first_block_fails(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "preamble\n### test: tests/x.py::t\nbroken: a\nred: b\n"
    )
    assert any("line 1" in e for e in load(proj).check_evidence(proj))


def test_wellformed_evidence_passes(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken: flipped sign\nred: AssertionError\n"
    )
    assert load(proj).check_evidence(proj) == []


def test_test_header_without_id_fails(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text("### test:\nbroken: a\nred: b\n")
    errors = load(proj).check_evidence(proj)
    assert errors == ["evidence line 1: '### test:' needs an id"]


def test_empty_value_is_reported_as_empty(proj):
    (proj / ".review").mkdir()
    (proj / ".review/evidence.md").write_text(
        "### test: tests/x.py::t\nbroken:\nred: AssertionError\n"
    )
    errors = load(proj).check_evidence(proj)
    assert "evidence line 2: empty value for 'broken'" in errors
    assert not any("only 'broken:' and 'red:'" in e for e in errors)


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
    f.write_text(f"x = 1  {_noqa()}: E501 why: long url until: 2027-01\n")
    subprocess.run(["git", "add", str(f)], cwd=proj, check=True)
    assert load(proj).check_suppressions(proj) == []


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
    add_rule(proj, "- **Be nice.** Because.")
    bad = subprocess.run(
        ["uv", "run", "--script", GUARD, "--base-branch", "main"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 1 and "GUARD:" in bad.stdout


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
        f"x = 1  {_noqa()} why: moved from a.py until: 2027-01\n"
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
    fix = "copier update -a .copier-answers.scaffold.yml --trust --defaults -d base_branch=<name>"
    assert fix in msg  # I1: the plugin-less fix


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
