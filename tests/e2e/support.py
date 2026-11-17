"""Shared e2e helpers (network). Not a test module: pytest collects only test_*.py."""

import json
import os
import secrets
import shutil
import string
import subprocess
from pathlib import Path

import yaml
from helpers import REPO

COPIER = (
    "copier@"
    + yaml.safe_load((REPO / "template/pins.yml").read_text())["copier_version"][
        "default"
    ]
)
# rendered projects run in their own .venv; the dev venv must not leak in; git needs an identity
ENV = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"} | {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@t",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@t",
}


def fake_token() -> str:
    """A GitHub token shape (gitleaks rule github-pat), built at runtime from random characters. No
    scanner-matching literal is in the repository, in the source or in a .pyc."""
    alphabet = string.ascii_letters + string.digits
    return "ghp_" + "".join(secrets.choice(alphabet) for _ in range(36))


def sh(
    cmd: list, cwd: Path, ok: bool = True, env: dict | None = None
) -> subprocess.CompletedProcess:
    r = subprocess.run(
        [str(c) for c in cmd],
        cwd=cwd,
        env=ENV if env is None else env,
        capture_output=True,
        text=True,
        check=False,
    )
    if ok:
        assert r.returncode == 0, f"{cmd}\n{r.stdout}{r.stderr}"
    return r


def commit_working_tree(clone: Path) -> None:
    """Replace the clone's tree with the real repo's working tree (tracked + untracked, not ignored)."""
    for rel in sh(["git", "ls-files", "-z"], clone).stdout.split("\0"):
        if rel:
            (clone / rel).unlink(missing_ok=True)
    listed = sh(
        ["git", "ls-files", "-co", "--exclude-standard", "-z"], REPO
    ).stdout.split("\0")
    copied = 0
    for rel in filter(None, listed):
        src = REPO / rel
        if src.is_file():  # tracked-but-deleted paths are listed too
            (clone / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, clone / rel)
            copied += 1
    assert copied > 50
    # N9: copier clones this repo right after the commit. With auto maintenance on, the commit starts a detached
    # `git maintenance run --auto`, which packs the clone's loose objects (the source repo's ~570, above the
    # loose-objects threshold of 100) and deletes them while copier's `git clone` still copies them: "fatal: failed
    # to copy file to ... No such file or directory". Off in this throwaway clone, its objects stay put.
    sh(["git", "config", "maintenance.auto", "false"], clone)
    sh(["git", "add", "-A"], clone)
    sh(["git", "commit", "-qm", "working tree", "--allow-empty"], clone)


SCAFFOLD = ["uv", "run", "--script", str(REPO / "scripts/scaffold.py")]
# Spec §1.7: a repo shaped like the spike fixture — a team Makefile with its own `ci`, block-style pre-commit,
# .gitignore, a CI workflow, docs/, CLAUDE.md and .claude/settings.json. Shared by the adopt and dbt e2e files (S46).
TEAM = {
    "dbt_project.yml": "name: fixture\nversion: '1.0.0'\nprofile: fixture\nmodel-paths: [models]\n",
    "models/staging/stg_orders.sql": "select 1 as order_id\n",
    "profiles.yml": "fixture:\n  target: dev\n  outputs:\n    dev: {type: duckdb, path: ':memory:'}\n",
    "Makefile": ".DEFAULT_GOAL := build\n.PHONY: build test ci\nbuild:\n\t@echo team-build\ntest:\n\t@echo team-test\n"
    "ci: build test\n\t@echo team-ci-done\n",
    ".pre-commit-config.yaml": "repos:\n  - repo: local\n    hooks:\n      - id: team-check\n        name: team check\n"
    "        entry: 'true'\n        language: system\n        pass_filenames: false\n",
    ".gitignore": "target/\ndbt_packages/\nlogs/\n# team additions\nnotes/\n",
    ".github/workflows/ci.yml": "name: team-ci\non: [pull_request]\npermissions: {}\njobs:\n  build:\n"
    "    runs-on: ubuntu-24.04\n    permissions: {contents: read}\n    steps:\n      - run: echo team\n",
    "docs/architecture.md": "# Architecture\n",
    "README.md": "# Team repo\n",
    "CLAUDE.md": "# Team notes\n\nUse the team runbook.\n",
    ".claude/settings.json": json.dumps(
        {"permissions": {"allow": ["Bash(dbt *)"]}}, indent=2
    )
    + "\n",
}


def _fixture(base, name="fixture", drop=(), extra=None):
    fx = base / name
    for rel, text in {
        **{k: v for k, v in TEAM.items() if k not in drop},
        **(extra or {}),
    }.items():
        (fx / rel).parent.mkdir(parents=True, exist_ok=True)
        (fx / rel).write_text(text)
    sh(["git", "init", "-q", "-b", "main"], fx)
    # N9 (T11 review M6): copier update reads this repo's objects; no background repack under it
    sh(["git", "config", "maintenance.auto", "false"], fx)
    sh(["git", "add", "-A"], fx)
    sh(["git", "commit", "-qm", "existing team repo"], fx)
    return fx


def _adopt(base, fx, answers, *extra, src=REPO):
    """`src`: a committed clone (commit_working_tree) when a later `copier update` must replay the recorded commit;
    the working tree's dirty-template commit exists only in copier's throwaway clone."""
    af = base / f"{fx.name}.json"
    af.write_text(json.dumps({"base_branch": "main", **answers}))
    return sh(
        [
            *SCAFFOLD,
            "adopt",
            "--answers",
            af,
            "--dest",
            fx,
            "--ref",
            "HEAD",
            "--src",
            src,
            *extra,
        ],
        base,
        ok=False,
    )
