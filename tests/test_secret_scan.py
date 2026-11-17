"""v0.5.3: scripts/scaffold/secret-scan.sh copies the working tree without the untracked files of the skip folders,
then runs gitleaks on the copy. A fake gitleaks on PATH records what the copy holds, so no network is needed."""

import os
import subprocess
from pathlib import Path

import pytest
from helpers import REPO

SCRIPT = REPO / "template/project/scripts/scaffold/secret-scan.sh"
G = ["git", "-c", "user.email=t@t", "-c", "user.name=t"]
SKIP = "# core\n.venv/\n__pycache__/\n/.scaffold/dbt/\n/dbt_packages/\n/projects/mkt/target/\n"
# The fake gitleaks lists the files of the copy and its own arguments. It exits 1 when a copied file holds
# FAKE_LEAK (a stand-in for a finding), else with $FAKE_RC.
FAKE = """#!/bin/sh
printf '%s\\n' "$*" > "$FAKE_OUT.args"
find . \\( -type f -o -type l \\) | sed 's|^\\./||' | LC_ALL=C sort > "$FAKE_OUT"
if grep -rqs FAKE_LEAK .; then exit 1; fi
exit "${FAKE_RC:-0}"
"""


@pytest.fixture
def repo(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gitleaks").write_text(FAKE)
    (bin_dir / "gitleaks").chmod(0o755)
    r = tmp_path / "r"
    r.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=r, check=True)
    (r / "scripts/scaffold").mkdir(parents=True)
    (r / "scripts/scaffold/secret-scan-skip.lines").write_text(SKIP)
    (r / ".gitignore").write_text(".env\ndbt_packages/\ntarget/\nlogs/\n")
    return r


def _write(root: Path, *rels: str) -> None:
    for rel in rels:
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x\n")


