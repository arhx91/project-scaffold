"""Spec §1.7: adopt the core into a repo shaped like the spike fixture — a team Makefile with its own `ci`,
block-style pre-commit, .gitignore, a CI workflow, docs/, CLAUDE.md and .claude/settings.json (support.TEAM)."""

import json
import re
import shutil

import pytest
from dbt_fixture import ADOPT_BASE, PINNED_DBT
from helpers import MANAGED, REPO, load_module
from support import SCAFFOLD, TEAM, _adopt, _fixture, commit_working_tree, sh

pytestmark = pytest.mark.e2e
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
        "permissions": {
            "allow": ["Bash(dbt *)"],
            "deny": [
                "Bash(git commit *)",
                "Bash(git -C * commit *)",
                "Bash(git -c * commit *)",
                "Bash(git merge *)",
                "Bash(git cherry-pick *)",
                "Bash(git revert *)",
                "Bash(git am *)",
                "Bash(git rebase *)",
            ],
        }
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
        "x = 1  # no" + "qa: E1 why: generated code until: 2099-12\n"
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


def test_adopt_with_the_dbt_pack_writes_the_framework_files_and_scaffold_ci_passes(
    tmp_path,
):
    fx = _fixture(tmp_path)  # TEAM is already a dbt repo
    r = _adopt(tmp_path, fx, {**ADOPT_BASE, **PINNED_DBT, "dbt_adapter": "duckdb"})
    assert r.returncode == 0, r.stdout + r.stderr
    assert (fx / ".dbt-bouncer-baseline.json").is_file()
    assert (
        fx / "dbt-bouncer.yml"
    ).is_file()  # TEAM has none, so adopt wrote the minimal one
    record = next(
        (fx / "docs/decisions").glob("*-adopt-project-scaffold.md")
    ).read_text()
    assert (
        f"- dbt-bouncer: {PINNED_DBT['dbt_bouncer_version']} (scaffold pin)" in record
    )
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "adopt"], fx)
    ci = sh(["make", "scaffold-ci"], fx)
    assert (
        "scaffold-dbt-test: .: dbt-bouncer passed" in ci.stdout
    )  # presence sibling: the dbt gates ran
    # Hardening 42 (b): the adopt commit touches no SQL, so the lint gate ran its smoke run over the team's SQL
    assert "no SQL changed; smoke run over" in ci.stdout, ci.stdout
    for rel in UNTOUCHED:
        assert (fx / rel).read_text() == TEAM[rel], rel


def test_adopt_refuses_dbt_pins_that_do_not_install_before_any_change(tmp_path):
    """R1 (spec §3.1 trial resolve): dbt-databricks 1.12.0 caps dbt-core below 1.11.9, so uv cannot resolve it with
    the pinned dbt-core. Adopt refuses with the resolver's text before the branch or any file exists."""
    fx = _fixture(tmp_path)
    answers = {
        **ADOPT_BASE,
        **PINNED_DBT,
        "dbt_adapter": "databricks",
        "dbt_adapter_version": "1.12.0",
    }
    r = _adopt(tmp_path, fx, answers)
    assert r.returncode == 2, r.stdout + r.stderr
    assert (
        "the dbt pins do not install: uvx --python 3.12 --from"
        f" dbt-core=={PINNED_DBT['dbt_version']} --with dbt-databricks==1.12.0"
        in r.stderr
    )
    assert (
        "dbt-core" in r.stderr.split("failed (exit", 1)[1]
    )  # the resolver's own explanation follows
    assert (
        r.stderr.count(" failed (exit ") == 1
    )  # only the adapter argv failed: bouncer and sqlfluff resolved
    assert r.stderr.rstrip().endswith(
        "Pick versions that install together, then run the command again"
    )
    assert sh(["git", "status", "--porcelain"], fx).stdout == ""
    assert sh(["git", "branch", "--format=%(refname:short)"], fx).stdout.split() == [
        "main"
    ]


