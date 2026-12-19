import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import jinja2
import pytest
import yaml
from copier import run_copy
from helpers import (
    ALLOWLIST,
    BASE_ANSWERS,
    BILLED_ANSWERS,
    DBT_ANSWERS,
    DBT_TOKENS,
    FABRIC_BILLED_ANSWERS,
    MANAGED,
    MANAGED_PRETTIER,
    PERSONAL_MARKERS,
    PLATFORM_ANSWERS,
    PRETTIER,
    REPO,
    load_module,
    ownership,
    pack_question_specs,
    remote_src_prefixes,
    render,
    rendered_files,
    spec_for,
    sync_blocks,
)

TARGET = re.compile(r"^([A-Za-z0-9_.-]+):(?!=)", re.MULTILINE)
SCAFFOLD_CI_PREREQS = [
    "scaffold-lint",
    "scaffold-typecheck",
    "scaffold-test",
    "scaffold-guard",
    "scaffold-audit",
]
ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*[:+?]?=", re.MULTILINE)


@pytest.fixture
def proj(tmp_path):
    return render(tmp_path / "p", sync=True)


def test_no_duplicate_make_targets(proj):
    text = (proj / "Makefile").read_text()
    for mk in proj.glob("*.mk"):
        text += "\n" + mk.read_text()
    names = [m for m in TARGET.findall(text) if m != ".PHONY"]
    assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)


def test_makefile_recipes_use_tabs(proj):
    for mk in [proj / "Makefile", *proj.glob("*.mk")]:
        for line in mk.read_text().splitlines():
            assert not line.startswith("    ") or line.strip().startswith("#"), (
                mk.name,
                line,
            )


@pytest.fixture(scope="module")
def core_proj(tmp_path_factory):
    return render(tmp_path_factory.mktemp("core") / "p", sync=True, packs=[])


@pytest.fixture(scope="module")
def dbt_proj(tmp_path_factory):
    return render(tmp_path_factory.mktemp("dbt") / "p", sync=True, **DBT_ANSWERS)


@pytest.fixture(scope="module")
def billed_proj(tmp_path_factory):
    return render(tmp_path_factory.mktemp("billed") / "p", sync=True, **BILLED_ANSWERS)


@pytest.fixture(scope="module")
def fabric_billed_proj(tmp_path_factory):
    return render(
        tmp_path_factory.mktemp("fabric_billed") / "p",
        sync=True,
        **FABRIC_BILLED_ANSWERS,
    )


@pytest.fixture(scope="module")
def platform_proj(tmp_path_factory):
    return render(
        tmp_path_factory.mktemp("platform") / "p", sync=True, **PLATFORM_ANSWERS
    )


BILLED_WORKFLOWS = ["scaffold-dbt-warehouse.yml", "scaffold-dbt-sweep.yml"]


@pytest.mark.parametrize(
    "which", ["proj", "core_proj", "dbt_proj", "billed_proj", "platform_proj"]
)
def test_yaml_files_parse_and_lint(which, request):
    project = request.getfixturevalue(which)
    files = [
        project / ".pre-commit-config.yaml",
        project / ".github/workflows/scaffold-ci.yml",
        project / ".github/dependabot.yml",
    ]
    deps = project / ".github/workflows/scaffold-dbt-deps.yml"
    assert deps.is_file() == (
        which in ("dbt_proj", "billed_proj", "platform_proj")
    )  # H4: yamllint sees the deps workflow too
    files += [deps] if deps.is_file() else []
    billed = [project / ".github/workflows" / w for w in BILLED_WORKFLOWS]
    assert [f.is_file() for f in billed] == [which == "billed_proj"] * 2
    files += [f for f in billed if f.is_file()]
    jobs = project / ".github/workflows/scaffold-dbt-jobs.yml"
    assert jobs.is_file() == (which == "platform_proj")
    files += [jobs] if jobs.is_file() else []
    for f in files:
        yaml.safe_load(f.read_text())
    subprocess.run(
        ["uv", "run", "yamllint", "-d", "relaxed", *map(str, files)], check=True
    )
    subprocess.run(
        ["uv", "run", "pre-commit", "validate-config", str(files[0])], check=True
    )


@pytest.mark.parametrize(
    ("which", "workflow"),
    [
        ("proj", "scaffold-ci.yml"),
        ("core_proj", "scaffold-ci.yml"),
        ("dbt_proj", "scaffold-ci.yml"),
        ("dbt_proj", "scaffold-dbt-deps.yml"),
        ("billed_proj", "scaffold-dbt-warehouse.yml"),
        ("billed_proj", "scaffold-dbt-sweep.yml"),
        ("fabric_billed_proj", "scaffold-dbt-warehouse.yml"),
        ("fabric_billed_proj", "scaffold-dbt-sweep.yml"),
        ("platform_proj", "scaffold-dbt-jobs.yml"),
    ],
)
def test_workflow_linters(which, workflow, request):
    project = request.getfixturevalue(which)
    wf = str(project / ".github/workflows" / workflow)
    subprocess.run(["uv", "run", "actionlint", wf], check=True)
    subprocess.run(
        [
            "uv",
            "run",
            "zizmor",
            "--offline",
            "--persona",
            "auditor",
            "--min-severity",
            "low",
            wf,
        ],
        check=True,
    )


# C10: scaffold-dbt-deps.yml is the one named exception to `contents: read` for writing; it pushes a branch, opens
# a PR, and keeps one issue for the releases that packages.yml blocks (decision 0007). The billed-tier jobs add
# id-token: write for keyless login (decision 0008), and the sweep reads pull requests.
# The plan job of the platform writes one pull request comment (v0.4.2).
WORKFLOW_PERMISSIONS = {
    "scaffold-ci.yml": {"scaffold-ci": {"contents": "read"}},
    "scaffold-dbt-deps.yml": {
        "scaffold-dbt-deps": {
            "contents": "write",
            "pull-requests": "write",
            "issues": "write",
        }
    },
    "scaffold-dbt-warehouse.yml": {
        "build": {"contents": "read", "id-token": "write"},
        "cleanup": {"contents": "read", "id-token": "write"},
        "fork": {},
    },
    "scaffold-dbt-sweep.yml": {
        "sweep": {"contents": "read", "id-token": "write", "pull-requests": "read"}
    },
    "scaffold-dbt-jobs.yml": {
        "plan": {"contents": "read", "pull-requests": "write"},
        "sync": {"contents": "read"},
        "fork": {},
    },
}


@pytest.mark.parametrize(
    "which", ["proj", "core_proj", "dbt_proj", "billed_proj", "platform_proj"]
)
def test_every_workflow_grants_only_its_named_permissions(which, request):
    workflows = sorted(
        (request.getfixturevalue(which) / ".github/workflows").glob("*.yml")
    )
    assert workflows  # zero-input rule
    for wf in workflows:
        data = yaml.safe_load(wf.read_text())
        # the top level grants nothing, so each job's own block is what it gets
        assert data["permissions"] == {}, wf.name
        assert set(data["jobs"]) == set(WORKFLOW_PERMISSIONS[wf.name]), wf.name
        for name, job in data["jobs"].items():
            assert job["permissions"] == WORKFLOW_PERMISSIONS[wf.name][name], (
                wf.name,
                name,
            )


def test_a_dbt_render_has_the_deps_workflow_and_a_python_render_has_not(dbt_proj, proj):
    assert (dbt_proj / ".github/workflows/scaffold-dbt-deps.yml").is_file()
    assert not (proj / ".github/workflows/scaffold-dbt-deps.yml").exists()


def test_the_warehouse_workflow_builds_same_repo_pull_requests_and_cleans_up_on_close(
    billed_proj,
):
    wf = yaml.safe_load(
        (billed_proj / ".github/workflows/scaffold-dbt-warehouse.yml").read_text()
    )
    # YAML 1.1: on -> True
    assert wf[True]["pull_request"]["types"] == [
        "opened",
        "synchronize",
        "reopened",
        "closed",
    ]
    assert wf["concurrency"]["cancel-in-progress"] is True
    same_repo = "github.event.pull_request.head.repo.full_name == github.repository"
    # R15: a Dependabot pull request gets read-only permissions, so no keyless login
    no_bot = "github.event.pull_request.user.login != 'dependabot[bot]'"
    build, cleanup, fork = (wf["jobs"][k] for k in ("build", "cleanup", "fork"))
    assert "github.event.action != 'closed'" in build["if"]
    assert "github.event.action == 'closed'" in cleanup["if"]
    for job in (build, cleanup):
        assert same_repo in job["if"] and no_bot in job["if"], job["if"]
    assert fork["if"] == (
        "github.event.pull_request.head.repo.full_name != github.repository"
        " || github.event.pull_request.user.login == 'dependabot[bot]'"
    )
    assert fork["steps"][-1]["run"] == (
        'echo "scaffold-dbt-warehouse: skipped, because a pull request from a fork'
        ' or from Dependabot gets no warehouse credentials"'
    )
    runs = [s.get("run", "") for s in build["steps"]]
    assert runs[-1] == "make scaffold-dbt-warehouse"
    assert build["steps"][-1]["env"] == {
        "SCAFFOLD_PR": "${{ github.event.pull_request.number }}",
        "SCAFFOLD_WIF_PROVIDER": "${{ vars.SCAFFOLD_WIF_PROVIDER }}",
    }
    checkout = build["steps"][0]
    assert checkout["with"]["fetch-depth"] == 0
    assert checkout["with"]["persist-credentials"] is False
    sweep = yaml.safe_load(
        (billed_proj / ".github/workflows/scaffold-dbt-sweep.yml").read_text()
    )["jobs"]["sweep"]
    # a hung billed job holds a runner for six hours: the build gets an hour, the drops a quarter
    timeouts = {"build": 60, "cleanup": 15, "sweep": 15}
    for name, job in (("build", build), ("cleanup", cleanup), ("sweep", sweep)):
        assert job["timeout-minutes"] == timeouts[name], name
        auth = [
            s
            for s in job["steps"]
            if s.get("uses", "").startswith("google-github-actions/auth@")
        ]
        assert len(auth) == 1, name  # every credentialed job logs in
        assert auth[0]["with"] == {
            "workload_identity_provider": "${{ vars.SCAFFOLD_WIF_PROVIDER }}"
        }, name
    uv = [
        s for s in build["steps"] if s.get("uses", "").startswith("astral-sh/setup-uv@")
    ]
    assert uv[0]["with"] == {"enable-cache": False}
    assert any(
        "make scaffold-dbt-cleanup" in s.get("run", "") for s in cleanup["steps"]
    )