def scan(
    repo: Path, *args: str, rc: int = 0, extra_env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess, list[str]]:
    out = repo.parent / "scanned"
    out.unlink(missing_ok=True)
    env = (
        os.environ
        | {
            "PATH": f"{repo.parent / 'bin'}:{os.environ['PATH']}",
            "FAKE_OUT": str(out),
            "FAKE_RC": str(rc),
        }
        | (extra_env or {})
    )
    r = subprocess.run(
        [str(SCRIPT), *args],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return r, (out.read_text().splitlines() if out.exists() else [])


def test_skips_untracked_files_of_the_skip_folders_and_keeps_everything_else(repo):
    _write(
        repo,
        ".env",  # ignored, not generated: scanned
        "dbt_packages/pkg/integration_tests/test_sampling.py",  # anchored: skipped
        "app/dbt_packages/own.py",  # the anchored name elsewhere: scanned
        "projects/mkt/target/run.sql",  # anchored under a project: skipped
        "projects/core/target/run.sql",  # not in the list: scanned
        "app/logs/server.log",  # ignored, not in the list: scanned
        ".venv/lib/x.py",  # core name at the root: skipped
        "sub/.venv/lib/x.py",  # core name at any depth: skipped
        "src/__pycache__/m.pyc",
        ".scaffold/dbt/base/profiles.yml",
        "dir with space/a b.txt",
    )
    r, files = scan(repo)
    assert r.returncode == 0, r.stderr
    assert files == [
        ".env",
        ".gitignore",
        "app/dbt_packages/own.py",
        "app/logs/server.log",
        "dir with space/a b.txt",
        "projects/core/target/run.sql",
        "scripts/scaffold/secret-scan-skip.lines",
    ]
    assert (repo.parent / "scanned.args").read_text().split() == [
        "dir",
        ".",
        "--redact",
    ]


def test_a_tracked_file_under_a_skip_folder_is_always_scanned(repo):
    tracked = [
        "dbt_packages/pkg/committed.py",
        "projects/mkt/target/committed.sql",
        "sub/.venv/committed.py",
        ".scaffold/dbt/committed.yml",
    ]
    _write(repo, *tracked, "dbt_packages/pkg/untracked.py", "dbt_packages/gone.py")
    subprocess.run(
        [*G, "add", "-f", *tracked, "dbt_packages/gone.py"], cwd=repo, check=True
    )
    (
        repo / "dbt_packages/gone.py"
    ).unlink()  # tracked but deleted: no error, not copied
    r, files = scan(repo)
    assert r.returncode == 0, r.stderr
    assert set(tracked) <= set(files)
    assert (
        "dbt_packages/pkg/untracked.py" not in files
        and "dbt_packages/gone.py" not in files
    )


@pytest.mark.parametrize(
    "var",
    [
        "GIT_LITERAL_PATHSPECS",
        "GIT_GLOB_PATHSPECS",
        "GIT_NOGLOB_PATHSPECS",
        "GIT_ICASE_PATHSPECS",
    ],
)
def test_a_pathspec_variable_in_the_environment_cannot_drop_a_tracked_file(repo, var):
    """Re-review N1: GIT_LITERAL_PATHSPECS=1 read the :(glob) pathspecs as literal paths, so a tracked key under a
    skip folder dropped out of the scan and the scan passed. The script clears these variables."""
    rel = "logs/committed.log"
    (repo / "scripts/scaffold/secret-scan-skip.lines").write_text("/logs/\n.venv/\n")
    (repo / "logs").mkdir()
    (repo / rel).write_text("token = FAKE_LEAK\n")
    subprocess.run([*G, "add", "-f", rel], cwd=repo, check=True)
    r, files = scan(repo, extra_env={var: "1"})
    assert rel in files
    assert r.returncode == 1  # the stand-in finding: the scan fails


def test_the_exit_code_of_gitleaks_passes_through_and_extra_arguments_reach_it(repo):
    r, files = scan(repo, "--no-banner", rc=1)
    assert r.returncode == 1 and files  # presence sibling: the fake ran on the copy
    assert (repo.parent / "scanned.args").read_text().split() == [
        "dir",
        ".",
        "--redact",
        "--no-banner",
    ]


def test_a_skip_list_given_by_option_replaces_the_default(repo):
    (repo / "alt.lines").write_text("/app/\n")
    _write(repo, "app/x.py", "dbt_packages/p.py")
    r, files = scan(repo, "--skip-list", "alt.lines")
    assert r.returncode == 0, r.stderr
    assert "app/x.py" not in files and "dbt_packages/p.py" in files


@pytest.mark.parametrize(
    "entry", ["/", "//x/", "a/../b/", "./x/", "x\\y/", "a*/", "a?/", "[ab]/"]
)
def test_an_entry_that_is_not_a_plain_folder_path_stops_the_scan(repo, entry):
    (repo / "scripts/scaffold/secret-scan-skip.lines").write_text(f"{entry}\n")
    r, files = scan(repo)
    assert (
        r.returncode == 2 and "is not a plain folder path" in r.stderr and files == []
    )


def test_a_missing_skip_list_stops_the_scan(repo):
    (repo / "scripts/scaffold/secret-scan-skip.lines").unlink()
    r, files = scan(repo)
    assert r.returncode == 2 and "run the scaffold update" in r.stderr and files == []


def test_no_temp_folder_is_left_behind(repo, tmp_path):
    tmp = tmp_path / "t"
    tmp.mkdir()
    env = os.environ | {
        "PATH": f"{repo.parent / 'bin'}:{os.environ['PATH']}",
        "FAKE_OUT": str(tmp_path / "scanned"),
        "TMPDIR": str(tmp),
    }
    for rc in ("0", "1"):
        subprocess.run(
            [str(SCRIPT)],
            cwd=repo,
            env=env | {"FAKE_RC": rc},
            capture_output=True,
            check=False,
        )
    assert list(tmp.iterdir()) == []
