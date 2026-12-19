"""The dbt pack's gates on a real dbt fixture, through the pinned uvx tools (network on the first run). Each test
adopts the spike fixture with the dbt pack, merges the adopt into main, and works on a feature branch: a clean run
passes, a planted defect fails with the gate's sentence and the tool text of decision 0005 P7."""

import json
import re

import pytest
from dbt_fixture import (
    LT01_ONLY,
    OFFLINE,
    P7_SQLFLUFF,
    P7_SQLFMT,
    P7_STALE_LOCK,
    P7_TEST_UNRESOLVED_REF,
    P7_UNRESOLVED_REF,
    SQLFMT_ANSWERS,
    V2_OSS_ANSWERS,
    adopted_dbt_repo,
    dbt_cmd,
)
from support import ENV, fake_token, sh

pytestmark = pytest.mark.e2e
ENGINES = {"v1": {}, "v2-oss": V2_OSS_ANSWERS}
BASELINE = ".dbt-bouncer-baseline.json"


@pytest.mark.parametrize("engine", ["v1", "v2-oss"])
def test_typecheck_passes_clean_and_fails_on_an_unresolvable_ref(tmp_path, engine):
    fx = adopted_dbt_repo(tmp_path, **ENGINES[engine])
    assert sh(["make", "scaffold-dbt-typecheck"], fx).returncode == 0
    (fx / "models/marts/bad.sql").write_text(
        "select * from {{ ref('no_such_model') }}\n"
    )
    r = sh(["make", "scaffold-dbt-typecheck"], fx, ok=False)
    out = r.stdout + r.stderr
    assert r.returncode != 0 and "scaffold-dbt-typecheck: .: dbt parse failed" in out
    assert P7_UNRESOLVED_REF[engine] in out


@pytest.mark.parametrize("engine", ["v1", "v2-oss"])
def test_typecheck_fails_on_a_test_with_an_unresolved_ref(tmp_path, engine):
    """Hardening 41 (c), v0.8.0 probe A: dbt disables a test whose ref() names a missing model, warns once, and
    exits 0. The order matters. The test file comes first, then a plain parse with the gate's profile, so target/
    holds partial-parse state that already has the disabled test. On v1 that state hides the warning even from
    --warn-error-options, so only a full parse catches it. In the other order the option alone catches it."""
    fx = adopted_dbt_repo(tmp_path, **ENGINES[engine])
    sh(["make", "scaffold-dbt-typecheck"], fx)  # a clean pass writes the gate's profile
    (fx / "tests/t.sql").write_text("select * from {{ ref('no_such_model') }}\n")
    dbt_env = {"DBT_SEND_ANONYMOUS_USAGE_STATS": "false", "DBT_USE_COLORS": "false"}
    plain = [*dbt_cmd(engine), "parse", "--profiles-dir", ".scaffold/dbt"]
    sh(plain, fx, env=ENV | dbt_env)
    r = sh(["make", "scaffold-dbt-typecheck"], fx, ok=False)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "scaffold-dbt-typecheck: .: dbt parse failed" in out
    assert P7_TEST_UNRESOLVED_REF[engine] in out


def test_typecheck_fails_on_an_unresolved_ref_with_the_v2_parser_on(tmp_path):
    """Hardening 59 (a): the developer's terminal turns dbt's v2 parser on. The gate turns it off for its parse."""
    fx = adopted_dbt_repo(tmp_path)
    env = ENV | {"DBT_ENGINE_USE_V2_PARSER": "true"}
    sh(["make", "scaffold-dbt-typecheck"], fx, env=env)
    (fx / "tests/t.sql").write_text("select * from {{ ref('no_such_model') }}\n")
    r = sh(["make", "scaffold-dbt-typecheck"], fx, ok=False, env=env)
    assert r.returncode != 0, r.stdout + r.stderr
    assert P7_TEST_UNRESOLVED_REF["v1"] in r.stdout + r.stderr


@pytest.mark.parametrize("value", ["true", "false"])
def test_typecheck_works_in_a_project_that_sets_warn_error(tmp_path, value):
    """Hardening 59 (c): dbt-core refuses the gate's option next to warn_error, with either value."""
    fx = adopted_dbt_repo(tmp_path)
    with (fx / "dbt_project.yml").open("a") as f:
        f.write(f"\nflags:\n  warn_error: {value}\n")
    sh(["make", "scaffold-dbt-typecheck"], fx)
    (fx / "tests/t.sql").write_text("select * from {{ ref('no_such_model') }}\n")
    r = sh(["make", "scaffold-dbt-typecheck"], fx, ok=False)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "scaffold-dbt-typecheck: .: dbt parse failed" in out
    assert P7_TEST_UNRESOLVED_REF["v1"] in out