def test_the_sweep_passes_the_open_pull_requests(billed_proj):
    wf = yaml.safe_load(
        (billed_proj / ".github/workflows/scaffold-dbt-sweep.yml").read_text()
    )
    run = wf["jobs"]["sweep"]["steps"][-1]["run"]
    assert "gh pr list --state open --limit 1000" in run
    assert "make scaffold-dbt-sweep" in run and "set -eu" in run
    # R14: a full list may be cut, so the sweep stops before it drops anything
    guard = 'if [ "$count" -ge 1000 ]; then'
    assert guard in run and run.index(guard) < run.index("make scaffold-dbt-sweep")


def test_a_billed_duckdb_render_has_no_google_login(tmp_path):
    p = render(
        tmp_path / "p",
        **{
            **BILLED_ANSWERS,
            "dbt_adapter": "duckdb",
            "dbt_adapter_version": "1.11.0",
            "dbt_ci_database": "wh.duckdb",
            "dbt_prod_targets": {".": {"database": "wh", "schema": "analytics"}},
        },
    )
    workflows = p / ".github/workflows"
    for w in BILLED_WORKFLOWS:
        assert "google-github-actions/auth" not in (workflows / w).read_text(), w
    # R-AC: the make line asks the gates for their DuckDB, so the warehouse script and the dbt env run one DuckDB:
    # pins.yml's duckdb_pin, or the one in uv.lock (Hardening 45)
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())["duckdb_pin"][
        "default"
    ]
    [line] = [
        ln
        for ln in (p / "scaffold.mk").read_text().splitlines()
        if ln.startswith("SCAFFOLD_DBT_WAREHOUSE :=")
    ]
    assert '--with "duckdb==$$($(SCAFFOLD_DBT) duckdb-version)"' in line
    assert "'duckdb==" not in line  # no fixed pin next to it
    dbt_yml = yaml.safe_load((p / "scripts/scaffold/dbt.yml").read_text())
    assert dbt_yml["duckdb_version"] == pin


def test_duckdb_version_subcommand_prints_the_effective_pin(tmp_path):
    """Hardening 45: the make line of the warehouse script installs the DuckDB this prints. Without uv.lock it is
    dbt.yml's pin. With a uv.lock that locks dbt-core and dbt-duckdb, it is the lock's DuckDB."""
    p = render(
        tmp_path / "p",
        **{
            **BILLED_ANSWERS,
            "dbt_adapter": "duckdb",
            "dbt_adapter_version": "1.11.0",
            "dbt_ci_database": "wh.duckdb",
            "dbt_prod_targets": {".": {"database": "wh", "schema": "analytics"}},
        },
    )
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())["duckdb_pin"][
        "default"
    ]

    def duckdb_version() -> str:
        r = subprocess.run(
            [sys.executable, "scripts/scaffold/dbt_gates.py", "duckdb-version"],
            cwd=p,
            capture_output=True,
            text=True,
            check=True,
        )
        return r.stdout

    assert duckdb_version() == f"{pin}\n"
    locked = (("dbt-core", "1.11.17"), ("dbt-duckdb", "1.10.1"), ("duckdb", "2.0.1"))
    (p / "uv.lock").write_text(
        "version = 1\n"
        + "".join(f'\n[[package]]\nname = "{n}"\nversion = "{v}"\n' for n, v in locked)
    )
    assert duckdb_version() == "2.0.1\n"


def test_a_billed_fabric_render_has_no_google_login(fabric_billed_proj):
    """v0.5.0 Task 4: Fabric logs in inside the script (workload identity), so no login step and no Google text."""
    workflows = fabric_billed_proj / ".github/workflows"
    for w in BILLED_WORKFLOWS:
        text = (workflows / w).read_text()
        assert "google-github-actions/auth" not in text, w
        assert "SCAFFOLD_WIF_PROVIDER" not in text, w
        assert "bigquery" not in text.lower() and "dataset" not in text.lower(), w
    fabric_env = {
        "SCAFFOLD_FABRIC_TENANT_ID": "${{ vars.SCAFFOLD_FABRIC_TENANT_ID }}",
        "SCAFFOLD_FABRIC_CLIENT_ID": "${{ vars.SCAFFOLD_FABRIC_CLIENT_ID }}",
    }
    wf = yaml.safe_load((workflows / "scaffold-dbt-warehouse.yml").read_text())
    sweep = yaml.safe_load((workflows / "scaffold-dbt-sweep.yml").read_text())
    jobs = {
        "build": wf["jobs"]["build"],
        "cleanup": wf["jobs"]["cleanup"],
        "sweep": sweep["jobs"]["sweep"],
    }
    for name, job in jobs.items():
        assert job["permissions"]["id-token"] == "write", name
        step = job["steps"][-1]
        assert fabric_env.items() <= step["env"].items(), name
    assert jobs["build"]["steps"][-1]["env"] == {
        "SCAFFOLD_PR": "${{ github.event.pull_request.number }}",
        **fabric_env,
    }
    [line] = [
        ln
        for ln in (fabric_billed_proj / "scaffold.mk").read_text().splitlines()
        if ln.startswith("SCAFFOLD_DBT_WAREHOUSE :=")
    ]
    # Hardening 25: the make line installs the Fabric clients of pins.yml, the one source of their versions
    pins = yaml.safe_load((REPO / "template/pins.yml").read_text())
    mssql = pins["mssql_python_pin"]["default"]
    azure = pins["azure_identity_pin"]["default"]
    assert f"--with 'mssql-python=={mssql}' --with 'azure-identity=={azure}'" in line
    assert "google-cloud-bigquery" not in line and "--with duckdb" not in line


def test_the_billed_tier_renders_only_when_it_is_on(billed_proj, dbt_proj):
    for rel in (
        ".github/workflows/scaffold-dbt-warehouse.yml",
        ".github/workflows/scaffold-dbt-sweep.yml",
        "scripts/scaffold/dbt_warehouse.py",
    ):
        assert (billed_proj / rel).is_file(), rel
        assert not (dbt_proj / rel).exists(), rel  # absence sibling
    mk = (billed_proj / "scaffold.mk").read_text()
    assert "SCAFFOLD_TEST_TARGETS += scaffold-dbt-guard" in mk
    assert "scaffold-dbt-guard" not in (dbt_proj / "scaffold.mk").read_text()
    billed_doc = (billed_proj / "docs/scaffold/testing.md").read_text()
    dbt_doc = (dbt_proj / "docs/scaffold/testing.md").read_text()
    assert "scaffold_allow_empty" in billed_doc
    assert "scaffold_allow_empty" not in dbt_doc  # absence sibling
    assert "a check that the table is not empty" in dbt_doc


def test_the_bigquery_client_comes_from_the_make_line(billed_proj):
    """v0.5.0 Task 2: the warehouse script declares no warehouse client. The make line adds the one its adapter
    needs, as it does for DuckDB."""
    [line] = [
        ln
        for ln in (billed_proj / "scaffold.mk").read_text().splitlines()
        if ln.startswith("SCAFFOLD_DBT_WAREHOUSE :=")
    ]
    assert "--with 'google-cloud-bigquery>=3,<4'" in line
    assert "--with duckdb" not in line
    script = (billed_proj / "scripts/scaffold/dbt_warehouse.py").read_text()
    header = script.split("# ///", 2)[1]
    assert "google-cloud-bigquery" not in header


@pytest.mark.parametrize(
    ("billing", "ref"),
    [("on-demand", "gate(make scaffold-dbt-guard)"), ("editions", "review")],
)
def test_the_cost_rule_follows_the_billing_model(tmp_path, billing, ref):
    p = render(
        tmp_path / "p", sync=True, **{**BILLED_ANSWERS, "bigquery_billing": billing}
    )
    rules = (p / "docs/scaffold/constitution.md").read_text()
    [cost] = [
        ln
        for ln in rules.splitlines()
        if ln.startswith("- **Every billed CI run has a cost limit.**")
    ]
    assert cost.endswith(f"Enforced by: {ref}.")


def test_the_fabric_cost_rule_names_the_timeout_and_the_guard(fabric_billed_proj):
    """v0.5.0 Task 7: on Fabric, the statement timeout is the cost limit, and the guard checks the CI profile."""
    rules = (fabric_billed_proj / "docs/scaffold/constitution.md").read_text()
    [rule] = [
        ln
        for ln in rules.splitlines()
        if ln.startswith("- **Every billed CI run has a cost limit.**")
    ]
    assert "fabric_query_timeout" in rule and "gate(make scaffold-dbt-guard)" in rule
    # Hardening 26: the timeout is a key of the dbt profile, so it stops dbt's statements, not the script's reads
    assert "`fabric_query_timeout` stops each dbt statement of the CI profile." in rule
    guard = load_module(
        fabric_billed_proj / "scripts/scaffold/guard.py", "guard_fabric_render"
    )
    assert guard.check_rules(fabric_billed_proj) == []  # the rule's gate is real


# design §2 anti-goals 1 and 3: a rendered Fabric file holds no BigQuery text, no Google login and no BigQuery claim
FABRIC_BANNED = (
    "BigQuery",
    "bigquery",
    "dataset",
    "principalSet",
    "SCAFFOLD_WIF_PROVIDER",
    "google-github-actions",
    "workload identity federation",
)
# the shared files serve every adapter, so they are out of scope (design §2)
FABRIC_SHARED = (
    "scripts/scaffold/dbt_warehouse.py",
    "scripts/scaffold/dbt_gates.py",
    "scripts/scaffold/dbt.yml",
)


def test_a_fabric_render_names_no_bigquery_term(fabric_billed_proj):
    files = [f for f in rendered_files(fabric_billed_proj) if f not in FABRIC_SHARED]
    assert len(files) > 30  # the zero-input rule: the scan saw the render
    assert "docs/scaffold/constitution.md" in files  # presence sibling
    hits = [
        f"{f}: {word}"
        for f in files
        for word in FABRIC_BANNED
        if word in (fabric_billed_proj / f).read_text(errors="ignore")
    ]
    assert hits == []


# anti-goal 1: on BigQuery the CI identity reads production and writes only the pull request datasets. On Fabric
# the CI app holds CONTROL on production, so no rendered Fabric file may say that it writes only there.
FABRIC_BANNED_CLAIMS = (
    "writes only the pull request",
    "reads production and writes only",
)


