"""dbt_warehouse.py without network or warehouse: a fake runner stands in for uvx, and git is real.
The real dbt tools and a DuckDB warehouse run in tests/e2e/test_dbt_warehouse_e2e.py (Task 6)."""

import json
import subprocess
import sys
import types
from pathlib import Path

import duckdb
import pytest
import yaml
from helpers import REPO, load_module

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
        "base_branch": "main",
        "billed_tier": True,
        "ci_database": "acme-ci",
        "prod_targets": {".": {"database": "acme-prod", "schema": "analytics"}},
        "bigquery_location": "EU",
        "bigquery_billing": "on-demand",
        "maximum_bytes_billed": 10_000_000_000,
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
    return load_module(
        repo / "scripts/scaffold/dbt_warehouse.py", "dbt_warehouse_under_test"
    )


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
    with pytest.raises(m.gates.GateError, match="supports bigquery"):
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


class Mem:
    """A fake warehouse client: relations maps (database, schema, name) to a row count, None for a view."""

    def __init__(self, relations=None, schemas=()):
        self.relations = dict(relations or {})
        self.names = list(schemas)
        self.dropped = []

    def exists(self, database, schema, name):
        return (database, schema, name) in self.relations

    def row_count(self, database, schema, name):
        return self.relations.get((database, schema, name), None)

    def schemas(self, database):
        return list(self.names)

    def drop_schema(self, database, schema):
        self.dropped.append((database, schema))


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


def test_sweep_drops_the_schemas_of_closed_pull_requests(repo):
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
