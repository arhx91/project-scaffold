"""dbt_warehouse.py without network or warehouse: a fake runner stands in for uvx, and git is real.
The real dbt tools and a DuckDB warehouse run in tests/e2e/test_dbt_warehouse_e2e.py (Task 6)."""

import dataclasses
import json
import subprocess
import sys
import types
from pathlib import Path

import duckdb
import pytest
import yaml
from helpers import BILLED_ANSWERS, FABRIC_BILLED_ANSWERS, REPO, load_module

SCAFFOLD_DIR = REPO / "template/project/scripts/scaffold"
FILES = {
    "inputs.py": SCAFFOLD_DIR / "inputs.py",
    "guard.py": SCAFFOLD_DIR / "guard.py",
    "dbt_gates.py": SCAFFOLD_DIR / "{% if 'dbt' in packs %}dbt_gates.py{% endif %}",
    "dbt_warehouse.py": SCAFFOLD_DIR
    / "{% if 'dbt' in packs and (dbt_billed_tier | default(false)) %}dbt_warehouse.py{% endif %}",
}
G = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]


def dbt_yml(**kw):
    base = {
        "projects": ["."],
        "engine": "v1",
        "adapter": "bigquery",
        "dbt_version": "1.12.5",
        "adapter_version": "1.12.1",
        "bouncer_version": "4.0.0",
        "sql_formatter": "sqlfluff",
        "sql_formatter_version": "4.3.0",
        "dbt_loom_version": "0.9.6",
        "duckdb_version": "1.5.6",
        "base_branch": "main",
        "billed_tier": True,
        "ci_database": "acme-ci",
        "prod_targets": {".": {"database": "acme-prod", "schema": "analytics"}},
        "bigquery_location": "EU",
        "bigquery_billing": "on-demand",
        "maximum_bytes_billed": 10_000_000_000,
        "fabric_sql_host": "",
        "fabric_query_timeout": 1200,
        "decisions_dir": "docs/decisions",
    }
    return {**base, **kw}


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "scripts/scaffold").mkdir(parents=True)
    for name, src in FILES.items():
        (tmp_path / "scripts/scaffold" / name).write_text(src.read_text())
    (tmp_path / "dbt_project.yml").write_text("name: shop\nprofile: shop\n")
    (tmp_path / "scripts/scaffold/dbt.yml").write_text(yaml.safe_dump(dbt_yml()))
    subprocess.run([*G, "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run([*G, "commit", "-qm", "base"], cwd=tmp_path, check=True)
    subprocess.run(["git", "switch", "-qc", "feature"], cwd=tmp_path, check=True)
    return tmp_path


def wh(repo):
    global WH_GATE_ERROR
    m = load_module(
        repo / "scripts/scaffold/dbt_warehouse.py", "dbt_warehouse_under_test"
    )
    WH_GATE_ERROR = m.gates.GateError
    return m


WH_GATE_ERROR = Exception


@pytest.fixture(autouse=True)
def _no_ci_provider(monkeypatch):
    """A runner that sets SCAFFOLD_WIF_PROVIDER, an OIDC token URL or the Fabric variables must not change the build
    tests: each test sets them itself."""
    for name in (
        "SCAFFOLD_WIF_PROVIDER",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "SCAFFOLD_FABRIC_TENANT_ID",
        "SCAFFOLD_FABRIC_CLIENT_ID",
    ):
        monkeypatch.delenv(name, raising=False)


def ls_line(
    uid,
    rtype="model",
    schema="analytics_pr_0",
    database="acme-ci",
    mat="table",
    meta=None,
):
    return json.dumps(
        {
            "unique_id": uid,
            "resource_type": rtype,
            "database": database,
            "schema": schema,
            "alias": uid.split(".")[-1],
            "relation_name": f"`{database}`.`{schema}`.`{uid.split('.')[-1]}`",
            "config": {"materialized": mat, "meta": meta or {}},
        }
    )


class Fake:
    """Stands in for uvx: `ls` prints `lines`. `parse` and `ls` write a manifest into --target-path, or into dbt's
    default target/ under the working folder."""

    def __init__(self, lines=(), fail=None):
        self.calls, self.lines, self.fail = [], list(lines), fail or {}

    def __call__(self, argv, cwd, env):
        self.calls.append((argv, cwd, env))
        for key, (code, out) in self.fail.items():
            if key in argv:
                return subprocess.CompletedProcess(argv, code, out, "")
        if "--target-path" in argv:
            target = Path(argv[argv.index("--target-path") + 1])
        elif "parse" in argv or "ls" in argv:
            target = Path(cwd) / "target"
        else:
            target = None
        if target is not None:
            target.mkdir(parents=True, exist_ok=True)
            (target / "manifest.json").write_text(json.dumps({"nodes": {}}))
        out = "\n".join(self.lines) if "ls" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")


def test_load_wconfig_reads_the_billed_keys(repo):
    w = wh(repo).load_wconfig(repo)
    assert w.ci_database == "acme-ci" and w.billing == "on-demand"
    assert w.prod_targets == {".": {"database": "acme-prod", "schema": "analytics"}}
    assert (w.sql_host, w.query_timeout, w.decisions_dir) == (
        "",
        1200,
        "docs/decisions",
    )


def test_load_wconfig_reads_the_fabric_keys(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            dbt_yml(
                fabric_sql_host="abc-def.datawarehouse.fabric.microsoft.com",
                fabric_query_timeout=600,
                decisions_dir="adr",
            )
        )
    )
    w = wh(repo).load_wconfig(repo)
    assert w.sql_host == "abc-def.datawarehouse.fabric.microsoft.com"
    assert (w.query_timeout, w.decisions_dir) == (600, "adr")


def test_load_wconfig_refuses_a_dbt_yml_from_before_the_fabric_keys(repo):
    new = ("fabric_sql_host", "fabric_query_timeout", "decisions_dir")
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump({k: v for k, v in dbt_yml().items() if k not in new})
    )
    m = wh(repo)
    with pytest.raises(
        m.gates.GateError,
        match="lacks fabric_sql_host, fabric_query_timeout, decisions_dir: run the scaffold update to render it",
    ):
        m.load_wconfig(repo)


def test_load_wconfig_refuses_a_dbt_yml_without_the_billed_keys(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump({k: v for k, v in dbt_yml().items() if k != "prod_targets"})
    )
    m = wh(repo)
    with pytest.raises(
        m.gates.GateError, match="lacks prod_targets: run the scaffold update"
    ):
        m.load_wconfig(repo)


def test_load_wconfig_refuses_when_the_billed_tier_is_off(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(billed_tier=False))
    )
    m = wh(repo)
    with pytest.raises(m.gates.GateError, match="the billed tier is off"):
        m.load_wconfig(repo)


def test_adapter_for_refuses_an_adapter_without_the_billed_tier(repo):
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    cfg.adapter = "snowflake"
    with pytest.raises(
        m.gates.GateError,
        match=r"the billed tier supports bigquery and fabric in this release \(duckdb for tests\), not snowflake",
    ):
        m.adapter_for(cfg)


def test_the_warehouse_profile_has_prod_and_a_capped_ci_output(repo):
    m = wh(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    folder = m.write_warehouse_profiles(repo, cfg, w, ".", "7")
    outputs = yaml.safe_load((folder / "profiles.yml").read_text())["shop"]["outputs"]
    assert (
        outputs["prod"]["project"] == "acme-prod"
        and outputs["prod"]["dataset"] == "analytics"
    )
    assert (
        outputs["ci"]["project"] == "acme-ci"
        and outputs["ci"]["dataset"] == "analytics_pr_7"
    )
    assert outputs["ci"]["method"] == "oauth" and outputs["ci"]["location"] == "EU"
    assert outputs["ci"]["maximum_bytes_billed"] == 10_000_000_000


def test_on_editions_the_profile_has_no_byte_cap(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(bigquery_billing="editions"))
    )
    m = wh(repo)
    folder = m.write_warehouse_profiles(
        repo, m.gates.load_config(repo), m.load_wconfig(repo), ".", "7"
    )
    assert "maximum_bytes_billed" not in (folder / "profiles.yml").read_text()


def _worktrees(repo):
    return subprocess.run(
        ["git", "worktree", "list"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def test_base_states_parses_the_merge_base_in_a_worktree(repo):
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    run = Fake()
    states = m.base_states(repo, cfg, {".": repo / "p"}, "prod", run)
    assert (states["."] / "manifest.json").is_file()
    [(argv, cwd, _)] = run.calls
    assert argv[argv.index("--target") + 1] == "prod" and "parse" in argv
    assert (
        "--target-path" not in argv
    )  # dbt's default target/: a downstream loom config reads it
    assert cwd != repo  # the base parse runs in the worktree, not in HEAD
    assert _worktrees(repo).count("\n") == 1


def test_base_states_is_none_for_a_project_new_on_this_branch(repo):
    (repo / "transform").mkdir()
    (repo / "transform/dbt_project.yml").write_text("name: t\nprofile: t\n")
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    cfg.projects = ["transform"]
    states = m.base_states(repo, cfg, {"transform": repo / "p"}, "prod", Fake())
    assert states == {"transform": None}


def test_base_states_names_a_missing_base_branch(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(base_branch="develop"))
    )
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    with pytest.raises(m.gates.GateError, match="cannot find the base branch develop"):
        m.base_states(repo, cfg, {".": repo / "p"}, "prod", Fake())


def test_base_states_removes_the_worktree_when_a_parse_fails(repo):
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    run = Fake(fail={"parse": (2, "Compilation Error")})
    with pytest.raises(m.gates.GateError, match="dbt parse of the base branch failed"):
        m.base_states(repo, cfg, {".": repo / "p"}, "prod", run)
    assert _worktrees(repo).count("\n") == 1


PACKAGES = {
    "packages.yml": "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.3.0\n",
    "package-lock.yml": "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.3.0\nsha1_hash: a\n",
}


@pytest.mark.parametrize("lock_changed", [False, True])
def test_base_states_reuses_head_packages_when_the_locks_match(repo, lock_changed):
    """Final review Important 2: equal lock files mean the same packages, so the base worktree gets HEAD's
    dbt_packages and its deps stamp, and runs no dbt deps (no network call in the free guard)."""
    _commit_on_main(repo, PACKAGES)
    if lock_changed:
        (repo / "package-lock.yml").write_text(PACKAGES["package-lock.yml"] + "# b\n")
        subprocess.run([*G, "commit", "-qam", "lock"], cwd=repo, check=True)
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    assert m.gates.ensure_deps(repo, cfg, ".", repo / "p", Fake()) == []
    assert (repo / "dbt_packages/.scaffold-deps-key").is_file()
    run = Fake()
    m.base_states(repo, cfg, {".": repo / "p"}, "prod", run)
    deps = [cwd for argv, cwd, _ in run.calls if "deps" in argv]
    assert len(deps) == (1 if lock_changed else 0)
    assert all(Path(cwd) != repo for cwd in deps)  # a deps call runs in the worktree


LOCAL = {
    "packages.yml": "packages:\n  - local: ../shared\n",
    "package-lock.yml": "packages:\n  - local: ../shared\nsha1_hash: a\n",
}


def test_base_states_runs_deps_for_a_local_package_without_a_symlink(repo):
    """Final re-review Minor 1: an engine may copy a local: package instead of linking
    it. HEAD's copy must not serve the base parse, so equal files with a local: entry
    still run dbt deps in the worktree."""
    _commit_on_main(repo, LOCAL)
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    assert m.gates.ensure_deps(repo, cfg, ".", repo / "p", Fake()) == []
    (repo / "dbt_packages/shared").mkdir()  # a copied package, no symlink
    assert not any(p.is_symlink() for p in (repo / "dbt_packages").iterdir())
    run = Fake()
    m.base_states(repo, cfg, {".": repo / "p"}, "prod", run)
    deps = [cwd for argv, cwd, _ in run.calls if "deps" in argv]
    assert len(deps) == 1
    assert Path(deps[0]) != repo  # the deps call runs in the worktree


def test_reuse_packages_skips_a_malformed_package_file(repo, tmp_path):
    """Equal but malformed package files: no reuse (dbt deps decides), no exception."""
    tree = tmp_path / "base"
    for d in (repo, tree):
        (d / "dbt_packages").mkdir(parents=True)
        (d / "packages.yml").write_text("packages: [\n")
    (repo / "dbt_packages/.scaffold-deps-key").write_text("k")
    wh(repo)._reuse_packages(repo, tree, ".")
    assert not (tree / "dbt_packages/.scaffold-deps-key").exists()


def test_target_dir_is_target_by_default(repo, monkeypatch):
    monkeypatch.delenv("DBT_TARGET_PATH", raising=False)
    assert wh(repo).target_dir(repo, ".") == repo / "target"


def test_target_dir_reads_target_path_from_dbt_project(repo, monkeypatch):
    monkeypatch.delenv("DBT_TARGET_PATH", raising=False)
    (repo / "dbt_project.yml").write_text(
        "name: shop\nprofile: shop\ntarget-path: out\n"
    )
    assert wh(repo).target_dir(repo, ".") == repo / "out"


def test_target_dir_prefers_the_dbt_target_path_variable(repo, monkeypatch):
    (repo / "dbt_project.yml").write_text(
        "name: shop\nprofile: shop\ntarget-path: out\n"
    )
    monkeypatch.setenv("DBT_TARGET_PATH", "ci-target")
    assert wh(repo).target_dir(repo, ".") == repo / "ci-target"


def test_base_states_names_the_target_path_it_read(repo, monkeypatch):
    """Final review Important 3: the fake parse writes to target/, the base project says out/."""
    monkeypatch.delenv("DBT_TARGET_PATH", raising=False)
    _commit_on_main(
        repo, {"dbt_project.yml": "name: shop\nprofile: shop\ntarget-path: out\n"}
    )
    m = wh(repo)
    with pytest.raises(m.gates.GateError, match=r"wrote no out/manifest\.json"):
        m.base_states(
            repo, m.gates.load_config(repo), {".": repo / "p"}, "prod", Fake()
        )


def test_select_reads_the_ls_json_of_both_engines(repo):
    m = wh(repo)
    v2 = (
        '{"alias":"b","config":{"materialized":"view"},"database":"acme-ci","materialized":"view",'
        '"relation_name":"x","resource_type":"model","schema":"analytics_pr_0","unique_id":"model.shop.b"}'
    )
    run = Fake(lines=[ls_line("model.shop.a"), v2, "", "a log line that is not JSON"])
    nodes = m.select(
        repo, m.gates.load_config(repo), ".", repo / "p", repo / "state", run
    )
    assert [(n.unique_id, n.materialized) for n in nodes] == [
        ("model.shop.a", "table"),
        ("model.shop.b", "view"),
    ]
    argv = run.calls[0][0]
    assert argv[argv.index("--select") + 1] == "state:modified+" and "--quiet" in argv
    assert argv[argv.index("--output-keys") + 1 :][:7] == list(m.LS_KEYS)


def test_select_refuses_a_line_that_lacks_a_key(repo):
    m = wh(repo)
    run = Fake(lines=['{"unique_id": "model.shop.a", "schema": "s"}'])
    with pytest.raises(m.gates.GateError, match="dbt ls left out"):
        m.select(repo, m.gates.load_config(repo), ".", repo / "p", repo / "state", run)


def test_select_without_base_state_selects_every_node(repo):
    """Review Focus 1: a project new on this branch has no production state, so all of it is new."""
    m = wh(repo)
    run = Fake(lines=[ls_line("model.shop.a")])
    m.select(repo, m.gates.load_config(repo), ".", repo / "p", None, run)
    argv = run.calls[0][0]
    assert "--select" not in argv and "--state" not in argv


@pytest.mark.parametrize(
    ("schema", "database", "ok"),
    [
        ("analytics_pr_0", "acme-ci", True),
        ("analytics_pr_0_finance", "acme-ci", True),
        ("analytics_pr_01", "acme-ci", False),
        ("snapshots", "acme-ci", False),
        ("analytics_pr_0", "acme-prod", False),
    ],
)
def test_outside_keeps_only_the_pull_request_schemas(repo, schema, database, ok):
    m = wh(repo)
    nodes = [m.Node("model.shop.a", "model", database, schema, "a", "table", {})]
    assert (m.outside(nodes, "acme-ci", "analytics_pr_0") == []) is ok


def test_outside_ignores_tests_and_ephemeral_models(repo):
    m = wh(repo)
    nodes = [
        m.Node("test.shop.t", "test", "acme-ci", "dbt_test__audit", "t", "test", {}),
        m.Node("model.shop.e", "model", "acme-ci", "elsewhere", "e", "ephemeral", {}),
    ]
    assert m.outside(nodes, "acme-ci", "analytics_pr_0") == []


def test_guard_fails_on_a_snapshot_outside_the_pull_request_schemas(repo, capsys):
    """Review Focus 4: a legacy snapshot with target_schema escapes the CI schema."""
    m = wh(repo)
    run = Fake(
        lines=[
            ls_line("model.shop.a"),
            ls_line("snapshot.shop.s", "snapshot", schema="snapshots", mat="snapshot"),
        ]
    )
    errors = m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), run)
    assert errors == [
        (
            ".: snapshot snapshot.shop.s writes to acme-ci.snapshots, outside the pull request's schemas"
            " (acme-ci.analytics_pr_0 and analytics_pr_0_*): give it a schema through generate_schema_name,"
            " not a fixed one"
        )
    ]