def test_a_fabric_render_makes_no_bigquery_claim(fabric_billed_proj, billed_proj):
    files = [f for f in rendered_files(fabric_billed_proj) if f not in FABRIC_SHARED]
    assert len(files) > 30  # the zero-input rule: the scan saw the render
    bigquery = (
        billed_proj / ".github/workflows/scaffold-dbt-warehouse.yml"
    ).read_text()
    assert (
        "reads production and writes only" in bigquery
    )  # presence sibling: the claim is real on BigQuery
    hits = [
        f"{f}: {claim}"
        for f in files
        for claim in FABRIC_BANNED_CLAIMS
        if claim in (fabric_billed_proj / f).read_text(errors="ignore")
    ]
    assert hits == []
    header = (
        fabric_billed_proj / ".github/workflows/scaffold-dbt-warehouse.yml"
    ).read_text()
    assert (
        "DENY" in header and "Fabric CI risk" in header
    )  # the Fabric header names both


def test_every_rule_of_a_billed_render_has_a_real_enforcement(billed_proj):
    """Codebase map §7: no unit test checked the dbt render's rules; this closes it for the billed render."""
    guard = load_module(
        billed_proj / "scripts/scaffold/guard.py", "guard_billed_render"
    )
    assert guard.check_rules(billed_proj) == []
    rules = (billed_proj / "docs/scaffold/constitution.md").read_text()
    assert rules.count("make scaffold-dbt-guard") >= 2
    assert "gate(make scaffold-dbt-warehouse)" in rules


SAME_REPO = "github.event.pull_request.head.repo.full_name == github.repository"
NO_BOT = "github.event.pull_request.user.login != 'dependabot[bot]'"


def _jobs_wf(project):
    return yaml.safe_load(
        (project / ".github/workflows/scaffold-dbt-jobs.yml").read_text()
    )