def test_lint_flags_a_changed_file_and_ignores_unchanged_debt(tmp_path):
    fx = adopted_dbt_repo(tmp_path, sql_formatter="sqlfluff")
    clean = sh(
        ["make", "scaffold-dbt-lint"], fx
    )  # OrdersReport's old debt is not changed
    # presence sibling: the gate counted its inputs, OrdersReport's debt among them (T11 review M1)
    assert re.search(r"sqlfluff: 0 changed of [1-9]\d* files", clean.stdout), (
        clean.stdout
    )
    # Hardening 42 (b): no SQL changed, so the smoke run parsed OrdersReport and did not judge its style
    assert "no SQL changed; smoke run over" in clean.stdout
    (fx / "models/marts/lt01.sql").write_text(LT01_ONLY)
    r = sh(["make", "scaffold-dbt-lint"], fx, ok=False)
    assert r.returncode != 0 and "sqlfluff: 1 changed of" in r.stdout
    assert (
        "sqlfluff found issues in 1 checked files" in r.stdout
        and P7_SQLFLUFF in r.stdout
    )


def test_lint_smoke_run_catches_the_missing_macros_folder(tmp_path):
    """Hardening 42 (b), the finance case: .sqlfluff names load_macros_from_path = macros, the macros/ folder is
    gone, and the change touches no SQL. sqlfluff crashes on its config, so the smoke run fails as a crash."""
    fx = adopted_dbt_repo(tmp_path, sql_formatter="sqlfluff")
    # presence sibling: the seed names the folder, because the fixture had macros/ on the day of adopt
    assert "load_macros_from_path = macros" in (fx / ".sqlfluff").read_text()
    sh(["git", "rm", "-q", "-r", "macros"], fx)
    assert not (fx / "macros").exists()
    r = sh(["make", "scaffold-dbt-lint"], fx, ok=False)
    out = r.stdout + r.stderr
    assert r.returncode != 0, out
    assert "sqlfluff: 0 changed of" in out and "no SQL changed; smoke run over" in out
    assert "sqlfluff crashed (exit 1)" in out and "Path does not exist: macros" in out


def test_lint_with_a_team_dbt_templater_config_accepts_a_package_macro(tmp_path):
    """R3 (A20): a team .sqlfluff on the dbt templater, without ignore = templating. The gate lints with jinja and
    drops the templating errors itself, so a package macro passes; an LT01 defect in the same file still fails."""
    fx = adopted_dbt_repo(tmp_path, packages=True, sql_formatter="sqlfluff")
    (fx / ".sqlfluff").write_text("[sqlfluff]\ntemplater = dbt\ndialect = duckdb\n")
    keyed = "select\n    {{ dbt_utils.generate_surrogate_key(['order_id']) }} as order_key\nfrom {{ ref('fct_orders') }}\n"
    (fx / "models/marts/keyed.sql").write_text(keyed)
    ok = sh(["make", "scaffold-dbt-lint"], fx)
    assert (
        "sqlfluff: 1 changed of" in ok.stdout
    )  # presence sibling: the macro file was checked
    (fx / "models/marts/keyed.sql").write_text(keyed.replace("from {{", "from  {{"))
    r = sh(["make", "scaffold-dbt-lint"], fx, ok=False)
    assert r.returncode != 0 and P7_SQLFLUFF in r.stdout and "TMP" not in r.stdout


def test_lint_with_sqlfmt_accepts_a_package_macro(tmp_path):
    fx = adopted_dbt_repo(tmp_path, packages=True, **SQLFMT_ANSWERS)
    sqlfmt = [
        "uvx",
        "--python",
        "3.12",
        "--from",
        f"shandy-sqlfmt[jinjafmt]=={SQLFMT_ANSWERS['sql_formatter_version']}",
        "sqlfmt",
    ]
    # Hardening 42 (b): a clean tree takes the sqlfmt smoke run. Format debt in files the change did not touch is
    # not judged, so the gate passes. Presence sibling: OrdersReport fails sqlfmt's own check (exit 1).
    debt = sh([*sqlfmt, "--check", "models/marts/OrdersReport.sql"], fx, ok=False)
    assert debt.returncode == 1, debt.stdout + debt.stderr
    clean = sh(["make", "scaffold-dbt-lint"], fx, ok=False)
    assert clean.returncode == 0, clean.stdout + clean.stderr
    assert "no SQL changed; smoke run over 3 files" in clean.stdout
    (fx / "models/marts/keyed.sql").write_text(
        "select {{ dbt_utils.generate_surrogate_key(['order_id']) }} as k from {{ ref('fct_orders') }}\n"
    )
    # decision 0005 P2: sqlfmt formats inside Jinja tags too, so the fixture is formatted first
    sh([*sqlfmt, "models/marts/keyed.sql"], fx)
    assert "sqlfmt: 1 changed of" in sh(["make", "scaffold-dbt-lint"], fx).stdout
    (fx / "models/marts/lt01.sql").write_text(LT01_ONLY)
    r = sh(["make", "scaffold-dbt-lint"], fx, ok=False)
    assert r.returncode != 0 and "sqlfmt found issues in 2 checked files" in r.stdout
    assert f"models/marts/lt01.sql {P7_SQLFMT}" in r.stdout


