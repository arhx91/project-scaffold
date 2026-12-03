"""Builders for the dbt e2e tests (network on the first run): the spike fixture of the v0.3.0 evidence digest §2,
a two-project mesh, and a repo adopted with the dbt pack. Synthetic only. Not a test module."""

import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import yaml
from helpers import DBT_ANSWERS, REPO
from support import ENV, _adopt, sh

# S42: the base answers of every dbt adopt in the e2e tests
ADOPT_BASE = {
    "project_name": "spike fixture",
    "audience": "personal",
    "claude_commits": "never",
}
# v0.7.2: the e2e dbt runs take their tool versions from pins.yml, so make e2e runs the tools that a new adopt gets.
# DBT_ANSWERS stays a literal unit fixture; dbt_adapter_version has no pin, so it keeps the value DBT_ANSWERS sets.
PINS = {
    k: v["default"]
    for k, v in yaml.safe_load((REPO / "template/pins.yml").read_text()).items()
}
PINNED_DBT = {
    **DBT_ANSWERS,
    "dbt_version": PINS["dbt_core_pin"],
    "dbt_bouncer_version": PINS["dbt_bouncer_pin"],
    "sql_formatter_version": PINS["sqlfluff_pin"],
}
# S43: the v2-oss row (dbt-oss ships its adapters) and the sqlfmt row
V2_OSS_ANSWERS = {
    "engine": "v2-oss",
    "dbt_version": PINS["dbt_oss_pin"],
    "dbt_adapter_version": "",
}
SQLFMT_ANSWERS = {
    "sql_formatter": "sqlfmt",
    "sql_formatter_version": PINS["sqlfmt_pin"],
}
# decision 0005 P7: stable substrings of the tools' failure output
P7_UNRESOLVED_REF = {
    "v1": "depends on a node named 'no_such_model' which was not found",
    "v2-oss": "DependencyNotFound (dbt1048)",
}
# Hardening 41 (c), v0.8.0 probe A: a test whose ref() names a missing model. Parse disables it and warns.
P7_TEST_UNRESOLVED_REF = {
    "v1": "depends on a node named 'no_such_model' in package ''",
    "v2-oss": "NodeNotFoundOrDisabled",
}
P7_STALE_LOCK = "Updating lock file in file path"
P7_SQLFLUFF = "LT01"
P7_SQLFMT = "failed formatting check."
# decision 0005 P7: the one file that breaks LT01 and no other rule (and fails sqlfmt's check)
LT01_ONLY = "select a  from t\n"
# decision 0005 P9: uv offline, a dead proxy for Python HTTP clients, no proxy bypass. The lower-case names too:
# Python's urllib reads them first, so a lower-case proxy in the caller's environment would otherwise win.
_DEAD_PROXY = "http://127.0.0.1:9"
OFFLINE = ENV | {
    "UV_OFFLINE": "1",
    "HTTPS_PROXY": _DEAD_PROXY,
    "HTTP_PROXY": _DEAD_PROXY,
    "https_proxy": _DEAD_PROXY,
    "http_proxy": _DEAD_PROXY,
    "NO_PROXY": "",
    "no_proxy": "",
}
DBT_UTILS = "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.4.1\n"


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)


def _dbt_project(name: str) -> str:
    """What `dbt init <name> --skip-profile-setup` writes, without the example models' config."""
    return (
        f"name: '{name}'\nversion: '1.0.0'\nprofile: '{name}'\n\n"
        'model-paths: ["models"]\nanalysis-paths: ["analyses"]\ntest-paths: ["tests"]\n'
        'seed-paths: ["seeds"]\nmacro-paths: ["macros"]\nsnapshot-paths: ["snapshots"]\n\n'
        'clean-targets:\n  - "target"\n  - "dbt_packages"\n'
    )


def _gitkeeps() -> dict[str, str]:
    return {
        f"{d}/.gitkeep": ""
        for d in ("analyses", "macros", "seeds", "snapshots", "tests")
    }