def test_the_jobs_workflow_plans_pull_requests_with_the_read_only_token(platform_proj):
    wf = _jobs_wf(platform_proj)
    assert wf[True]["pull_request"]["types"] == ["opened", "synchronize", "reopened"]
    plan = wf["jobs"]["plan"]
    assert "github.event_name == 'pull_request'" in plan["if"]
    assert SAME_REPO in plan["if"] and NO_BOT in plan["if"]
    assert (
        "environment" not in plan
    )  # D8: an environment cannot fence a pull request job
    assert plan["concurrency"]["cancel-in-progress"] is True
    steps = plan["steps"]
    assert steps[0]["with"] == {"persist-credentials": False}
    [uv] = [s for s in steps if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert uv["with"] == {"enable-cache": False}
    [step] = [s for s in steps if s.get("run") == "make scaffold-dbt-jobs-plan"]
    assert step["env"] == {
        "DBT_API_KEY": "${{ secrets.DBT_API_KEY_READONLY }}",
        "SCAFFOLD_REPORT": "${{ runner.temp }}/scaffold-dbt-jobs-plan.md",
    }
    comment = steps[-1]
    # Review Focus 2: it runs after a failed plan
    assert comment["if"] == "${{ !cancelled() }}"
    assert (
        'gh pr comment "$PR" --edit-last --create-if-none --body-file'
        ' "$RUNNER_TEMP/scaffold-dbt-jobs-plan.md"' in comment["run"]
    )
    assert plan["timeout-minutes"] == 15


def test_sync_runs_only_on_a_push_to_the_base_branch_in_its_environment(tmp_path):
    """Spec §4.8: sync on pull_request is red. D9: only a push job uses the environment."""
    p = render(tmp_path / "p", **{**PLATFORM_ANSWERS, "base_branch": "develop"})
    wf = _jobs_wf(p)
    assert wf[True]["push"] == {"branches": ["develop"]}
    sync = wf["jobs"]["sync"]
    assert sync["if"] == "github.event_name == 'push'"
    assert sync["environment"] == "scaffold-dbt-jobs"
    assert sync["concurrency"] == {
        "group": "scaffold-dbt-jobs-sync",
        "cancel-in-progress": False,
    }
    assert sync["steps"][-1]["env"] == {"DBT_API_KEY": "${{ secrets.DBT_API_KEY }}"}
    assert sync["steps"][-1]["run"] == "make scaffold-dbt-jobs-sync"
    others = [j for n, j in wf["jobs"].items() if n != "sync"]
    assert others and all("environment" not in j for j in others)


def test_a_manual_sync_renders_no_sync_job_and_no_push_trigger(tmp_path):
    p = render(tmp_path / "p", **{**PLATFORM_ANSWERS, "dbt_jobs_sync": "manual"})
    wf = _jobs_wf(p)
    assert set(wf["jobs"]) == {"plan", "fork"} and "push" not in wf[True]
    text = (p / ".github/workflows/scaffold-dbt-jobs.yml").read_text()
    assert "secrets.DBT_API_KEY }}" not in text  # no admin token in GitHub
    # by hand: the target stays
    assert "scaffold-dbt-jobs-sync:" in (p / "scaffold.mk").read_text()


def test_the_jobs_workflow_skips_forks_and_dependabot(platform_proj):
    fork = _jobs_wf(platform_proj)["jobs"]["fork"]
    assert fork["if"] == (
        "github.event_name == 'pull_request' && ("
        "github.event.pull_request.head.repo.full_name != github.repository"
        " || github.event.pull_request.user.login == 'dependabot[bot]')"
    )
    assert fork["steps"][-1]["run"] == (
        'echo "scaffold-dbt-jobs: plan skipped, because a pull request from a fork'
        ' or from Dependabot gets no dbt platform token"'
    )


def test_the_read_only_secret_is_the_only_zizmor_ignore(platform_proj):
    """F3: one named ignore, with its reason on the line before it."""
    lines = [
        (wf.name, i, ln)
        for wf in sorted((platform_proj / ".github/workflows").glob("*.yml"))
        for i, ln in enumerate(wf.read_text().splitlines())
        if "zizmor: ignore" in ln
    ]
    assert len(lines) == 1, lines
    name, i, line = lines[0]
    assert name == "scaffold-dbt-jobs.yml"
    assert line.strip().startswith(
        "DBT_API_KEY: ${{ secrets.DBT_API_KEY_READONLY }}"
    ) and line.endswith("# zizmor: ignore[secrets-outside-env]")
    text = (platform_proj / ".github/workflows/scaffold-dbt-jobs.yml").read_text()
    assert "an environment cannot fence a pull request job" in text.splitlines()[i - 1]


def test_the_platform_renders_only_with_orchestration_platform(platform_proj, dbt_proj):
    for rel in (
        ".github/workflows/scaffold-dbt-jobs.yml",
        "scripts/scaffold/dbt_jobs.py",
    ):
        assert (platform_proj / rel).is_file(), rel
        assert not (dbt_proj / rel).exists(), rel  # absence sibling
    mk = (platform_proj / "scaffold.mk").read_text()
    assert "scaffold-dbt-jobs-plan:" in mk and "scaffold-dbt-jobs-sync:" in mk
    assert "scaffold-dbt-jobs" not in (dbt_proj / "scaffold.mk").read_text()
    assert not re.search(
        r"^SCAFFOLD_[A-Z]+_TARGETS \+= scaffold-dbt-jobs", mk, re.MULTILINE
    )
    files = rendered_files(platform_proj)
    assert files  # zero-input rule
    for f in files:
        # hub.getdbt.com is the package hub, another service: only the jobs API
        # host is retired (D2)
        assert "cloud.getdbt.com" not in (platform_proj / f).read_text(
            errors="ignore"
        ), f


def test_every_rule_of_a_platform_render_has_a_real_enforcement(platform_proj):
    guard = load_module(
        platform_proj / "scripts/scaffold/guard.py", "guard_platform_render"
    )
    assert guard.check_rules(platform_proj) == []
    rules = (platform_proj / "docs/scaffold/constitution.md").read_text()
    assert "- **Jobs change only through `jobs/*.yml` and sync.**" in rules
    assert "- **Every jobs file is valid and declares at least one job.**" in rules
    self_hosted = render(platform_proj.parent / "self", **DBT_ANSWERS)
    assert (
        "Jobs change only"
        not in (self_hosted / "docs/scaffold/constitution.md").read_text()
    )  # absence sibling


def test_constitution_rules_have_enforcement(proj):
    text = (proj / "docs/scaffold/constitution.md").read_text()
    rules = text.split("## Rules", 1)[1].split("## Deliberate omissions", 1)[0]
    lines = [ln for ln in rules.splitlines() if ln.startswith("- **")]
    assert len(lines) >= 7
    assert all("Enforced by:" in ln for ln in lines)


def _rule(project: Path, title: str) -> str:
    """The one constitution rule line that starts with the bold title."""
    text = (project / "docs/scaffold/constitution.md").read_text()
    found = [ln for ln in text.splitlines() if ln.startswith(f"- **{title}**")]
    assert len(found) == 1, (title, found)
    return found[0]


def test_naming_rule_is_enforced_by_review(dbt_proj):
    """Hardening 41 (a): the test gate checks descriptions only, so the naming half is a review rule that says how a
    project makes it a gate."""
    described = _rule(dbt_proj, "Every model has a description.")
    assert described.endswith("Enforced by: gate(make scaffold-dbt-test).")
    naming = _rule(dbt_proj, "Every model follows the project's naming convention.")
    assert naming.endswith("Enforced by: review.")
    assert "`check_model_names`" in naming


def test_suppression_rule_names_the_markers_the_guard_reads(proj):
    """Hardening 41 (b): the guard reads four inline markers; config-file ignores and fmt: skip are left to review."""
    inline = _rule(proj, "Every inline suppression carries `why:` and `until:`.")
    for marker in ("`noqa`", "`type: ignore`", "`ty: ignore`", "`eslint-disable`"):
        assert marker in inline, marker
    assert inline.endswith("Enforced by: gate(make scaffold-guard).")
    other = _rule(proj, "Every other suppression carries a reason.")
    assert "`# fmt: skip`" in other and "config" in other
    assert other.endswith("Enforced by: review.")


def test_dbt_yml_header_keeps_the_template_version(dbt_proj):
    """Hardening 12: a plain copier update pulls the newest template; `--vcs-ref=:current:` changes answers only."""
    first, second = (dbt_proj / "scripts/scaffold/dbt.yml").read_text().splitlines()[:2]
    assert "copier update" in first and "--vcs-ref=:current:" in first
    assert "DuckDB pin moves only with a scaffold release" in first
    # the change mode takes only the billed-tier and platform answers (line 14 names it)
    assert "scaffold.py update --answers" not in first
    # Hardening 45: the versions above are the fallback when uv.lock locks dbt
    assert second == (
        "# When uv.lock locks dbt-core and the adapter (engine v1), the gates take dbt-core, the adapter,"
        " dbt-common, dbt-adapters, duckdb and dbt-loom from uv.lock instead. They do not read poetry.lock or"
        " requirements*.txt."
    )


def _says_one_block_per_mutation(text: str) -> None:
    assert "one block per mutation" in text
    assert "`### test: <ids>`" in text
    assert "names the tests that the one break turned red" in text
    assert "without line numbers" in text
    # Hardening 43 (d, e): both core texts give the id, diff and superseded rules in the same words
    assert (
        "Write each id exactly as the test runner prints it, escapes included, and separate ids with commas"
        " (a comma inside `[...]` belongs to the id). Each block names at least one test from a file the change"
        " touches. A fix round marks a block it made stale with `superseded: <why>`. When no other block names"
        " a test of the retired block, write a new block for that test. The evidence file is local"
        " (git ignores `.review/`), so CI prints `evidence: not checked`."
    ) in text


def test_claude_block_asks_one_block_per_mutation(proj):
    """Hardening 43 (a): the managed CLAUDE.md block and the doctrine ask for the format the guard accepts."""
    _says_one_block_per_mutation((proj / "CLAUDE.md").read_text())


def test_doctrine_asks_one_block_per_mutation(proj):
    _says_one_block_per_mutation((proj / "docs/scaffold/testing.md").read_text())


def test_review_skill_names_unpushed_commits(proj):
    """Hardening 47 (d): review-diff.sh diffs from the merge base with origin/<base>."""
    skill = (proj / ".claude/skills/isolated-review/SKILL.md").read_text()
    assert "Commits not yet on `origin/<base>` enter the review" in skill


def test_template_owned_rule_exempts_copier_update(proj):
    """copier update rewrites template-owned files; the rule must not forbid the update itself."""
    text = (proj / "docs/scaffold/constitution.md").read_text()
    rule = [ln for ln in text.splitlines() if ln.startswith("- **Owned scaffold files")]
    assert len(rule) == 1  # presence sibling: the rule rendered
    assert "copier update" in rule[0] and "Dependabot" in rule[0]


def test_commit_rule_only_with_agent_layer(tmp_path):
    client_no = render(tmp_path / "a", audience="client", agent_layer=False)
    assert (
        "Claude does not commit"
        not in (client_no / "docs/scaffold/constitution.md").read_text()
    )
    allowed = render(tmp_path / "b", claude_commits="allowed")
    assert (
        "Claude does not commit"
        not in (allowed / "docs/scaffold/constitution.md").read_text()
    )
    never = render(tmp_path / "c", claude_commits="never")
    assert (
        "Claude does not commit"
        in (never / "docs/scaffold/constitution.md").read_text()
    )


def test_scaffold_doc_names_commit(proj):
    answers = (proj / ".copier-answers.scaffold.yml").read_text()
    commit = next(
        ln.split(":", 1)[1].strip()
        for ln in answers.splitlines()
        if ln.startswith("_commit:")
    )
    assert commit in (proj / "docs/scaffold/about.md").read_text()


def test_agent_layer_off_renders_no_agent_files(tmp_path):
    p = render(tmp_path / "c", sync=True, audience="client", agent_layer=False)
    assert not (p / "CLAUDE.md").exists()
    assert not (p / ".claude").exists()


def test_agent_layer_on_renders_agent_files(tmp_path):  # presence sibling
    p = render(
        tmp_path / "c",
        sync=True,
        audience="client",
        agent_layer=True,
        claude_commits="ask",
    )
    assert (p / "CLAUDE.md").exists() and (
        p / ".claude/skills/isolated-review/SKILL.md"
    ).exists()
    assert json.loads((p / ".claude/settings.json").read_text()) == {
        "permissions": {"ask": COMMIT_SPELLINGS}
    }


# Hardening 46 (a): every usual spelling that makes a commit. A `*` in the middle of a rule matches too
# (code.claude.com/docs/en/permissions, "A `*` can go anywhere in the rule").
COMMIT_SPELLINGS = [
    "Bash(git commit *)",
    "Bash(git -C * commit *)",
    "Bash(git -c * commit *)",
    "Bash(git merge *)",
    "Bash(git cherry-pick *)",
    "Bash(git revert *)",
    "Bash(git am *)",
    "Bash(git rebase *)",
]


@pytest.mark.parametrize(
    ("commits", "expected"),
    [
        ("never", {"permissions": {"deny": COMMIT_SPELLINGS}}),
        ("ask", {"permissions": {"ask": COMMIT_SPELLINGS}}),
        ("allowed", None),
    ],
)
def test_commit_spellings_are_denied(tmp_path, commits, expected):
    p = render(tmp_path / "p", sync=True, packs=[], claude_commits=commits)
    settings = p / ".claude/settings.json"
    if expected is None:  # allowed: no entry, so sync writes no settings file
        assert (p / "scripts/scaffold/settings.lines").read_text() == ""
        assert (p / ".claude").is_dir()  # presence: the agent layer rendered
        assert not settings.exists()
    else:
        assert json.loads(settings.read_text()) == expected


def test_retired_lines_keep_the_commit_entries_of_older_releases(tmp_path):
    """Fix round 1: the sync retires what the previous render wrote (git HEAD), so settings.retired.lines holds only
    the entries of a project whose HEAD has no settings.lines: the `git commit` entry in both forms, which both
    modes still write."""
    written = set()
    for commits in ("never", "ask"):
        p = render(tmp_path / commits, packs=[], claude_commits=commits)
        lines = (p / "scripts/scaffold/settings.lines").read_text().splitlines()
        assert len(lines) == len(COMMIT_SPELLINGS), commits  # zero-input rule
        written |= set(lines)
    retired = (p / "scripts/scaffold/settings.retired.lines").read_text().splitlines()
    assert retired == [
        "permissions.deny Bash(git commit *)",
        "permissions.ask Bash(git commit *)",
    ]
    assert set(retired) <= written


def test_rendered_block_sources_sync_cleanly(tmp_path):
    p = render(tmp_path / "p")
    assert [
        m for m in MANAGED if (p / m).exists()
    ] == []  # copier renders no managed file
    assert sync_blocks(p) == []
    first = {m: (p / m).read_bytes() for m in MANAGED}
    assert (
        sync_blocks(p) == [] and {m: (p / m).read_bytes() for m in MANAGED} == first
    )  # idempotent
    make = (p / "Makefile").read_text()
    assert (
        "ci: scaffold-ci" in make
        and "# >>> scaffold:core >>>\n-include scaffold.mk\n" in make
    )
    gitignore = (p / ".gitignore").read_text()
    assert (
        "# >>> scaffold:core >>>" in gitignore
        and "# >>> scaffold:python >>>\n.venv/" in gitignore
    )
    dry = subprocess.run(
        ["make", "-n", "ci"], cwd=p, capture_output=True, text=True, check=True
    ).stdout
    assert (
        "uv run --script scripts/scaffold/guard.py" in dry
    )  # the alias reaches scaffold.mk through the block


def test_agent_layer_off_keeps_a_team_claude_md(tmp_path):
    p = render(tmp_path / "c", audience="client", agent_layer=False)
    (p / "CLAUDE.md").write_text("# Team notes\n")
    sync_blocks(p)
    assert (p / "CLAUDE.md").read_text() == "# Team notes\n"
    assert not (p / ".claude").exists()
    assert (p / "Makefile").exists()  # presence sibling: sync ran


def _dbt_row(row: dict) -> dict:
    """A dbt row; with agent_layer False it has no claude_commits, as the core rows (copier never asks it)."""
    answers = {**DBT_ANSWERS, "audience": "client", "agent_layer": True, **row}
    return answers | ({"claude_commits": "never"} if answers["agent_layer"] else {})


MATRIX = [
    *[
        {"audience": a, "agent_layer": True, "claude_commits": c, "observability": o}
        for a, c, o in itertools.product(
            ["personal", "client"],
            ["never", "ask", "allowed"],
            ["none", "logfire", "otel"],
        )
    ],
    *[
        {"audience": "client", "agent_layer": False, "observability": o}
        for o in ["none", "logfire", "otel"]
    ],
    *[
        {
            "packs": [],
            "audience": "client",
            "agent_layer": a,
            **({"claude_commits": "never"} if a else {}),
        }
        for a in (True, False)
    ],
    *[
        _dbt_row(row)
        for row in (
            {
                "dbt_adapter": "bigquery",
                "dbt_adapter_version": "1.10.2",
                "sql_formatter": "sqlfmt",
                "sql_formatter_version": "0.28.2",
            },
            {
                "dbt_projects": ["transform"],
                "dbt_adapter": "snowflake",
                "dbt_adapter_version": "1.10.0",
                "agent_layer": False,
            },
            {"dbt_projects": ["projects/core", "projects/mkt"]},
            {
                "engine": "v2-oss",
                "dbt_version": "2.0.5",
                "dbt_adapter_version": "",
                "audience": "personal",
            },
            {
                k: v
                for k, v in BILLED_ANSWERS.items()
                if k not in DBT_ANSWERS or k in ("dbt_adapter", "dbt_adapter_version")
            },
            {
                k: v
                for k, v in FABRIC_BILLED_ANSWERS.items()
                if k not in DBT_ANSWERS or k in ("dbt_adapter", "dbt_adapter_version")
            },
            {
                k: v
                for k, v in PLATFORM_ANSWERS.items()
                if k not in DBT_ANSWERS or k in ("dbt_adapter", "dbt_adapter_version")
            }
            | {"orchestration": "platform"},
        )
    ],
]


def _asked(spec: dict, recorded: dict) -> bool:
    """Copier records an answer only when its `when` is true (codebase map §0.2)."""
    when = spec.get("when", True)
    if isinstance(when, bool):
        return when
    rendered = jinja2.Environment().from_string(when).render(**recorded)
    return rendered.strip().lower() not in ("", "false", "none")


def test_matrix_size():
    assert len(MATRIX) == 30


@pytest.mark.matrix
@pytest.mark.parametrize(
    "answers", MATRIX, ids=lambda a: "-".join(str(v) for v in a.values())
)
def test_matrix_render(tmp_path, answers):
    p = render(tmp_path / "p", **answers)
    classes = {k: spec_for(v) for k, v in ownership().items()}

    def hits(rel):
        return [k for k, s in classes.items() if s.match_file(rel)]

    copier_files = rendered_files(p)
    for rel in copier_files:
        assert hits(rel) in (["owned"], ["seed"]), (
            f"{rel}: {hits(rel)}"
        )  # copier renders owned and seed only
    assert {h for rel in copier_files for h in hits(rel)} == {"owned", "seed"}
    sync_blocks(p)
    for rel in rendered_files(p):
        assert len(hits(rel)) == 1, f"{rel}: {hits(rel)}"
    assert any(
        hits(rel) == ["managed"] for rel in rendered_files(p)
    )  # presence: sync wrote managed files
    answers_text = (p / ".copier-answers.scaffold.yml").read_text()
    recorded = yaml.safe_load(answers_text)
    for pack in answers.get("packs", ["python"]):
        specs = pack_question_specs(pack)
        assert specs, f"pack {pack} has no questions"  # the check examined some
        for q, spec in specs.items():
            asked = _asked(spec, recorded)
            assert (q in recorded) == asked, (
                f"pack question {q}: recorded {q in recorded}, asked {asked}"
                " (silent !include miss?)"
            )
    adr = p / "docs/decisions/0001-logfire-sub-processor.md"
    if answers["audience"] == "client" and answers.get("observability") == "logfire":
        assert adr.exists(), "client + logfire must render the egress ADR"
        assert "sub-processor" in adr.read_text()
    else:
        assert not adr.exists(), (
            "egress ADR only for client + logfire"
        )  # absence sibling
    scaffold_doc = (p / "docs/scaffold/about.md").read_text()
    assert str(REPO) not in scaffold_doc, (
        "local template path leaked into docs/scaffold/about.md"
    )
    assert "a local checkout of project-scaffold" in scaffold_doc  # presence sibling
    assert "`.copier-answers.scaffold.yml`" in scaffold_doc
    if answers["agent_layer"]:
        assert "/scaffold:update-project" in scaffold_doc
    else:
        assert "/scaffold:" not in scaffold_doc  # tool-neutral repo: no plugin commands
        assert "uvx copier@" in scaffold_doc
    if answers["audience"] == "client":
        for rel in rendered_files(p):
            if rel == ".copier-answers.scaffold.yml":
                # tests render from the local checkout by construction; scaffold.py refuses that for real
                # client renders, so there _src_path is the public GitHub handle (spec §6, R5-I5)
                continue
            low = (p / rel).read_text(errors="ignore").lower()
            for a in ALLOWLIST:
                low = low.replace(a, "")
            assert not [m for m in PERSONAL_MARKERS if m in low], rel


def test_makefile_has_pinned_hooks_target(proj):
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())[
        "pre_commit_version"
    ]["default"]
    text = (proj / "scaffold.mk").read_text()
    assert re.search(r"^scaffold-hooks: .*## ", text, re.MULTILINE), (
        "scaffold-hooks target missing or not in make scaffold-help"
    )
    assert f"\tuvx pre-commit@{pin} install\n" in text


