"""Hardening 38: a project adopted before v0.6.0 keeps the scaffold's `.github/PULL_REQUEST_TEMPLATE.md` after the
update, next to the team's own template. The README section "Updating to v0.6.0" gives a copier command and a hand
step to stop that. This test runs both: the command is read from the README, and the hand step follows its text."""

import json
import re
import shlex

import pytest
import yaml
from helpers import REPO
from support import _fixture, sh

pytestmark = pytest.mark.e2e
OLD, NEW = "v0.5.3", "v0.6.0"
TEAM_TEMPLATE = "docs/pull_request_template.md"
TEAM_TEXT = "## What changed\n\n- [ ] The team's own checklist\n"
SCAFFOLD_TEMPLATE = ".github/PULL_REQUEST_TEMPLATE.md"
BLOCK_SOURCE = "scripts/scaffold/blocks/PULL_REQUEST_TEMPLATE.md.blocks"
ANSWERS = ".copier-answers.scaffold.yml"
ABOUT = "docs/scaffold/about.md"


def readme_command() -> list[str]:
    """The one `uvx copier@... update` line in the README section "Updating to v0.6.0"."""
    text = (REPO / "README.md").read_text()
    heading = "### Updating to v0.6.0\n"
    assert heading in text, (
        "README: the section 'Updating to v0.6.0' is gone; this test runs its copier command"
    )
    section = text.split(heading, 1)[1].split("\n### ", 1)[0]
    lines = re.findall(r"^\s*(uvx copier@\S+ update .*)$", section, re.MULTILINE)
    assert len(lines) == 1, (
        f"README 'Updating to v0.6.0': expected one uvx copier update line, found {lines}"
    )
    return shlex.split(lines[0])


def _scaffold(checkout) -> list:
    return ["uv", "run", "--script", str(checkout / "scripts/scaffold.py")]


def _commit_all(proj, msg):
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", msg], proj)


def test_the_readme_steps_drop_the_scaffold_template_and_keep_the_team_one(
    tmp_path,
):
    cmd = readme_command()
    assert "pr_template_block=false" in cmd
    clone = tmp_path / "project-scaffold"
    sh(["git", "clone", "-q", str(REPO), str(clone)], tmp_path)
    checkouts = {tag: tmp_path / tag for tag in (OLD, NEW)}
    for tag, checkout in checkouts.items():
        assert sh(["git", "tag", "-l", tag], clone).stdout.strip() == tag, (
            f"the {tag} tag is missing (precondition: fetch the tags)"
        )
        sh(["git", "worktree", "add", "-q", "--detach", checkout, tag], clone)
    # the update targets v<plugin version>: the v0.6.0 checkout is a v0.6.0 plugin
    plugin = json.loads((checkouts[NEW] / ".claude-plugin/plugin.json").read_text())
    assert plugin["version"] == NEW.removeprefix("v")

    fx = _fixture(tmp_path, extra={TEAM_TEMPLATE: TEAM_TEXT})
    af = tmp_path / "answers.json"
    af.write_text(
        json.dumps(
            {
                "project_name": "pr template demo",
                "packs": [],
                "audience": "personal",
                "claude_commits": "never",
                "base_branch": "main",
            }
        )
    )
    adopt = [*_scaffold(checkouts[OLD]), "adopt", "--answers", af, "--dest", fx]
    sh([*adopt, "--ref", OLD, "--src", clone], tmp_path)
    _commit_all(fx, f"adopt the scaffold at {OLD}")
    # precondition: v0.5.3 knows no team template, so the scaffold's template sits next to it
    assert (fx / SCAFFOLD_TEMPLATE).is_file() and (fx / BLOCK_SOURCE).is_file()

    r = sh([*_scaffold(checkouts[NEW]), "update", "--dest", fx], tmp_path, ok=False)
    assert r.returncode == 0, r.stdout + r.stderr
    recorded = yaml.safe_load((fx / ANSWERS).read_text())
    assert recorded["_commit"] == NEW
    # precondition (README): the update alone keeps the old behaviour
    assert recorded.get("pr_template_block", True) is True
    assert (fx / SCAFFOLD_TEMPLATE).is_file() and (fx / BLOCK_SOURCE).is_file()
    _commit_all(fx, f"update the scaffold to {NEW}")  # the README: on a clean tree

    sh(cmd, fx)
    # the README: no preview and no rollback, so the run must change only what it says
    changed = sh(["git", "status", "--porcelain"], fx).stdout.splitlines()
    # about.md renders the managed list, and the template leaves it with the answer
    expected = [f" M {ANSWERS}", f" M {ABOUT}", f" D {BLOCK_SOURCE}"]
    assert sorted(changed) == sorted(expected), changed
    assert SCAFFOLD_TEMPLATE not in (fx / ABOUT).read_text()
    markers = sh(["git", "grep", "-nE", "^(<{7}|>{7}) "], fx, ok=False)
    assert markers.returncode == 1 and markers.stdout == "", markers.stdout
    # the README: copier removes the block source, and the sync leaves the scaffold's template as it is
    assert not (fx / BLOCK_SOURCE).exists()
    assert (fx / SCAFFOLD_TEMPLATE).is_file()
    # the hand step: the scaffold created the file, so delete it
    (fx / SCAFFOLD_TEMPLATE).unlink()
    # the sync of a later update creates no new one
    sync = sh(["uv", "run", "--script", "scripts/scaffold/sync_blocks.py"], fx)
    assert not (fx / SCAFFOLD_TEMPLATE).exists(), sync.stdout
    assert (fx / TEAM_TEMPLATE).read_text() == TEAM_TEXT
    assert yaml.safe_load((fx / ANSWERS).read_text())["pr_template_block"] is False
