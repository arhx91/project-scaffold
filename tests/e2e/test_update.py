"""L4: `scaffold.py update` of a v0.1.0 render to this checkout: the v0.1.1 skill rename and the v0.2.0
one-shape migration both run. The target tag is made in a throwaway clone; nothing is tagged in the real repo."""

import json

import pytest
from helpers import REPO
from support import ENV, SCAFFOLD, commit_working_tree, sh

pytestmark = pytest.mark.e2e
V010_SHA = "321f19d734cf5baa27f9f3705ff17a4d2bf4041c"  # the v0.1.0 release commit


def summary(r) -> str:
    return r.stdout[r.stdout.index("\ntemplate ") :]


def test_update_from_v010_renames_skills_and_migrates_to_one_shape(tmp_path):
    version = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
    # `update` treats .copier-answers.yml as a v0.1.x project only when _src_path ends in project-scaffold
    clone = tmp_path / "project-scaffold"
    sh(["git", "clone", "-q", str(REPO), str(clone)], tmp_path)
    if not sh(["git", "tag", "-l", "v0.1.0"], clone).stdout.strip():
        sh(["git", "tag", "v0.1.0", V010_SHA], clone)
    old = tmp_path / "old-checkout"
    sh(["git", "worktree", "add", "-q", "--detach", str(old), "v0.1.0"], clone)
    answers = tmp_path / "answers.json"
    answers.write_text(
        json.dumps(
            {
                "project_name": "upd demo",
                "packs": ["python"],
                "audience": "personal",
                "python_version": "3.12",
                "observability": "none",
            }
        )
    )
    proj = tmp_path / "upd-demo"
    sh(
        [
            "uv",
            "run",
            "--script",
            str(old / "scripts/scaffold.py"),
            "new",
            "--answers",
            str(answers),
            "--dest",
            str(proj),
            "--ref",
            "v0.1.0",
            "--src",
            str(clone),
        ],
        tmp_path,
    )
    skills = proj / ".claude/skills"
    model_line = next(
        ln
        for ln in (skills / "review-personal/SKILL.md").read_text().splitlines()
        if ln.startswith("model: ")
    )
    # a team target in v0.1.x's extension point: copier deletes project.mk, the migration restores and folds it
    team = "team-target: ## a team's own target\n\techo team\n"
    with (proj / "project.mk").open("a") as f:
        f.write(team)
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "v0.1.0 render"], proj)
    branch = sh(
        ["git", "branch", "--show-current"], proj
    ).stdout.strip()  # the base branch of this project

    commit_working_tree(clone)
    sh(["git", "tag", "-f", f"v{version}"], clone)
    update = [*SCAFFOLD, "update", "--dest", str(proj), "--base-branch", branch]
    # a real project: without the fix, the `uv add` of the pin migration changes its files. The folder has to
    # exist: uv 0.14.0 refuses to start without it, and uv 0.11.8 does not
    outside, other = tmp_path / "outside-env", tmp_path / "other-project"
    other.mkdir()
    other_toml = (
        '[project]\nname = "other"\nversion = "0.1.0"\nrequires-python = ">=3.12"\n'
    )
    (other / "pyproject.toml").write_text(other_toml)
    env = ENV | {"UV_PROJECT_ENVIRONMENT": str(outside), "UV_PROJECT": str(other)}
    state = ["git", "for-each-ref", "--format=%(refname) %(objectname)"]
    before = sh(state, proj).stdout
    dry = sh([*update, "--dry-run"], tmp_path, env=env)
    assert sh(state, proj).stdout == before and not outside.exists()
    assert [p.name for p in other.iterdir()] == ["pyproject.toml"]
    assert (other / "pyproject.toml").read_text() == other_toml
    assert sh(["git", "status", "--porcelain"], proj).stdout == ""
    assert "the update makes one commit: chore(scaffold)" in dry.stdout
    assert (
        "scaffold-update-" not in dry.stdout
        and "copier@" not in summary(dry).split("tool versions")[0]
    )
    out = sh(update, tmp_path)
    assert "  ruff " in summary(
        dry
    )  # presence sibling: the update crossed v0.7.2, whose migration runs uv add
    assert summary(dry) == summary(out)
    assert "created branch scaffold-update-" in out.stdout
    assert (
        f"_commit: v{version}\n" in (proj / ".copier-answers.scaffold.yml").read_text()
    )
    assert not (proj / ".copier-answers.yml").exists()
    moved = skills / "isolated-review-personal/SKILL.md"
    assert (skills / "isolated-review/SKILL.md").is_file() and not (
        skills / "review"
    ).exists()
    assert not (skills / "review-personal").exists()
    # Task 14b: v0.1.0's own .gitignore line is no team edit, and the task sync defers on the v0.1.x tree
    said = out.stdout + out.stderr
    assert "edited v0.1.x" not in said and "review-personal/' is not in" not in said
    assert "skipped a scaffold:core entry" not in said
    assert "sync_blocks: deferred to the v0.2.0 migration" in said
    assert (
        "name: isolated-review-personal\n" in moved.read_text()
        and model_line in moved.read_text()
    )
    assert (proj / "docs/scaffold/constitution.md").is_file() and not (
        proj / "docs/constitution.md"
    ).exists()
    make = (proj / "Makefile").read_text()
    assert "# >>> scaffold:core >>>\n-include scaffold.mk" in make
    assert team in make and make.index(team) < make.index("# >>> scaffold:core >>>")
    assert not (proj / "project.mk").exists()
    sh(["git", "check-ignore", "-q", str(moved.relative_to(proj))], proj)
    assert (
        (proj / ".scaffold/guard.baseline").read_text().startswith("# guard baseline")
    )
    assert (
        len(list((proj / "docs/decisions").glob("*-scaffold-migration-record.md"))) == 1
    )
    assert (
        f"base_branch: {branch}\n"
        in (proj / ".copier-answers.scaffold.yml").read_text()
    )

    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "update"], proj)
    again = sh(
        [
            "uv",
            "run",
            "--script",
            str(REPO / "scripts/scaffold.py"),
            "update",
            "--dest",
            str(proj),
        ],
        tmp_path,
    )
    assert f"already at plugin version v{version} — nothing to update" in again.stdout