def test_plain_update_refreshes_the_adopt_day_exclude(tmp_path, monkeypatch, capsys):
    """v0.6.0 Hardening 4: a version that adds an owned path refreshes the adopt-day exclude, through a real copier
    update. The team's hooks and its own text in the file stay."""
    template = tmp_path / "template"
    sh(["git", "clone", "-q", REPO, template], tmp_path)
    commit_working_tree(
        template
    )  # copier update replays the recorded commit: it must exist in the source
    fx = _fixture(tmp_path, extra={".pre-commit-config.yaml": FIELD_PC})
    answers = {**ADOPT_BASE, "packs": [], "exclude_owned": True}
    r = _adopt(tmp_path, fx, answers, src=template)
    assert r.returncode == 0, r.stdout + r.stderr
    adopt_day = (fx / ".pre-commit-config.yaml").read_text()
    assert "exclude: '^(?:" in adopt_day  # presence sibling: adopt wrote the line
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "adopt"], fx)
    # the next template version adds an owned path that no adopt-day pattern covers
    canary = template / "template/project/tests/canary/README.md"
    canary.parent.mkdir(parents=True)
    canary.write_text("# canary\n")
    sh(["git", "add", "-A"], template)
    sh(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "owned"],
        template,
    )
    sc = load_module(REPO / "scripts/scaffold.py", "scaffold")
    kept, real = tmp_path / "kept", sc.run_update

    def keep(dest, run, preview=False):
        rc = real(dest, run, preview)
        shutil.copytree(dest, kept)
        return rc

    monkeypatch.setattr(sc, "run_update", keep)
    assert sc.main(["update", "--dest", str(fx), "--ref", "HEAD", "--dry-run"]) == 0
    dry = capsys.readouterr()
    plan = "edit   .pre-commit-config.yaml: the scaffold exclude gains the owned paths of template HEAD"
    assert plan in dry.out
    r = sh([*SCAFFOLD, "update", "--dest", ".", "--ref", "HEAD"], fx, ok=False)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (fx / "tests/canary/README.md").is_file()
    differ = sh(
        ["diff", "-rq", "-x", ".git", "-x", "isolated-review-personal", kept, fx],
        tmp_path,
        ok=False,
    )
    listed = set(re.findall(r"^  ([AMD]) (.+) \(\+\d+ -\d+\)$", r.stdout, re.MULTILINE))
    status = sh(["git", "status", "--porcelain", "-uall", "-z"], fx).stdout.split("\0")
    changed = {("A" if x[:2] == "??" else x[:2].strip()[0], x[3:]) for x in status if x}
    assert listed == changed and ("A", "tests/canary/README.md") in listed
    trees = {p: (p / "scaffold.mk").is_file() for p in (kept, fx)}
    assert all(trees.values())
    assert differ.returncode == 0, differ.stdout
    assert (
        "pre-commit exclude: refreshed with the owned paths of template HEAD"
        in r.stdout
    )
    text = (fx / ".pre-commit-config.yaml").read_text()
    exclude = re.search(r"^exclude: '(.*)'$", text, re.MULTILINE)[1]
    assert re.search(exclude, "tests/canary/README.md")
    assert re.search(exclude, "scaffold.mk") and not re.search(exclude, "etl/load.py")
    # only the exclude line changed: the team's hooks and the scaffold block stay as the adopt left them
    assert text.splitlines()[1:] == adopt_day.splitlines()[1:]


def test_add_pack_to_a_core_adopt_keeps_old_sql_debt_baselined(tmp_path):
    """Review Focus 5: the .sql noqa debt moves to the dbt rule, and the add-pack commit passes the ratchet."""
    template = tmp_path / "template"
    sh(["git", "clone", "-q", REPO, template], tmp_path)
    commit_working_tree(
        template
    )  # copier update replays the recorded commit: it must exist in the source
    fx = _fixture(tmp_path, extra={"models/legacy.sql": "select 1 -- noqa\n"})
    r = _adopt(tmp_path, fx, {**ADOPT_BASE, "packs": []}, src=template)
    assert r.returncode == 0, r.stdout + r.stderr
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "core adopt"], fx)
    sh(
        ["git", "branch", "-f", "main", "HEAD"], fx
    )  # the core adopt merged: the ratchet's base has the baseline
    answers = tmp_path / "dbt.json"
    answers.write_text(
        json.dumps({k: v for k, v in PINNED_DBT.items() if k != "packs"})
    )
    r = sh(
        [
            *SCAFFOLD,
            "update",
            "--dest",
            ".",
            "--ref",
            "HEAD",
            "--add-pack",
            "dbt",
            "--answers",
            answers,
        ],
        fx,
        ok=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "add dbt pack"], fx)
    guard = sh(["make", "scaffold-guard"], fx)
    assert "re-baselined for pack dbt by this change" in guard.stdout  # ratchet case 4b
    (fx / "models/new.sql").write_text("select 2 -- noqa\n")
    r = sh(["make", "scaffold-guard"], fx, ok=False)
    assert r.returncode != 0 and "models/new.sql:1: a SQL suppression needs" in r.stdout
