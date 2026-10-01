"""Spec §5.1 proof. A v0.1.3 render updated to this checkout equals a fresh `adopt --new` of the same answers
(owned files: bytes; managed files: block contents; seeds: the pre-update HEAD), with the spec's exclusions
(framework files, the local overlay). An edited project loses nothing silently: every edit survives or shows
as a conflict the scan reports."""

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml
from helpers import REPO, load_module, ownership, rendered_files, spec_for
from support import commit_working_tree, sh

pytestmark = pytest.mark.e2e
VERSION = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
MIGRATIONS = yaml.safe_load((REPO / "template/migrations.yml").read_text())
# every path the v0.2.0 migration moves, deletes or folds away: none may survive the update
GONE = sorted(
    {e["path"] for e in MIGRATIONS if e["action"] in {"move", "delete", "fold"}}
)
ANSWERS = {
    "project_name": "mig demo",
    "packs": ["python"],
    "audience": "personal",
    "claude_commits": "ask",
    "python_version": "3.12",
    "observability": "logfire",
}
SCAFFOLD = ["uv", "run", "--script", str(REPO / "scripts/scaffold.py")]
BEFORE_UPDATING = "<" * 7 + " before updating"
OLD_RUFF = "0.15.13"  # below the pin: the v0.2.0 bump_tools migration has work to do
# clone-local pin: a ruff version published on PyPI, above OLD_RUFF, and different from both v0.1.3's pin and the
# current pin (both read below, never hardcoded). It proves that the bump renders the NEW template's pins. A
# constant, not derived: only PyPI knows which versions exist. The fixture asserts each condition by name.
CLONE_RUFF = "0.16.8"
RUFF_PIN = re.compile(
    r'^(ruff_version: \{type: str, default: ")([^"]+)(", when: false\})$', re.MULTILINE
)
# scaffold.py update's leftovers report; Task 17 may reword it (one constant to change)
LEFTOVERS_HEADER = "review these v0.1.x leftovers by hand; nothing was lost:"


def _vtuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.split("."))


@pytest.fixture(scope="module")
def clone(tmp_path_factory):
    base = tmp_path_factory.mktemp("tmpl")
    # `update` treats .copier-answers.yml as a v0.1.x project only when _src_path ends in project-scaffold
    c = base / "project-scaffold"
    sh(["git", "clone", "-q", str(REPO), str(c)], base)
    old = base / "v013"
    sh(["git", "worktree", "add", "-q", "--detach", str(old), "v0.1.3"], c)
    commit_working_tree(c)
    pins = c / "template/pins.yml"
    text = pins.read_text()
    current = RUFF_PIN.search(text)
    assert current, "ruff_version line not found in template/pins.yml"
    v013 = RUFF_PIN.search(sh(["git", "show", "v0.1.3:template/pins.yml"], c).stdout)
    assert v013, "ruff_version line not found in v0.1.3:template/pins.yml"
    assert CLONE_RUFF != v013[2], (
        f"CLONE_RUFF {CLONE_RUFF} equals v0.1.3's pin; update CLONE_RUFF"
    )
    assert CLONE_RUFF != current[2], (
        f"CLONE_RUFF {CLONE_RUFF} equals the current ruff pin; set CLONE_RUFF in this file to another published version"
    )
    assert _vtuple(CLONE_RUFF) > _vtuple(OLD_RUFF), (
        f"CLONE_RUFF must be above OLD_RUFF {OLD_RUFF}"
    )
    pins.write_text(RUFF_PIN.sub(rf"\g<1>{CLONE_RUFF}\g<3>", text, count=1))
    sh(["git", "commit", "-qam", "clone-local ruff pin"], c)
    sh(["git", "tag", "-f", f"v{VERSION}"], c)
    return c, old


def _v013_project(base, clone, old, dirname):
    af = base / f"{dirname}.json"
    af.write_text(json.dumps(ANSWERS))
    proj = base / dirname
    sh(
        [
            "uv",
            "run",
            "--script",
            str(old / "scripts/scaffold.py"),
            "new",
            "--answers",
            af,
            "--dest",
            proj,
            "--ref",
            "v0.1.3",
            "--src",
            clone,
        ],
        base,
    )
    rules = (
        proj / "docs/rules.project.md"
    )  # project life: a team rule in the seed, a decision record
    rules.write_text(
        rules.read_text().replace(
            "## Rules\n",
            "## Rules\n- **Every export is idempotent.** Re-runs happen. Enforced by: review.\n",
            1,
        )
    )
    (proj / "docs/decisions/0002-team-choice.md").write_text("# 0002 — team choice\n")
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "v0.1.3 render + project life"], proj)
    return proj


