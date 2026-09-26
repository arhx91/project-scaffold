import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
from helpers import render

GUARD = "scripts/guard.py"


def load(proj: Path):
    spec = importlib.util.spec_from_file_location("guard", proj / GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def proj(tmp_path):
    p = render(tmp_path / "p")
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    return p


def add_rule(proj: Path, line: str) -> None:
    f = proj / "docs/rules.project.md"
    f.write_text(f.read_text().replace("## Rules\n", f"## Rules\n{line}\n", 1))


def test_clean_render_passes(proj):  # positive sibling for every negative below
    g = load(proj)
    assert (
        g.check_rules(proj) == []
        and g.check_evidence(proj) == []
        and g.check_suppressions(proj) == []
    )


def test_rule_without_enforcement_fails(proj):
    add_rule(proj, "- **Be nice.** Because.")
    assert any("no 'Enforced by'" in e for e in load(proj).check_rules(proj))


def test_missing_test_path_fails(proj):
    add_rule(proj, "- **X.** Y. Enforced by: test(tests/does_not_exist.py).")
    assert any("does_not_exist" in e for e in load(proj).check_rules(proj))


def test_missing_make_target_fails(proj):
    add_rule(proj, "- **X.** Y. Enforced by: gate(make nope-target).")
    assert any("nope-target" in e for e in load(proj).check_rules(proj))


def test_project_mk_target_resolves(proj):
    (proj / "project.mk").write_text(
        (proj / "project.mk").read_text() + "\nmy-check:\n\t@true\n"
    )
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


def test_canary_is_the_only_exemption(proj):
    g = load(proj)
    assert g.EXEMPT_PREFIXES == ("tests/canary/",)


def test_cli_exit_codes(proj):
    ok = subprocess.run(
        ["uv", "run", "--script", GUARD],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0 and "review-only rules:" in ok.stdout
    add_rule(proj, "- **Be nice.** Because.")
    bad = subprocess.run(
        ["uv", "run", "--script", GUARD],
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