def team_repo_files(root: Path) -> None:
    """The repo-level files of the spike fixture: dbt init's .gitignore plus team lines, a team Makefile, a README."""
    _write(
        root,
        {
            ".gitignore": "target/\ndbt_packages/\nlogs/\n# team additions\n.venv/\n*.duckdb\n",
            "Makefile": "DBT ?= dbt\n.PHONY: build test ci\nbuild:\n\t$(DBT) build\ntest:\n\t$(DBT) test\n"
            'ci: build test\n\t@echo "team ci done"\n',
            "README.md": "# Orders analytics\n",
        },
    )


def _lock(project: Path, name: str) -> None:
    """A real `dbt deps --lock` (network: hub.getdbt.com) writes package-lock.yml. Its profile and .user.yml stay in
    a scratch folder outside the repo."""
    pins = PINNED_DBT
    with tempfile.TemporaryDirectory() as profiles:
        Path(profiles, "profiles.yml").write_text(
            f"{name}:\n  target: ci\n  outputs:\n    ci: {{type: duckdb, path: ':memory:', threads: 1}}\n"
        )
        r = subprocess.run(
            [
                "uvx",
                "--python",
                "3.12",
                "--from",
                f"dbt-core=={pins['dbt_version']}",
                "--with",
                f"dbt-duckdb=={pins['dbt_adapter_version']}",
                "--with",
                f"duckdb=={DUCKDB_PIN}",
                "dbt",
                "deps",
                "--lock",
                "--profiles-dir",
                profiles,
            ],
            cwd=project,
            env=ENV | {"DBT_SEND_ANONYMOUS_USAGE_STATS": "false"},
            capture_output=True,
            text=True,
            check=False,
        )
    # T11 review M3: a hub or network failure shows dbt's own text
    assert r.returncode == 0, r.stdout + r.stderr
    assert "sha1_hash:" in (project / "package-lock.yml").read_text()


def spike_project(
    root: Path, path: str = ".", name: str = "jaffle", packages: bool = False
) -> Path:
    """The spike fixture (evidence digest §2), built in place: stg_orders and fct_orders with descriptions, the
    badly styled OrdersReport without one, and no models/example. packages=True adds dbt_utils 1.4.1 and its lock."""
    project = root / path
    _write(
        project,
        {
            "dbt_project.yml": _dbt_project(name),
            **_gitkeeps(),
            "models/staging/stg_orders.sql": "select\n    1 as order_id,\n    10 as customer_id,\n"
            "    cast('2026-01-01' as date) as ordered_at\n",
            "models/staging/_stg.yml": "version: 2\nmodels:\n  - name: stg_orders\n"
            "    description: One row per order, as the source system records it.\n"
            "    columns:\n      - name: order_id\n        data_tests: [unique, not_null]\n",
            "models/marts/fct_orders.sql": "select\n    order_id,\n    customer_id,\n    ordered_at\n"
            "from {{ ref('stg_orders') }}\n",
            "models/marts/_marts.yml": "version: 2\nmodels:\n  - name: fct_orders\n"
            "    description: One row per order.\n",
            "models/marts/OrdersReport.sql": "SELECT *, CUSTOMER_ID as cust\nFROM {{ ref('fct_orders') }} o   where 1=1\n",
        },
    )
    if packages:
        (project / "packages.yml").write_text(DBT_UTILS)
        _lock(project, name)
    return project