def test_guard_passes_and_counts_the_relations(repo, capsys):
    m = wh(repo)
    run = Fake(
        lines=[
            ls_line("model.shop.a"),
            ls_line("test.shop.t", "test", schema="dbt_test__audit"),
        ]
    )
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), run) == []
    assert (
        "scaffold-dbt-guard: .: 1 relation(s), all in the pull request's schemas"
        in capsys.readouterr().out
    )


def test_guard_says_nothing_modified(repo, capsys):
    """Review Focus 2: a pull request that changes no model passes."""
    m = wh(repo)
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake()) == []
    assert "scaffold-dbt-guard: .: nothing modified" in capsys.readouterr().out


def test_guard_fails_without_a_byte_cap_on_demand(repo, monkeypatch):
    m = wh(repo)
    monkeypatch.setattr(
        m,
        "_bigquery_output",
        lambda w, database, schema: {
            "type": "bigquery",
            "project": database,
            "dataset": schema,
        },
    )
    errors = m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake())
    assert errors[0].startswith(".: the CI profile has no maximum_bytes_billed")


def test_guard_names_a_project_without_a_production_target(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(prod_targets={}))
    )
    m = wh(repo)
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake()) == [
        f".: no production target in {m.gates.CONFIG} (prod_targets): run scaffold.py update --answers"
    ]


def test_main_prints_errors_with_the_command_label(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(billed_tier=False))
    )
    assert wh(repo).main(["guard"]) == 1
    assert capsys.readouterr().out.startswith(
        "scaffold-dbt-guard: the billed tier is off"
    )


def test_main_stops_when_its_duckdb_is_not_the_gates_duckdb(repo, monkeypatch, capsys):
    """R-AC, Hardening 45: the make line installs the DuckDB that dbt_gates.py duckdb-version prints. A run outside
    make installs any DuckDB, so the script checks its own DuckDB first."""
    monkeypatch.chdir(repo)
    _duckdb_repo(repo)
    config = repo / "scripts/scaffold/dbt.yml"
    data = yaml.safe_load(config.read_text())
    config.write_text(yaml.safe_dump({**data, "duckdb_version": "9.9.9"}))
    assert wh(repo).main(["cleanup", "--pr", "7"]) == 1
    assert capsys.readouterr().out == (
        f"scaffold-dbt-cleanup: the warehouse script runs DuckDB {duckdb.__version__}, but the dbt gates run"
        " DuckDB 9.9.9 (versions from dbt.yml): run it through make, which installs the DuckDB of the gates\n"
    )
    # off the duckdb adapter, the DuckDB pin is not the warehouse script's business
    config.write_text(
        yaml.safe_dump(dbt_yml(billed_tier=False, duckdb_version="9.9.9"))
    )
    assert wh(repo).main(["guard"]) == 1
    assert "the billed tier is off" in capsys.readouterr().out


class Mem:
    """A fake warehouse client: relations maps (database, schema, name) to a row count, None for a view."""

    def __init__(self, relations=None, schemas=(), undroppable=()):
        self.relations = dict(relations or {})
        self.names = list(schemas)
        self.dropped = []
        self.shared = []
        self.undroppable = set(undroppable)

    def exists(self, database, schema, name):
        return (database, schema, name) in self.relations

    def row_count(self, database, schema, name):
        return self.relations.get((database, schema, name), None)

    def schemas(self, database):
        return list(self.names)

    def drop_schema(self, database, schema):
        if schema in self.undroppable:
            raise WH_GATE_ERROR(
                f"BigQuery: 403 Access Denied: Dataset {database}:{schema}"
            )
        self.dropped.append((database, schema))

    def share(self, database, schema, member):
        self.shared.append((schema, member))
        if schema not in self.names:
            self.names.append(schema)


def test_duckdb_client_lists_counts_and_drops(repo, tmp_path):
    path = tmp_path / "wh.duckdb"
    con = duckdb.connect(str(path))
    for sql in (
        "create schema analytics_pr_7",
        "create table analytics_pr_7.a as select 1 as x",
        "create schema analytics_pr_70",
        "create view analytics_pr_7.v as select 1 as x",
    ):
        con.execute(sql)
    con.close()
    c = wh(repo).DuckDBWarehouse(str(path))
    assert c.exists("wh", "analytics_pr_7", "a") and not c.exists(
        "wh", "analytics_pr_7", "b"
    )
    assert (
        c.row_count("wh", "analytics_pr_7", "a") == 1
        and c.row_count("wh", "analytics_pr_7", "b") is None
    )
    assert {"analytics_pr_7", "analytics_pr_70"} <= set(c.schemas("wh"))
    c.drop_schema("wh", "analytics_pr_7")
    assert "analytics_pr_7" not in c.schemas("wh") and "analytics_pr_70" in c.schemas(
        "wh"
    )


@pytest.mark.parametrize(
    ("names", "dropped"),
    [
        (
            [
                "analytics_pr_7",
                "analytics_pr_7_finance",
                "analytics_pr_70",
                "analytics",
                "analytics_pr_7x",
            ],
            ["analytics_pr_7", "analytics_pr_7_finance"],
        ),
        (["analytics"], []),
    ],
)
def test_cleanup_drops_only_this_pull_request(repo, names, dropped, capsys):
    """Review Focus 3 (A32): analytics_pr_70 belongs to PR 70, not PR 7."""
    m = wh(repo)
    mem = Mem(schemas=names)
    assert (
        m.cleanup(
            repo,
            m.gates.load_config(repo),
            m.load_wconfig(repo),
            "7",
            connect=lambda w: mem,
        )
        == []
    )
    assert [s for _, s in mem.dropped] == dropped
    assert (
        f"scaffold-dbt-cleanup: dropped {len(dropped)} schema(s)"
        in capsys.readouterr().out
    )


def test_sweep_drops_the_schemas_of_closed_pull_requests(repo, capsys):
    m = wh(repo)
    mem = Mem(
        schemas=[
            "analytics_pr_3",
            "analytics_pr_3_fin",
            "analytics_pr_7",
            "analytics_pr_70",
            "analytics",
        ]
    )
    m.sweep(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        {"7"},
        connect=lambda w: mem,
    )
    assert [s for _, s in mem.dropped] == [
        "analytics_pr_3",
        "analytics_pr_3_fin",
        "analytics_pr_70",
    ]
    # Hardening 30: the log names each dropped schema, as cleanup does, so an audit needs no warehouse read
    assert capsys.readouterr().out == (
        "scaffold-dbt-sweep: dropped 3 schema(s) of closed pull requests: analytics_pr_3,"
        " analytics_pr_3_fin, analytics_pr_70\n"
    )


def test_sweep_that_drops_nothing_names_no_schema(repo, capsys):
    m = wh(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert (
        m.sweep(repo, cfg, w, {"7"}, connect=lambda w: Mem(schemas=["analytics_pr_7"]))
        == []
    )
    assert capsys.readouterr().out == (
        "scaffold-dbt-sweep: dropped 0 schema(s) of closed pull requests\n"
    )


def test_main_refuses_a_sweep_list_that_is_not_numbers(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    assert wh(repo).main(["sweep", "--open", "7,abc"]) == 1
    assert (
        "scaffold-dbt-sweep: --open must list pull request numbers"
        in capsys.readouterr().out
    )


def test_main_refuses_a_build_without_a_pull_request_number(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)
    assert wh(repo).main(["build", "--pr", ""]) == 1
    assert "needs SCAFFOLD_PR" in capsys.readouterr().out


def _manifests(tmp_path, head_nodes, base_nodes):
    (tmp_path / "head").mkdir()
    (tmp_path / "base").mkdir()
    (tmp_path / "head/manifest.json").write_text(json.dumps({"nodes": head_nodes}))
    (tmp_path / "base/manifest.json").write_text(json.dumps({"nodes": base_nodes}))
    return tmp_path / "head", tmp_path / "base"


def test_missing_parents_names_a_deferred_parent_absent_in_production(repo, tmp_path):
    m = wh(repo)
    head, base = _manifests(
        tmp_path,
        {
            "model.shop.fct": {
                "depends_on": {"nodes": ["model.shop.stg", "source.shop.raw.o"]}
            }
        },
        {
            "model.shop.stg": {
                "database": "acme-prod",
                "schema": "analytics",
                "alias": "stg",
                "config": {"materialized": "view"},
            }
        },
    )
    nodes = [
        m.Node(
            "model.shop.fct", "model", "acme-ci", "analytics_pr_7", "fct", "table", {}
        )
    ]
    assert m.missing_parents(head, base, nodes, Mem()) == ["acme-prod.analytics.stg"]
    present = Mem({("acme-prod", "analytics", "stg"): 5})
    assert m.missing_parents(head, base, nodes, present) == []  # presence sibling


def test_presence_fails_an_empty_table_and_skips_views(repo, capsys):
    """Review Focus 5 (A34): a view is never counted, and an empty model can declare why."""
    m = wh(repo)
    nodes = [
        m.Node("model.shop.a", "model", "acme-ci", "s", "a", "table", {}),
        m.Node(
            "model.shop.b",
            "model",
            "acme-ci",
            "s",
            "b",
            "incremental",
            {"scaffold_allow_empty": "dev filter"},
        ),
        m.Node("model.shop.v", "model", "acme-ci", "s", "v", "view", {}),
        m.Node("test.shop.t", "test", "acme-ci", "s", "t", "test", {}),
    ]
    client = Mem({("acme-ci", "s", "a"): 0, ("acme-ci", "s", "b"): 0})
    assert m.presence(".", nodes, client) == [
        '.: model.shop.a is empty after the build: fix the model, or set meta: {scaffold_allow_empty: "<reason>"}'
    ]
    out = capsys.readouterr().out
    assert (
        "scaffold-dbt-build: .: presence checked 2 relation(s), skipped 1 view or ephemeral"
        in out
    )


def _build_fake(lines):
    """parse/ls write a manifest into --target-path; ls prints the selection; build and clone succeed."""
    return Fake(lines=lines)


def test_build_runs_guard_precheck_clone_build_and_presence_in_order(repo):
    m = wh(repo)
    run = _build_fake(
        [ls_line("model.shop.a", schema="analytics_pr_7", mat="incremental")]
    )
    client = Mem({("acme-ci", "analytics_pr_7", "a"): 3})
    assert (
        m.build(
            repo,
            m.gates.load_config(repo),
            m.load_wconfig(repo),
            "7",
            run,
            connect=lambda w: client,
        )
        == []
    )
    verbs = [
        next(v for v in ("parse", "ls", "clone", "build") if v in argv)
        for argv, _, _ in run.calls
        if any(v in argv for v in ("parse", "ls", "clone", "build"))
    ]
    assert verbs == ["parse", "ls", "clone", "build"]
    build = run.calls[-1][0]
    for flag in ("--defer", "--favor-state", "--state"):
        assert flag in build, flag
    assert build[build.index("--target") + 1] == "ci"


def test_build_on_v2_oss_skips_clone_and_says_so(repo, capsys):
    """A33: dbt clone fails on dbt-oss 2.0.5."""
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            dbt_yml(engine="v2-oss", dbt_version="2.0.5", adapter_version="")
        )
    )
    m = wh(repo)
    run = _build_fake([ls_line("model.shop.a", schema="analytics_pr_7")])
    m.build(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        run,
        connect=lambda w: Mem({("acme-ci", "analytics_pr_7", "a"): 1}),
    )
    assert not any("clone" in argv for argv, _, _ in run.calls)
    assert (
        "engine v2-oss has no dbt clone: incremental models build in full"
        in capsys.readouterr().out
    )


