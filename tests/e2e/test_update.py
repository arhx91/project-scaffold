"""L4: `scaffold.py update` of a project rendered from v0.1.0 to this checkout (the v0.1.1 skill rename).

Migrations only fire when the target is a tag newer than the project's `_commit`, so the test works
in a throwaway clone: it commits the current working tree there and tags it `v<plugin.json version>`.
Nothing is committed or tagged in the real repo.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from helpers import REPO

pytestmark = pytest.mark.e2e

V010_SHA = "321f19d734cf5baa27f9f3705ff17a4d2bf4041c"  # the v0.1.0 release commit
_ENV = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"} | {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def sh(cmd: list[str], cwd: Path) -> subprocess.CompletedProcess:
    r = subprocess.run(
        cmd, cwd=cwd, env=_ENV, capture_output=True, text=True, check=False
    )
    assert r.returncode == 0, f"{cmd}\n{r.stdout}{r.stderr}"
    return r


def _commit_working_tree(clone: Path) -> None:
    """Replace the clone's tree with the real repo's working tree (tracked + untracked, not ignored)."""
    for rel in sh(["git", "ls-files", "-z"], clone).stdout.split("\0"):
        if rel:
            (clone / rel).unlink(missing_ok=True)
    listed = sh(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"], REPO
    ).stdout.split("\0")
    copied = 0
    for rel in filter(None, listed):
        src = REPO / rel
        # tracked-but-deleted paths (the old skill dir) are listed too
        if src.is_file():
            (clone / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, clone / rel)
            copied += 1
    assert copied > 50
    sh(["git", "add", "-A"], clone)
    sh(["git", "commit", "-qm", "working tree", "--allow-empty"], clone)


def test_update_from_v010_renames_review_skills(tmp_path):
    version = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
    assert version != "0.1.0"
    clone = tmp_path / "scaffold"
    sh(["git", "clone", "-q", str(REPO), str(clone)], tmp_path)
    if not sh(["git", "tag", "-l", "v0.1.0"], clone).stdout.strip():
        sh(["git", "tag", "v0.1.0", V010_SHA], clone)
    # render with v0.1.0's own scaffold.py, so the overlay is the old `review-personal`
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
    assert (skills / "review/SKILL.md").is_file()
    assert (skills / "review-personal/SKILL.md").is_file()
    model_line = next(
        ln
        for ln in (skills / "review-personal/SKILL.md").read_text().splitlines()
        if ln.startswith("model: ")
    )
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "v0.1.0 render"], proj)

    _commit_working_tree(clone)
    sh(["git", "tag", "-f", f"v{version}"], clone)
    # the way /scaffold:update-project runs it: this checkout is the installed plugin, so the
    # target is v<plugin.json version>; _src_path is the local clone, so no ls-remote pre-check
    out = sh(
        ["uv", "run", "--script", str(REPO / "scripts/scaffold.py"), "update"]
        + ["--dest", str(proj)],
        tmp_path,
    )
    assert "nothing to update" not in out.stdout
    answers_after = (proj / ".copier-answers.yml").read_text()
    assert f"_commit: v{version}\n" in answers_after

    assert (skills / "isolated-review/SKILL.md").is_file()
    assert not (skills / "review").exists()
    moved = skills / "isolated-review-personal/SKILL.md"
    assert moved.is_file(), "migration did not move the personal overlay"
    # the migration renames the frontmatter so a plain `copier update` gives a correctly named
    # skill; the body, incl. the personal model line, is kept (step 6 regenerates it anyway)
    text = moved.read_text()
    assert "name: isolated-review-personal\n" in text
    assert model_line in text
    assert not (skills / "review-personal").exists()
    sh(["git", "check-ignore", "-q", str(moved.relative_to(proj))], proj)

    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "update"], proj)
    again = sh(
        ["uv", "run", "--script", str(REPO / "scripts/scaffold.py"), "update"]
        + ["--dest", str(proj)],
        tmp_path,
    )
    assert f"already at plugin version v{version} — nothing to update" in again.stdout
