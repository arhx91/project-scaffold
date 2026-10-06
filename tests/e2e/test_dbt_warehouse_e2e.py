"""The billed tier end to end on a DuckDB file warehouse: production in schema analytics,
the pull request in analytics_pr_7. Real dbt through the pinned uvx tools (network on
the first run)."""

import duckdb
import pytest
from dbt_fixture import (
    V2_OSS_ANSWERS,
    adopted_dbt_repo,
    billed_duckdb,
    build_production,
    relations,
    switch_engine,
    warehouse_project,
)
from support import ENV, sh

pytestmark = pytest.mark.e2e
ENGINES = {"v1": {}, "v2-oss": V2_OSS_ANSWERS}


def billed_repo(tmp_path, engine="v1"):
    answers = {**ENGINES[engine], **billed_duckdb(tmp_path)}
    fx = adopted_dbt_repo(tmp_path, builder=warehouse_project, **answers)
    build_production(fx, tmp_path, engine)
    return fx


def warehouse(fx, pr="7", ok=True):
    # sh replaces the whole environment when it gets env
    return sh(
        ["make", "scaffold-dbt-warehouse"], fx, ok=ok, env={**ENV, "SCAFFOLD_PR": pr}
    )


def schemas(path):
    con = duckdb.connect(str(path))
    try:
        sql = "select schema_name from information_schema.schemata"
        return {r[0] for r in con.execute(sql).fetchall()}
    finally:
        con.close()


def execute(path, *statements):
    con = duckdb.connect(str(path))
    try:
        for sql in statements:
            con.execute(sql)
    finally:
        con.close()


def change_fct(fx):
    (fx / "models/fct_orders.sql").write_text(
        "{{ config(materialized='table') }}\n"
        "select id, amount * 3 as amount3 from {{ ref('stg_orders') }}\n"
    )
    sh(["git", "commit", "-qam", "change fct"], fx)


@pytest.mark.parametrize("engine", ["v1", "v2-oss"])
def test_the_build_defers_to_production_and_ignores_a_stale_pull_request_relation(
    tmp_path, engine
):
    fx = billed_repo(tmp_path, engine)
    execute(
        tmp_path / "wh.duckdb",
        "create schema analytics_pr_7",
        # stale (probe P4)
        "create table analytics_pr_7.stg_orders as select 99 as id, 0 as amount",
    )
    change_fct(fx)
    r = warehouse(fx)
    assert "scaffold-dbt-build: .: presence checked 1 relation(s)" in r.stdout
    rows = relations(tmp_path / "wh.duckdb")
    # built from production's stg_orders, not the stale one
    assert rows[("analytics_pr_7", "fct_orders")] == 3
    # unchanged: deferred, not built
    assert ("analytics_pr_7", "orders_inc") not in rows


def test_the_guard_fails_on_a_fixed_schema(tmp_path):
    fx = billed_repo(tmp_path)
    guard = sh(["make", "scaffold-dbt-guard"], fx)
    assert "scaffold-dbt-guard: .: nothing modified" in guard.stdout
    (fx / "models/fct_orders.sql").write_text(
        "{{ config(materialized='table', schema='finance') }}\nselect 1 as id\n"
    )
    (fx / "macros").mkdir(exist_ok=True)
    (fx / "macros/generate_schema_name.sql").write_text(
        "{% macro generate_schema_name(custom, node) %}"
        "{{ custom if custom else target.schema }}{% endmacro %}\n"
    )
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "fixed schema"], fx)
    r = sh(["make", "scaffold-dbt-guard"], fx, ok=False)
    assert r.returncode != 0
    assert (
        "model model.shop.fct_orders writes to wh.finance,"
        " outside the pull request's schemas" in r.stdout
    )


