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
BARE = "x = 1  # no" + "qa\n"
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
    af.write_text(json.dumps({"base_branch": "main", **answers}))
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
    fx = _fixture(tmp_path, extra={"scripts/legacy.py": BARE})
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
    assert (
        "gitleaks: " in ci.stdout and " files" in ci.stdout
    )  # R14: the core audit counted its inputs
    assert (
        "ratchet: base and HEAD are the same commit" in ci.stdout
    )  # case 3: nothing committed yet
    baseline = (fx / ".scaffold/guard.baseline").read_text().splitlines()
    assert [ln.split("\t")[0] for ln in baseline if not ln.startswith("#")] == [
        "scripts/legacy.py"
    ]
    record = (fx / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "1 baselined suppression(s)" in record and "Base branch: `main`" in record
    # D15: the debt of adoption day passes, new debt does not
    sh(["git", "commit", "-qm", "adopt"], fx)
    (fx / "scripts/new.py").write_text(BARE)
    sh(["git", "add", "-A"], fx)
    guard = sh(["make", "scaffold-guard"], fx, ok=False)
    assert (
        guard.returncode != 0
        and "scripts/new.py:1: suppression without why:/until:" in guard.stdout
    )
    (fx / "scripts/new.py").write_text(
        "x = 1  # no" + "qa: E1 why: generated code until: 2027-01\n"
    )
    sh(["git", "add", "-A"], fx)
    assert (
        "is added by this change" in sh(["make", "scaffold-guard"], fx).stdout
    )  # ratchet case 4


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


def test_agent_layer_off_leaves_a_malformed_team_settings_file_alone(tmp_path):
    """I1 residual (R19): with the agent layer off, the copier task's sync never reads .claude/settings.json."""
    fx = _fixture(
        tmp_path, "badsettings", extra={".claude/settings.json": "{not json\n"}
    )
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
    assert (fx / ".claude/settings.json").read_text() == "{not json\n"
    assert (
        "# >>> scaffold:core >>>" in (fx / "Makefile").read_text()
    )  # presence sibling: the adopt ran


# The hooks that failed an adopt commit in the field on 2026-10-01 (v0.2.2).
FIELD_PC = """repos:
  - repo: https://github.com/pre-commit/pre-commit-hooks
    rev: v4.6.0
    hooks:
      - id: trailing-whitespace
      - id: check-yaml
      - id: end-of-file-fixer
  - repo: https://github.com/psf/black-pre-commit-mirror
    rev: 24.1.0
    hooks:
      - id: black
  - repo: https://github.com/pre-commit/mirrors-prettier
    rev: v3.1.0
    hooks:
      - id: prettier
        types_or: [json, markdown, yaml]
"""
FIELD_HOOKS = (
    "check-yaml",
    "end-of-file-fixer",
    "trailing-whitespace",
    "prettier",
    "black",
)
# prettier-clean versions of the TEAM files that prettier rewrites; the test judges the scaffold, not the team
PRETTIER_CLEAN_TEAM = {
    "dbt_project.yml": TEAM["dbt_project.yml"].replace("'1.0.0'", '"1.0.0"'),
    "profiles.yml": TEAM["profiles.yml"].replace(
        "{type: duckdb, path: ':memory:'}", '{ type: duckdb, path: ":memory:" }'
    ),
    ".github/workflows/ci.yml": TEAM[".github/workflows/ci.yml"].replace(
        "{contents: read}", "{ contents: read }"
    ),
}


def test_adopt_commit_passes_team_formatters(tmp_path):
    """v0.2.2: with exclude_owned, the adopt commit passes the team's own formatter hooks unchanged."""
    fx = _fixture(
        tmp_path,
        "formatters",
        extra={
            **PRETTIER_CLEAN_TEAM,
            ".pre-commit-config.yaml": FIELD_PC,
            "etl/load.py": "x = 1\n",  # black needs one team file to see
        },
    )
    r = _adopt(
        tmp_path,
        fx,
        {
            "project_name": "spike fixture",
            "packs": [],
            "audience": "personal",
            "exclude_owned": True,
        },
    )
    assert r.returncode == 0, r.stdout + r.stderr
    pc = (fx / ".pre-commit-config.yaml").read_text()
    assert "exclude:" in pc and "scaffold\\.mk$" in pc
    assert (
        "ruff\\.toml" not in pc
    )  # S17: core only, a team ruff.toml stays visible to its hooks
    sh(["git", "add", "-A"], fx)
    for hook in FIELD_HOOKS:
        r = sh(
            ["uv", "run", "--project", REPO, "pre-commit", "run", hook, "--all-files"],
            fx,
            ok=False,
        )
        assert r.returncode == 0, (hook, r.stdout[-3000:], r.stderr[-2000:])
        # "Skipped" means the hook saw no files, which proves nothing
        assert re.search(r"\.Passed$", r.stdout, re.MULTILINE), (hook, r.stdout)
    # no hook rewrote a staged file
    assert sh(["git", "diff", "--quiet"], fx, ok=False).returncode == 0
