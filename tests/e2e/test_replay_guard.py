"""Spec §1.7: an update from a version whose task fails in an empty directory succeeds, because every
task carries scaffold_real_dst and copier skips it in its old/new replay copies."""

import json

import pytest
from helpers import REPO
from support import COPIER, commit_working_tree, sh

pytestmark = pytest.mark.e2e

PROBE = '  - command: test -f team-marker.txt\n    when: "{{ scaffold_real_dst }}"\n'


def test_update_from_a_guarded_version_skips_its_tasks_in_the_replays(tmp_path):
    clone = tmp_path / "tmpl"
    sh(["git", "clone", "-q", str(REPO), str(clone)], tmp_path)
    commit_working_tree(clone)
    cfg = clone / "copier.yml"
    cfg.write_text(cfg.read_text().replace("_tasks:\n", "_tasks:\n" + PROBE, 1))
    sh(
        ["git", "commit", "-qam", "probe task: fails anywhere but the real project"],
        clone,
    )
    sh(["git", "tag", "v90.0.0"], clone)
    mk = clone / "template/project/scaffold.mk.jinja"
    mk.write_text(mk.read_text() + "# v90.0.1\n")
    sh(["git", "commit", "-qam", "v90.0.1"], clone)
    sh(["git", "tag", "v90.0.1"], clone)

    proj = tmp_path / "proj"
    proj.mkdir()
    sh(["git", "init", "-q"], proj)
    # no --package: without a build system, the `uv add` tasks resolve deps without building a src/ package
    sh(["uv", "init", "-q", "--bare", "--name", "probe"], proj)
    (proj / "team-marker.txt").write_text("exists only in the real project\n")
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "team"], proj)
    answers = tmp_path / "answers.json"
    answers.write_text(
        json.dumps(
            {
                "project_name": "probe",
                "packs": ["python"],
                "audience": "personal",
                "python_version": "3.12",
                "observability": "none",
            }
        )
    )
    sh(
        [
            "uvx",
            COPIER,
            "copy",
            "--trust",
            "--defaults",
            "--data-file",
            answers,
            "--vcs-ref",
            "v90.0.0",
            clone,
            proj,
        ],
        tmp_path,
    )
    assert (
        proj / "Makefile"
    ).is_file()  # presence: the guarded sync task ran in the real destination
    sh(["git", "add", "-A"], proj)
    sh(["git", "commit", "-qm", "v90.0.0 render"], proj)

    update = [
        "uvx",
        COPIER,
        "update",
        "--trust",
        "--defaults",
        "-a",
        ".copier-answers.scaffold.yml",
    ]
    sh([*update, "--vcs-ref", "v90.0.1"], proj)
    assert "_commit: v90.0.1" in (proj / ".copier-answers.scaffold.yml").read_text()
    assert "# v90.0.1" in (proj / "scaffold.mk").read_text()
