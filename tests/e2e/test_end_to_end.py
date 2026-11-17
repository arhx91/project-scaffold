"""L3: render real projects (network) and run their own gates (spec §6 L3)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml
from helpers import REPO
from support import fake_token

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
    assert (project / "uv.lock").is_file()  # carry 4: a real copy ran the uv lock task
    out = sh(["make", "scaffold-ci"], cwd=project).stdout
    for label in (
        "ruff",
        "ty",
        "pytest",
        "uv-audit",
        "gitleaks",
    ):  # R14: each real gate counted a non-empty set
        assert re.search(rf"^{label}: [1-9]\d* files$", out, re.MULTILINE), label
    assert (
        "ratchet: skipped, the repository has no commits yet" in out
    )  # case 1: before the first commit
    assert (project / ".scaffold/guard.baseline").is_file()
    assert (
        len(list((project / "docs/decisions").glob("*-adopt-project-scaffold.md"))) == 1
    )


def _canary(project: Path) -> Path:
    return project / "tests/canary/typegate.py"


def test_canary_mutation_a_well_typed_keeps_comment(project):
    f = _canary(project)
    orig = f.read_text()
    assert 'takes_int("not an int")' in orig
    try:
        f.write_text(orig.replace('takes_int("not an int")', "takes_int(1)"))
        r = sh(["make", "scaffold-python-typecheck"], cwd=project, ok=False)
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
        r = sh(["make", "scaffold-python-typecheck"], cwd=project, ok=False)
        assert r.returncode != 0 and "invalid-argument-type" in r.stdout + r.stderr
    finally:
        f.write_text(orig)


def test_audit_red_on_planted_secret_then_green(project):
    leak = project / "leak.txt"
    leak.write_text(f"token = {fake_token()}\n")
    try:
        assert (
            sh(["make", "scaffold-audit"], cwd=project, ok=False).returncode != 0
        )  # untracked
        sh(["git", "add", "leak.txt"], cwd=project)
        assert (
            sh(["make", "scaffold-audit"], cwd=project, ok=False).returncode != 0
        )  # tracked
    finally:
        sh(["git", "rm", "-q", "--cached", "leak.txt"], cwd=project, ok=False)
        leak.unlink()
    sh(["make", "scaffold-audit"], cwd=project)


def test_audit_skips_core_generated_folders_but_scans_an_ignored_env(project):
    """v0.5.3: the scan skips the untracked files of the skip folders (core: .venv/, node_modules/, __pycache__/).
    It still scans files that git ignores, such as .env: a real token in a local .env turns the audit red. A file
    that git tracks is scanned also under a skip folder."""
    gitignore = project / ".gitignore"
    orig = gitignore.read_text()
    venv_pkg = project / ".venv/lib/pkg"
    committed = ".venv/lib/pkg/committed.py"
    env = project / ".env"
    token = fake_token()
    try:
        venv_pkg.mkdir(parents=True)
        (venv_pkg / "test_sampling.py").write_text(f'token = "{token}"\n')
        out = sh(
            ["make", "scaffold-core-audit"], cwd=project
        ).stdout  # generated folder: green
        assert re.search(
            r"gitleaks \(working tree scan.*Passed", out
        )  # presence sibling: the hook ran
        (project / committed).write_text(f'token = "{token}"\n')
        sh(["git", "add", "-f", committed], cwd=project)
        r = sh(["make", "scaffold-core-audit"], cwd=project, ok=False)
        assert r.returncode != 0 and "leaks found" in r.stdout + r.stderr, (
            "tracked .venv/"
        )
        sh(["git", "rm", "-q", "--cached", committed], cwd=project)
        (project / committed).unlink()
        gitignore.write_text(orig + ".env\n")
        env.write_text(f"TOKEN={token}\n")
        ignored = sh(["git", "check-ignore", ".env"], cwd=project)
        assert ignored.stdout.strip()  # presence sibling: git ignores the planted file
        r = sh(["make", "scaffold-core-audit"], cwd=project, ok=False)
        assert r.returncode != 0 and "leaks found" in r.stdout + r.stderr, ".env"
    finally:
        sh(
            ["git", "rm", "-q", "--cached", "--ignore-unmatch", committed],
            cwd=project,
            ok=False,
        )
        env.unlink(missing_ok=True)
        shutil.rmtree(venv_pkg, ignore_errors=True)
        gitignore.write_text(orig)


def test_gitignore_block_and_overlay_ignored(project):
    text = (project / ".gitignore").read_text()
    assert "# >>> scaffold:core >>>" in text and ".review/" in text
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
    sh(["make", "scaffold-hooks"], cwd=project)
    assert "pre-commit" in (project / ".git/hooks/pre-commit").read_text()


def test_local_ruff_hooks_use_the_project_pin(project):
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())[
        "pre_commit_version"
    ]["default"]
    for hook in ("scaffold-ruff-check", "scaffold-ruff-format"):
        sh(["uvx", f"pre-commit@{pin}", "run", hook, "--all-files"], cwd=project)


def test_new_project_has_the_one_shape(project):
    assert (project / ".copier-answers.scaffold.yml").is_file() and not (
        project / ".copier-answers.yml"
    ).exists()
    make = (project / "Makefile").read_text()
    assert "ci: scaffold-ci" in make and make.rstrip().endswith(
        "# <<< scaffold:core <<<"
    )
    # the alias reaches the gates: `make -n` prints recipes, and this line is scaffold-python-lint's
    assert (
        "uv run ruff check ."
        in sh(["make", "-n", "ci"], cwd=project).stdout.splitlines()
    )
