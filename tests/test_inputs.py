"""Spec §2.1a zero-input rule (plan R14): a gate counts its input set, not the diff, and fails when it is empty."""

import subprocess

import pytest
from helpers import REPO, load_module

inputs = load_module(
    REPO / "template/project/scripts/scaffold/inputs.py", "inputs_under_test"
)
G = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
PY = [":(glob)**/*.py"]


@pytest.fixture
def repo(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "README.md").write_text("# r\n")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _commit(repo):
    subprocess.run([*G, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*G, "commit", "-qm", "c"], cwd=repo, check=True)


def test_an_empty_input_set_fails(repo, capsys):
    assert inputs.main(["pycheck", *PY]) == 1
    assert capsys.readouterr().out.startswith("pycheck: 0 files")


def test_untracked_files_count_and_ignored_files_do_not(repo, capsys):
    (repo / "a.py").write_text("x = 1\n")
    (repo / ".gitignore").write_text("b.py\n")
    (repo / "b.py").write_text("x = 1\n")
    assert inputs.main(["pycheck", *PY]) == 0
    assert capsys.readouterr().out == "pycheck: 1 files\n"


def test_a_committed_unchanged_file_counts(repo, capsys):
    """The input set, not the diff: a change that touches no Python file still has inputs."""
    (repo / "src").mkdir()
    (repo / "src/a.py").write_text("x = 1\n")
    _commit(repo)
    (repo / "README.md").write_text("# changed\n")
    assert inputs.main(["pycheck", *PY]) == 0
    assert capsys.readouterr().out == "pycheck: 1 files\n"


def test_a_deleted_tracked_file_does_not_count(repo):
    (repo / "a.py").write_text("x = 1\n")
    _commit(repo)
    (repo / "a.py").unlink()
    assert inputs.main(["pycheck", *PY]) == 1


def test_outside_a_git_repository_it_exits_2(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as e:
        inputs.main(["pycheck", *PY])
    assert e.value.code == 2


def test_a_call_without_pathspecs_is_a_usage_error(repo):
    assert inputs.main(["pycheck"]) == 2


def _on_feature(repo):
    """main holds one commit; HEAD is on `feature`, one commit ahead."""
    subprocess.run(
        ["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=repo, check=True
    )
    _commit(repo)
    subprocess.run([*G, "checkout", "-qb", "feature"], cwd=repo, check=True)


SQL = [":(glob)**/*.sql"]


def test_changed_counts_committed_staged_and_untracked_changes(repo, capsys, tmp_path):
    (repo / "old.sql").write_text("select 1\n")
    (repo / "gone.sql").write_text("select 2\n")
    (repo / "staged.sql").write_text("select 5\n")
    (repo / "unstaged.sql").write_text("select 6\n")
    _on_feature(repo)
    (repo / "old.sql").write_text("select 3\n")
    _commit(repo)  # committed change
    (repo / "staged.sql").write_text("select 7\n")
    subprocess.run([*G, "add", "staged.sql"], cwd=repo, check=True)  # staged only
    (repo / "unstaged.sql").write_text("select 8\n")  # unstaged only
    (repo / "new.sql").write_text("select 4\n")  # untracked
    (repo / "gone.sql").unlink()  # deleted: no input, no change
    listing = tmp_path / "changed.txt"
    assert (
        inputs.main(
            ["sql", "--changed", "--base-branch", "main", "--list", str(listing), *SQL]
        )
        == 0
    )
    assert capsys.readouterr().out == "sql: 4 changed of 4 files\n"
    assert listing.read_text().splitlines() == [
        "new.sql",
        "old.sql",
        "staged.sql",
        "unstaged.sql",
    ]


def test_no_changed_file_passes_but_an_empty_input_set_fails(repo, capsys):
    (repo / "a.sql").write_text("select 1\n")
    _on_feature(repo)
    assert inputs.main(["sql", "--changed", "--base-branch", "main", *SQL]) == 0
    assert capsys.readouterr().out == "sql: 0 changed of 1 files\n"
    assert inputs.main(["py", "--changed", "--base-branch", "main", *PY]) == 1
    assert "0 files" in capsys.readouterr().out


def test_changed_fails_when_the_base_does_not_resolve(repo, capsys):
    (repo / "a.sql").write_text("select 1\n")
    _on_feature(repo)
    assert inputs.main(["sql", "--changed", "--base-branch", "trunk", *SQL]) == 1
    assert "cannot resolve the base branch 'trunk'" in capsys.readouterr().out


def test_a_renamed_file_counts_once_at_its_new_path(repo):
    (repo / "a.sql").write_text("select 1\n")
    _on_feature(repo)
    subprocess.run([*G, "mv", "a.sql", "b.sql"], cwd=repo, check=True)
    _commit(repo)
    assert inputs.changed(repo, SQL, inputs.resolve_base(repo, "main")) == ["b.sql"]


def test_unrelated_history_fails_loudly_with_a_fetch_hint(repo, capsys):
    """No merge base (a shallow clone, or an unrelated base): exit 2, not a count against the base tip."""
    (repo / "a.sql").write_text("select 1\n")
    _on_feature(repo)
    subprocess.run([*G, "checkout", "-q", "--orphan", "other"], cwd=repo, check=True)
    # its own message: same tree, author and second as main's commit would give the same SHA
    subprocess.run([*G, "commit", "-qm", "unrelated"], cwd=repo, check=True)
    subprocess.run([*G, "checkout", "-q", "feature"], cwd=repo, check=True)
    with pytest.raises(SystemExit) as e:
        inputs.main(["sql", "--changed", "--base-branch", "other", *SQL])
    assert e.value.code == 2
    err = capsys.readouterr().err
    assert "inputs: no merge base with '" in err
    # the fetch hint is the fix (F1); fix re-review 1 found it unasserted
    assert "fetch more history: git fetch --deepen, or fetch-depth: 0" in err


def test_changed_without_a_base_branch_is_a_usage_error(repo):
    (repo / "a.sql").write_text("select 1\n")
    assert inputs.main(["sql", "--changed", *SQL]) == 2


@pytest.mark.parametrize(
    "option", [["--base-branch", "main"], ["--before", "HEAD"], ["--list", "x.txt"]]
)
def test_a_changed_option_without_changed_is_a_usage_error(repo, option):
    (repo / "a.sql").write_text("select 1\n")
    assert inputs.main(["sql", *option, *SQL]) == 2
