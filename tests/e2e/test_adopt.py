"""Spec §1.7: adopt the core into a repo shaped like the spike fixture — a team Makefile with its own `ci`,
block-style pre-commit, .gitignore, a CI workflow, docs/, CLAUDE.md and .claude/settings.json. Built here."""

import json
import re

import pytest
from helpers import MANAGED, REPO
from support import sh

pytestmark = pytest.mark.e2e
SCAFFOLD = ["uv", "run", "--script", str(REPO / "scripts/scaffold.py")]
TEAM = {
    "dbt_project.yml": "name: fixture\nversion: '1.0.0'\nprofile: fixture\nmodel-paths: [models]\n",
    "models/staging/stg_orders.sql": "select 1 as order_id\n",
    "profiles.yml": "fixture:\n  target: dev\n  outputs:\n    dev: {type: duckdb, path: ':memory:'}\n",
    "Makefile": ".DEFAULT_GOAL := build\n.PHONY: build test ci\nbuild:\n\t@echo team-build\ntest:\n\t@echo team-test\n"
    "ci: build test\n\t@echo team-ci-done\n",
    ".pre-commit-config.yaml": "repos:\n  - repo: local\n    hooks:\n      - id: team-check\n        name: team check\n"
    "        entry: 'true'\n        language: system\n        pass_filenames: false\n",
    ".gitignore": "target/\ndbt_packages/\nlogs/\n# team additions\nnotes/\n",
    ".github/workflows/ci.yml": "name: team-ci\non: [pull_request]\npermissions: {}\njobs:\n  build:\n"
    "    runs-on: ubuntu-24.04\n    permissions: {contents: read}\n    steps:\n      - run: echo team\n",
    "docs/architecture.md": "# Architecture\n",
    "README.md": "# Team repo\n",
    "CLAUDE.md": "# Team notes\n\nUse the team runbook.\n",
    ".claude/settings.json": json.dumps(
        {"permissions": {"allow": ["Bash(dbt *)"]}}, indent=2
    )
    + "\n",
}
UNTOUCHED = [
    "dbt_project.yml",
    "models/staging/stg_orders.sql",
    "profiles.yml",
    ".github/workflows/ci.yml",
    "docs/architecture.md",
    "README.md",
]
MARKER = re.compile(r"^\s*(# |<!-- )(>>>|<<<) scaffold:[a-z0-9-]+ (>>>|<<<)( -->)?\s*$")


def _fixture(base, name="fixture", drop=(), extra=None):
    fx = base / name
    for rel, text in {
        **{k: v for k, v in TEAM.items() if k not in drop},
        **(extra or {}),
    }.items():
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        (fx / rel).write_text(text)
    sh(["git", "init", "-q", "-b", "main"], fx)
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "existing team repo"], fx)
    return fx


def _adopt(base, fx, answers, *extra):
    af = base / f"{fx.name}.json"
    af.write_text(json.dumps(answers))
    return sh(
        [
            *SCAFFOLD,
            "adopt",
            "--answers",
            af,
            "--dest",
            fx,
            "--ref",
            "HEAD",
            "--src",
            REPO,
            *extra,
        ],
        base,
        ok=False,
    )


def _outside_blocks(text):
    out, inside = [], False
    for ln in text.splitlines():
        if MARKER.match(ln):
            inside = not inside
            continue
        if not inside and ln.strip():
            out.append(ln)
    return out


def test_core_only_adopt_keeps_the_team_content_and_passes_scaffold_ci(tmp_path):
    fx = _fixture(tmp_path)
    r = _adopt(
        tmp_path,
        fx,
        {
            "project_name": "spike fixture",
            "packs": [],
            "audience": "personal",
            "claude_commits": "never",
        },
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert sh(["git", "branch", "--show-current"], fx).stdout.startswith(
        "scaffold-adopt-"
    )
    for rel in UNTOUCHED:
        assert (fx / rel).read_text() == TEAM[rel], rel
    for rel in ("Makefile", ".gitignore", ".pre-commit-config.yaml", "CLAUDE.md"):
        assert _outside_blocks((fx / rel).read_text()) == [
            ln for ln in TEAM[rel].splitlines() if ln.strip()
        ], rel
    assert json.loads((fx / ".claude/settings.json").read_text()) == {
        "permissions": {"allow": ["Bash(dbt *)"], "deny": ["Bash(git commit *)"]}
    }
    assert (
        "ci: scaffold-ci" not in (fx / "Makefile").read_text()
    )  # no preamble in a team Makefile
    assert (
        "team-build" in sh(["make", "-n"], fx).stdout
    )  # the team's default goal is unchanged
    assert (
        "team-ci-done" in sh(["make", "ci"], fx).stdout
    )  # the team's ci recipe is not overridden
    assert (fx / ".github/workflows/scaffold-ci.yml").is_file() and (
        fx / ".copier-answers.scaffold.yml"
    ).is_file()
    assert not (fx / ".copier-answers.yml").exists()
    first = {m: (fx / m).read_bytes() for m in MANAGED if (fx / m).exists()}
    sh(["uv", "run", "--script", "scripts/scaffold/sync_blocks.py"], fx)
    assert {m: (fx / m).read_bytes() for m in first} == first  # idempotent
    sh(["git", "add", "-A"], fx)
    ci = sh(
        ["make", "scaffold-ci"], fx
    )  # core only: three -na stubs, the guard, the secret scan
    assert ci.stdout.count("no stack pack selected") == 3


def test_agent_layer_off_leaves_the_team_claude_md_byte_identical(tmp_path):
    fx = _fixture(tmp_path, "noagent", drop=(".claude/settings.json",))
    r = _adopt(
        tmp_path,
        fx,
        {
            "project_name": "spike fixture",
            "packs": [],
            "audience": "client",
            "agent_layer": False,
        },
        "--allow-local-src",
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (fx / "CLAUDE.md").read_text() == TEAM["CLAUDE.md"]
    assert not (fx / ".claude").exists()
    assert (
        "# >>> scaffold:core >>>" in (fx / "Makefile").read_text()
    )  # presence sibling: the adopt ran


def test_an_existing_owned_path_aborts_before_any_write(tmp_path):
    fx = _fixture(tmp_path, "collide", extra={"scaffold.mk": "# the team's own file\n"})
    r = _adopt(
        tmp_path,
        fx,
        {"project_name": "spike fixture", "packs": [], "audience": "personal"},
    )
    assert r.returncode == 2 and "scaffold.mk" in r.stderr
    assert sh(["git", "status", "--porcelain"], fx).stdout == ""
    assert sh(["git", "branch", "--show-current"], fx).stdout.strip() == "main"
    assert sh(["git", "branch", "--list", "scaffold-adopt-*"], fx).stdout == ""
