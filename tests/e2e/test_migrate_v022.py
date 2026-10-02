"""v0.2.2: the block sources moved to `<name>.blocks`. In the field a team's end-of-file-fixer had already edited an
old source; the update must still remove every old-name source, leave no conflict, and keep the new ones."""

import json

import pytest
from helpers import REPO, load_module
from support import commit_working_tree, sh

pytestmark = pytest.mark.e2e
VERSION = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
OLD_SOURCES = (
    "Makefile",
    "gitignore",
    "pre-commit.yaml",
    "dependabot.yml",
    "PULL_REQUEST_TEMPLATE.md",
    "CLAUDE.md",
)


@pytest.fixture(scope="module")
def clone(tmp_path_factory):
    base = tmp_path_factory.mktemp("tmpl")
    c = base / "project-scaffold"
    sh(["git", "clone", "-q", str(REPO), str(c)], base)
    assert sh(["git", "tag", "-l", "v0.2.1"], c).stdout.strip() == "v0.2.1", (
        "the v0.2.1 tag is missing (precondition)"
    )
    old021 = base / "v021"
    sh(["git", "worktree", "add", "-q", "--detach", str(old021), "v0.2.1"], c)
    commit_working_tree(c)
    sh(["git", "tag", "-f", f"v{VERSION}"], c)
    return c, old021


def _scaffold(checkout) -> list:
    return ["uv", "run", "--script", str(checkout / "scripts/scaffold.py")]


def _commit_all(proj, msg):
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", msg], proj)


def test_an_edited_old_block_source_is_removed_without_a_conflict(clone, tmp_path):
    c, old021 = clone
    af = tmp_path / "p.json"
    af.write_text(
        json.dumps(
            {
                "project_name": "blocks demo",
                "packs": ["python"],
                "audience": "personal",
                "claude_commits": "ask",
                "python_version": "3.12",
                "observability": "none",
            }
        )
    )
    proj = tmp_path / "blocks-demo"
    sh(
        [
            *_scaffold(old021),
            "new",
            "--answers",
            af,
            "--dest",
            proj,
            "--ref",
            "v0.2.1",
            "--src",
            c,
        ],
        tmp_path,
    )
    base = sh(["git", "branch", "--show-current"], proj).stdout.strip()
    blocks = proj / "scripts/scaffold/blocks"
    # precondition: the v0.2.1 names, and the ending the team's hook fixed
    assert sorted(p.name for p in blocks.iterdir()) == sorted(OLD_SOURCES)
    old = blocks / "gitignore"
    assert old.read_text().endswith("\n\n")
    old.write_text(old.read_text().rstrip("\n") + "\n")
    _commit_all(proj, "team hook fixed the file ending")
    r = sh(
        [*_scaffold(REPO), "update", "--dest", proj, "--base-branch", base],
        tmp_path,
        ok=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert not old.exists()
    names = sorted(p.name for p in blocks.iterdir())
    assert names == sorted(f"{n}.blocks" for n in OLD_SOURCES), names
    sc = load_module(REPO / "scripts/scaffold.py", "scaffold_v022")
    assert sc.conflict_scan(proj) == []
    assert not [str(p) for p in proj.rglob("*.rej")]