def test_build_skips_a_project_with_nothing_modified(repo, capsys):
    """Review Focus 2: no build and no query when the pull request changes no model."""
    m = wh(repo)
    run = _build_fake([])
    assert (
        m.build(
            repo,
            m.gates.load_config(repo),
            m.load_wconfig(repo),
            "7",
            run,
            connect=lambda w: Mem(),
        )
        == []
    )
    assert not any("build" in argv for argv, _, _ in run.calls)
    assert "scaffold-dbt-build: .: nothing modified" in capsys.readouterr().out


def test_build_stops_a_project_whose_relation_leaves_the_pull_request_schemas(repo):
    m = wh(repo)
    run = _build_fake(
        [ls_line("snapshot.shop.s", "snapshot", schema="snapshots", mat="snapshot")]
    )
    errors = m.build(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        run,
        connect=lambda w: Mem(),
    )
    assert "outside the pull request's schemas" in errors[0]
    assert not any("build" in argv for argv, _, _ in run.calls)


def test_build_without_base_state_builds_everything_without_defer(repo, capsys):
    """Review Focus 1: a project new on this branch."""
    (repo / "transform").mkdir()
    (repo / "transform/dbt_project.yml").write_text("name: t\nprofile: t\n")
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            dbt_yml(
                projects=["transform"],
                prod_targets={"transform": {"database": "acme-prod", "schema": "t"}},
            )
        )
    )
    m = wh(repo)
    run = _build_fake([ls_line("model.t.a", schema="t_pr_7")])
    m.build(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        run,
        connect=lambda w: Mem({("acme-ci", "t_pr_7", "a"): 1}),
    )
    build = run.calls[-1][0]
    assert "build" in build and "--defer" not in build and "--state" not in build
    assert (
        "scaffold-dbt-build: transform: new on this branch: building every node, without defer"
        in capsys.readouterr().out
    )


def test_live_prints_the_output_as_it_runs_and_keeps_it(repo, capfd):
    m = wh(repo)
    r = m.LIVE(
        [sys.executable, "-c", "print('1 of 2 OK'); print('2 of 2 OK')"], repo, {}
    )
    assert r.returncode == 0
    assert r.stdout == "1 of 2 OK\n2 of 2 OK\n"
    assert "1 of 2 OK\n2 of 2 OK\n" in capfd.readouterr().out


def test_live_names_a_missing_program(repo):
    m = wh(repo)
    r = m.LIVE(["no-such-program-scaffold"], repo, {})
    assert r.returncode == 127 and "cannot run no-such-program-scaffold" in r.stdout


def test_build_runs_the_dbt_steps_through_live_and_ls_through_run(repo):
    m = wh(repo)
    run = _build_fake(
        [ls_line("model.shop.a", schema="analytics_pr_7", mat="incremental")]
    )
    live = Fake()
    client = Mem({("acme-ci", "analytics_pr_7", "a"): 3})
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: client, live=live) == []
    assert [
        next(v for v in ("clone", "build") if v in a) for a, _, _ in live.calls
    ] == ["clone", "build"]
    assert not any("clone" in a or "build" in a for a, _, _ in run.calls)


def test_build_runs_changed_tests_when_no_model_changed(repo, capsys):
    m = wh(repo)
    run = _build_fake([ls_line("test.shop.not_null_a_id", rtype="test", mat="test")])
    client = Mem()
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: client) == []
    out = capsys.readouterr().out
    assert "no model changed: running 1 changed test(s) against production" in out
    builds = [a for a, _, _ in run.calls if "build" in a]
    assert len(builds) == 1
    for flag in ("--defer", "--favor-state", "--state"):
        assert flag in builds[0], flag
    assert not any("clone" in a for a, _, _ in run.calls)


# R6, checked 2026-10-06: real `dbt ls` unit_test lines. Neither engine prints config.materialized, and dbt-core
# also leaves out database and alias.
UT_V1 = (
    '{"unique_id": "unit_test.probe.customer_rank.ut_customer_rank", "resource_type": "unit_test",'
    ' "schema": "analytics_pr_7", "config": {"tags": [], "meta": {}, "enabled": true, "static_analysis": null}}'
)
UT_V2 = (
    '{"alias":"ut_customer_rank","config":{"enabled":true,"static_analysis":"baseline","tags":[]},'
    '"database":"p2","resource_type":"unit_test","schema":"analytics_pr_7",'
    '"unique_id":"unit_test.probe.customer_rank.ut_customer_rank"}'
)


@pytest.mark.parametrize(
    ("line", "database", "alias"),
    [(UT_V1, "", ""), (UT_V2, "p2", "ut_customer_rank")],
    ids=["v1", "v2-oss"],
)
def test_select_reads_a_unit_test_line_of_both_engines(repo, line, database, alias):
    m = wh(repo)
    run = Fake(lines=[ls_line("model.shop.a"), line])
    nodes = m.select(
        repo, m.gates.load_config(repo), ".", repo / "p", repo / "state", run
    )
    assert nodes[0].unique_id == "model.shop.a" and nodes[0].materialized == "table"
    assert nodes[1] == m.Node(
        "unit_test.probe.customer_rank.ut_customer_rank",
        "unit_test",
        database,
        "analytics_pr_7",
        alias,
        "unit_test",
        {},
    )


def test_select_still_refuses_a_model_line_without_materialized(repo):
    m = wh(repo)
    line = json.loads(ls_line("model.shop.a"))
    line["config"] = {"meta": {}}
    run = Fake(lines=[json.dumps(line)])
    with pytest.raises(m.gates.GateError, match="config.materialized"):
        m.select(repo, m.gates.load_config(repo), ".", repo / "p", repo / "state", run)


def test_select_refuses_a_unit_test_line_without_unique_id(repo):
    m = wh(repo)
    run = Fake(lines=['{"resource_type": "unit_test", "schema": "s"}'])
    with pytest.raises(m.gates.GateError, match="left out unique_id"):
        m.select(repo, m.gates.load_config(repo), ".", repo / "p", repo / "state", run)


def test_build_runs_a_changed_unit_test_when_no_model_changed(repo, capsys):
    m = wh(repo)
    run = _build_fake([UT_V1])
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: Mem()) == []
    out = capsys.readouterr().out
    assert "nothing modified" not in out
    assert "no model changed: running 1 changed test(s) against production" in out
    builds = [a for a, _, _ in run.calls if "build" in a]
    assert len(builds) == 1 and "--defer" in builds[0]


def test_test_only_build_shares_the_ci_schema_before_and_the_audit_schema_after(
    repo, monkeypatch
):
    monkeypatch.setenv("SCAFFOLD_WIF_PROVIDER", PROVIDER)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    m = wh(repo)
    run = _build_fake([ls_line("test.shop.not_null_a_id", rtype="test", mat="test")])
    client = Mem()
    shared_before_dbt = []

    def live(argv, cwd, env):
        shared_before_dbt.extend(s for s, _ in client.shared)
        client.names.append("analytics_pr_7_dbt_test__audit")  # dbt makes it
        return subprocess.CompletedProcess(argv, 0, "", "")

    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: client, live=live) == []
    assert shared_before_dbt == ["analytics_pr_7"]
    after = [s for s, _ in client.shared[len(shared_before_dbt) :]]
    assert after == ["analytics_pr_7", "analytics_pr_7_dbt_test__audit"]
    assert all(member == MEMBER for _, member in client.shared)


def test_live_keeps_stdout_and_stderr_of_a_failing_step(repo):
    m = wh(repo)
    code = (
        "import sys; print('out line'); print('err line', file=sys.stderr); sys.exit(2)"
    )
    r = m.LIVE([sys.executable, "-c", code], repo, {})
    assert r.returncode == 2
    assert "out line" in r.stdout and "err line" in r.stdout


def _fake_google(monkeypatch, failure):
    """The dev environment has no google-cloud-bigquery: fake modules, so the error path of BigQueryWarehouse runs
    offline. failure "credentials": Client() fails as it does without credentials. failure "refresh": Client()
    works and the first API call fails its token exchange, as a broken keyless (WIF) login does."""

    class GoogleAPIError(Exception):
        pass

    class NotFound(GoogleAPIError):
        pass

    class GoogleAuthError(Exception):
        pass

    class DefaultCredentialsError(GoogleAuthError):
        pass

    class RefreshError(GoogleAuthError):
        pass

    class Client:
        def __init__(self, **kw):
            if failure == "credentials":
                raise DefaultCredentialsError(
                    "Your default credentials were not found."
                )

        def list_datasets(self, project):
            raise RefreshError("Unable to acquire impersonated credentials")

    modules = {
        "google": types.ModuleType("google"),
        "google.cloud": types.ModuleType("google.cloud"),
        "google.cloud.bigquery": types.ModuleType("google.cloud.bigquery"),
        "google.api_core": types.ModuleType("google.api_core"),
        "google.api_core.exceptions": types.ModuleType("google.api_core.exceptions"),
        "google.auth": types.ModuleType("google.auth"),
        "google.auth.exceptions": types.ModuleType("google.auth.exceptions"),
    }
    modules["google.cloud.bigquery"].Client = Client
    modules["google.cloud"].bigquery = modules["google.cloud.bigquery"]
    modules["google.api_core.exceptions"].GoogleAPIError = GoogleAPIError
    modules["google.api_core.exceptions"].NotFound = NotFound
    modules["google.auth.exceptions"].GoogleAuthError = GoogleAuthError
    modules["google.auth.exceptions"].DefaultCredentialsError = DefaultCredentialsError
    modules["google.auth.exceptions"].RefreshError = RefreshError
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("credentials", "Your default credentials were not found."),
        ("refresh", "Unable to acquire impersonated credentials"),
    ],
)
def test_main_prints_a_google_error_as_one_line(
    repo, monkeypatch, capsys, failure, message
):
    """No credentials, or a failed token exchange, is an error line, not a traceback."""
    monkeypatch.chdir(repo)
    _fake_google(monkeypatch, failure)
    assert wh(repo).main(["cleanup", "--pr", "7"]) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"scaffold-dbt-cleanup: BigQuery: {message}")
    assert len(out.splitlines()) == 1


# Fix round 1 (review of Tasks 1 and 2)


def _commit_on_main(repo, files):
    """Add files to the base branch, so they exist on the merge base, then branch off again."""
    subprocess.run(["git", "switch", "-q", "main"], cwd=repo, check=True)
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run([*G, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*G, "commit", "-qm", "mesh"], cwd=repo, check=True)
    subprocess.run(["git", "switch", "-qc", "mesh-feature"], cwd=repo, check=True)


MESH = {
    "core/dbt_project.yml": "name: core\nprofile: core\n",
    "mkt/dbt_project.yml": "name: mkt\nprofile: mkt\n",
    "mkt/dependencies.yml": "projects:\n  - name: core\n",
    "mkt/dbt_loom.config.yml": "manifests:\n  - name: core\n    type: file\n    config:\n"
    "      path: ../core/target/manifest.json\n",
    "scripts/scaffold/dbt.yml": yaml.safe_dump(
        dbt_yml(
            projects=["mkt", "core"],
            prod_targets={
                "core": {"database": "acme-prod", "schema": "core"},
                "mkt": {"database": "acme-prod", "schema": "mkt"},
            },
        )
    ),
}


class LoomFake(Fake):
    """dbt-loom: a parse or ls of mkt fails unless core's target/manifest.json exists next to it."""

    def __call__(self, argv, cwd, env):
        upstream = Path(cwd).parent / "core/target/manifest.json"
        if Path(cwd).name == "mkt" and not upstream.is_file():
            self.calls.append((argv, cwd, env))
            return subprocess.CompletedProcess(
                argv, 1, f"dbt-loom: {upstream} not found", ""
            )
        return super().__call__(argv, cwd, env)