def mesh_pair(root: Path) -> None:
    """projects/core with a public dim_x; projects/mkt refs it across projects and resolves it through dbt-loom,
    whose manifest path resolves against the project folder (decision 0005 P4)."""
    _write(
        root / "projects/core",
        {
            "dbt_project.yml": _dbt_project("core"),
            **_gitkeeps(),
            "models/dim_x.sql": "select 1 as x_id\n",
            "models/_core.yml": "version: 2\nmodels:\n  - name: dim_x\n    description: One row per x.\n"
            "    config:\n      access: public\n",
        },
    )
    _write(
        root / "projects/mkt",
        {
            "dbt_project.yml": _dbt_project("mkt"),
            **_gitkeeps(),
            "dependencies.yml": "projects:\n  - name: core\n",
            "dbt_loom.config.yml": "manifests:\n  - name: core\n    type: file\n    config:\n"
            "      path: ../core/target/manifest.json\n",
            "models/mkt_x.sql": "select x_id from {{ ref('core', 'dim_x') }}\n",
            "models/_mkt.yml": "version: 2\nmodels:\n  - name: mkt_x\n    description: One row per x, for marketing.\n",
        },
    )


def adopted_dbt_repo(
    tmp_path: Path,
    *,
    packages: bool = False,
    mesh: bool = False,
    builder: Callable[..., object] = spike_project,
    **answers,
) -> Path:
    """S42: the spike fixture (or the mesh pair) committed on main, adopted with the dbt pack, the adopt merged into
    main (so the ratchets compare against an adopted base), and a feature branch checked out."""
    fx = tmp_path / "repo"
    fx.mkdir()
    team_repo_files(fx)
    if mesh:
        mesh_pair(fx)
        answers = {"dbt_projects": ["projects/core", "projects/mkt"], **answers}
    else:
        builder(fx, packages=packages)
    sh(["git", "init", "-q", "-b", "main"], fx)
    # N9 (T11 review M6): copier update reads this repo's objects; no background repack under it
    sh(["git", "config", "maintenance.auto", "false"], fx)
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "existing dbt repo"], fx)
    r = _adopt(tmp_path, fx, {**ADOPT_BASE, **PINNED_DBT, **answers})
    assert r.returncode == 0, r.stdout + r.stderr
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "adopt project-scaffold"], fx)
    sh(
        ["git", "branch", "-f", "main", "HEAD"], fx
    )  # the adopt branch merged (fast-forward)
    sh(["git", "switch", "-qc", "feature"], fx)
    return fx


# Task 6: the billed tier on a DuckDB file warehouse (probes P1 to P5)
WAREHOUSE_FILES = {
    "dbt_project.yml": "name: shop\nprofile: shop\nversion: '1.0'\nmodels:\n  shop:\n"
    "    +materialized: view\n",
    "seeds/raw_orders.csv": "id,amount\n1,10\n2,20\n3,30\n",
    "models/stg_orders.sql": "select id, amount from {{ ref('raw_orders') }}\n",
    "models/fct_orders.sql": "{{ config(materialized='table') }}\n"
    "select id, amount * 2 as amount2 from {{ ref('stg_orders') }}\n",
    "models/orders_inc.sql": (
        "{{ config(materialized='incremental', unique_key='id') }}\n"
        "select id, amount from {{ ref('stg_orders') }}\n"
        "{% if is_incremental() %}"
        "where id > (select coalesce(max(id), 0) from {{ this }})"
        "{% endif %}\n"
    ),
}


def warehouse_project(
    root: Path, path: str = ".", name: str = "shop", packages: bool = False
) -> None:
    """Probe P1 to P5 shape: a seed referenced with ref() (a source over a seed has no
    DAG link), a view, a table and an incremental model. Synthetic data only.
    packages=True adds dbt_utils and its lock."""
    _write(root / path, WAREHOUSE_FILES)
    if packages:
        (root / path / "packages.yml").write_text(DBT_UTILS)
        _lock(root / path, name)


def billed_duckdb(tmp_path: Path) -> dict:
    """The billed answers on DuckDB. The adapter and its version come from PINNED_DBT
    (v1) or V2_OSS_ANSWERS (v2-oss), so they are not repeated here."""
    return {
        "dbt_adapter": "duckdb",
        "dbt_billed_tier": True,
        "dbt_ci_database": str(tmp_path / "wh.duckdb"),
        "dbt_prod_targets": {".": {"database": "wh", "schema": "analytics"}},
    }