def _git_dir(proj) -> Path:
    return Path(sh(["git", "rev-parse", "--absolute-git-dir"], proj).stdout.strip())


def _pin(root, key) -> str:
    return yaml.safe_load((root / "template/pins.yml").read_text())[key]["default"]


def _branch(proj) -> str:
    return sh(["git", "branch", "--show-current"], proj).stdout.strip()


def _locked(proj, name) -> str:
    return next(
        p["version"]
        for p in tomllib.loads((proj / "uv.lock").read_text())["package"]
        if p["name"] == name
    )


def test_update_of_a_pristine_v013_project_equals_a_fresh_adopt(clone, tmp_path):
    c, old = clone
    proj = _v013_project(tmp_path, c, old, "pristine")
    # ledger (Task 10): the tool-pin bump must run for real, so the project's ruff sits below the pin
    sh(["uv", "add", "--dev", f"ruff=={OLD_RUFF}"], proj)
    sh(["git", "commit", "-qam", "an older ruff"], proj)
    assert _locked(proj, "ruff") == OLD_RUFF
    old_ty = _locked(proj, "ty")
    before = sh(["git", "rev-parse", "HEAD"], proj).stdout.strip()
    out = sh(
        [*SCAFFOLD, "update", "--dest", proj, "--base-branch", _branch(proj)], tmp_path
    )
    assert "created branch scaffold-update-" in out.stdout
    assert sh(["git", "log", "-1", "--format=%s"], proj).stdout.startswith(
        "chore(scaffold): rename .copier-answers.yml"
    )

    # the after-stage bump: this checkout's pins, run once in the real project (a replay copy has no uv.lock)
    said = out.stdout + out.stderr
    ruff_pin, ty_pin = _pin(c, "ruff_version"), _pin(c, "ty_version")
    assert ruff_pin != _pin(
        old, "ruff_version"
    )  # else old and new pins are indistinguishable
    ty_bumps = _vtuple(old_ty) < _vtuple(ty_pin)
    bumps = ([f"ty=={ty_pin}"] if ty_bumps else []) + [f"ruff=={ruff_pin}"]
    assert said.count("bump_tools: uv add --dev") == 1, said
    assert f"bump_tools: uv add --dev {' '.join(bumps)}\n" in said, said
    if not ty_bumps:
        assert (
            f"bump_tools: ty: locked {old_ty} >= pin {ty_pin}, not downgraded" in said
        ), said
    assert "not in uv.lock, not added" not in said, said
    assert _locked(proj, "ruff") == ruff_pin
    assert _vtuple(_locked(proj, "ty")) == max(_vtuple(old_ty), _vtuple(ty_pin))
    sh(["uv", "lock", "--check"], proj)

    af = tmp_path / "fresh.json"
    af.write_text(json.dumps(ANSWERS))
    fresh = tmp_path / "fresh"
    sh(
        [
            *SCAFFOLD,
            "new",
            "--answers",
            af,
            "--dest",
            fresh,
            "--ref",
            f"v{VERSION}",
            "--src",
            c,
        ],
        tmp_path,
    )

    owned = spec_for(ownership()["owned"])
    compared = [rel for rel in rendered_files(fresh) if owned.match_file(rel)]
    assert len(compared) > 15  # presence sibling
    for rel in compared:
        assert (proj / rel).read_bytes() == (fresh / rel).read_bytes(), rel
    sb = load_module(fresh / "scripts/scaffold/sync_blocks.py", "sb_migrate_e2e")
    blocks = 0
    for t in sb.TARGETS:
        if (fresh / t.path).exists():
            got = sb.block_bodies((proj / t.path).read_text(), t.style, t.path)
            assert got == sb.block_bodies(
                (fresh / t.path).read_text(), t.style, t.path
            ), t.path
            blocks += 1
    assert blocks == 6
    assert json.loads((proj / ".claude/settings.json").read_text()) == json.loads(
        (fresh / ".claude/settings.json").read_text()
    )
    for new_rel, old_rel in [
        ("docs/scaffold/rules.project.md", "docs/rules.project.md"),
        ("docs/decisions/0002-team-choice.md", "docs/decisions/0002-team-choice.md"),
        ("README.md", "README.md"),
    ]:
        assert (proj / new_rel).read_text() == sh(
            ["git", "show", f"{before}:{old_rel}"], proj
        ).stdout, new_rel
    assert len(GONE) > 10  # presence sibling
    for gone in GONE:
        assert not (proj / gone).exists(), gone
    guard = load_module(proj / "scripts/scaffold/guard.py", "guard_migrate_e2e")
    assert (
        guard.read_baseline(proj) is not None
    )  # spec §5.1: exists and parses; content not compared
    assert (
        len(list((proj / "docs/decisions").glob("*-scaffold-migration-record.md"))) == 1
    )
    assert (
        len(list((fresh / "docs/decisions").glob("*-adopt-project-scaffold.md"))) == 1
    )  # the fresh adopt's record
    assert not (_git_dir(proj) / "scaffold/legacy-targets").exists()
    sh(["git", "add", "-A"], proj)
    sh(["make", "scaffold-ci"], proj)  # the migrated project is green on its own gates


