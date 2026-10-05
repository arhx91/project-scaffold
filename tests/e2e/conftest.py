import os
import sys

import pytest
import support

DBT_MODULES = {"test_dbt_gates_e2e.py", "test_dbt_warehouse_e2e.py"}


@pytest.fixture(autouse=True)
def _dbt_python(request, monkeypatch):
    """Pin the Python that the dbt tests' uvx calls resolve to 3.12.

    A local workaround until the rendered dbt tools pin a Python themselves (v0.4.1, ruling R27): on a
    machine whose newest Python is a free-threaded 3.14, uvx picks it and dbt's dependencies have no
    wheels for it. GitHub's ubuntu runner finds Python 3.12 by itself. Scoped to the dbt tests because
    the Python-pack projects require Python >=3.14 and uv refuses them under UV_PYTHON=3.12. A caller's
    own UV_PYTHON wins.
    """
    is_dbt = request.path.name in DBT_MODULES or "dbt" in request.node.name
    if not is_dbt or "UV_PYTHON" in os.environ:
        return
    monkeypatch.setenv("UV_PYTHON", "3.12")
    # support.sh passes support.ENV to the child processes: a copy of os.environ taken at import time
    monkeypatch.setitem(support.ENV, "UV_PYTHON", "3.12")
    # dbt_fixture.OFFLINE is a second import-time copy of support.ENV, used by the offline gate tests
    dbt_fixture = sys.modules.get("dbt_fixture")
    if dbt_fixture is not None:
        monkeypatch.setitem(dbt_fixture.OFFLINE, "UV_PYTHON", "3.12")
