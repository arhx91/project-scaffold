"""L3: render real projects (network) and run their own gates (spec §6 L3)."""

import json
import os
import subprocess
from pathlib import Path

import pytest
from helpers import REPO

pytestmark = pytest.mark.e2e


# The rendered project runs in its own .venv, as a user would run it; the dev venv must not leak in.
_ENV = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}


def sh(cmd: list[str], cwd: Path, ok: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(
        cmd, cwd=cwd, env=_ENV, capture_output=True, text=True, check=False
    )
    if ok:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


@pytest.fixture(scope="module", params=["personal", "client-noagent"])
def project(request, tmp_path_factory):
    base = tmp_path_factory.mktemp(request.param)
    answers = {
        "project_name": "e2e demo",
        "packs": ["python"],
        "python_version": "3.12",
        "observability": "none",
    }
    if request.param == "personal":
        # 3.14: PEP 723 scripts must stay 3.11-valid under a newer project python (ruff target)
        answers |= {"audience": "personal", "python_version": "3.14"}
    else:
        answers |= {"audience": "client", "agent_layer": False}
    af = base / "answers.json"
    af.write_text(json.dumps(answers))
    dest = base / "e2e-demo"
    sh(
        [
            "uv",
            "run",
            "--script",
            str(REPO / "scripts/scaffold.py"),
            "new",
            "--answers",
            str(af),
            "--dest",
            str(dest),
            "--ref",
            "HEAD",
            "--src",
            str(REPO),
            "--allow-local-src",  # the client row renders the unreleased checkout on purpose
        ],
        cwd=base,
    )
    sh(["git", "add", "-A"], cwd=dest)
    return dest


def test_make_ci_green(project):
    sh(["make", "ci"], cwd=project)


def _canary(project: Path) -> Path:
    return project / "tests/canary/typegate.py"


def test_canary_mutation_a_well_typed_keeps_comment(project):
    f = _canary(project)
    orig = f.read_text()
    assert 'takes_int("not an int")' in orig
    try:
        f.write_text(orig.replace('takes_int("not an int")', "takes_int(1)"))
        r = sh(["make", "python-typecheck"], cwd=project, ok=False)
        assert r.returncode != 0 and "unused-ignore-comment" in r.stdout + r.stderr
    finally:
        f.write_text(orig)


def test_canary_mutation_b_drop_comment_keeps_error(project):
    f = _canary(project)
    orig = f.read_text()
    marked = "Canary(x=object())  # ty: ignore[invalid-argument-type]"
    assert marked in orig
    try:
        f.write_text(orig.replace(marked, "Canary(x=object())"))
        r = sh(["make", "python-typecheck"], cwd=project, ok=False)
        assert r.returncode != 0 and "invalid-argument-type" in r.stdout + r.stderr
    finally:
        f.write_text(orig)


_TOKEN_PREFIX = "ghp"


def _fake_token() -> str:
    # Assembled at runtime so no scanner-matching literal lands in the repo, not even in the
    # .pyc: CPython constant-folds `"ghp_" + "..."` into one literal that `gitleaks dir` flags.
    return f"{_TOKEN_PREFIX}_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


def test_audit_red_on_planted_secret_then_green(project):
    leak = project / "leak.txt"
    leak.write_text(f"token = {_fake_token()}\n")
    try:
        assert sh(["make", "audit"], cwd=project, ok=False).returncode != 0  # untracked
        sh(["git", "add", "leak.txt"], cwd=project)
        assert sh(["make", "audit"], cwd=project, ok=False).returncode != 0  # tracked
    finally:
        sh(["git", "rm", "-q", "--cached", "leak.txt"], cwd=project, ok=False)
        leak.unlink()
    sh(["make", "audit"], cwd=project)


def test_gitignore_block_and_overlay_ignored(project):
    text = (project / ".gitignore").read_text()
    assert "# >>> scaffold >>>" in text and ".review/" in text
    for path in [
        ".review/x",
        ".claude/settings.local.json",
        "CLAUDE.local.md",
        ".claude/skills/isolated-review-personal/SKILL.md",
    ]:
        assert (
            sh(["git", "check-ignore", "-q", path], cwd=project, ok=False).returncode
            == 0
        ), path


def test_dependencies_present(project):
    lock = (project / "uv.lock").read_text()
    for dep in [
        "structlog",
        "pydantic-settings",
        "ty",
        "ruff",
        "pytest-randomly",
        "deptry",
    ]:
        assert f'name = "{dep}"' in lock, dep


def test_make_hooks_installs_pre_commit(project):
    sh(["make", "hooks"], cwd=project)
    assert "pre-commit" in (project / ".git/hooks/pre-commit").read_text()