# R-AC: the DuckDB that the rendered dbt env pins. The production build here writes wh.duckdb with it, and the
# pull request build reads that file, on either engine.
DUCKDB_PIN = PINS["duckdb_pin"]


def dbt_cmd(engine: str) -> list[str]:
    uvx = ["uvx", "--python", "3.12", "--from"]
    if engine == "v2-oss":
        return [*uvx, f"dbt-oss=={V2_OSS_ANSWERS['dbt_version']}", "dbt"]
    core, adapter = PINNED_DBT["dbt_version"], PINNED_DBT["dbt_adapter_version"]
    duckdb = ("--with", f"dbt-duckdb=={adapter}", "--with", f"duckdb=={DUCKDB_PIN}")
    return [*uvx, f"dbt-core=={core}", *duckdb, "dbt"]


ENGINE_KEYS = {
    "v1": {
        "engine": "v1",
        "dbt_version": PINNED_DBT["dbt_version"],
        "adapter_version": PINNED_DBT["dbt_adapter_version"],
    },
    "v2-oss": {
        "engine": "v2-oss",
        "dbt_version": V2_OSS_ANSWERS["dbt_version"],
        "adapter_version": "",
    },
}


def switch_engine(fx: Path, engine: str) -> None:
    """What a team commits to switch the engine: the engine keys in dbt.yml, and the lock that the new engine's
    dbt deps writes (probe 2: same versions, another format)."""
    cfg = fx / "scripts/scaffold/dbt.yml"
    keys = ENGINE_KEYS[engine]
    out = []
    for line in cfg.read_text().splitlines():
        key = line.split(":", 1)[0]
        out.append(f'{key}: "{keys[key]}"' if key in keys else line)
    cfg.write_text("\n".join(out) + "\n")
    with tempfile.TemporaryDirectory() as profiles:
        Path(profiles, "profiles.yml").write_text(
            "shop:\n  target: ci\n  outputs:\n    ci: {type: duckdb, path: ':memory:', threads: 1}\n"
        )
        sh([*dbt_cmd(engine), "deps", "--profiles-dir", profiles], fx)
    sh(["git", "commit", "-qam", f"switch the engine to {engine}"], fx)


def build_production(fx: Path, tmp_path: Path, engine: str) -> None:
    """Production as of the base branch: seed and build into schema analytics of
    wh.duckdb."""
    prof = tmp_path / "prod-profile"
    prof.mkdir(exist_ok=True)
    out = {
        "type": "duckdb",
        "path": str(tmp_path / "wh.duckdb"),
        "schema": "analytics",
        "threads": 1,
    }
    profiles = {"shop": {"target": "prod", "outputs": {"prod": out}}}
    (prof / "profiles.yml").write_text(yaml.safe_dump(profiles))
    sh(["git", "switch", "-q", "main"], fx)
    # _lock writes the lock and installs nothing: dbt refuses to build undeclared packages
    verbs = (
        ("deps", "seed", "build")
        if (fx / "packages.yml").is_file()
        else ("seed", "build")
    )
    for verb in verbs:
        sh([*dbt_cmd(engine), verb, "--profiles-dir", prof, "--target", "prod"], fx)
    sh(["git", "switch", "-q", "feature"], fx)


def relations(path: Path) -> dict[tuple[str, str], int]:
    """(schema, table) -> row count, for every base table in the DuckDB file."""
    import duckdb

    con = duckdb.connect(str(path))
    try:
        tables = con.execute(
            "select table_schema, table_name from information_schema.tables"
            " where table_type = 'BASE TABLE'"
        ).fetchall()
        return {
            (s, t): con.execute(f'select count(*) from "{s}"."{t}"').fetchone()[0]
            for s, t in tables
        }
    finally:
        con.close()