def test_presence_fails_an_empty_table_unless_it_declares_why(tmp_path):
    fx = billed_repo(tmp_path)
    (fx / "models/fct_orders.sql").write_text(
        "{{ config(materialized='table') }}\n"
        "select id from {{ ref('stg_orders') }} where false\n"
    )
    sh(["git", "commit", "-qam", "empty"], fx)
    r = warehouse(fx, ok=False)
    assert r.returncode != 0
    assert "model.shop.fct_orders is empty after the build" in r.stdout
    (fx / "models/fct_orders.sql").write_text(
        "{{ config(materialized='table', meta={'scaffold_allow_empty': 'dev filter'}) }}\n"
        "select id from {{ ref('stg_orders') }} where false\n"
    )
    sh(["git", "commit", "-qam", "allowed"], fx)
    assert warehouse(fx).returncode == 0


def test_a_missing_production_parent_is_named_before_the_build(tmp_path):
    fx = billed_repo(tmp_path)
    execute(tmp_path / "wh.duckdb", "drop view analytics.stg_orders")
    change_fct(fx)
    r = warehouse(fx, ok=False)
    assert r.returncode != 0
    assert (
        "production relation wh.analytics.stg_orders does not exist:"
        " deploy the base branch first" in r.stdout
    )
    # nothing was built
    assert ("analytics_pr_7", "fct_orders") not in relations(tmp_path / "wh.duckdb")


def test_cleanup_and_sweep_drop_only_pull_request_schemas(tmp_path):
    fx = billed_repo(tmp_path)
    wh = tmp_path / "wh.duckdb"
    execute(
        wh,
        *(
            f"create schema analytics_{s}"
            for s in ("pr_7", "pr_7_finance", "pr_70", "pr_8")
        ),
    )
    sh(["make", "scaffold-dbt-cleanup"], fx, env={**ENV, "SCAFFOLD_PR": "7"})
    left = schemas(wh)
    assert "analytics_pr_7" not in left and "analytics_pr_7_finance" not in left
    assert {"analytics_pr_70", "analytics_pr_8", "analytics"} <= left
    sh(["make", "scaffold-dbt-sweep"], fx, env={**ENV, "SCAFFOLD_OPEN": "8"})
    left = schemas(wh)
    assert "analytics_pr_70" not in left and {"analytics_pr_8", "analytics"} <= left


def test_adopt_with_the_billed_tier_writes_the_egress_record_and_passes_scaffold_ci(
    tmp_path,
):
    fx = billed_repo(tmp_path)
    [record] = (fx / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    assert "analytics_pr_<number>" in record.read_text()
    r = sh(["make", "scaffold-ci"], fx)
    assert "scaffold-dbt-guard: .:" in r.stdout


@pytest.mark.parametrize(("base", "head"), [("v1", "v2-oss"), ("v2-oss", "v1")])
def test_a_pull_request_can_switch_the_engine(tmp_path, base, head):
    """Task 8 finding (v0.4.0): the guard failed on 'the lock is stale' when a pull request switched the engine."""
    answers = {**ENGINES["v1"], **billed_duckdb(tmp_path)}
    fx = adopted_dbt_repo(tmp_path, builder=warehouse_project, packages=True, **answers)
    if base == "v2-oss":  # main switched first, and production runs on it
        sh(["git", "switch", "-q", "main"], fx)
        switch_engine(fx, "v2-oss")
        sh(["git", "switch", "-q", "feature"], fx)
        sh(["git", "reset", "-q", "--hard", "main"], fx)
    build_production(fx, tmp_path, base)
    switch_engine(fx, head)
    change_fct(fx)
    guard = sh(["make", "scaffold-dbt-guard"], fx)
    assert "1 relation(s), all in the pull request's schemas" in guard.stdout
    r = warehouse(fx)
    assert "presence checked 1 relation(s)" in r.stdout
    rows = relations(tmp_path / "wh.duckdb")
    assert (
        rows[("analytics_pr_7", "fct_orders")] == 3
    )  # deferred to production's stg_orders
    assert ("analytics_pr_7", "orders_inc") not in rows
