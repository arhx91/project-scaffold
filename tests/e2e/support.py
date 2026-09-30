"""Shared e2e helpers (network). Not a test module: pytest collects only test_*.py."""

import os
import shutil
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


def sh(cmd: list, cwd: Path, ok: bool = True) -> subprocess.CompletedProcess:
    r = subprocess.run(
        [str(c) for c in cmd],
        cwd=cwd,
        env=ENV,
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
    sh(["git", "add", "-A"], clone)
    sh(["git", "commit", "-qm", "working tree", "--allow-empty"], clone)