def test_test_gate_fails_on_a_new_model_without_description_and_on_baseline_growth(
    tmp_path,
):
    fx = adopted_dbt_repo(tmp_path)
    clean = sh(
        ["make", "scaffold-dbt-test"], fx
    )  # the adopt-day failures are baselined
    assert "scaffold-dbt-test: .: dbt-bouncer passed" in clean.stdout
    assert (
        len(json.loads((fx / BASELINE).read_text())["failures"]) == 1
    )  # OrdersReport has no description
    (fx / "models/marts/fct_new.sql").write_text("select 1 as id\n")
    r = sh(["make", "scaffold-dbt-test"], fx, ok=False)
    assert r.returncode != 0 and "check_model_description_populated" in r.stdout
    assert (
        f"scaffold-dbt-test: .: dbt-bouncer found failures beyond {BASELINE}"
        in r.stdout
    )
    # baselining the new failure instead of fixing it: the bouncer passes, the ratchet does not
    (fx / BASELINE).unlink()
    sh(["make", "scaffold-dbt-bouncer-baseline"], fx)
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "baseline the new model"], fx)
    r = sh(["make", "scaffold-dbt-test"], fx, ok=False)
    assert r.returncode != 0 and "scaffold-dbt-test: .: dbt-bouncer passed" in r.stdout
    assert (
        f"ratchet: {BASELINE} grew from 1 to 2 baselined bouncer failures" in r.stdout
    )


def test_audit_fails_on_a_stale_lock(tmp_path):
    fx = adopted_dbt_repo(tmp_path, packages=True)
    clean = sh(["make", "scaffold-dbt-audit"], fx)
    assert (
        "scaffold-dbt-audit: .: package-lock.yml matches the declared packages"
        in clean.stdout
    )
    (fx / "packages.yml").write_text(
        "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.3.0\n"
    )
    sh(["git", "commit", "-qam", "bump without lock"], fx)
    r = sh(["make", "scaffold-dbt-audit"], fx, ok=False)
    out = r.stdout + r.stderr
    assert (
        r.returncode != 0
        and "dbt deps --lock changed package-lock.yml: the lock is stale" in out
    )
    assert P7_STALE_LOCK in out


@pytest.mark.parametrize("engine", ["v1", "v2-oss"])
def test_deps_upgrade_reports_a_release_that_an_exact_pin_blocks(tmp_path, engine):
    """Review Focus 1 (plan F1 to F3): dbt_utils 1.3.0 is pinned exactly and is not the latest release."""
    # the packages come after adopt: the fixture's lock is dbt-core's, and adopt on v2-oss fails on it (dbt-oss
    # rewrites it). deps-upgrade reads no lock, so the project needs packages.yml alone.
    fx = adopted_dbt_repo(tmp_path, **ENGINES[engine])
    (fx / "packages.yml").write_text(
        "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.3.0\n"
    )
    report = tmp_path / "updates.md"
    r = sh(
        [
            "uv",
            "run",
            "--script",
            "scripts/scaffold/dbt_gates.py",
            "deps-upgrade",
            "--report",
            str(report),
        ],
        fx,
    )
    assert (
        "scaffold-dbt-deps: .: 1 package(s) have a newer release than packages.yml allows"
        in r.stdout
    )
    row = [ln for ln in report.read_text().splitlines() if "dbt_utils" in ln]
    assert len(row) == 1 and "| 1.3.0 |" in row[0]


def test_a_mesh_downstream_needs_its_resolver(tmp_path):
    fx = adopted_dbt_repo(tmp_path, mesh=True)
    assert (
        sh(["make", "scaffold-dbt-typecheck"], fx).returncode == 0
    )  # core parses first, then mkt through loom
    assert (
        fx / "projects/core/target/manifest.json"
    ).is_file()  # presence sibling: core parsed
    (fx / "projects/mkt/dbt_loom.config.yml").unlink()
    r = sh(["make", "scaffold-dbt-typecheck"], fx, ok=False)
    assert r.returncode != 0
    assert (
        "scaffold-dbt-typecheck: projects/mkt: depends on project core but has no dbt_loom.config.yml"
        in r.stdout
    )