def test_base_states_parses_a_mesh_upstream_first_in_one_worktree(repo):
    """Review Important 1: the downstream base parse reads the upstream's target/manifest.json. The billed tier
    refuses mesh in v0.4.0 (R11), but base_states keeps the order a later release builds on."""
    _commit_on_main(repo, MESH)
    m = wh(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    profiles = {
        p: m.write_warehouse_profiles(repo, cfg, w, p, "0") for p in ("core", "mkt")
    }
    run = LoomFake()
    states = m.base_states(repo, cfg, profiles, "prod", run)
    parses = [Path(cwd) for argv, cwd, _ in run.calls if "parse" in argv]
    assert [p.name for p in parses] == ["core", "mkt"]
    assert all(m.BASE_TREE.as_posix() in p.as_posix() for p in parses)
    assert len({p.parent for p in parses}) == 1  # one worktree for the whole run
    for proj in ("core", "mkt"):
        assert states[proj] == (repo / m.WAREHOUSE_PROFILES / proj / "state").resolve()
        assert (states[proj] / "manifest.json").is_file()
    assert _worktrees(repo).count("\n") == 1


MESH_REFUSAL = (
    "mkt: the billed tier does not support dbt mesh (cross-project refs) in this release:"
    " the free gates still run"
)


def test_guard_skips_a_mesh_repository_without_a_dbt_call(repo, capsys):
    """Rulings R11 and R17: the guard is a free gate in make scaffold-ci, so it skips a mesh with a note."""
    _commit_on_main(repo, MESH)
    m = wh(repo)
    run = Fake()
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.guard(repo, cfg, w, run) == []
    assert run.calls == []
    assert (
        "scaffold-dbt-guard: mkt: skipped: the billed tier does not support dbt mesh"
        " (cross-project refs) in this release" in capsys.readouterr().out
    )


def test_build_refuses_a_mesh_repository_without_a_dbt_call(repo):
    _commit_on_main(repo, MESH)
    m = wh(repo)
    run = Fake()
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: Mem()) == [MESH_REFUSAL]
    assert run.calls == []


def test_build_checks_the_byte_cap_before_any_dbt_call(repo, monkeypatch):
    """Review Important 2: build refuses an on-demand CI profile without maximum_bytes_billed."""
    m = wh(repo)
    monkeypatch.setattr(
        m,
        "_bigquery_output",
        lambda w, database, schema: {"type": "bigquery", "project": database},
    )
    run = _build_fake([ls_line("model.shop.a", schema="analytics_pr_7")])
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    errors = m.build(repo, cfg, w, "7", run, connect=lambda w: Mem())
    assert errors[0].startswith(".: the CI profile has no maximum_bytes_billed")
    assert run.calls == []


def test_build_keeps_the_errors_of_every_project(repo):
    """Review Important 3: a GateError in one project does not drop another's errors."""
    for proj in ("a", "b"):
        (repo / proj).mkdir()
        (repo / proj / "dbt_project.yml").write_text(f"name: {proj}\nprofile: {proj}\n")
    targets = {p: {"database": "acme-prod", "schema": p} for p in ("a", "b")}
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(projects=["a", "b"], prod_targets=targets))
    )
    m = wh(repo)

    def run(argv, cwd, env):
        if "ls" in argv and Path(cwd).name == "a":
            return subprocess.CompletedProcess(argv, 2, "Compilation Error", "")
        out = ls_line("model.b.x", schema="b_pr_7") if "ls" in argv else ""
        return subprocess.CompletedProcess(argv, 0, out, "")

    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    client = Mem({("acme-ci", "b_pr_7", "x"): 0})
    errors = m.build(repo, cfg, w, "7", run, connect=lambda w: client)
    assert errors == [
        "a: dbt ls failed: Compilation Error",
        (
            "b: model.b.x is empty after the build: fix the model,"
            ' or set meta: {scaffold_allow_empty: "<reason>"}'
        ),
    ]


def test_select_refuses_output_without_a_json_line(repo):
    """Review Minor 1: a changed engine output must not pass as "nothing modified"."""
    m = wh(repo)
    run = Fake(lines=["model.shop.a", "model.shop.b"])
    with pytest.raises(m.gates.GateError, match="printed no JSON line.*model.shop.a"):
        m.select(repo, m.gates.load_config(repo), ".", repo / "p", None, run)


def test_select_refuses_a_line_without_config_materialized(repo):
    """Review Minor 2: a node without config.materialized must not be skipped as a view."""
    m = wh(repo)
    line = json.loads(ls_line("model.shop.a"))
    line["config"] = {"meta": {}}
    run = Fake(lines=[json.dumps(line)])
    with pytest.raises(m.gates.GateError, match="left out config.materialized"):
        m.select(repo, m.gates.load_config(repo), ".", repo / "p", None, run)


@pytest.mark.parametrize("command", ["cleanup", "sweep"])
def test_cleanup_and_sweep_name_a_project_without_a_production_target(repo, command):
    """Review Minor 4: a project without prod_targets is an error, not a silent skip."""
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(dbt_yml(projects=[".", "transform"]))
    )
    m = wh(repo)
    mem = Mem(schemas=["analytics_pr_7", "analytics_pr_3"])
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    if command == "cleanup":
        errors = m.cleanup(repo, cfg, w, "7", connect=lambda w: mem)
    else:
        errors = m.sweep(repo, cfg, w, {"7"}, connect=lambda w: mem)
    assert errors == [
        (
            f"transform: no production target in {m.gates.CONFIG} (prod_targets):"
            " run scaffold.py update --answers"
        )
    ]
    assert mem.dropped  # the project with a target is still cleaned


def test_the_duckdb_profile_and_client_open_the_same_file(repo):
    """Review Minor 6: a relative ci_database resolves against the repository, once."""
    (repo / "transform").mkdir()
    (repo / "transform/dbt_project.yml").write_text("name: t\nprofile: t\n")
    targets = {"transform": {"database": "wh", "schema": "t"}}
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            dbt_yml(
                adapter="duckdb",
                ci_database="wh.duckdb",
                projects=["transform"],
                prod_targets=targets,
            )
        )
    )
    m = wh(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    expected = str((repo / "wh.duckdb").resolve())
    assert w.ci_database == expected
    folder = m.write_warehouse_profiles(repo, cfg, w, "transform", "7")
    outputs = yaml.safe_load((folder / "profiles.yml").read_text())["t"]["outputs"]
    assert outputs["ci"]["path"] == outputs["prod"]["path"] == expected
    assert m.adapter_for(cfg).connect(w).path == expected
    assert m.adapter_for(cfg).ci_database(w) == "wh"


# v0.5.0 Task 2: the adapter table carries every part that differs per warehouse


def _duckdb_repo(repo):
    targets = {".": {"database": "wh", "schema": "analytics"}}
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            dbt_yml(adapter="duckdb", ci_database="wh.duckdb", prod_targets=targets)
        )
    )
    return wh(repo)


def test_the_adapter_table_carries_the_bigquery_parts(repo):
    m = wh(repo)
    bq, duck = m.ADAPTERS["bigquery"], m.ADAPTERS["duckdb"]
    assert bq.member_note is True and duck.member_note is False
    assert bq.clone is True and duck.clone is True
    assert duck.member({}) is None
    env = {"SCAFFOLD_WIF_PROVIDER": PROVIDER, "GITHUB_REPOSITORY": "acme/shop"}
    assert bq.member(env) == MEMBER
    assert (
        bq.self_check(Path("."), None, None, None)
        == []
        == duck.self_check(Path("."), None, None, None)
    )


def test_build_prints_no_member_only_when_the_adapter_asks(repo, capsys):
    m = _duckdb_repo(repo)
    run = _build_fake([ls_line("model.shop.a", schema="analytics_pr_7", database="wh")])
    client = Mem({("wh", "analytics_pr_7", "a"): 1})
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: client) == []
    assert m.NO_MEMBER not in capsys.readouterr().out


def test_build_runs_the_self_check_after_connect_and_before_dbt(repo, monkeypatch):
    m = _duckdb_repo(repo)
    calls = []

    def check(root, cfg, w, client):
        calls.append(("check", client))
        return ["stop"]

    monkeypatch.setattr(m, "_no_check", check)
    client = Mem()

    def connect(w):
        calls.append(("connect", None))
        return client

    run = _build_fake([ls_line("model.shop.a", schema="analytics_pr_7", database="wh")])
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    errors = m.build(repo, cfg, w, "7", run, connect=connect)
    assert errors == ["stop"] and run.calls == []
    assert calls == [("connect", None), ("check", client)]


def test_build_skips_clone_when_the_adapter_has_none(repo, monkeypatch):
    m = wh(repo)
    no_clone = dataclasses.replace(m.ADAPTERS["bigquery"], clone=False)
    monkeypatch.setitem(m.ADAPTERS, "bigquery", no_clone)
    run = _build_fake(
        [ls_line("model.shop.a", schema="analytics_pr_7", mat="incremental")]
    )
    client = Mem({("acme-ci", "analytics_pr_7", "a"): 3})
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: client) == []
    assert not any("clone" in argv for argv, _, _ in run.calls)
    assert any("build" in argv for argv, _, _ in run.calls)


def test_bigquery_cost_errors_checks_on_demand_only(repo):
    m = wh(repo)
    cfg = m.gates.load_config(repo)
    folder = repo / "p"
    folder.mkdir()
    (folder / "profiles.yml").write_text(
        yaml.safe_dump({"shop": {"outputs": {"ci": {"type": "bigquery"}}}})
    )
    w = m.load_wconfig(repo)
    assert m.ADAPTERS["bigquery"].cost_errors(cfg, w, ".", folder) == [
        ".: the CI profile has no maximum_bytes_billed: every billed run needs a cost limit"
    ]
    editions = dataclasses.replace(w, billing="editions")
    assert m.ADAPTERS["bigquery"].cost_errors(cfg, editions, ".", folder) == []
    assert m.ADAPTERS["duckdb"].cost_errors(cfg, w, ".", folder) == []


# v0.4.1 Task 1: the sweep can drop pull request datasets

PROVIDER = "projects/123456789012/locations/global/workloadIdentityPools/ci-pool/providers/github"
MEMBER = (
    "principalSet://iam.googleapis.com/projects/123456789012/locations/global/"
    "workloadIdentityPools/ci-pool/attribute.repository/acme/shop"
)


@pytest.mark.parametrize(
    ("provider", "member"),
    [
        (PROVIDER, MEMBER),
        ("//iam.googleapis.com/" + PROVIDER, MEMBER),
        (PROVIDER + "\n", MEMBER),
        ("", None),
    ],
)
def test_ci_member(repo, provider, member):
    m = wh(repo)
    env = {"SCAFFOLD_WIF_PROVIDER": provider, "GITHUB_REPOSITORY": "acme/shop"}
    assert m.ci_member(env) == member


@pytest.mark.parametrize(
    "env",
    [
        {
            "SCAFFOLD_WIF_PROVIDER": "ci@acme.iam.gserviceaccount.com",
            "GITHUB_REPOSITORY": "acme/shop",
        },
        {"SCAFFOLD_WIF_PROVIDER": PROVIDER},  # no GITHUB_REPOSITORY
    ],
)
def test_ci_member_refuses_another_form(repo, env):
    m = wh(repo)
    with pytest.raises(
        m.gates.GateError,
        match="projects/<number>/locations/global/workloadIdentityPools",
    ):
        m.ci_member(env)


def test_with_owner_adds_the_entry_once(repo):
    m = wh(repo)
    defaults = [{"role": "WRITER", "specialGroup": "projectWriters"}]
    added = m.with_owner(defaults, MEMBER)
    assert added == [*defaults, {"role": "OWNER", "iamMember": MEMBER}]
    assert m.with_owner(added, MEMBER) is None  # already there: no update call
    reader = [{"role": "READER", "iamMember": MEMBER}]
    assert m.with_owner(reader, MEMBER) == [
        *reader,
        {"role": "OWNER", "iamMember": MEMBER},
    ]


def test_build_shares_every_pull_request_schema_before_and_after_dbt(repo, monkeypatch):
    monkeypatch.setenv("SCAFFOLD_WIF_PROVIDER", PROVIDER)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    m = wh(repo)
    run = _build_fake([ls_line("model.shop.a", schema="analytics_pr_7_fin")])

    class AuditMem(Mem):
        """dbt makes the test audit schema during the build: the second pass must find it."""

        def schemas(self, database):
            return [*self.names, "analytics_pr_7_dbt_test__audit", "analytics_pr_70"]

    client = AuditMem({("acme-ci", "analytics_pr_7_fin", "a"): 1})
    errors = m.build(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        run,
        connect=lambda w: client,
    )
    assert errors == []
    before = [s for s, _ in client.shared[:2]]
    assert before == ["analytics_pr_7", "analytics_pr_7_fin"]
    after = {s for s, _ in client.shared[2:]}
    assert after == {
        "analytics_pr_7",
        "analytics_pr_7_fin",
        "analytics_pr_7_dbt_test__audit",
    }
    # never analytics_pr_70, never production
    assert all(member == MEMBER for _, member in client.shared)


def test_build_shares_after_a_failed_dbt_step(repo, monkeypatch):
    monkeypatch.setenv("SCAFFOLD_WIF_PROVIDER", PROVIDER)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    m = wh(repo)
    run = Fake(
        lines=[ls_line("model.shop.a", schema="analytics_pr_7")],
        fail={"build": (2, "boom")},
    )
    client = Mem()
    errors = m.build(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        run,
        connect=lambda w: client,
    )
    assert errors and "dbt build failed" in errors[0]
    assert ("analytics_pr_7", MEMBER) in client.shared[1:]  # the pass after dbt ran


