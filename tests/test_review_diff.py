import os
import stat
import subprocess
from pathlib import Path

import pytest
from helpers import REPO, render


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


def test_template_script_is_executable_in_the_git_index():
    """copier update from a committed ref takes the mode from the template's git index (decision 0003 P3);
    a render from the dirty working tree reads the file's mode instead, so test_executable cannot see this."""
    rel = "template/project/scripts/scaffold/review-diff.sh.jinja"
    out = subprocess.run(
        ["git", "ls-files", "-s", "--", rel],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.split()[:1] == ["100755"], (
        out.stdout
    )  # an empty listing (path untracked) is red too


def test_untracked_new_file_is_shown(repo):
    (repo / "brand_new.py").write_text("x = 1\n")
    out = run(repo)
    assert out.returncode == 0 and "brand_new.py" in out.stdout


def test_modified_tracked_file_is_shown(repo):  # presence sibling of the untracked case
    (repo / "README.md").write_text("# changed\n")
    assert "README.md" in run(repo).stdout


def test_no_evidence_file(repo):
    assert "NO EVIDENCE FILE" in run(repo).stdout


def test_a_master_base_branch_answer_diffs_against_master(tmp_path):
    # Committed on a branch off master: only a master merge-base shows it
    # (diff against HEAD would be empty and the file is no longer untracked).
    p = render(tmp_path / "m", base_branch="master")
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
    assert out.stdout.splitlines() == ["BASE UNRESOLVED: main"]


def test_the_base_branch_answer_is_the_base(tmp_path):
    """Spec §2.3 "Base branch": a repo whose base is develop diffs against develop, not against main."""
    p = render(tmp_path / "d", base_branch="develop")
    git(p, "init", "-q", "-b", "main")
    git(p, "add", "-A")
    git(p, "commit", "-qm", "base")
    git(p, "checkout", "-qb", "develop")
    (p / "on_develop.txt").write_text("d\n")
    git(p, "add", "on_develop.txt")
    git(p, "commit", "-qm", "develop work")
    git(p, "checkout", "-qb", "feature")
    (p / "feature.txt").write_text("f\n")
    git(p, "add", "feature.txt")
    git(p, "commit", "-qm", "feature work")
    out = run(p)
    assert out.returncode == 0 and "feature.txt" in out.stdout
    assert (
        "on_develop.txt" not in out.stdout
    )  # the commit on develop is part of the base, not of the review


def test_the_remote_tracking_base_serves_without_a_local_branch(tmp_path):
    """R4: a clone whose local base branch is gone still diffs against origin/<base_branch>."""
    origin = render(tmp_path / "origin")
    git(origin, "init", "-q", "-b", "main")
    git(origin, "add", "-A")
    git(origin, "commit", "-qm", "base")
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    git(clone, "checkout", "-qb", "feature")
    git(clone, "branch", "-D", "main")
    (clone / "feature.txt").write_text("f\n")
    git(clone, "add", "feature.txt")
    git(clone, "commit", "-qm", "feature work")
    out = run(clone)
    assert out.returncode == 0 and "feature.txt" in out.stdout


def test_tier_line_comes_first_with_a_base(repo):
    # the fixture's feature branch changes no file, so every count is 0; the exact line
    # tells a real guard run apart from the "tier: not computed" fallback
    out = run(repo).stdout.splitlines()
    assert out[0] == "tier: 0 slim, 0 full, 0 test"


def test_tier_notes_and_guard_errors_reach_the_reviewer(repo):
    """Hardening 57 (l): the reviewer needs the note and the slim-file errors, not only the first line."""
    (repo / "docs/scaffold/slim-paths.lines").write_text(
        "docs/**\nnope/**  why: none yet\n"
    )
    out = run(repo).stdout.splitlines()
    assert out[0].startswith("tier: ") and "not computed" not in out[0]
    assert out[1:3] == [
        "tier note: slim-paths.lines:2 matches no file yet",
        "GUARD: slim-paths.lines:1: add why: <reason> after the pattern",
    ]


def test_a_failing_guard_gives_a_not_computed_line_and_exit_0(repo):
    # a guard that fails on purpose: the review input says so and the review goes on
    (repo / "scripts/scaffold/guard.py").write_text(
        "import sys\nsys.stderr.write('boom\\n')\nsys.exit(2)\n"
    )
    r = run(repo)
    assert r.returncode == 0
    assert r.stdout.splitlines()[0] == "tier: not computed (guard failed: boom)"


def test_a_guard_crash_with_exit_1_gives_a_not_computed_line(repo):
    # an uncaught exception: Python prints a traceback to stderr and exits 1
    (repo / "scripts/scaffold/guard.py").write_text("raise RuntimeError('kaput')\n")
    r = run(repo)
    assert r.returncode == 0
    assert r.stdout.splitlines()[0] == (
        "tier: not computed (guard failed: RuntimeError: kaput)"
    )
