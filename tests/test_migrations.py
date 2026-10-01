import re

import pytest
import yaml
from copier import run_copy
from helpers import (
    BASE_ANSWERS,
    REPO,
    load_yaml_docs,
    previous_tag,
    render,
    rendered_files,
    version_tuple,
)

ACTIONS = {"move", "restore", "delete", "fold"}


def _entries() -> list[dict]:
    return yaml.safe_load((REPO / "template/migrations.yml").read_text())


def test_migration_entries_are_well_formed():
    entries = _entries()
    assert entries  # presence sibling
    for e in entries:
        assert e["action"] in ACTIONS, e
        assert version_tuple(e["version"]) and e["version"].startswith("v"), e
        assert ("to" in e) == (e["action"] in {"move", "fold"}), e
        assert e.get("performed_by", "scaffold.py") == "scaffold.py", e
        assert "performed_by" not in e or e["action"] == "move", e


@pytest.mark.parametrize(
    "answers",
    [{}, {"audience": "client", "agent_layer": False}],
    ids=["personal", "client-noagent"],
)
def test_every_path_the_previous_release_rendered_has_a_migration_entry(
    tmp_path, answers
):
    """D17: a path one release renders and the next stops rendering needs a migration entry."""
    prev = previous_tag()
    old = tmp_path / "old"
    run_copy(
        str(REPO),
        str(old),
        data={**BASE_ANSWERS, **answers},
        vcs_ref=prev,
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    old_files = set(rendered_files(old))
    assert len(old_files) > 10  # presence sibling: the previous release really rendered
    new_files = set(rendered_files(render(tmp_path / "new", **answers)))
    covered = {
        e["path"]
        for e in _entries()
        if version_tuple(e["version"]) > version_tuple(prev)
    }
    assert sorted(old_files - new_files - covered) == []


def test_migrate_script_runs_both_stages_for_every_version():
    runs = [
        m
        for m in load_yaml_docs(REPO / "copier.yml")[0]["_migrations"]
        if re.search(r'migrate\.py" (before|after) ', str(m.get("command")))
    ]
    got = {
        (m["version"], "before" if " before " in m["command"] else "after")
        for m in runs
    }
    versions = {e["version"] for e in _entries()}
    assert versions and got == {(v, s) for v in versions for s in ("before", "after")}
    for m in runs:
        if " before " in m["command"]:
            assert "_stage == 'before'" in m["when"], (
                m
            )  # copier's default stage is after
        assert '"{{ _copier_conf.src_path }}/scripts/migrate.py"' in m["command"], (
            m
        )  # R4: from the template checkout


def test_the_practices_migration_runs_after_the_render_with_the_answers():
    """R11: v0.2.1 has no path entry; its migration is migrate.py practices, in copier's default after stage."""
    [m] = [
        m
        for m in load_yaml_docs(REPO / "copier.yml")[0]["_migrations"]
        if " practices " in str(m.get("command"))
    ]
    assert m["version"] == "v0.2.1" and "when" not in m
    for arg in (
        '"{{ _copier_conf.src_path }}/scripts/migrate.py" practices',
        "--version v0.2.1",
        '--decisions-dir "{{ decisions_dir }}"',
        '--base-branch "{{ base_branch }}"',
    ):
        assert arg in m["command"], arg