def test_build_without_a_provider_shares_nothing_and_says_so(repo, monkeypatch, capsys):
    monkeypatch.delenv("SCAFFOLD_WIF_PROVIDER", raising=False)
    m = wh(repo)
    run = _build_fake([ls_line("model.shop.a", schema="analytics_pr_7")])
    client = Mem({("acme-ci", "analytics_pr_7", "a"): 1})
    assert (
        m.build(
            repo,
            m.gates.load_config(repo),
            m.load_wconfig(repo),
            "7",
            run,
            connect=lambda w: client,
        )
        == []
    )
    assert client.shared == []
    out = capsys.readouterr().out
    assert "SCAFFOLD_WIF_PROVIDER is not set" in out
    assert "make scaffold-dbt-cleanup" in out


def test_build_refuses_a_bad_provider_before_any_dbt_call(repo, monkeypatch):
    monkeypatch.setenv("SCAFFOLD_WIF_PROVIDER", "ci@acme.iam.gserviceaccount.com")
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/shop")
    m = wh(repo)
    run = _build_fake([])
    # main prints it as one line
    with pytest.raises(m.gates.GateError, match="SCAFFOLD_WIF_PROVIDER"):
        m.build(
            repo,
            m.gates.load_config(repo),
            m.load_wconfig(repo),
            "7",
            run,
            connect=lambda w: Mem(),
        )
    assert run.calls == []


def test_sweep_drops_the_rest_and_names_a_schema_it_cannot_drop(repo, capsys):
    m = wh(repo)
    mem = Mem(
        schemas=["analytics_pr_3", "analytics_pr_4", "analytics_pr_5"],
        undroppable={"analytics_pr_4"},
    )
    errors = m.sweep(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        set(),
        connect=lambda w: mem,
    )
    assert [s for _, s in mem.dropped] == ["analytics_pr_3", "analytics_pr_5"]
    assert len(errors) == 1
    assert errors[0].startswith("analytics_pr_4: cannot drop it: BigQuery: 403")
    assert "made in a local run" in errors[0]
    assert "dropped 2 schema(s)" in capsys.readouterr().out


def test_cleanup_drops_the_rest_and_names_a_schema_it_cannot_drop(repo):
    m = wh(repo)
    mem = Mem(
        schemas=["analytics_pr_7", "analytics_pr_7_fin"], undroppable={"analytics_pr_7"}
    )
    errors = m.cleanup(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        connect=lambda w: mem,
    )
    assert [s for _, s in mem.dropped] == ["analytics_pr_7_fin"]
    assert len(errors) == 1 and errors[0].startswith("analytics_pr_7: cannot drop it")


def _fake_bigquery_share(monkeypatch, existing):
    """google-cloud-bigquery is not in the dev environment: fakes for get/create/update_dataset. existing is the
    access list of a dataset that exists, or None for a missing dataset."""
    calls = []

    class GoogleAPIError(Exception):
        pass

    class NotFound(GoogleAPIError):
        pass

    class AccessEntry:
        def __init__(self, d):
            self.d = d

        @classmethod
        def from_api_repr(cls, d):
            return cls(dict(d))

        def to_api_repr(self):
            return dict(self.d)

    class Dataset:
        def __init__(self, ref):
            self.ref, self.location, self.access_entries = ref, None, []

    class Client:
        def __init__(self, **kw):  # BigQueryWarehouse passes project and location
            pass

        def get_dataset(self, ref):
            calls.append(("get", ref))
            if existing is None and not any(c[0] == "create" for c in calls):
                raise NotFound(ref)
            ds = Dataset(ref)
            ds.access_entries = [AccessEntry(e) for e in (existing or [])]
            return ds

        def create_dataset(self, ds, exists_ok):
            calls.append(("create", ds.ref, ds.location, exists_ok))
            return ds

        def update_dataset(self, ds, fields):
            calls.append(
                ("update", ds.ref, [e.to_api_repr() for e in ds.access_entries], fields)
            )
            return ds

    bq = types.ModuleType("google.cloud.bigquery")
    bq.AccessEntry, bq.Dataset, bq.Client = AccessEntry, Dataset, Client
    exc = types.ModuleType("google.api_core.exceptions")
    exc.NotFound, exc.GoogleAPIError = NotFound, GoogleAPIError
    auth = types.ModuleType("google.auth.exceptions")
    auth.GoogleAuthError = type("GoogleAuthError", (Exception,), {})
    for name, mod in {
        "google": types.ModuleType("google"),
        "google.cloud": types.ModuleType("google.cloud"),
        "google.cloud.bigquery": bq,
        "google.api_core": types.ModuleType("google.api_core"),
        "google.api_core.exceptions": exc,
        "google.auth": types.ModuleType("google.auth"),
        "google.auth.exceptions": auth,
    }.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return calls


@pytest.mark.parametrize(
    "existing", [None, [{"role": "OWNER", "specialGroup": "projectOwners"}]]
)
def test_bigquery_share_creates_a_missing_dataset_and_adds_the_owner(
    repo, monkeypatch, existing
):
    calls = _fake_bigquery_share(monkeypatch, existing)
    m = wh(repo)
    client = m.BigQueryWarehouse(m.load_wconfig(repo))
    client.share("acme-ci", "analytics_pr_7", MEMBER)
    creates = [c for c in calls if c[0] == "create"]
    assert creates == (
        [("create", "acme-ci.analytics_pr_7", "EU", True)] if existing is None else []
    )
    update = [c for c in calls if c[0] == "update"]
    assert update[-1][2][-1] == {"role": "OWNER", "iamMember": MEMBER}
    assert update[-1][3] == ["access_entries"]


# Task 3 (v0.4.1): a pull request can switch the dbt engine


def test_base_states_accepts_a_lock_that_deps_rewrites(repo):
    """Probe 2 (v0.4.1): the head's engine rewrites the base's lock in the throwaway worktree. That is not stale."""
    _commit_on_main(repo, {**PACKAGES})
    m = wh(repo)

    class Rewrites(Fake):
        def __call__(self, argv, cwd, env):
            if "deps" in argv:
                (Path(cwd) / "package-lock.yml").write_text(
                    "packages: []\nsha1_hash: other\n"
                )
            return super().__call__(argv, cwd, env)

    run = Rewrites()
    cfg = m.gates.load_config(repo)
    folder = m.write_warehouse_profiles(repo, cfg, m.load_wconfig(repo), ".", "0")
    states = m.base_states(repo, cfg, {".": folder}, "prod", run)
    assert states["."] is not None


def test_head_deps_run_before_the_base_worktree(repo):
    """C6: HEAD's dbt_packages exist before base_states, so a matching lock is reused on the first run."""
    _commit_on_main(repo, {**PACKAGES})
    m = wh(repo)
    run = _build_fake([])
    m.build(
        repo,
        m.gates.load_config(repo),
        m.load_wconfig(repo),
        "7",
        run,
        connect=lambda w: Mem(),
    )
    cwds = [Path(cwd) for argv, cwd, _ in run.calls if "deps" in argv]
    assert cwds and cwds[0] == repo  # the first deps call is at HEAD


def test_reuse_packages_falls_back_to_deps_when_the_copy_fails(
    repo, monkeypatch, tmp_path
):
    m = wh(repo)
    (repo / "dbt_packages/dbt_utils").mkdir(parents=True)
    tree = tmp_path / "tree"
    tree.mkdir()

    def broken(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(m.shutil, "copytree", broken)
    m._reuse_packages(repo, tree, ".")  # no traceback
    assert not (tree / "dbt_packages").exists()


def test_guard_names_every_project_it_skips_for_mesh(repo, capsys):
    """The parked minor: core has no cross-project ref, but the guard skips it too. Each skipped project gets a line."""
    _commit_on_main(repo, MESH)
    m = wh(repo)
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake()) == []
    out = capsys.readouterr().out
    assert (
        "scaffold-dbt-guard: mkt: skipped: the billed tier does not support dbt mesh"
        in out
    )
    assert (
        "scaffold-dbt-guard: core: skipped, because another project in this repository"
        " uses dbt mesh" in out
    )


def test_head_deps_keeps_a_bad_package_file_to_its_project(repo):
    """A GateError in one project stops that project only, also in the HEAD deps step."""
    (repo / "packages.yml").write_text("packages: [\n")
    m = wh(repo)
    errors = m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake())
    assert len(errors) == 1 and "packages.yml: not valid YAML" in errors[0]


# v0.5.0 Task 4: the Fabric adapter, its client and the egress record check

FABRIC_HOST = "abc-def.datawarehouse.fabric.microsoft.com"
FABRIC_TARGETS = {".": {"database": "acme_prod_wh", "schema": "analytics"}}
FABRIC_ENV = {
    "GITHUB_ACTIONS": "true",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://token.actions.example/x?api-version=2.0",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "eyJ-not-a-real-token",
    "SCAFFOLD_FABRIC_TENANT_ID": "11111111-2222-3333-4444-555555555555",
    "SCAFFOLD_FABRIC_CLIENT_ID": "66666666-7777-8888-9999-000000000000",
}


def _fabric_repo(repo):
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            dbt_yml(
                adapter="fabric",
                adapter_version="1.12.0",
                ci_database="acme_ci_wh",
                prod_targets=FABRIC_TARGETS,
                fabric_sql_host=FABRIC_HOST,
            )
        )
    )
    return wh(repo)


def test_fabric_output_in_a_job_uses_workload_identity_through_env_var(
    repo, monkeypatch
):
    m = _fabric_repo(repo)
    for k, v in FABRIC_ENV.items():
        monkeypatch.setenv(k, v)
    w = m.load_wconfig(repo)
    out = m._fabric_output(w, "acme_ci_wh", "analytics_pr_7")
    assert out["type"] == "fabric"
    assert out["authentication"] == "workload_identity"
    assert out["tenant_id"] == "{{ env_var('SCAFFOLD_FABRIC_TENANT_ID') }}"
    assert out["client_id"] == "{{ env_var('SCAFFOLD_FABRIC_CLIENT_ID') }}"
    assert out["federated_token_url"] == (
        "{{ env_var('ACTIONS_ID_TOKEN_REQUEST_URL') }}&audience=api://AzureADTokenExchange"
    )
    assert out["federated_token_header"] == (
        "bearer {{ env_var('ACTIONS_ID_TOKEN_REQUEST_TOKEN') }}"
    )
    dumped = yaml.safe_dump(out)
    assert "eyJ" not in dumped  # no literal token
    assert FABRIC_ENV["SCAFFOLD_FABRIC_TENANT_ID"] not in dumped  # no resolved value
    assert out["host"] == w.sql_host and out["query_timeout"] == 1200
    assert (out["database"], out["schema"]) == ("acme_ci_wh", "analytics_pr_7")


def test_guard_writes_the_cli_profile_without_a_token(repo, monkeypatch):
    """The scaffold-ci job: GITHUB_ACTIONS is set, but the job has no OIDC token and no Fabric variables."""
    m = _fabric_repo(repo)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert m.fabric_login({"GITHUB_ACTIONS": "true"}) == "CLI"
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.guard(repo, cfg, w, Fake()) == []
    profile = yaml.safe_load(
        (repo / m.WAREHOUSE_PROFILES / "root/profiles.yml").read_text()
    )["shop"]
    for name in ("ci", "prod"):
        out = profile["outputs"][name]
        assert out["authentication"] == "CLI", name
        assert not {"tenant_id", "client_id", "federated_token_url"} & set(out), name
    assert profile["outputs"]["ci"]["database"] == "acme_ci_wh"
    assert profile["outputs"]["prod"]["database"] == "acme_prod_wh"


def test_guard_writes_the_cli_profile_in_a_job_with_an_oidc_token(
    repo, monkeypatch, capsys
):
    """Hardening 27: a team job with `id-token: write` and no SCAFFOLD_FABRIC_* variables. The guard only parses,
    so it writes the CLI login form and passes. The build in the same job still stops with the named error."""
    m = _fabric_repo(repo)
    for k, v in FABRIC_ENV.items():
        if k in m.FABRIC_VARS:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.guard(repo, cfg, w, Fake()) == []
    profile = yaml.safe_load(
        (repo / m.WAREHOUSE_PROFILES / "root/profiles.yml").read_text()
    )["shop"]
    for name in ("ci", "prod"):
        out = profile["outputs"][name]
        assert out["authentication"] == "CLI", name
        assert not {"tenant_id", "client_id", "federated_token_url"} & set(out), name
    capsys.readouterr()
    monkeypatch.chdir(repo)
    assert m.main(["build", "--pr", "7"]) == 1
    assert capsys.readouterr().out == (
        "scaffold-dbt-build: this job has a GitHub OIDC token, but SCAFFOLD_FABRIC_TENANT_ID and"
        " SCAFFOLD_FABRIC_CLIENT_ID are empty: set the repository variables SCAFFOLD_FABRIC_TENANT_ID and"
        " SCAFFOLD_FABRIC_CLIENT_ID (the Entra tenant and the CI app)\n"
    )


@pytest.mark.parametrize(
    "empty", ["SCAFFOLD_FABRIC_CLIENT_ID", "SCAFFOLD_FABRIC_TENANT_ID"]
)
def test_a_job_without_the_fabric_variables_stops(repo, monkeypatch, empty):
    m = _fabric_repo(repo)
    env = {**FABRIC_ENV, empty: ""}
    with pytest.raises(m.gates.GateError, match=empty):
        m.fabric_login(env)
    # the client takes the same decision: no CLI login in a job with an OIDC token
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(m.gates.GateError, match=empty):
        m.FabricWarehouse(m.load_wconfig(repo))
    assert m.fabric_login(FABRIC_ENV) == "workload_identity"


