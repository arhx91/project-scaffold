"""Spec §5.4 (v0.2.1 gate) and §5.5: the v0.2.1 migration on a project adopted at v0.2.0, and on a project that
took the path of the trial (v0.1.3 → v0.2.0 → v0.2.1). Both gain a guard baseline and a migration record."""

import json
from pathlib import Path

import pytest
from helpers import REPO, load_module
from support import commit_working_tree, sh

pytestmark = pytest.mark.e2e
VERSION = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
BARE = "x = 1  # no" + "qa\n"
# a seed file (copier.yml _skip_if_exists): an update never rewrites it, though this release changed the template's
# text (one bullet moved to packs/python/rubric.md) and renamed its source to .jinja
RUBRIC = ".claude/rubric.project.md"
TEAM_RUBRIC = "- Team: every export is idempotent.\n"


@pytest.fixture(scope="module")
def clone(tmp_path_factory):
    base = tmp_path_factory.mktemp("tmpl")
    c = (
        base / "project-scaffold"
    )  # update treats .copier-answers.yml as v0.1.x for a src named project-scaffold
    sh(["git", "clone", "-q", str(REPO), str(c)], base)
    assert sh(["git", "tag", "-l", "v0.2.0"], c).stdout.strip() == "v0.2.0", (
        "the v0.2.0 tag is missing (precondition)"
    )
    old020, old013 = base / "v020", base / "v013"
    sh(["git", "worktree", "add", "-q", "--detach", str(old020), "v0.2.0"], c)
    sh(["git", "worktree", "add", "-q", "--detach", str(old013), "v0.1.3"], c)
    commit_working_tree(c)
    sh(["git", "tag", "-f", f"v{VERSION}"], c)
    return c, old020, old013


def _scaffold(checkout: Path) -> list:
    return ["uv", "run", "--script", str(checkout / "scripts/scaffold.py")]


def _commit_all(proj, msg):
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", msg], proj)


def _merge_into(proj, base):
    """The real flow: the scaffold's branch is merged into the base branch before the next update starts there."""
    branch = sh(["git", "branch", "--show-current"], proj).stdout.strip()
    assert branch.startswith(("scaffold-adopt-", "scaffold-update-")), branch
    sh(["git", "switch", "-q", base], proj)
    sh(["git", "merge", "-q", "--ff-only", branch], proj)
    sh(["git", "branch", "-q", "-d", branch], proj)


def _record(proj) -> str:
    [f] = (proj / "docs/decisions").glob("*-scaffold-migration-record.md")
    return f.read_text()


def test_a_project_adopted_at_v020_gains_a_baseline_and_a_record(clone, tmp_path):
    c, old020, _ = clone
    fx = tmp_path / "team"
    for rel, text in {
        "README.md": "# team\n",
        "Makefile": "build:\n\t@echo build\n",
        "scripts/legacy.py": BARE,
    }.items():
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        (fx / rel).write_text(text)
    sh(["git", "init", "-q", "-b", "main"], fx)
    _commit_all(fx, "team repo")
    af = tmp_path / "a.json"
    af.write_text(
        json.dumps({"project_name": "team", "packs": [], "audience": "personal"})
    )
    sh(
        [
            *_scaffold(old020),
            "adopt",
            "--answers",
            af,
            "--dest",
            fx,
            "--ref",
            "v0.2.0",
            "--src",
            c,
        ],
        tmp_path,
    )
    _commit_all(fx, "adopt at v0.2.0")
    _merge_into(fx, "main")
    assert not (fx / ".scaffold").exists()  # the gap that this release closes
    rubric = (fx / RUBRIC).read_bytes()  # carry 3: a pristine copy of the seed
    r = sh(
        [*_scaffold(REPO), "update", "--dest", fx, "--base-branch", "main"],
        tmp_path,
        ok=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (
        (fx / RUBRIC).read_bytes() == rubric
    )  # carry 3: the seed is skipped on update, so the pristine v0.2.0 copy stays byte-equal
    guard = load_module(fx / "scripts/scaffold/guard.py", "guard_v021_adopted")
    assert sum(guard.read_baseline(fx).values()) == 1  # the team's bare suppression
    record = _record(fx)
    assert (
        "Base branch: `main`" in record
        and "taken by this update" in record
        and "Open." in record
    )
    assert "base_branch: main\n" in (fx / ".copier-answers.scaffold.yml").read_text()
    # carry 1 (ruling C3): the update works on its own branch; until it is committed there, HEAD is the base
    assert sh(["git", "branch", "--show-current"], fx).stdout.startswith(
        "scaffold-update-"
    )
    sh(["git", "add", "-A"], fx)
    assert (
        "ratchet: base and HEAD are the same commit"
        in sh(["make", "scaffold-guard"], fx).stdout
    )  # case 3
    _commit_all(fx, "scaffold update to v0.2.1")
    assert (
        "is added by this change" in sh(["make", "scaffold-ci"], fx).stdout
    )  # ratchet case 4 on the update


def test_the_trial_path_keeps_its_leftovers_in_the_record(clone, tmp_path):
    """v0.1.3 → v0.2.0 lists legacy targets; v0.2.0 → v0.2.1 writes them into the record (R10)."""
    c, old020, old013 = clone
    af = tmp_path / "p.json"
    af.write_text(
        json.dumps(
            {
                "project_name": "trial demo",
                "packs": ["python"],
                "audience": "personal",
                "claude_commits": "ask",
                "python_version": "3.12",
                "observability": "none",
            }
        )
    )
    proj = tmp_path / "trial-demo"
    sh(
        [
            *_scaffold(old013),
            "new",
            "--answers",
            af,
            "--dest",
            proj,
            "--ref",
            "v0.1.3",
            "--src",
            c,
        ],
        tmp_path,
    )
    base = sh(["git", "branch", "--show-current"], proj).stdout.strip()
    mk = proj / "Makefile"
    mk.write_text(mk.read_text() + "\nteam-target:\n\t@echo team\n")
    _commit_all(proj, "v0.1.3 render and a team target")
    first = sh([*_scaffold(old020), "update", "--dest", proj], tmp_path, ok=False)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "v0.1.x target 'guard'" in first.stdout  # the v0.2.0 leftovers list
    rubric = (
        proj / RUBRIC
    )  # carry 3: the seed is skipped on update, so a team edit survives
    rubric.write_text(rubric.read_text() + TEAM_RUBRIC)
    edited = rubric.read_bytes()
    _commit_all(proj, "update to v0.2.0")
    _merge_into(
        proj, base
    )  # two updates within one minute would also collide on the branch name
    second = sh(
        [*_scaffold(REPO), "update", "--dest", proj, "--base-branch", base],
        tmp_path,
        ok=False,
    )
    assert second.returncode == 0, second.stdout + second.stderr
    assert "v0.1.x target 'guard'" in _record(proj)
    assert (proj / ".scaffold/guard.baseline").is_file()
    assert (
        proj / "scripts/scaffold/review-diff.sh"
    ).stat().st_mode & 0o111  # P3: executable after the .jinja rename
    assert (
        rubric.read_bytes() == edited
    )  # the team's bytes, whole: neither lost nor rewritten around the edit
