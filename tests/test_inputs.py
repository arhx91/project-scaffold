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