def _fake_fabric(monkeypatch):
    """The dev environment has no mssql-python and no azure-identity: fake modules for their error classes."""

    class Error(Exception):
        pass

    class ClientAuthenticationError(Exception):
        pass

    modules = {
        "mssql_python": types.ModuleType("mssql_python"),
        "azure": types.ModuleType("azure"),
        "azure.core": types.ModuleType("azure.core"),
        "azure.core.exceptions": types.ModuleType("azure.core.exceptions"),
    }
    modules["mssql_python"].Error = Error
    # mssql-python 1.17.0: neither class is a subclass of Error
    modules["mssql_python"].Warning = type("Warning", (Exception,), {})
    modules["mssql_python"].ConnectionStringParseError = type(
        "ConnectionStringParseError", (Exception,), {}
    )
    modules[
        "azure.core.exceptions"
    ].ClientAuthenticationError = ClientAuthenticationError
    for name, mod in modules.items():
        monkeypatch.setitem(sys.modules, name, mod)
    return Error, ClientAuthenticationError


class FakeCursor:
    def __init__(self, con):
        self.con = con
        self.result = []

    def execute(self, sql, *params):
        self.con.statements.append((sql, params))
        self.result = self.con.answer(sql, params)

    def fetchall(self):
        return list(self.result)

    def close(self):
        pass


class FakeConnection:
    """A DB-API connection: answer(sql, params) gives the rows of a statement."""

    def __init__(self, answer):
        self.answer = answer
        self.statements = []

    def cursor(self):
        return FakeCursor(self)


def _fabric_client(m, repo, answer=lambda sql, params: []):
    opened = []

    def connector(host, database, token):
        con = FakeConnection(answer)
        opened.append((host, database, token, con))
        return con

    token = object()
    client = m.FabricWarehouse(
        m.load_wconfig(repo), credential=token, connector=connector
    )
    return client, opened, token


def test_fabric_client_opens_one_connection_per_warehouse(repo, monkeypatch):
    _fake_fabric(monkeypatch)
    m = _fabric_repo(repo)
    client, opened, token = _fabric_client(m, repo, lambda sql, params: [(0,)])
    client.schemas("acme_ci_wh")
    client.exists("acme_ci_wh", "analytics_pr_7", "a")
    client.exists("acme_prod_wh", "analytics", "a")
    client.rows("acme_prod_wh", "select 1")
    assert [(h, d, t) for h, d, t, _ in opened] == [
        (FABRIC_HOST, "acme_ci_wh", token),
        (FABRIC_HOST, "acme_prod_wh", token),
    ]
    assert client.share("acme_ci_wh", "analytics_pr_7", "member") is None
    assert len(opened[0][3].statements) == 2  # share runs no statement


def test_fabric_client_drops_views_then_tables_then_the_schema(repo, monkeypatch):
    _fake_fabric(monkeypatch)
    m = _fabric_repo(repo)

    def answer(sql, params):
        if "SCHEMATA" in sql:
            return [(1,)] if params == ("analytics_pr_7",) else [(0,)]
        if "'VIEW'" in sql:
            return [("v1",), ("v2",)]
        if "'BASE TABLE'" in sql:
            return [("t1",)]
        return []

    client, opened, _ = _fabric_client(m, repo, answer)
    client.drop_schema("acme_ci_wh", "analytics_pr_7")
    drops = [
        sql for sql, _ in opened[0][3].statements if sql.lower().startswith("drop")
    ]
    assert drops == [
        "drop view [analytics_pr_7].[v1]",
        "drop view [analytics_pr_7].[v2]",
        "drop table [analytics_pr_7].[t1]",
        "drop schema [analytics_pr_7]",
    ]


def test_fabric_client_drops_nothing_for_a_missing_schema(repo, monkeypatch):
    _fake_fabric(monkeypatch)
    m = _fabric_repo(repo)
    client, opened, _ = _fabric_client(m, repo, lambda sql, params: [(0,)])
    client.drop_schema("acme_ci_wh", "analytics_pr_7")
    assert not [s for s, _ in opened[0][3].statements if s.lower().startswith("drop")]


def test_fabric_client_matches_names_with_equals_not_like(repo, monkeypatch):
    _fake_fabric(monkeypatch)
    m = _fabric_repo(repo)

    def answer(sql, params):
        if "SCHEMATA" in sql:
            if not params:
                return [("analytics_pr_7",), ("dbo",), ("analytics_pr_7",)]
            return [(1,)] if params == ("analytics_pr_7",) else [(0,)]
        if "count(*)" in sql and "INFORMATION_SCHEMA.TABLES" in sql:
            return [(1,)] if params == ("analytics_pr_7", "a") else [(0,)]
        if "count_big" in sql:
            return [(5,)]
        return []

    client, opened, _ = _fabric_client(m, repo, answer)
    assert client.schemas("acme_ci_wh") == ["analytics_pr_7", "dbo"]
    assert client.exists("acme_ci_wh", "analytics_pr_7", "a")
    assert not client.exists("acme_ci_wh", "analytics_pr_7", "b")
    assert client.row_count("acme_ci_wh", "analytics_pr_7", "a") == 5
    assert client.row_count("acme_ci_wh", "analytics_pr_7", "b") is None
    client.drop_schema("acme_ci_wh", "analytics_pr_7")
    statements = opened[0][3].statements
    for sql, params in statements:
        assert " like " not in sql.lower(), sql
        assert "owner" not in sql.lower(), (
            sql
        )  # by name only: the CI schemas read SCHEMA_OWNER = dbo
        if "INFORMATION_SCHEMA" in sql and params:
            assert "= ?" in sql, sql
        assert "information_schema" not in sql, sql  # upper case
    assert (
        "select count_big(*) as n from [analytics_pr_7].[a]",
        (),
    ) in statements
    assert (
        "select count(*) from INFORMATION_SCHEMA.TABLES where TABLE_SCHEMA = ? and TABLE_NAME = ?",
        ("analytics_pr_7", "a"),
    ) in statements


def test_fabric_client_quotes_a_bracket_in_a_name(repo, monkeypatch):
    _fake_fabric(monkeypatch)
    m = _fabric_repo(repo)
    assert m._bracket("a]b") == "[a]]b]"


def test_fabric_errors_keep_the_aadsts_code(repo, monkeypatch):
    error, auth_error = _fake_fabric(monkeypatch)
    m = wh(repo)
    text = (
        "ClientAssertionCredential.get_token failed: Authentication failed:\n"
        "AADSTS700213: No matching federated identity record found for presented assertion subject\n"
        "Trace ID: 1234"
    )
    with pytest.raises(m.gates.GateError) as e, m._fabric_errors():
        raise auth_error(text)
    assert "AADSTS700213" in str(e.value) and "\n" not in str(e.value)
    assert str(e.value).startswith("Fabric: ")
    with pytest.raises(m.gates.GateError) as e, m._fabric_errors():
        raise error("Login failed for user '<token-identified principal>'.\nmore")
    assert (
        str(e.value) == "Fabric: Login failed for user '<token-identified principal>'."
    )


@pytest.mark.parametrize("name", ["Error", "Warning", "ConnectionStringParseError"])
def test_fabric_errors_turn_every_driver_class_into_one_line(repo, monkeypatch, name):
    """Task 5 fix round 1: at mssql-python 1.17.0, Warning and ConnectionStringParseError are not Error subclasses.
    The self-check catches only GateError, so _fabric_errors must turn each one into a GateError."""
    _fake_fabric(monkeypatch)
    m = wh(repo)
    driver_class = getattr(sys.modules["mssql_python"], name)
    with (
        pytest.raises(m.gates.GateError, match=r"^Fabric: bad thing$"),
        m._fabric_errors(),
    ):
        raise driver_class("bad thing")
    with (
        pytest.raises(RuntimeError),
        m._fabric_errors(),
    ):  # no driver class: it goes up unchanged
        raise RuntimeError("other")


def test_main_prints_a_fabric_error_as_one_line(repo, monkeypatch, capsys):
    error, _ = _fake_fabric(monkeypatch)
    m = _fabric_repo(repo)
    monkeypatch.chdir(repo)

    def refuse(host, database, token):
        raise error("Cannot open server 'x' requested by the login.\nmore")

    monkeypatch.setitem(
        m.ADAPTERS,
        "fabric",
        dataclasses.replace(
            m.ADAPTERS["fabric"],
            connect=lambda w: m.FabricWarehouse(
                w, credential=object(), connector=refuse
            ),
        ),
    )
    assert m.main(["cleanup", "--pr", "7"]) == 1
    out = capsys.readouterr().out
    assert (
        out
        == "scaffold-dbt-cleanup: Fabric: Cannot open server 'x' requested by the login.\n"
    )


def test_fabric_cost_errors_refuse_a_missing_or_zero_timeout(repo, tmp_path):
    m = _fabric_repo(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    fabric = m.ADAPTERS["fabric"]
    folder = tmp_path / "p"
    folder.mkdir()
    message = (
        ".: the CI profile has no query_timeout: every billed run needs a cost limit"
    )
    for ci in ({"type": "fabric"}, {"type": "fabric", "query_timeout": 0}):
        (folder / "profiles.yml").write_text(
            yaml.safe_dump({"shop": {"outputs": {"ci": ci}}})
        )
        assert fabric.cost_errors(cfg, w, ".", folder) == [message], ci
    ok = {"type": "fabric", "query_timeout": 1200}
    (folder / "profiles.yml").write_text(
        yaml.safe_dump({"shop": {"outputs": {"ci": ok}}})
    )
    assert fabric.cost_errors(cfg, w, ".", folder) == []


def test_the_adapter_table_carries_the_fabric_parts(repo):
    m = _fabric_repo(repo)
    fabric = m.ADAPTERS["fabric"]
    assert fabric.member(FABRIC_ENV) is None and fabric.member_note is False
    assert fabric.clone is False
    w = m.load_wconfig(repo)
    assert fabric.ci_database(w) == "acme_ci_wh"
    assert m.adapter_for(m.gates.load_config(repo)) is fabric
    # the routing to fabric_self_check: test_the_fabric_entry_runs_fabric_self_check


def test_fabric_build_prints_no_clone_and_no_member_line(repo, capsys, monkeypatch):
    m = _fabric_repo(repo)
    checked = []
    monkeypatch.setattr(
        m,
        "fabric_self_check",
        lambda root, cfg, w, client: checked.append(client) or [],
    )
    run = _build_fake(
        [
            ls_line(
                "model.shop.a",
                schema="analytics_pr_7",
                database="acme_ci_wh",
                mat="incremental",
            )
        ]
    )
    client = Mem({("acme_ci_wh", "analytics_pr_7", "a"): 3})
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: client) == []
    assert checked == [client]
    out = capsys.readouterr().out
    assert f"scaffold-dbt-build: .: {m.FABRIC_NO_CLONE}" in out
    assert m.FABRIC_NO_CLONE == (
        "Fabric cannot clone across warehouses: incremental models build in full"
    )
    assert m.NO_MEMBER not in out and "SCAFFOLD_WIF_PROVIDER" not in out
    assert not any("clone" in argv for argv, _, _ in run.calls)
    assert any("build" in argv for argv, _, _ in run.calls)
    assert client.shared == []


def _commit(repo, files):
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run([*G, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*G, "commit", "-qm", "records"], cwd=repo, check=True)


def _record(adapter=None):
    line = f"**Adapter:** {adapter}\n" if adapter else ""
    return f"# 0009 — The billed tier queries the warehouse\n\n**Status:** proposed\n{line}**Supersedes:** —\n"


EGRESS = "docs/decisions/0009-scaffold-warehouse-egress.md"


def test_guard_stops_when_the_egress_record_names_another_adapter(repo):
    _commit(
        repo,
        {
            "docs/decisions/0003-scaffold-warehouse-egress.md": _record("bigquery"),
            EGRESS: _record("fabric"),
        },
    )
    m = wh(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    message = (
        f"the newest egress record ({EGRESS}) is for fabric, not bigquery: turn the billed tier off and on"
        " again to write the records for bigquery"
    )
    run = Fake()
    assert m.guard(repo, cfg, w, run) == [message]
    assert run.calls == []  # before any dbt call
    connected = []
    assert m.build(repo, cfg, w, "7", run, connect=lambda w: connected.append(w)) == [
        message
    ]
    assert connected == [] and run.calls == []
    # the check reads HEAD: a change in the working tree does not count
    (repo / EGRESS).write_text(_record("bigquery"))
    assert m.guard(repo, cfg, w, run) == [message]
    _commit(repo, {EGRESS: _record("bigquery")})
    assert m.guard(repo, cfg, w, Fake()) == []


@pytest.mark.parametrize(("older", "newer"), [("0099", "0100"), ("9999", "10000")])
def test_the_egress_check_picks_the_newest_record_by_number(repo, older, newer):
    """Hardening 28: the newest egress record has the highest number, as in risk_record_status. A text sort puts
    9999 after 10000."""
    newest = f"docs/decisions/{newer}-scaffold-warehouse-egress.md"
    _commit(
        repo,
        {
            f"docs/decisions/{older}-scaffold-warehouse-egress.md": _record("bigquery"),
            newest: _record("fabric"),
        },
    )
    m = wh(repo)
    assert m._egress_errors(repo, m.gates.load_config(repo), m.load_wconfig(repo)) == [
        (
            f"the newest egress record ({newest}) is for fabric, not bigquery: turn the billed tier off and on"
            " again to write the records for bigquery"
        )
    ]


def test_an_egress_record_without_a_number_stops_the_check(repo):
    """Hardening 28: one rule for both record kinds. A risk record without a number stops the run, so an egress
    record without one stops it too."""
    _commit(
        repo, {"docs/decisions/x-scaffold-warehouse-egress.md": _record("bigquery")}
    )
    m = wh(repo)
    with pytest.raises(
        m.gates.GateError,
        match=(
            "the egress record docs/decisions/x-scaffold-warehouse-egress.md has no record number: name it"
            " NNNN-scaffold-warehouse-egress.md"
        ),
    ):
        m._egress_errors(repo, m.gates.load_config(repo), m.load_wconfig(repo))


def test_an_egress_record_without_an_adapter_line_counts_as_bigquery(repo):
    _commit(repo, {EGRESS: _record()})
    m = wh(repo)
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake()) == []
    m = _fabric_repo(repo)
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake()) == [
        (
            f"the newest egress record ({EGRESS}) is for bigquery, not fabric: turn the billed tier off and on"
            " again to write the records for fabric"
        )
    ]


