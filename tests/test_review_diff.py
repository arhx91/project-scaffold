import os
import stat
import subprocess
from pathlib import Path

import pytest
from helpers import render


def git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def repo(tmp_path):
    p = render(tmp_path / "p")
    git(p, "init", "-q", "-b", "main")
    git(p, "add", "-A")
    git(p, "commit", "-qm", "base")
    git(p, "checkout", "-qb", "feature")
    return p


def run(p: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["./scripts/scaffold/review-diff.sh"],
        cwd=p,
        capture_output=True,
        text=True,
        check=False,
    )


def test_executable(repo):
    assert os.stat(repo / "scripts/scaffold/review-diff.sh").st_mode & stat.S_IXUSR


def test_untracked_new_file_is_shown(repo):
    (repo / "brand_new.py").write_text("x = 1\n")
    out = run(repo)
    assert out.returncode == 0 and "brand_new.py" in out.stdout


def test_modified_tracked_file_is_shown(repo):  # presence sibling of the untracked case
    (repo / "README.md").write_text("# changed\n")
    assert "README.md" in run(repo).stdout


def test_no_evidence_file(repo):
    assert "NO EVIDENCE FILE" in run(repo).stdout


def test_master_default_branch(tmp_path):
    # Committed on a branch off master: only a master merge-base shows it
    # (diff against HEAD would be empty and the file is no longer untracked).
    p = render(tmp_path / "m")
    git(p, "init", "-q", "-b", "master")
    git(p, "add", "-A")
    git(p, "commit", "-qm", "base")
    git(p, "checkout", "-qb", "feature")
    (p / "new.txt").write_text("n\n")
    git(p, "add", "new.txt")
    git(p, "commit", "-qm", "feature work")
    out = run(p)
    assert out.returncode == 0 and "new.txt" in out.stdout


def test_committed_change_against_main(repo):  # sibling of the master case
    (repo / "committed.txt").write_text("c\n")
    git(repo, "add", "committed.txt")
    git(repo, "commit", "-qm", "feature work")
    out = run(repo)
    assert out.returncode == 0 and "committed.txt" in out.stdout


def test_detached_head_and_single_commit(repo):
    git(repo, "checkout", "-q", "--detach")
    out = run(repo)
    assert (
        out.returncode == 0
        and "NO EVIDENCE FILE" in out.stdout
        and "fatal" not in out.stderr
    )


def test_untracked_path_with_space_is_shown(repo):
    (repo / "my file.py").write_text("x = 1\n")
    out = run(repo)
    assert out.returncode == 0 and "+++ b/my file.py" in out.stdout


def test_untracked_non_ascii_path_is_shown(repo):
    # git quotes non-ASCII paths ("caf\303\251.py") unless core.quotePath=false; the quoted
    # name is not a file, so diff --no-index could not access it and the file vanished
    (repo / "café.py").write_text("x = 1\n")
    out = run(repo)
    assert out.returncode == 0 and "+++ b/café.py" in out.stdout
    assert "Could not access" not in out.stderr


def test_tracked_non_ascii_path_is_shown_unquoted(
    repo,
):  # sibling: the diff "$base" call
    (repo / "naïve.txt").write_text("a\n")
    git(repo, "add", "naïve.txt")
    git(repo, "commit", "-qm", "feature work")
    assert "+++ b/naïve.txt" in run(repo).stdout


def test_unresolvable_base_prints_the_marker_first_and_exits_0(tmp_path):
    p = render(tmp_path / "d")
    git(p, "init", "-q", "-b", "develop")
    git(p, "add", "-A")
    git(p, "commit", "-qm", "base")
    (p / "x.txt").write_text("x\n")
    out = run(p)
    assert out.returncode == 0  # a non-zero exit would abort the whole skill (C6)
    assert out.stdout.splitlines() == ["BASE UNRESOLVED: main, master"]