def test_the_gates_leave_no_telemetry_file(tmp_path):
    fx = adopted_dbt_repo(tmp_path)
    sh(["make", "scaffold-dbt-typecheck"], fx)
    assert not (fx / ".scaffold/dbt/.user.yml").exists()
    assert (
        fx / "target/manifest.json"
    ).is_file()  # presence sibling: dbt parse ran (T11 review M2)


@pytest.mark.parametrize(
    ("adapter", "version"),
    [
        ("bigquery", "1.12.1"),
        ("snowflake", "1.12.0"),
        # dbt-databricks caps dbt-core tightly: 1.12.6 needs <1.12.6, 1.13.1 needs <1.12.8 (dbt_core_pin 1.12.7)
        ("databricks", "1.13.1"),
        ("postgres", "1.11.0"),
        ("fabric", "1.12.0"),
    ],
)
def test_each_adapter_placeholder_parses_without_network(tmp_path, adapter, version):
    """Spec §3.9 "Parse profile". dbt-fabric 1.12.0 connects through mssql-python, not ODBC (probe F6), so Fabric
    parses on the runner too. Findings R8: its placeholder parses unchanged at 1.12.0."""
    fx = adopted_dbt_repo(tmp_path, dbt_adapter=adapter, dbt_adapter_version=version)
    sh(["make", "scaffold-dbt-typecheck"], fx)  # warms the uvx cache
    assert sh(["make", "scaffold-dbt-typecheck"], fx, env=OFFLINE).returncode == 0
    assert (
        f"type: {adapter}" in (fx / ".scaffold/dbt/profiles.yml").read_text()
    )  # the placeholder parsed


def test_parse_runs_offline_after_a_warm_cache(tmp_path):
    fx = adopted_dbt_repo(tmp_path)
    sh(["make", "scaffold-dbt-typecheck"], fx)  # warms the uvx cache
    (fx / "target/manifest.json").unlink()
    r = sh(["make", "scaffold-dbt-typecheck"], fx, env=OFFLINE)  # the 0005 P9 mechanism
    assert r.returncode == 0
    assert (
        fx / "target/manifest.json"
    ).is_file()  # dbt parsed again, offline (T11 review M2)


# pre-commit prints a passing hook's name and "Passed", not the output of gitleaks
SCAN_PASSED = re.compile(r"gitleaks \(working tree scan.*Passed")


def test_secret_scan_skips_dbt_packages_but_not_an_ignored_env_a_tracked_file_or_a_team_logs_folder(
    tmp_path,
):
    """v0.5.3: a test file of a dbt package in dbt_packages/ held a generic-api-key match, and scaffold-ci was red on
    adoption day. The scan skips the untracked files of the generated folders of the dbt pack, at the dbt project
    root. The same key is still red in a git-ignored .env, in a tracked file, in a git-ignored logs/ folder that
    dbt did not write, and in a tracked file under the skipped logs/ folder."""
    fx = adopted_dbt_repo(tmp_path)
    token = fake_token()

    def plant(rel: str) -> None:
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        (fx / rel).write_text(f'token = "{token}"\n')

    def red(case: str) -> None:
        r = sh(["make", "scaffold-core-audit"], fx, ok=False)
        assert r.returncode != 0 and "leaks found" in r.stdout + r.stderr, case

    planted = "dbt_packages/pkg/integration_tests/tests/test_binary_sampling.py"
    plant(planted)
    assert sh(["git", "check-ignore", planted], fx).stdout.strip()  # ignored, generated
    assert SCAN_PASSED.search(
        sh(["make", "scaffold-core-audit"], fx).stdout
    )  # skipped: green
    with (fx / ".gitignore").open("a") as f:
        f.write(".env\n")
    plant(".env")
    assert sh(
        ["git", "check-ignore", ".env"], fx
    ).stdout.strip()  # ignored, not generated
    red(".env")
    (fx / ".env").unlink()
    plant("app/logs/server.log")
    assert sh(
        ["git", "check-ignore", "app/logs/server.log"], fx
    ).stdout.strip()  # the team's logs/, ignored
    red("ignored app/logs/")
    (fx / "app/logs/server.log").unlink()
    plant("logs/committed.log")
    sh(
        ["git", "add", "-f", "logs/committed.log"], fx
    )  # tracked, under the skipped /logs/
    red("tracked logs/")
    sh(["git", "rm", "-q", "--cached", "logs/committed.log"], fx)
    (fx / "logs/committed.log").unlink()
    plant("leak.txt")
    sh(["git", "add", "leak.txt"], fx)
    red("tracked")