# Fix round 1, R-N: the v0.4.x record of a DuckDB tier (scripts/scaffold.py warehouse_record, v0.4.0 to v0.4.3)
DUCKDB_IDENTITY = (
    "- CI identity: none. DuckDB runs on the runner itself (tests only).\n"
)
BIGQUERY_IDENTITY = (
    "- CI identity: the workload identity pool's `principalSet` for this repository.\n"
)


def _duckdb_egress_repo(repo, identity):
    _commit(repo, {EGRESS: _record() + "\n## Choice\n\n" + identity})
    m = _duckdb_repo(repo)
    return m, m.gates.load_config(repo), m.load_wconfig(repo)


def test_a_line_less_duckdb_record_passes_on_duckdb(repo):
    m, cfg, w = _duckdb_egress_repo(repo, DUCKDB_IDENTITY)
    assert m._egress_errors(repo, cfg, w) == []


def test_a_line_less_bigquery_record_stops_on_duckdb(repo):
    m, cfg, w = _duckdb_egress_repo(repo, BIGQUERY_IDENTITY)
    assert m.guard(repo, cfg, w, Fake()) == [
        (
            f"the newest egress record ({EGRESS}) is for bigquery, not duckdb: turn the billed tier off and on"
            " again to write the records for duckdb"
        )
    ]


def test_a_line_less_duckdb_record_stops_on_fabric(repo):
    _commit(repo, {EGRESS: _record() + "\n## Choice\n\n" + DUCKDB_IDENTITY})
    m = _fabric_repo(repo)
    assert m.guard(repo, m.gates.load_config(repo), m.load_wconfig(repo), Fake()) == [
        (
            f"the newest egress record ({EGRESS}) is for duckdb, not fabric: turn the billed tier off and on"
            " again to write the records for fabric"
        )
    ]


def test_an_adapter_line_wins_over_the_duckdb_text(repo):
    m = wh(repo)
    assert m._record_adapter(_record("fabric") + DUCKDB_IDENTITY) == "fabric"


# Fix round 1, R-O: only a repository without a commit passes; every other git error stops


def test_the_egress_check_passes_in_a_repository_without_a_commit(repo, tmp_path):
    m = wh(repo)
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=fresh, check=True)
    assert (
        m._egress_errors(fresh, m.gates.load_config(repo), m.load_wconfig(repo)) == []
    )


def test_the_egress_check_stops_outside_a_git_repository(repo, tmp_path, monkeypatch):
    m = wh(repo)
    plain = tmp_path / "plain"
    plain.mkdir()
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))
    with pytest.raises(
        m.gates.GateError,
        match="cannot list the egress records at HEAD: fatal: not a git",
    ):
        m._egress_errors(plain, m.gates.load_config(repo), m.load_wconfig(repo))


def test_the_egress_check_stops_when_git_cannot_list_the_records(repo, monkeypatch):
    m = wh(repo)
    real = m._git

    def failing(root, *args):
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(
                ["git", *args], 128, "", "fatal: bad tree object HEAD\n"
            )
        return real(root, *args)

    monkeypatch.setattr(m, "_git", failing)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    with pytest.raises(
        m.gates.GateError,
        match="cannot list the egress records at HEAD: fatal: bad tree object HEAD",
    ):
        m._egress_errors(repo, cfg, w)
    run = Fake()
    with pytest.raises(m.gates.GateError, match="fatal: bad tree object HEAD"):
        m.guard(repo, cfg, w, run)  # main prints it as one error line
    assert run.calls == []


