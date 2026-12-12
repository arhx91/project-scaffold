"""L3: make scaffold-mutate in a real project (network). One plan-named break goes red, the file comes back with its
original bytes, the named tests pass again, and the guard accepts the block the helper wrote."""

import json
from pathlib import Path

import pytest
from dbt_fixture import V2_OSS_ANSWERS, adopted_dbt_repo
from helpers import REPO
from support import ENV, sh

pytestmark = pytest.mark.e2e

# git's init.defaultBranch for the new project, so its first commit lands on main whatever the machine's git says
MAIN = ENV | {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "init.defaultBranch",
    "GIT_CONFIG_VALUE_0": "main",
}
CALC = "def add(a, b):\n    return a + b\n"
TEST_CALC = """from e2e_demo.calc import add


def test_add_small():
    assert add(1, 2) == 3


def test_add_negative():
    assert add(-1, -2) == -3
"""
IDS = "tests/test_calc.py::test_add_small, tests/test_calc.py::test_add_negative"
MUTATIONS = f"""### mutation: m1
file: src/e2e_demo/calc.py
tests: {IDS}
broken: add subtracts
old:
```
    return a + b
```
new:
```
    return a - b
```
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory):
    """A project built as the `project` fixture of test_end_to_end.py builds it (a plain render has no pyproject.toml
    or uv.lock), committed on main. The code, its tests and the mutation file stay uncommitted on main: the
    ratchet's uncommitted case, so the guard diffs the change against main's tip with no second commit."""
    base = tmp_path_factory.mktemp("mutate")
    answers = {
        "project_name": "e2e demo",
        "packs": ["python"],
        "audience": "personal",
        "python_version": "3.12",
        "observability": "none",
    }
    af = base / "answers.json"
    af.write_text(json.dumps(answers))
    dest = base / "e2e-demo"
    sh(
        [
            "uv",
            "run",
            "--script",
            REPO / "scripts/scaffold.py",
            "new",
            "--answers",
            af,
            "--dest",
            dest,
            "--ref",
            "HEAD",
            "--src",
            REPO,
            "--allow-local-src",  # the unreleased checkout, as in test_end_to_end.py
        ],
        cwd=base,
        env=MAIN,
    )
    assert sh(["git", "symbolic-ref", "--short", "HEAD"], dest).stdout.strip() == "main"
    sh(["git", "add", "-A"], dest)
    sh(["git", "commit", "-qm", "scaffold", "--no-verify"], dest)
    (dest / "src/e2e_demo/calc.py").write_text(CALC)
    (dest / "tests/test_calc.py").write_text(TEST_CALC)
    (dest / ".review").mkdir(exist_ok=True)
    (dest / ".review/mutations.md").write_text(MUTATIONS)
    return dest


def test_mutate_writes_a_block_the_guard_accepts(project: Path):
    first = sh(["make", "scaffold-mutate", "SCAFFOLD_MUTATE=m1"], project)
    assert "m1: red 2 of 2 named, green after restore, block written" in first.stdout, (
        first.stdout
    )
    assert (project / "src/e2e_demo/calc.py").read_text() == CALC
    assert not (project / ".review/mutate.lock").exists()
    evidence = (project / ".review/evidence.md").read_text()
    assert evidence.count("### test:") == 1
    block = evidence.splitlines()
    assert block[:2] == [f"### test: {IDS}", "broken: add subtracts"], evidence
    assert block[2].startswith("red: ") and block[2] != "red: ", evidence

    guard = sh(["make", "scaffold-guard"], project)
    assert (
        "evidence: 1 blocks (0 superseded), 2 ids checked, diff checked" in guard.stdout
    ), guard.stdout

    second = sh(["make", "scaffold-mutate", "SCAFFOLD_MUTATE=m1"], project)
    assert "add superseded: <why> to the older block" in second.stdout, second.stdout
    assert (project / ".review/evidence.md").read_text().count("### test:") == 2
    assert (project / "src/e2e_demo/calc.py").read_text() == CALC


# --- the dbt runner (Task 7): an adopted DuckDB project, on both engines ---

ENGINES = {"v1": {}, "v2-oss": V2_OSS_ANSWERS}
ORDER_STATUS = (
    "select\n    order_id,\n    case when paid_at is not null then 'paid' else 'open' end as status\n"
    "from {{ ref('stg_payments') }}\n"
)
DBT_FILES = {
    "seeds/raw_payments.csv": "order_id,paid_at\n1,2026-01-02\n2,\n",
    "models/staging/stg_payments.sql": "select\n    order_id,\n    cast(paid_at as date) as paid_at\n"
    "from {{ ref('raw_payments') }}\n",
    "models/marts/order_status.sql": ORDER_STATUS,
    "models/marts/_order_status.yml": "version: 2\nmodels:\n  - name: order_status\n"
    "    description: One row per order, with its payment status.\nunit_tests:\n"
    "  - name: order_status_paid\n    model: order_status\n    given:\n"
    "      - input: ref('stg_payments')\n        rows:\n          - {order_id: 1, paid_at: '2026-01-02'}\n"
    "    expect:\n      rows:\n        - {order_id: 1, status: paid}\n"
    "  - name: order_status_open\n    model: order_status\n    given:\n"
    "      - input: ref('stg_payments')\n        rows:\n          - {order_id: 2, paid_at: null}\n"
    "    expect:\n      rows:\n        - {order_id: 2, status: open}\n",
}
DBT_IDS = "order_status_paid, order_status_open"
DBT_MUTATIONS = f"""### mutation: m1
file: models/marts/order_status.sql
tests: {DBT_IDS}
broken: paid and open swap
old:
```
then 'paid' else 'open' end
```
new:
```
then 'open' else 'paid' end
```
"""
HINT = (
    "hint: if the parents of order_status are missing in the target, build them empty: "
)


@pytest.mark.parametrize("engine", ["v1", "v2-oss"])
def test_dbt_mutate_writes_a_block(tmp_path: Path, engine: str):
    """The spike fixture has no unit test, so this adds a model with two. The team's profile sits in a folder of its
    own (DBT_PROFILES_DIR), on a DuckDB file. The first run has no parents in that file: both unit tests error, no
    block is written, and the runner's last output lines show the parents hint, whole. The hint command builds the
    parents, and the second run writes the block."""
    fx = adopted_dbt_repo(tmp_path, **ENGINES[engine])
    for rel, text in DBT_FILES.items():
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        (fx / rel).write_text(text)
    (fx / ".review").mkdir(exist_ok=True)
    (fx / ".review/mutations.md").write_text(DBT_MUTATIONS)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    warehouse = tmp_path / "team.duckdb"
    (profiles / "profiles.yml").write_text(
        f"jaffle:\n  target: dev\n  outputs:\n    dev: {{type: duckdb, path: '{warehouse}', threads: 1}}\n"
    )
    env = {**ENV, "DBT_PROFILES_DIR": str(profiles)}

    first = sh(["make", "scaffold-mutate", "SCAFFOLD_MUTATE=m1"], fx, ok=False, env=env)
    assert first.returncode != 0, first.stdout
    assert "m1: red 2 of 2 named, no block written" in first.stdout, first.stdout
    hints = [
        ln.strip() for ln in first.stdout.splitlines() if ln.strip().startswith(HINT)
    ]
    assert hints, first.stdout
    assert (fx / "models/marts/order_status.sql").read_text() == ORDER_STATUS
    assert not (fx / ".review/evidence.md").exists()

    sh(["/bin/sh", "-c", hints[0].removeprefix(HINT)], fx, env=env)
    second = sh(["make", "scaffold-mutate", "SCAFFOLD_MUTATE=m1"], fx, env=env)
    assert (
        "m1: red 2 of 2 named, green after restore, block written" in second.stdout
    ), second.stdout
    assert (fx / "models/marts/order_status.sql").read_text() == ORDER_STATUS
    assert not (fx / ".review/mutate.lock").exists()
    block = (fx / ".review/evidence.md").read_text().splitlines()
    assert block[:2] == [f"### test: {DBT_IDS}", "broken: paid and open swap"], block
    assert block[2].startswith("red: ") and block[2] != "red: ", block