def test_update_of_an_edited_v013_project_loses_nothing_silently(clone, tmp_path):
    c, old = clone
    proj = _v013_project(tmp_path, c, old, "edited")
    appends = {
        "Makefile": "\nteam-target: ## the team's own\n\t@echo team\n",
        "CLAUDE.md": "\n- Team note: the nightly job owns the warehouse.\n",
        "project.mk": "\nmine:\n\t@echo mine\n",
    }
    for rel, text in appends.items():
        (proj / rel).write_text((proj / rel).read_text() + text)
    (proj / ".gitignore").write_text("notes/\n" + (proj / ".gitignore").read_text())
    con = proj / "docs/constitution.md"
    con.write_text(
        con.read_text().replace(
            "A test never seen red proves nothing about the code.",
            "A test never seen red proves nothing (team emphasis).",
        )
    )
    ruff = proj / "ruff.toml"  # an owned file that keeps its path: a plain 3-way merge
    ruff.write_text(
        ruff.read_text().replace("line-length = 120", "line-length = 100", 1)
    )
    skill = proj / ".claude/skills/isolated-review/SKILL.md"
    skill.write_text(
        skill.read_text().replace(
            "to be falsified against the diff.",
            "to be falsified against the diff. Team: read docs/runbook.md too.",
        )
    )
    sh(["git", "commit", "-qam", "team edits"], proj)

    r = sh(
        [*SCAFFOLD, "update", "--dest", proj, "--base-branch", _branch(proj)],
        tmp_path,
        ok=False,
    )
    assert "line-length = 100" in (proj / "ruff.toml").read_text()
    constitution = (proj / "docs/scaffold/constitution.md").read_text()
    assert "(team emphasis)" in constitution  # merged, or inside a conflict hunk
    if BEFORE_UPDATING in constitution:
        assert r.returncode == 1 and "docs/scaffold/constitution.md" in r.stdout, (
            r.stdout + r.stderr
        )
    else:
        assert r.returncode == 0, r.stdout + r.stderr
    _assert_team_edits_kept(proj)
    assert not (proj / "project.mk").exists()
    assert len(GONE) > 10  # presence sibling
    for gone in GONE:
        assert not (proj / gone).exists(), gone
    legacy = (_git_dir(proj) / "scaffold/legacy-targets").read_text()
    assert "v0.1.x target 'guard'" in legacy and "CLAUDE.md:" in legacy
    # the leftovers are reported whatever the exit code
    assert f"{LEFTOVERS_HEADER}\n{legacy}" in r.stdout, (
        r.stdout
    )  # scaffold.py prints the header and the file
    merged = (proj / ".claude/skills/isolated-review/SKILL.md").read_text()
    assert "Team: read docs/runbook.md too." in merged  # the team's side
    assert "./scripts/scaffold/review-diff.sh" in merged  # the template's side
    record = next(
        (proj / "docs/decisions").glob("*-scaffold-migration-record.md")
    ).read_text()
    assert (
        "v0.1.x target 'guard'" in record
    )  # this run's v0.2.0 leftovers reach the v0.2.1 record (R10)
    # a later sync (every update's task, or a manual run) keeps the team's content
    sh(["uv", "run", "--script", "scripts/scaffold/sync_blocks.py"], proj)
    _assert_team_edits_kept(proj)


def _assert_team_edits_kept(proj):
    make = (proj / "Makefile").read_text()
    assert (
        "team-target:" in make and "mine:" in make and "# >>> scaffold:core >>>" in make
    )
    assert make.index("mine:") < make.index("# >>> scaffold:core >>>")
    claude = (proj / "CLAUDE.md").read_text()
    assert "Team note" in claude and "<!-- >>> scaffold:core >>> -->" in claude
    gitignore = (proj / ".gitignore").read_text()
    assert gitignore.startswith("notes/\n") and "# >>> scaffold:core >>>" in gitignore
    assert "# >>> scaffold >>>" not in gitignore