def test_the_egress_check_stops_when_head_names_a_missing_object(repo):
    """Fix round 2: a corrupt store is no "no commit yet"."""
    m = wh(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    (repo / ".git/refs/heads/feature").write_text("deadbeef" * 5 + "\n")
    with pytest.raises(
        m.gates.GateError,
        match="cannot list the egress records at HEAD: fatal: not a tree object",
    ):
        m._egress_errors(repo, cfg, w)


def test_the_egress_check_passes_without_a_record(repo):
    m = _fabric_repo(repo)
    assert m._egress_errors(repo, m.gates.load_config(repo), m.load_wconfig(repo)) == []


def test_the_local_run_hint_says_schema(repo):
    m = wh(repo)
    assert (
        "dataset" not in m.LOCAL_RUN_HINT
        and "schema made in a local run" in m.LOCAL_RUN_HINT
    )


# v0.5.0 Task 5: the Fabric self-check (the risk-record block and the DENY check)

RISK = "docs/decisions/0011-scaffold-fabric-ci-risk.md"
CLIENT_ID = FABRIC_ENV["SCAFFOLD_FABRIC_CLIENT_ID"]
TENANT_ID = FABRIC_ENV["SCAFFOLD_FABRIC_TENANT_ID"]
DENY_HINT = "apply the DENY in docs/packs/dbt.md (section 'The CI identity on Fabric') before this tier builds"
LOCAL_ONLY = "The Fabric build runs only in CI: a developer login has no DENY."


def _risk(status):
    return (
        "# 0011 — The Fabric CI identity can reach production\n\n"
        f"**Status:** {status}\n**Supersedes:** —\n"
    )


def _commit_records_on_main(repo, records):
    """Commit `records` on main and merge main into the feature branch, so base_commit finds them. Can run more
    than once in a test."""
    subprocess.run(["git", "switch", "-q", "main"], cwd=repo, check=True)
    _commit(repo, records)
    subprocess.run(["git", "switch", "-q", "feature"], cwd=repo, check=True)
    subprocess.run([*G, "merge", "-q", "--no-edit", "main"], cwd=repo, check=True)


class Perms:
    """A Fabric client for the self-check reads: the identity read, the principal count and the own rows."""

    def __init__(self, own=None, who=None, count=1, fail=None):
        self.own = own
        self.who = who
        self.count = count
        self.fail = fail
        self.calls = []

    def rows(self, database, sql, params=()):
        self.calls.append((database, sql))
        if self.fail is not None:
            raise self.fail
        if "SUSER_SNAME()" in sql:
            return [self.who or (database, "scaffold-ci", f"{CLIENT_ID}@{TENANT_ID}")]
        if "count(*)" in sql:
            return [(self.count,)]
        return list(self.own if self.own is not None else _full_deny())


# the brief's seven names: test_deny_set_holds_the_seven_names pins DENY_SET to them
SEVEN = (
    "ALTER",
    "CREATE SCHEMA",
    "CREATE TABLE",
    "CREATE VIEW",
    "DELETE",
    "INSERT",
    "UPDATE",
)


def _full_deny():
    """The own rows of a CI identity with the full DENY, and the CONNECT row that its creation leaves."""
    return [("DATABASE", "DENY", p) for p in SEVEN] + [("DATABASE", "GRANT", "CONNECT")]


def _self_check(repo, monkeypatch, status="accepted", env=FABRIC_ENV):
    """A Fabric repository with a risk record at the base, the Fabric variables in the environment."""
    m = _fabric_repo(repo)
    _commit_records_on_main(repo, {RISK: _risk(status)})
    for k in FABRIC_ENV:
        monkeypatch.delenv(
            k, raising=False
        )  # a variable that `env` leaves out is unset, whatever the runner has
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return m, m.gates.load_config(repo), m.load_wconfig(repo)


def test_deny_set_holds_the_seven_names(repo):
    m = wh(repo)
    assert m.DENY_SET == SEVEN
    # R-AA: EXECUTE stays out on purpose (a database-wide DENY EXECUTE is untested on Fabric)
    assert "EXECUTE" not in m.DENY_SET
    source = (repo / "scripts/scaffold/dbt_warehouse.py").read_text()
    # the comment line right above DENY_SET gives the reason
    comment = source.split("\nDENY_SET:", 1)[0].rsplit("\n", 1)[1]
    assert "EXECUTE" in comment and "untested" in comment
    assert "later probe" not in comment
    assert m.RISK_SUFFIX == "-scaffold-fabric-ci-risk.md"


@pytest.mark.parametrize(
    "status, stops",
    [
        ("accepted", None),
        ("proposed", "accept or reject"),
        ("rejected", "the team rejected the Fabric CI risk"),
    ],
)
def test_risk_block_follows_the_status(repo, monkeypatch, status, stops):
    m, cfg, w = _self_check(repo, monkeypatch, status)
    client = Perms()
    errors = m.fabric_self_check(repo, cfg, w, client)
    if stops is None:
        assert errors == [] and client.calls  # the DENY check ran
        return
    assert client.calls == []  # the risk block reads no warehouse
    expected = {
        "proposed": (
            f"accept or reject {RISK} first: the Fabric billed tier waits for the team's decision on its CI risk"
        ),
        "rejected": (
            f"the team rejected the Fabric CI risk ({RISK}): turn the billed tier off or close the gap first"
        ),
    }[status]
    assert errors == [expected] and stops in expected


def test_risk_block_reads_the_base_commit(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch, "proposed")
    _commit(repo, {RISK: _risk("accepted")})  # the pull request accepts in its own diff
    (repo / RISK).write_text(_risk("accepted"))
    assert m.risk_record_status(
        repo, m.base_commit(repo, "main"), "docs/decisions"
    ) == ("proposed", RISK)
    client = Perms()
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert len(errors) == 1 and errors[0].startswith(f"accept or reject {RISK} first")
    assert client.calls == []


def test_risk_block_uses_the_newest_record(repo, monkeypatch):
    m = _fabric_repo(repo)
    old = "docs/decisions/0003-scaffold-fabric-ci-risk.md"
    new = "docs/decisions/0007-scaffold-fabric-ci-risk.md"
    _commit_records_on_main(repo, {old: _risk("accepted")})
    _commit_records_on_main(repo, {new: _risk("proposed")})
    base = m.base_commit(repo, "main")
    assert m.risk_record_status(repo, base, "docs/decisions") == ("proposed", new)
    # the number decides, as an integer: 10 is newer than 9
    ten = "docs/decisions/10-scaffold-fabric-ci-risk.md"
    _commit_records_on_main(
        repo,
        {
            "docs/decisions/0009-scaffold-fabric-ci-risk.md": _risk("rejected"),
            ten: _risk("accepted"),
        },
    )
    assert m.risk_record_status(
        repo, m.base_commit(repo, "main"), "docs/decisions"
    ) == ("accepted", ten)
    for k, v in FABRIC_ENV.items():
        monkeypatch.setenv(k, v)
    errors = m.fabric_self_check(
        repo, m.gates.load_config(repo), m.load_wconfig(repo), Perms()
    )
    assert errors == []


def test_risk_block_stops_without_a_record_or_on_an_odd_status_line(repo, monkeypatch):
    m = _fabric_repo(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    client = Perms()
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert (
        len(errors) == 1
        and "found no Fabric CI risk record" in errors[0]
        and "docs/decisions" in errors[0]
    )
    with pytest.raises(m.gates.GateError, match="found no Fabric CI risk record"):
        m.risk_record_status(repo, m.base_commit(repo, "main"), "docs/decisions")
    _commit_records_on_main(repo, {RISK: "# 0011\n\nStatus: accepted\n"})
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert len(errors) == 1 and RISK in errors[0] and "**Status:**" in errors[0]
    _commit_records_on_main(repo, {RISK: _risk("draft")})
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert len(errors) == 1 and RISK in errors[0] and "draft" in errors[0]
    assert client.calls == []


NO_RECORD = (
    "found no Fabric CI risk record (NNNN-scaffold-fabric-ci-risk.md) in docs/decisions on the base branch: turn the"
    " billed tier off and on again to write it, and merge it after review"
)


def test_risk_block_without_a_record_at_the_base_or_at_head_says_to_turn_the_tier_on_again(
    repo, monkeypatch
):
    m = _fabric_repo(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    _commit(
        repo, {"docs/decisions/0001-other.md": "# 0001 — Other\n"}
    )  # HEAD has a record, not a risk record
    client = Perms()
    assert m.fabric_self_check(repo, cfg, w, client) == [NO_RECORD]
    assert client.calls == []


def test_risk_block_on_the_pull_request_that_turns_the_tier_on_says_to_merge_first(
    repo, monkeypatch
):
    """I1: the pull request that turns the tier on holds the new risk record. The base branch does not hold it yet.
    Turning the tier off and on again would write a second pair of records, so the message says to merge first."""
    m = _fabric_repo(repo)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    _commit(repo, {RISK: _risk("proposed")})  # the record is on the feature branch only
    client = Perms()
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert errors == [
        (
            f"the risk record {RISK} is not on the base branch yet: merge this pull request, then accept the"
            " record in a reviewed pull request"
        )
    ]
    assert "off and on again" not in errors[0]
    assert client.calls == []  # the risk block reads no warehouse
    with pytest.raises(m.gates.GateError, match="merge this pull request"):
        m.risk_record_status(repo, m.base_commit(repo, "main"), "docs/decisions")


def test_risk_block_stops_when_git_cannot_list_the_records(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    real = m._git

    def failing(root, *args):
        if args[0] == "ls-tree":
            return subprocess.CompletedProcess(
                ["git", *args], 128, "", "fatal: bad tree object\n"
            )
        return real(root, *args)

    monkeypatch.setattr(m, "_git", failing)
    with pytest.raises(
        m.gates.GateError,
        match="cannot list the risk records at .*: fatal: bad tree object",
    ):
        m.risk_record_status(repo, m.base_commit(repo, "main"), "docs/decisions")
    client = Perms()
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert (
        len(errors) == 1
        and "fatal: bad tree object" in errors[0]
        and client.calls == []
    )


def test_deny_check_passes_a_full_deny(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    client = Perms()
    assert m.fabric_self_check(repo, cfg, w, client) == []
    assert {d for d, _ in client.calls} == {"acme_prod_wh"}
    own = [sql for _, sql in client.calls if "sys.database_permissions" in sql]
    assert own == [
        (
            "select pe.class_desc, pe.state_desc, pe.permission_name from sys.database_permissions as pe"
            " join sys.database_principals as pr on pe.grantee_principal_id = pr.principal_id"
            " where pr.name = USER_NAME()"
        )
    ]
    assert any(
        sql == "select DB_NAME(), USER_NAME(), SUSER_SNAME()" for _, sql in client.calls
    )
    assert any(
        sql == "select count(*) from sys.database_principals where name = USER_NAME()"
        for _, sql in client.calls
    )
    assert not any(
        "DATABASE_PRINCIPAL_ID" in sql or "USER_ID" in sql for _, sql in client.calls
    )


def test_deny_check_names_a_partial_deny(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    rows = [r for r in _full_deny() if r[2] != "INSERT"]
    errors = m.fabric_self_check(repo, cfg, w, Perms(own=rows))
    assert errors == [
        (
            "the CI identity can still INSERT in the production warehouse acme_prod_wh: apply the DENY in"
            " docs/packs/dbt.md (section 'The CI identity on Fabric') before this tier builds"
        )
    ]
    # more than one: in DENY_SET order, joined by ", "
    rows = [r for r in _full_deny() if r[2] not in ("UPDATE", "ALTER", "CREATE VIEW")]
    errors = m.fabric_self_check(repo, cfg, w, Perms(own=rows))
    assert errors == [
        f"the CI identity can still ALTER, CREATE VIEW, UPDATE in the production warehouse acme_prod_wh: {DENY_HINT}"
    ]


def test_deny_check_stops_on_an_empty_result_a_dbo_principal_or_a_read_error(
    repo, monkeypatch
):
    m, cfg, w = _self_check(repo, monkeypatch)
    every = ", ".join(m.DENY_SET)
    assert m.fabric_self_check(repo, cfg, w, Perms(own=[])) == [
        f"the CI identity can still {every} in the production warehouse acme_prod_wh: {DENY_HINT}"
    ]
    dbo = Perms(who=("acme_prod_wh", "dbo", f"{CLIENT_ID}@{TENANT_ID}"))
    errors = m.fabric_self_check(repo, cfg, w, dbo)
    assert len(errors) == 1 and "acme_prod_wh" in errors[0] and "dbo" in errors[0]
    assert not any(
        "sys.database_permissions" in sql for _, sql in dbo.calls
    )  # the control stops first
    # what the real client raises: a GateError for a driver or login error (_fabric_errors), a ValueError or a
    # TypeError for an odd row
    for fail in (
        m.gates.GateError("Fabric: Login failed for user (AADSTS700016)"),
        ValueError("odd row"),
        TypeError("odd row"),
    ):
        errors = m.fabric_self_check(repo, cfg, w, Perms(fail=fail))
        assert len(errors) == 1, fail
        assert errors[0] == (
            "cannot read the permissions of the CI identity in the production warehouse"
            f" acme_prod_wh: {fail}"
        )
    # odd rows from the reads themselves: two columns, no row tuple, a count that is no number
    for client in (
        Perms(own=[("DATABASE", "DENY")]),
        Perms(own=[None]),
        Perms(count="x"),
    ):
        errors = m.fabric_self_check(repo, cfg, w, client)
        assert len(errors) == 1 and errors[0].startswith(
            "cannot read the permissions of the CI identity in the production warehouse acme_prod_wh: "
        ), errors
    # any other exception is no read error of the client: it goes up, and main exits 1 with a traceback
    with pytest.raises(RuntimeError, match="boom"):
        m.fabric_self_check(repo, cfg, w, Perms(fail=RuntimeError("boom")))

    # an empty identity read never passes
    class NoRows(Perms):
        def rows(self, database, sql, params=()):
            return [] if "SUSER_SNAME()" in sql else super().rows(database, sql, params)

    errors = m.fabric_self_check(repo, cfg, w, NoRows())
    assert len(errors) == 1 and "acme_prod_wh" in errors[0]


@pytest.mark.parametrize(
    "who, count, condition",
    [
        (("acme_ci_wh", "scaffold-ci", f"{CLIENT_ID}@{TENANT_ID}"), 1, "acme_ci_wh"),
        (("acme_prod_wh", "DBO", f"{CLIENT_ID}@{TENANT_ID}"), 1, "dbo"),
        (
            ("acme_prod_wh", "scaffold-ci", f"{CLIENT_ID}@{TENANT_ID}"),
            0,
            "0 database principal",
        ),
        (
            ("acme_prod_wh", "scaffold-ci", f"{CLIENT_ID}@{TENANT_ID}"),
            2,
            "2 database principal",
        ),
        (
            (
                "acme_prod_wh",
                "scaffold-ci",
                f"aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee@{TENANT_ID}",
            ),
            1,
            CLIENT_ID,
        ),
        (("acme_prod_wh", "scaffold-ci", f"{CLIENT_ID}x@{TENANT_ID}"), 1, CLIENT_ID),
        (("acme_prod_wh", "scaffold-ci", None), 1, CLIENT_ID),
    ],
)
def test_deny_check_stops_when_the_positive_control_fails(
    repo, monkeypatch, who, count, condition
):
    m, cfg, w = _self_check(repo, monkeypatch)
    client = Perms(who=who, count=count)
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert (
        len(errors) == 1 and "acme_prod_wh" in errors[0] and condition in errors[0]
    ), errors
    assert not any("sys.database_permissions" in sql for _, sql in client.calls)


def test_deny_check_matches_the_client_id_without_case(repo, monkeypatch):
    m, cfg, w = _self_check(
        repo,
        monkeypatch,
        env={**FABRIC_ENV, "SCAFFOLD_FABRIC_CLIENT_ID": CLIENT_ID.upper()},
    )
    who = ("acme_prod_wh", "scaffold-ci", f"{CLIENT_ID}@{TENANT_ID}")
    assert m.fabric_self_check(repo, cfg, w, Perms(who=who)) == []


@pytest.mark.parametrize("client_id", ["", "  ", None])
def test_deny_check_stops_without_the_client_id(repo, monkeypatch, client_id):
    env = {k: v for k, v in FABRIC_ENV.items() if k != "SCAFFOLD_FABRIC_CLIENT_ID"}
    if client_id is not None:
        env["SCAFFOLD_FABRIC_CLIENT_ID"] = client_id
    m, cfg, w = _self_check(repo, monkeypatch, env=env)
    client = Perms()
    errors = m.fabric_self_check(repo, cfg, w, client)
    assert (
        len(errors) == 1
        and "SCAFFOLD_FABRIC_CLIENT_ID" in errors[0]
        and "acme_prod_wh" in errors[0]
    )
    assert not any("sys.database_permissions" in sql for _, sql in client.calls)


def test_deny_check_stops_without_a_database_deny(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    rows = [("DATABASE", "GRANT", "CONNECT")] + [
        ("DATABASE", "GRANT", p) for p in m.DENY_SET
    ]
    errors = m.fabric_self_check(repo, cfg, w, Perms(own=rows))
    assert errors == [
        f"the CI identity can still {', '.join(m.DENY_SET)} in the production warehouse acme_prod_wh: {DENY_HINT}"
    ]


def test_deny_check_ignores_a_schema_level_deny(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    rows = [r for r in _full_deny() if r[2] != "DELETE"] + [
        ("SCHEMA", "DENY", "DELETE")
    ]
    errors = m.fabric_self_check(repo, cfg, w, Perms(own=rows))
    assert errors == [
        f"the CI identity can still DELETE in the production warehouse acme_prod_wh: {DENY_HINT}"
    ]


def test_a_local_run_adds_the_ci_only_sentence(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    rows = [r for r in _full_deny() if r[2] != "INSERT"]
    errors = m.fabric_self_check(repo, cfg, w, Perms(own=rows))
    assert errors == [
        f"the CI identity can still INSERT in the production warehouse acme_prod_wh: {DENY_HINT}",
        LOCAL_ONLY,
    ]
    assert m.fabric_self_check(repo, cfg, w, Perms()) == []  # a pass adds nothing


def test_deny_check_runs_once_per_production_warehouse(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    targets = {
        "a": {"database": "acme_prod_wh", "schema": "analytics"},
        "b": {"database": "acme_prod_wh", "schema": "finance"},
        "c": {"database": "other_prod_wh", "schema": "analytics"},
    }
    w = dataclasses.replace(w, prod_targets=targets)
    client = Perms()
    assert m.fabric_self_check(repo, cfg, w, client) == []
    own = [d for d, sql in client.calls if "sys.database_permissions" in sql]
    assert own == ["acme_prod_wh", "other_prod_wh"]
    for database in ("acme_prod_wh", "other_prod_wh"):
        assert (
            sum(
                1 for d, sql in client.calls if d == database and "SUSER_SNAME()" in sql
            )
            == 1
        )

    # a partial DENY in one warehouse names that warehouse only
    class OneShort(Perms):
        def rows(self, database, sql, params=()):
            got = super().rows(database, sql, params)
            if database == "other_prod_wh" and "sys.database_permissions" in sql:
                return [r for r in got if r[2] != "UPDATE"]
            return got

    errors = m.fabric_self_check(repo, cfg, w, OneShort())
    assert errors == [
        f"the CI identity can still UPDATE in the production warehouse other_prod_wh: {DENY_HINT}"
    ]


def test_deny_check_stops_without_a_production_warehouse(repo, monkeypatch):
    m, cfg, w = _self_check(repo, monkeypatch)
    client = Perms()
    errors = m.fabric_self_check(
        repo, cfg, dataclasses.replace(w, prod_targets={}), client
    )
    assert (
        len(errors) == 1 and "production warehouse" in errors[0] and client.calls == []
    )


def test_cleanup_and_sweep_never_run_the_self_check(repo, monkeypatch):
    m = _fabric_repo(repo)

    def refuse(*a):
        raise AssertionError("the self-check ran")

    monkeypatch.setattr(m, "fabric_self_check", refuse)
    cfg, w = m.gates.load_config(repo), m.load_wconfig(repo)
    for command in ("cleanup", "sweep"):
        client = Mem(schemas=["analytics_pr_7", "analytics_pr_8"])
        arg = "7" if command == "cleanup" else set()
        assert (
            getattr(m, command)(repo, cfg, w, arg, connect=lambda w, c=client: c) == []
        )
        assert ("acme_ci_wh", "analytics_pr_7") in client.dropped, command


def test_the_fabric_entry_runs_fabric_self_check(repo, monkeypatch):
    m = _fabric_repo(repo)
    seen = []
    monkeypatch.setattr(m, "fabric_self_check", lambda *a: seen.append(a) or ["stop"])
    assert m.ADAPTERS["fabric"].self_check(repo, None, None, None) == ["stop"]
    assert seen == [(repo, None, None, None)]


# v0.5.0 Task 6: the records that scaffold.py writes meet the readers of this script

SC = load_module(REPO / "scripts/scaffold.py", "scaffold_records_under_test")


def test_the_deny_set_mirror_matches_the_warehouse_script(repo):
    """P3: the risk record names the DENY that the self-check checks."""
    assert SC.DENY_SET == wh(repo).DENY_SET


@pytest.mark.parametrize(
    "answers",
    [
        BILLED_ANSWERS,
        FABRIC_BILLED_ANSWERS,
        {**BILLED_ANSWERS, "dbt_adapter": "duckdb", "dbt_adapter_version": "1.10.0"},
    ],
)
def test_the_guard_reads_the_adapter_line_of_each_new_egress_record(repo, answers):
    text = SC.warehouse_record({**answers, "base_branch": "main"}, "0009", "2026-11-16")
    assert wh(repo)._record_adapter(text) == answers["dbt_adapter"]


def test_the_risk_record_of_scaffold_py_meets_the_risk_record_reader(repo):
    m = _fabric_repo(repo)
    assert f"-{SC.RISK_RECORD}.md" == m.RISK_SUFFIX
    text = SC.risk_record(
        {**FABRIC_BILLED_ANSWERS, "base_branch": "main"}, "0011", "2026-11-16"
    )
    _commit_records_on_main(repo, {RISK: text})
    base = m.base_commit(repo, "main")
    assert m.risk_record_status(repo, base, "docs/decisions") == ("proposed", RISK)