def test_scaffold_hooks_never_run_on_push(tmp_path):
    """Hardening 47 (c): a hook without `stages` follows the team's `default_stages`, which can name pre-push."""
    p = render(
        tmp_path / "p",
        sync=True,
        **{**DBT_ANSWERS, "packs": ["python", "dbt"]},
        dbt_lint_hook=True,
    )
    config = yaml.safe_load((p / ".pre-commit-config.yaml").read_text())
    hooks = {h["id"]: h for repo in config["repos"] for h in repo["hooks"]}
    assert set(hooks) == {  # presence: every scaffold hook of this render is checked
        "gitleaks",
        "gitleaks-tree",
        "scaffold-ruff-check",
        "scaffold-ruff-format",
        "scaffold-dbt-lint",
    }
    for hook_id, hook in hooks.items():
        assert "stages" in hook, hook_id
        assert not {"pre-push", "push"} & set(hook["stages"]), hook_id
    assert hooks["gitleaks-tree"]["stages"] == ["manual"]
    assert all(
        h["stages"] == ["pre-commit"] for i, h in hooks.items() if i != "gitleaks-tree"
    )


def _make_hooks(
    project: Path, tmp_path: Path
) -> tuple[subprocess.CompletedProcess, list[str]]:
    """`make scaffold-hooks` with a fake uvx first on PATH that records its arguments. The real uv runs the
    hook-types command."""
    bin_dir, log = tmp_path / "bin", tmp_path / "uvx.log"
    bin_dir.mkdir()
    fake = bin_dir / "uvx"
    fake.write_text('#!/bin/sh\nprintf \'%s\\n\' "$*" >> "$FAKE_UVX_LOG"\n')
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "FAKE_UVX_LOG": str(log),
    }
    r = subprocess.run(
        ["make", "scaffold-hooks"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,  # the invalid-config test expects a failure
    )
    return r, log.read_text().splitlines() if log.exists() else []


@pytest.mark.matrix
def test_scaffold_hooks_adds_hook_types_and_keeps_the_team_default(proj, tmp_path):
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())[
        "pre_commit_version"
    ]["default"]
    cfg = proj / ".pre-commit-config.yaml"
    config = yaml.safe_load(cfg.read_text())
    config["repos"].append(  # a team hook on another stage, outside the scaffold block
        {
            "repo": "local",
            "hooks": [
                {
                    "id": "team-push",
                    "name": "team",
                    "entry": "true",
                    "language": "system",
                    "stages": ["pre-push"],
                }
            ],
        }
    )
    cfg.write_text(yaml.safe_dump(config, sort_keys=False))
    r, calls = _make_hooks(proj, tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    assert calls == [
        f"pre-commit@{pin} install",  # first: the team's default_install_hook_types
        f"pre-commit@{pin} install --hook-type pre-commit",
        f"pre-commit@{pin} install --hook-type pre-push",
    ]


@pytest.mark.matrix
def test_scaffold_hooks_fails_on_an_invalid_config(proj, tmp_path):
    (proj / ".pre-commit-config.yaml").write_text("repos: [unclosed\n")
    r, calls = _make_hooks(proj, tmp_path)
    assert r.returncode != 0
    # the hook-types command failed, not make or the fake
    assert "sync_blocks:" in r.stderr
    assert calls == [calls[0]] and calls[0].endswith(" install")  # no extra type


@pytest.mark.parametrize(
    ("src", "shown"),
    [
        ("gh:arhx91/project-scaffold", "`gh:arhx91/project-scaffold`"),
        (
            "https://github.com/arhx91/project-scaffold.git",
            "`https://github.com/arhx91/project-scaffold.git`",
        ),
        (
            "git@github.com:arhx91/project-scaffold.git",
            "`git@github.com:arhx91/project-scaffold.git`",
        ),
        ("/home/someone/src/project-scaffold", "a local checkout of project-scaffold"),
        # prefix, not substring: a local path containing "git@" stays local
        (
            "/home/someone/git@work/project-scaffold",
            "a local checkout of project-scaffold",
        ),
    ],
)
def test_scaffold_doc_src_path_only_when_remote(src, shown):
    import jinja2

    tmpl = jinja2.Template(
        (REPO / "template/project/docs/scaffold/about.md.jinja").read_text()
    )
    out = tmpl.render(
        _copier_answers={"_src_path": src, "_commit": "v1.0.0"},
        packs=["python"],
        agent_layer=True,
        claude_commits="never",
        copier_version="9.19.1",
        remote_src_prefixes=remote_src_prefixes(),
    )
    assert shown in out
    assert "/home/someone" not in out


def test_scripts_ruff_format_stable_under_newer_project_python(proj):
    """PEP 723 scripts run under their own requires-python (>=3.11): a project on 3.14 must not
    make ruff rewrite them into 3.14-only syntax (PEP 758 unparenthesised except)."""
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())["ruff_version"][
        "default"
    ]
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.14"\n'
    )
    scripts = sorted(
        str(p.relative_to(proj)) for p in (proj / "scripts/scaffold").glob("*.py")
    )
    assert (
        "scripts/scaffold/guard.py" in scripts
    )  # presence sibling: the check saw guard.py
    r = subprocess.run(
        ["uvx", f"ruff@{pin}", "format", "--check", *scripts],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_rendered_ci_uses_pinned_runner(proj):
    image = yaml.safe_load((REPO / "template/pins.yml").read_text())["runner_image"][
        "default"
    ]
    assert (
        f"runs-on: {image}\n"
        in (proj / ".github/workflows/scaffold-ci.yml").read_text()
    )


def test_scaffold_mk_targets_and_variables_are_namespaced(proj):
    text = (proj / "scaffold.mk").read_text()
    targets = [t for t in TARGET.findall(text) if t != ".PHONY"]
    assert (
        "scaffold-python-lint" in targets
    )  # presence sibling: the pack fragment was included
    assert [t for t in targets if not t.startswith("scaffold-")] == []
    assert [v for v in ASSIGN.findall(text) if not v.startswith("SCAFFOLD_")] == []
    ci = next(ln for ln in text.splitlines() if ln.startswith("scaffold-ci:"))
    assert ci.split(":", 1)[1].split("##")[0].split() == SCAFFOLD_CI_PREREQS


def test_answers_file_is_namespaced(proj):
    assert (proj / ".copier-answers.scaffold.yml").is_file()
    assert not (proj / ".copier-answers.yml").exists()


def test_wording_names_scaffold_targets(proj):
    constitution = (proj / "docs/scaffold/constitution.md").read_text()
    assert (
        "gate(make scaffold-ci)" in constitution
        and "gate(make scaffold-guard)" in constitution
    )
    assert "`make ci`" not in constitution and "gate(make ci)" not in constitution
    claude = (proj / "CLAUDE.md").read_text()
    assert "`make scaffold-help`" in claude and "`make scaffold-ci`" in claude
    assert "@docs/scaffold/constitution.md" in claude
    assert (
        "`make scaffold-ci`" in (proj / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    )


def test_decisions_dir_moves_the_ledger_and_its_references(tmp_path):
    p = render(
        tmp_path / "p",
        sync=True,
        decisions_dir="docs/adr",
        audience="client",
        agent_layer=True,
        claude_commits="never",
        observability="logfire",
    )
    assert (p / "docs/adr/_template.md").is_file() and (
        p / "docs/adr/0001-logfire-sub-processor.md"
    ).is_file()
    assert not (p / "docs/decisions").exists()
    assert (
        "**Decisions go in `docs/adr/`;"
        in (p / "docs/scaffold/constitution.md").read_text()
    )
    assert "`docs/adr/` updated" in (p / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    assert "decisions_dir: docs/adr" in (p / ".copier-answers.scaffold.yml").read_text()


def test_existing_team_adr_template_survives_a_copy(tmp_path):
    dst = tmp_path / "team"
    (dst / "docs/adr").mkdir(parents=True)
    (dst / "docs/adr/_template.md").write_text("mine\n")
    render(dst, decisions_dir="docs/adr")
    assert (dst / "docs/adr/_template.md").read_text() == "mine\n"
    assert (
        dst / "docs/handovers/_template.md"
    ).is_file()  # presence sibling: the copy ran


CORE_NA = [
    "scaffold-core-lint-na",
    "scaffold-core-typecheck-na",
    "scaffold-core-test-na",
]


def test_zero_pack_render_has_the_core_na_stubs(tmp_path):
    p = render(tmp_path / "p", sync=True, packs=[])
    mk = (p / "scaffold.mk").read_text()
    for t in CORE_NA:
        assert re.search(rf"^{t}: .*## ", mk, re.MULTILINE), t
    out = subprocess.run(
        ["make", "scaffold-lint", "scaffold-typecheck", "scaffold-test"],
        cwd=p,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.count("no stack pack selected") == 3
    omissions = (
        (p / "docs/scaffold/constitution.md")
        .read_text()
        .split("## Deliberate omissions", 1)[1]
    )
    assert all(f"`{t}`" in omissions for t in CORE_NA)
    assert "packs: none (core only)" in (p / "docs/scaffold/about.md").read_text()


def test_python_render_has_no_core_na_stubs(proj):  # absence sibling
    mk = (proj / "scaffold.mk").read_text()
    assert "scaffold-python-lint" in mk  # presence: this is a python render
    assert [t for t in CORE_NA if t in mk] == []
    assert "-na`" not in (proj / "docs/scaffold/constitution.md").read_text()


def test_zero_pack_render_passes_the_guard(tmp_path):
    p = render(tmp_path / "p", sync=True, packs=[])
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    r = subprocess.run(
        ["uv", "run", "--script", "scripts/scaffold/guard.py", "--base-branch", "main"],
        cwd=p,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout


@pytest.mark.parametrize("which", ["billed_proj", "fabric_billed_proj"])
def test_a_billed_render_passes_the_free_gates_that_run_offline(
    which, request, tmp_path
):
    """Hardening 24: in v0.5.0 a bare `# noqa: BLE001` in the owned warehouse script failed `scaffold-guard` in every
    billed project, and no test ran the guard there. Run it as the project's CI does: through make, in a git
    repository with one commit. No guard baseline: the scaffold's own files carry no suppression debt. The dbt gates
    need dbt and models (network, zero-input rule): the e2e tests run them. The other v0.5.0 defect, a false safety
    claim in the Fabric warehouse workflow, is prose that no gate judges: test_a_fabric_render_makes_no_bigquery_claim
    covers it."""
    p = shutil.copytree(request.getfixturevalue(which), tmp_path / "p")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "r"]):
        subprocess.run([*git, *args], cwd=p, check=True, capture_output=True)
    tracked = subprocess.run(
        ["git", "ls-files"], cwd=p, capture_output=True, text=True, check=True
    ).stdout.splitlines()
    # the zero-input rule: the guard scans the tracked files, the warehouse script among them
    assert len(tracked) > 30 and "scripts/scaffold/dbt_warehouse.py" in tracked
    guard = subprocess.run(
        ["make", "scaffold-guard"], cwd=p, capture_output=True, text=True, check=False
    )
    assert guard.returncode == 0, guard.stdout + guard.stderr
    assert "review-only rules:" in guard.stdout  # the guard ran to its end
    # presence sibling: the guard still reads the warehouse script, so a bare suppression there fails it
    script = p / "scripts/scaffold/dbt_warehouse.py"
    clean = script.read_text()
    script.write_text(
        clean + "x = 1  # no" + "qa: BLE001\n"
    )  # split: this file passes its own guard
    bare = subprocess.run(
        ["make", "scaffold-guard"], cwd=p, capture_output=True, text=True, check=False
    )
    line = len(clean.splitlines()) + 1
    assert bare.returncode != 0
    assert (
        f"scripts/scaffold/dbt_warehouse.py:{line}: suppression without why:/until:"
        in bare.stdout
    ), bare.stdout
    script.write_text(clean)
    # every prerequisite of scaffold-ci resolves in the billed scaffold.mk, the free relation guard among them
    plan = subprocess.run(
        ["make", "-n", "scaffold-ci"],
        cwd=p,
        capture_output=True,
        text=True,
        check=False,
    )
    assert plan.returncode == 0, plan.stdout + plan.stderr
    assert "scripts/scaffold/dbt_warehouse.py guard" in plan.stdout


@pytest.mark.parametrize("base", ["release/2026", "1.0"])
def test_scaffold_ci_follows_the_base_branch(tmp_path, base):
    """Spec §2.1 and §2.2 practice 5; Review Focus 1 and 2."""
    p = render(tmp_path / "p", base_branch=base)
    wf = yaml.safe_load((p / ".github/workflows/scaffold-ci.yml").read_text())
    assert wf[True]["push"]["branches"] == [
        base
    ]  # PyYAML reads the `on` key as True; "1.0" stays a string
    steps = wf["jobs"]["scaffold-ci"]["steps"]
    checkout = next(
        s for s in steps if s.get("uses", "").startswith("actions/checkout@")
    )
    assert checkout["with"]["fetch-depth"] == 0
    ci = next(s for s in steps if s.get("run") == "make scaffold-ci")
    # a pull_request synchronize payload also has `before`: only a push may set the ratchet's base
    assert (
        ci["env"]["SCAFFOLD_GUARD_BEFORE"]
        == "${{ github.event_name == 'push' && github.event.before || '' }}"
    )


def test_the_guard_targets_pass_the_base_branch(tmp_path):
    p = render(tmp_path / "p", base_branch="develop")
    mk = (p / "scaffold.mk").read_text()
    assert (
        '\tuv run --script scripts/scaffold/guard.py --base-branch develop --before "$$SCAFFOLD_GUARD_BEFORE"\n'
        in mk
    )
    for t in ("scaffold-guard-baseline", "scaffold-guard-prune"):
        assert re.search(rf"^{t}: .*## ", mk, re.MULTILINE), t


def test_no_gitignore_block_ignores_the_guard_baseline(proj):
    """Spec §2.3 "Tracking": the baseline must be committed."""
    subprocess.run(["git", "init", "-q"], cwd=proj, check=True)

    def ignored(rel):
        return (
            subprocess.run(
                ["git", "check-ignore", "-q", "--no-index", rel], cwd=proj, check=False
            ).returncode
            == 0
        )

    assert ignored(
        ".review/evidence.md"
    )  # presence sibling: the blocks do ignore paths
    assert not ignored(".scaffold/guard.baseline")


NA_TARGET = re.compile(r"^scaffold-([a-z0-9]+)-([a-z]+)-na:", re.MULTILINE)
HAND_CORE_NA = re.compile(r"scaffold-core-[a-z]+-na")


def test_the_core_na_stubs_exist_if_and_only_if_packs_is_empty(core_proj, proj):
    """C1 (v0.2.1): the core -na stubs are present iff packs is empty, generated from template/core.yml."""
    data = yaml.safe_load((REPO / "template/core.yml").read_text())["gates_na"]
    assert set(NA_TARGET.findall((core_proj / "scaffold.mk").read_text())) == {
        ("core", g) for g in data
    }
    assert NA_TARGET.findall((proj / "scaffold.mk").read_text()) == []
    for src in (
        "template/project/scaffold.mk.jinja",
        "template/project/docs/scaffold/constitution.md.jinja",
    ):
        # generated, never hand-written (scaffold-core-audit is a real gate and stays)
        assert HAND_CORE_NA.findall((REPO / src).read_text()) == [], src


def test_a_pack_gates_na_entry_generates_its_target_and_its_omission(tmp_path):
    """Spec §2.1a with a pack: a gate under gates_na gets a generated -na target and a constitution omission."""
    src = tmp_path / "src"
    shutil.copytree(REPO / "template", src / "template")
    shutil.copy2(REPO / "copier.yml", src / "copier.yml")
    pack = src / "template/packs/python"
    meta = yaml.safe_load((pack / "pack.yml").read_text())
    meta["gates_na"] = {
        "typecheck": {
            "reason": "no types in this stack",
            "trigger": "a type checker exists",
        },
        # an acronym keeps its case: only the first letter is raised in the constitution
        "test": {"reason": "no SQL tests yet", "trigger": "a test runner exists"},
    }
    (pack / "pack.yml").write_text(yaml.safe_dump(meta))
    mk = pack / "make.mk.jinja"
    text = mk.read_text()
    for line in (
        "SCAFFOLD_TYPECHECK_TARGETS += scaffold-python-typecheck\n",
        "SCAFFOLD_TEST_TARGETS += scaffold-python-test\n",
    ):
        assert line in text, line
        text = text.replace(line, "")
    mk.write_text(text)
    dst = tmp_path / "p"
    run_copy(
        str(src),
        str(dst),
        data=BASE_ANSWERS,
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    assert (
        "SCAFFOLD_TYPECHECK_TARGETS += scaffold-python-typecheck-na"
        in (dst / "scaffold.mk").read_text()
    )
    # skip_tasks writes no Makefile (the sync task does): run scaffold.mk itself
    out = subprocess.run(
        ["make", "-s", "-f", "scaffold.mk", "scaffold-typecheck"],
        cwd=dst,
        capture_output=True,
        text=True,
        check=True,
    )
    assert (
        "typecheck not applicable — no types in this stack (trigger to revisit: a type checker exists)"
        in out.stdout
    )
    omissions = (
        (dst / "docs/scaffold/constitution.md")
        .read_text()
        .split("## Deliberate omissions", 1)[1]
    )
    assert "`scaffold-python-typecheck-na`" in omissions
    assert (
        "No types in this stack. Trigger to revisit: a type checker exists."
        in omissions
    )
    assert "No SQL tests yet. Trigger to revisit: a test runner exists." in omissions


@pytest.mark.parametrize(("which", "pack"), [("proj", "python"), ("dbt_proj", "dbt")])
def test_every_real_gate_counts_its_inputs_first(which, pack, request):
    """R14: each real gate runs inputs.py as its first recipe line; a generated -na target counts nothing."""
    mk = (request.getfixturevalue(which) / "scaffold.mk").read_text()
    listed = re.findall(
        r"^SCAFFOLD_[A-Z]+_TARGETS \+= (scaffold-[a-z0-9-]+)$", mk, re.MULTILINE
    )
    real = [t for t in ["scaffold-core-audit", *listed] if not t.endswith("-na")]
    # presence: the core audit and the pack's four gates
    assert len(real) == 5 and f"scaffold-{pack}-lint" in real
    for t in real:
        first = mk.split(f"\n{t}:", 1)[1].split("\n")[1]
        assert first.startswith("\t@uv run --script scripts/scaffold/inputs.py "), (
            t,
            first,
        )


def test_the_deps_workflow_and_the_ci_cache_follow_the_answers(tmp_path):
    """H2: the locks come from the branch the PR targets. H3: a dbt upgrade changes the package cache key."""
    p = render(tmp_path / "p", **{**DBT_ANSWERS, "base_branch": "develop"})
    deps = yaml.safe_load((p / ".github/workflows/scaffold-dbt-deps.yml").read_text())
    steps = deps["jobs"]["scaffold-dbt-deps"]["steps"]
    checkout = [s for s in steps if s.get("uses", "").startswith("actions/checkout@")]
    assert len(checkout) == 1 and checkout[0]["with"]["ref"] == "develop"
    assert any("gh pr create --base 'develop'" in s.get("run", "") for s in steps)
    # R6 (final review M3): the run force-pushes the branch, so the pull request says not to push to it
    assert any(
        "rewrites the branch scaffold/dbt-deps every week" in s.get("run", "")
        for s in steps
    )
    ci = yaml.safe_load((p / ".github/workflows/scaffold-ci.yml").read_text())
    cache = [
        s
        for s in ci["jobs"]["scaffold-ci"]["steps"]
        if s.get("uses", "").startswith("actions/cache@")
    ]
    assert len(cache) == 1
    # Hardening 45: the key holds what the deps stamp holds (engine, dbt and adapter version), and uv.lock, where
    # the gates take those versions from. The 2 marks the stamp formula of v0.8.0.
    key = cache[0]["with"]["key"]
    assert key.startswith("dbt-2-v1-1.12.5-1.11.0-${{ hashFiles(")
    assert "'uv.lock')" in key


ISSUE_TITLE = "scaffold-dbt-deps: newer dbt package releases need a packages.yml change"


def _steps(project, workflow, job):
    return yaml.safe_load((project / ".github/workflows" / workflow).read_text())[
        "jobs"
    ][job]["steps"]


def test_the_deps_workflow_runs_deps_upgrade_through_the_gate_script(dbt_proj):
    steps = _steps(dbt_proj, "scaffold-dbt-deps.yml", "scaffold-dbt-deps")
    runs = [s.get("run", "") for s in steps]
    assert any(
        r.strip()
        == "uv run --python 3.12 --script scripts/scaffold/dbt_gates.py deps-upgrade"
        ' --report "$RUNNER_TEMP/dbt-updates.md"'
        for r in runs
    )
    # the pins live in dbt.yml, read by the script
    assert not any("uvx --from" in r for r in runs)


@pytest.mark.parametrize("which", ["dbt_proj", "billed_proj", "platform_proj"])
def test_every_dbt_script_line_pins_the_python(which, request):
    """C7 (v0.4.1, R27): every dbt script runs on the Python of the dbt tools."""
    project = request.getfixturevalue(which)
    files = [
        project / "scaffold.mk",
        project / ".pre-commit-config.yaml",
        *sorted((project / ".github/workflows").glob("*.yml")),
    ]
    lines = [
        (f.name, ln)
        for f in files
        for ln in f.read_text().splitlines()
        if "scripts/scaffold/dbt_" in ln
    ]
    assert len(lines) >= 3, lines
    assert [x for x in lines if "--python 3.12" not in x[1]] == []


def test_the_deps_workflow_opens_the_pr_before_it_touches_the_issue(dbt_proj):
    """Review Focus 2: with Issues turned off, the issue step fails, but the lock PR is open by then."""
    steps = _steps(dbt_proj, "scaffold-dbt-deps.yml", "scaffold-dbt-deps")
    names = [s.get("name", "") for s in steps]
    pr = names.index("Open or refresh the pull request when a lock changed")
    issue = names.index(
        "Open, refresh or close the issue for the releases that packages.yml blocks"
    )
    assert pr < issue
    step = steps[issue]
    assert step["env"]["TITLE"] == ISSUE_TITLE
    for command in (
        "gh issue list --state open",
        "gh issue edit",
        "gh issue create",
        "gh issue close",
    ):
        assert command in step["run"], command
    assert '[ -s "$RUNNER_TEMP/dbt-updates.md" ]' in step["run"]
    # v0.3.1 release check: the log line names what the step did to the issue
    assert 'echo "scaffold-dbt-deps: issue $outcome"' in step["run"]


def test_the_deps_workflow_runs_without_a_uv_cache(dbt_proj):
    """F5: a job that can push restores no cache (decision 0007)."""
    steps = _steps(dbt_proj, "scaffold-dbt-deps.yml", "scaffold-dbt-deps")
    [uv] = [s for s in steps if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    assert uv["with"] == {"enable-cache": False}


@pytest.mark.parametrize("which", ["proj", "core_proj", "dbt_proj"])
def test_the_ci_uv_cache_keys_on_the_scaffold_scripts_too(which, request):
    """F5: the default globs match no file in a repository without Python dependencies (decision 0007-2)."""
    steps = _steps(request.getfixturevalue(which), "scaffold-ci.yml", "scaffold-ci")
    [uv] = [s for s in steps if s.get("uses", "").startswith("astral-sh/setup-uv@")]
    globs = uv["with"]["cache-dependency-glob"].split()
    if which == "proj":
        # the python pack adds the action's Python defaults
        assert globs[-1] == "scripts/scaffold/**"
        assert "**/uv.lock" in globs and "**/pyproject.toml" in globs
    else:
        # R7: no Python glob outside the python pack (spec §2.3 pack leakage)
        assert globs == ["scripts/scaffold/**"]


def test_a_dbt_render_ships_the_sql_suppression_rules(dbt_proj, proj):
    """S14: a literal `{#` in the pack's .lines file opens a Jinja comment and breaks the render (Task 4)."""
    rules = (dbt_proj / "scripts/scaffold/guard-suppressions.lines").read_text()
    assert "sql-jinja-noqa" in rules
    assert (
        "sql-jinja-noqa"
        not in (proj / "scripts/scaffold/guard-suppressions.lines").read_text()
    )


def test_python_pack_renders_the_evidence_checker(proj, dbt_proj):
    """Hardening 43 (e): the Python pack contributes the id checker. A dbt-only render has ids but no command."""
    data = [
        ln
        for ln in (REPO / "template/packs/python/guard-evidence.lines")
        .read_text()
        .splitlines()
        if ln.strip() and not ln.startswith("#")
    ]
    assert len(data) == 1 and "\tuv run --locked pytest --collect-only" in data[0]
    _, command, _, missing_text = data[0].split("\t")
    # addopts and PYTEST_ADDOPTS cannot deselect an evidence id
    assert command.endswith(' -m "" -k ""')
    # no trailing space: the text still does not match `no tests collected (1 deselected) in`
    assert missing_text.endswith("no tests collected in")
    assert (
        data[0]
        in (proj / "scripts/scaffold/guard-evidence.lines").read_text().splitlines()
    )
    dbt = (dbt_proj / "scripts/scaffold/guard-evidence.lines").read_text().splitlines()
    dbt_data = [ln for ln in dbt if ln.strip() and not ln.startswith("#")]
    assert dbt_data  # presence: the dbt pack's id line is there
    assert all(ln.split("\t")[1:] == ["-", "-", "-"] for ln in dbt_data)
    # without the Python pack, a pytest id is accepted unchecked
    assert any(ln.startswith(r"^[^\s:-][^\s:]*\.py(::|$)" + "\t") for ln in dbt_data)


@pytest.mark.parametrize(
    ("projects", "pathspecs"),
    [
        (["."], ["':(glob)**/*.sql'", "'dbt_project.yml'"]),
        (
            ["transform"],
            ["':(glob)transform/**/*.sql'", "'transform/dbt_project.yml'"],
        ),
    ],
)
def test_the_dbt_gates_name_each_project_exactly(tmp_path, projects, pathspecs):
    """S14: a root project's pathspec has no `./` or `/` prefix; a subfolder's carries its folder."""
    p = render(tmp_path / "p", **{**DBT_ANSWERS, "dbt_projects": projects})
    mk = (p / "scaffold.mk").read_text()
    inputs = [
        ln
        for ln in mk.splitlines()
        if ln.startswith("\t@uv run --script scripts/scaffold/inputs.py ")
        and " gitleaks " not in ln
    ]
    assert (
        len(inputs) == 4
    )  # one per dbt gate (the core audit's gitleaks line left out)
    for spec in pathspecs:
        assert any(ln.endswith(" " + spec) for ln in inputs), spec
    assert (
        "'./" not in mk
        and "'/" not in mk
        and "glob)/" not in mk
        and "glob)./" not in mk
    )


LEAK = [
    r"pytest",
    r"ruff",
    r"\bty check\b",
    r"ty\.toml",
    r"uv add",
    r"tmp_path",
    r"tests/canary",
    r"pyproject",
]


@pytest.fixture(scope="module")
def py_proj(tmp_path_factory):
    """A read-only python render shared by the leakage tests (one render instead of one per test)."""
    return render(tmp_path_factory.mktemp("py") / "p", sync=True)


def _texts(root):
    return {
        rel: (root / rel).read_text(errors="ignore") for rel in rendered_files(root)
    }


def test_a_core_only_render_has_no_python_leakage(core_proj):
    """Spec §2.3 "Pack leakage" and "Core doctrine" (R12, R13: the core-only render stands in for dbt-only)."""
    hits = {
        rel: [t for t in LEAK if re.search(t, text)]
        for rel, text in _texts(core_proj).items()
    }
    assert {rel: found for rel, found in hits.items() if found} == {}


def test_a_python_render_has_every_leakage_token(py_proj):  # presence sibling
    text = "\n".join(_texts(py_proj).values())
    assert [t for t in LEAK if not re.search(t, text)] == []


# R5 of the v0.3.0 final fix batch: sqlfluff also reads its config from pyproject.toml, so the dbt gates name that
# file in their one sqlfluff-config table (parity with scaffold.py). This exact line is the one sanctioned mention.
SANCTIONED = {
    "scripts/scaffold/dbt_gates.py": '    "pyproject.toml": re.compile(r"^\\[tool\\.sqlfluff", re.MULTILINE),\n'
}


@pytest.mark.parametrize("which", ["dbt_proj", "billed_proj"])
def test_a_dbt_render_has_no_python_leakage(which, request):
    texts = _texts(request.getfixturevalue(which))
    for rel, line in SANCTIONED.items():
        assert texts[rel].count(line) == 1, (
            rel
        )  # presence: the carve-out matches the shipped line
        texts[rel] = texts[rel].replace(line, "")
    hits = {rel: [t for t in LEAK if re.search(t, text)] for rel, text in texts.items()}
    assert {rel: found for rel, found in hits.items() if found} == {}


def test_a_python_render_has_no_dbt_leakage(py_proj):
    hits = {
        rel: [t for t in DBT_TOKENS if re.search(t, text)]
        for rel, text in _texts(py_proj).items()
    }
    assert {rel: found for rel, found in hits.items() if found} == {}


def test_a_dbt_render_has_every_dbt_token(dbt_proj):  # presence sibling
    text = "\n".join(_texts(dbt_proj).values())
    assert [t for t in DBT_TOKENS if not re.search(t, text)] == []


@pytest.mark.parametrize(
    ("projects", "ignored"),
    [
        (["."], ["/target/", "/dbt_packages/", "/logs/"]),
        (
            ["transform"],
            ["/transform/target/", "/transform/dbt_packages/", "/transform/logs/"],
        ),
    ],
)
def test_the_dbt_gitignore_block_anchors_every_project(tmp_path, projects, ignored):
    p = render(tmp_path / "p", sync=True, **{**DBT_ANSWERS, "dbt_projects": projects})
    block = (
        (p / ".gitignore")
        .read_text()
        .split("# >>> scaffold:dbt >>>")[1]
        .split("# <<< scaffold:dbt <<<")[0]
    )
    assert [line for line in ignored if line not in block.splitlines()] == []
    assert "/.scaffold/dbt/" in block.splitlines()


def test_no_gitignore_block_hides_a_baseline(dbt_proj):
    """Spec §2.3 Tracking: both baselines must be committed, so no scaffold block may ignore them."""
    subprocess.run(["git", "init", "-q"], cwd=dbt_proj, check=True)
    for rel in (
        ".scaffold/guard.baseline",
        ".dbt-bouncer-baseline.json",
        "transform/.dbt-bouncer-baseline.json",
    ):
        r = subprocess.run(
            ["git", "check-ignore", "-q", rel], cwd=dbt_proj, check=False
        )
        assert r.returncode == 1, f"{rel} is ignored"
    assert (
        subprocess.run(
            ["git", "check-ignore", "-q", ".scaffold/dbt/profiles.yml"],
            cwd=dbt_proj,
            check=False,
        ).returncode
        == 0
    )


def test_the_settings_layer_rubric_line_comes_from_the_python_pack(core_proj, py_proj):
    assert "settings layer" in (py_proj / ".claude/rubric.project.md").read_text()
    assert "settings layer" not in (core_proj / ".claude/rubric.project.md").read_text()


def test_the_core_doctrine_covers_tests_from_adoption_forward(core_proj):
    """Spec §2.2 practice 4: existing tests are not retrofitted; new and changed ones carry evidence."""
    testing = (core_proj / "docs/scaffold/testing.md").read_text()
    assert "Existing tests are not retrofitted" in testing
    assert (
        "Each pack below" not in testing
    )  # M1: a core-only render has no pack section to point at


def test_the_python_doctrine_says_where_python_tests_go(py_proj):
    """The placement facts the core doctrine dropped (R12) reappear in the python pack's section. The
    whole-render presence test above cannot see this: `tmp_path` also occurs in tests/test_logging_setup.py."""
    doctrine = (
        (py_proj / "docs/scaffold/testing.md").read_text().split("\n## Python\n", 1)[1]
    )
    for line in (
        "Guard tests go in `tests/guards/`; the type canary is `tests/canary/typegate.py`.",
        "Build broken fixtures inside the test, in pytest's `tmp_path`.",
    ):
        assert line in doctrine
    assert (
        "Each pack below names where its guard and canary files live."
        in (py_proj / "docs/scaffold/testing.md").read_text()
    )  # M1 presence sibling


def _python_doctrine(project: Path) -> str:
    return (
        (project / "docs/scaffold/testing.md").read_text().split("\n## Python\n", 1)[1]
    )


def test_python_rule_uses_require_scrub_keys(py_proj):
    """Hardening 40 (a): `Path("scrub_keys.txt")` resolves against the working directory, and `load_scrub_keys`
    reads a missing file as an empty list, so an entry point started elsewhere masked nothing."""
    call = 'configure_logging(Settings(), require_scrub_keys(REPO_ROOT / "scrub_keys.txt"))'
    rule = (py_proj / ".claude/rules/scaffold-python.md").read_text()
    for text in (rule, _python_doctrine(py_proj)):
        assert call in text
        assert "`REPO_ROOT`" in text and "Path(__file__).resolve().parents[2]" in text
        assert "load_scrub_keys" not in text  # absence sibling of the call above
    # the rule carries the doctrine's packaged-install line word for word, so the two stay in step
    [packaged] = [
        ln
        for ln in _python_doctrine(py_proj).splitlines()
        if "non-editable install" in ln
    ]
    assert packaged in rule.splitlines()


def test_python_doctrine_names_the_noqa_stopgap_and_the_logging_scope(py_proj):
    """Hardening 40 (b, c, e): exception text goes around the scrubber, and the logging rules end at the project's
    own logging. The stopgap line is a suppression the guard reads, so why: and until: sit on that line."""
    doctrine = _python_doctrine(py_proj)
    assert "exact top-level keys only" in doctrine
    stopgap = [ln for ln in doctrine.splitlines() if "noqa: TRY400" in ln]
    assert len(stopgap) == 1, stopgap
    assert "why: privacy" in stopgap[0]
    assert (
        "until: ruff.toml lets this project ignore TRY400 (Hardening 44)" in stopgap[0]
    )
    assert "file descriptors 1 and 2" in doctrine and "subprocess" in doctrine
    logging_rule = _rule(
        py_proj, "Log only through `get_logger()`; one place configures logging."
    )
    assert "the project's own logging" in logging_rule
    assert "file descriptors 1 and 2" in logging_rule
    assert logging_rule.endswith("Enforced by: gate(make scaffold-python-lint).")


def test_owned_ruff_selects_ruf100(py_proj):
    """Hardening 41 (e): a noqa that suppresses nothing is a stale claim, so RUF100 makes the lint gate fail on it."""
    select = tomllib.loads((py_proj / "ruff.toml").read_text())["lint"]["select"]
    # presence sibling: the parse reached the real select list
    assert "TRY400" in select
    assert "RUF100" in select


def test_python_doctrine_and_rule_name_the_uncaught_hook(py_proj):
    """Hardening 40 (f): Python's own handler of an uncaught exception prints the exception text past the
    scrubber. The doctrine names the opt-in hook once, and the rule carries that line word for word. The line
    points to "the subprocess test above", so the rule carries the subprocess line too, directly above it."""
    doctrine = _python_doctrine(py_proj).splitlines()
    [hook] = [ln for ln in doctrine if "log_uncaught=True" in ln]
    [subprocess_line] = [ln for ln in doctrine if "subprocess.run(" in ln]
    assert "`sys.unraisablehook`" in hook  # the line names what the hook does not cover
    rule = (py_proj / ".claude/rules/scaffold-python.md").read_text().splitlines()
    assert hook in rule
    assert subprocess_line in rule
    assert rule.index(subprocess_line) == rule.index(hook) - 1


def test_settings_env_file_is_relative_and_documented(py_proj):
    """Hardening 15 (finance item 14): ScaffoldSettings reads .env from the working folder, not from the repository
    root. That is by design. This pins the relative path, and that the Python guide tells the reader."""
    [settings] = py_proj.glob("src/*/_scaffold/settings_base.py")
    assert 'env_file=".env"' in settings.read_text()
    assert "working folder" in (REPO / "docs/packs/python.md").read_text()


def test_python_doctrine_names_the_bytecode_trap(py_proj):
    """Hardening 43 (b): a stale .pyc gave a false pass in a mutation run."""
    doctrine = _python_doctrine(py_proj)
    assert "`__pycache__`" in doctrine and "`PYTHONDONTWRITEBYTECODE=1`" in doctrine
    assert "before a mutation run" in doctrine.lower()


def test_ruff_counter_counts_markdown(py_proj):
    """Hardening 47 (a): `ruff format --check .` also formats Markdown code blocks and notebooks (probed with
    ruff 0.16.9), so the ruff input count names them."""
    mk = (py_proj / "scaffold.mk").read_text()
    counter = mk.split("\nscaffold-python-lint:", 1)[1].split("\n")[1]
    assert counter.startswith("\t@uv run --script scripts/scaffold/inputs.py ruff ")
    for spec in ("**/*.py", "**/*.pyi", "**/*.md", "**/*.ipynb"):
        assert f" ':(glob){spec}'" in counter, spec


OLD_SOURCES = {
    "Makefile",
    "gitignore",
    "pre-commit.yaml",
    "dependabot.yml",
    "PULL_REQUEST_TEMPLATE.md",
    "CLAUDE.md",
}


@pytest.mark.parametrize("which", ["proj", "core_proj"])
def test_block_sources_have_no_tool_extension(which, request):
    """v0.2.2: prettier, check-yaml and editors read the last extension; `.blocks` makes them treat a source as text."""
    blocks = request.getfixturevalue(which) / "scripts/scaffold/blocks"
    names = {p.name for p in blocks.iterdir()}
    assert names, "no block sources rendered"
    assert all(n.endswith(".blocks") for n in names), names
    assert not names & OLD_SOURCES


def _bad_endings(project: Path) -> tuple[int, list[str]]:
    """v0.2.2: end-of-file-fixer rewrites a text file that ends in no newline or in a blank line."""
    seen, bad = 0, []
    for rel in rendered_files(project):
        data = (project / rel).read_bytes()
        if b"\0" in data:
            continue  # binary
        seen += 1
        # end-of-file-fixer also empties a file that holds only a newline
        if data and (
            not data.endswith(b"\n") or data.endswith(b"\n\n") or data == b"\n"
        ):
            bad.append(rel)
    return seen, bad


@pytest.mark.parametrize("which", ["proj", "core_proj", "dbt_proj"])
def test_text_files_end_with_one_newline(which, request):
    seen, bad = _bad_endings(request.getfixturevalue(which))
    assert seen >= 5, seen  # zero-input rule: the check must see files
    assert bad == []


@pytest.mark.parametrize("commits", ["never", "ask", "allowed"])
def test_settings_lines_end_with_one_newline(tmp_path, commits):
    """An empty settings.lines (`allowed`) passes: end-of-file-fixer accepts an empty file."""
    p = render(tmp_path / "p", packs=[], agent_layer=True, claude_commits=commits)
    # presence: the file this test is about
    assert (p / "scripts/scaffold/settings.lines").is_file()
    seen, bad = _bad_endings(p)
    assert seen > 0
    assert bad == []


# the seeds are not owned, so a team's prettier hook sees them too (v0.2.2)
SEEDS = ["docs/decisions/_template.md", "docs/handovers/_template.md"]


@pytest.mark.matrix
@pytest.mark.parametrize("which", ["proj", "core_proj", "dbt_proj"])
def test_managed_files_are_prettier_stable(which, request):
    """v0.2.2: a sync and a team's prettier run never undo each other."""
    project = request.getfixturevalue(which)
    files = [f for f in [*MANAGED_PRETTIER, *SEEDS] if (project / f).exists()]
    assert len(files) >= 5, files
    # FileNotFoundError without npx: red, never skipped
    subprocess.run([*PRETTIER, *files], cwd=project, check=True)
