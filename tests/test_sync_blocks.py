import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml
from helpers import PRETTIER, REPO, render

SB_PATH = REPO / "template/project/scripts/scaffold/sync_blocks.py"


def _load():
    spec = importlib.util.spec_from_file_location("sync_blocks_under_test", SB_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sb = _load()

MAKE_SRC = "@@ preamble @@\n.DEFAULT_GOAL := scaffold-help\nci: scaffold-ci\n@@ core @@\n-include scaffold.mk\n"
GITIGNORE_SRC = "@@ core @@\n.review/\n\n@@ python @@\n.venv/\n"
PR_SRC = (
    "@@ preamble @@\n## What is now true\n@@ core @@\n- [ ] `make scaffold-ci` green\n"
)


def project(tmp_path, sources: dict[str, str], files: dict[str, str] | None = None):
    root = tmp_path / "p"
    (root / sb.BLOCKS).mkdir(parents=True)
    for name, text in sources.items():
        (root / sb.BLOCKS / (name + sb.SUFFIX)).write_text(text)
    for rel, text in (files or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text)
    return root


def test_creates_makefile_with_preamble_then_block(tmp_path):
    root = project(tmp_path, {"Makefile": MAKE_SRC})
    assert sb.sync(root) == []
    assert (root / "Makefile").read_text() == (
        ".DEFAULT_GOAL := scaffold-help\nci: scaffold-ci\n\n"
        "# >>> scaffold:core >>>\n-include scaffold.mk\n# <<< scaffold:core <<<\n"
    )


def test_existing_makefile_keeps_team_content_and_gets_no_preamble(tmp_path):
    team = ".DEFAULT_GOAL := build\nbuild:\n\t@echo build\nci: build\n"
    root = project(tmp_path, {"Makefile": MAKE_SRC}, {"Makefile": team})
    sb.sync(root)
    text = (root / "Makefile").read_text()
    assert text.startswith(team)  # team content untouched and first
    assert "ci: scaffold-ci" not in text  # the preamble is for created files only
    assert text.endswith(
        "# >>> scaffold:core >>>\n-include scaffold.mk\n# <<< scaffold:core <<<\n"
    )


def test_rerun_is_byte_identical(tmp_path):
    root = project(
        tmp_path,
        {
            "Makefile": MAKE_SRC,
            "gitignore": GITIGNORE_SRC,
            "PULL_REQUEST_TEMPLATE.md": PR_SRC,
        },
        {"Makefile": "build:\n\t@true\n", ".gitignore": "node_modules/\n"},
    )
    sb.sync(root)
    first = {
        p: (root / p).read_bytes()
        for p in ("Makefile", ".gitignore", ".github/PULL_REQUEST_TEMPLATE.md")
    }
    sb.sync(root)
    assert {p: (root / p).read_bytes() for p in first} == first


def test_refresh_replaces_only_the_block_and_keeps_lines_after_it(tmp_path):
    before = "a/\n# >>> scaffold:core >>>\nold-line/\n# <<< scaffold:core <<<\ndbt_internal_packages/\n"
    root = project(
        tmp_path, {"gitignore": "@@ core @@\n.review/\n"}, {".gitignore": before}
    )
    sb.sync(root)
    assert (root / ".gitignore").read_text() == (
        "a/\n# >>> scaffold:core >>>\n.review/\n# <<< scaffold:core <<<\ndbt_internal_packages/\n"
    )


def test_parts_are_appended_in_source_order(tmp_path):
    root = project(
        tmp_path, {"gitignore": GITIGNORE_SRC}, {".gitignore": "node_modules/\n"}
    )
    sb.sync(root)
    text = (root / ".gitignore").read_text()
    assert text.startswith(
        "node_modules/\n\n# >>> scaffold:core >>>\n.review/\n# <<< scaffold:core <<<\n"
    )
    assert text.index("scaffold:core") < text.index("scaffold:python")


def test_v01_gitignore_markers_become_core(tmp_path):
    legacy = "notes/\n# >>> scaffold >>>\n.review/\n.venv/\n# <<< scaffold <<<\n"
    root = project(tmp_path, {"gitignore": GITIGNORE_SRC}, {".gitignore": legacy})
    sb.sync(root)
    text = (root / ".gitignore").read_text()
    assert (
        "# >>> scaffold >>>" not in text and text.count("# >>> scaffold:core >>>") == 1
    )
    assert text.startswith(
        "notes/\n# >>> scaffold:core >>>\n.review/\n# <<< scaffold:core <<<\n"
    )
    assert "# >>> scaffold:python >>>\n.venv/\n# <<< scaffold:python <<<" in text


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("a/\n# >>> scaffold:core >>>\nx/\n", id="never-closed"),
        pytest.param("a/\n# <<< scaffold:core <<<\n", id="orphan-end"),
        pytest.param(
            "# <<< scaffold:core <<<\n# >>> scaffold:core >>>\n", id="reversed"
        ),
        pytest.param(
            "# >>> scaffold:core >>>\nx/\n# <<< scaffold:core <<<\n# >>> scaffold:core >>>\ny/\n# <<< scaffold:core <<<\n",
            id="duplicate",
        ),
        pytest.param(
            "# >>> scaffold >>>\nx/\n# <<< scaffold <<<\n# >>> scaffold:core >>>\ny/\n# <<< scaffold:core <<<\n",
            id="legacy-and-core",
        ),
        pytest.param("# >>> scaffold >>>\nx/\n", id="legacy-orphan"),
    ],
)
def test_malformed_markers_refused_and_file_untouched(tmp_path, content):
    root = project(tmp_path, {"gitignore": GITIGNORE_SRC}, {".gitignore": content})
    with pytest.raises(SystemExit, match="sync_blocks: .gitignore"):
        sb.sync(root)
    assert (root / ".gitignore").read_text() == content


def test_missing_source_creates_nothing_and_keeps_team_file(tmp_path):
    team_claude = "# Team notes\nUse the team runbook.\n"
    root = project(tmp_path, {"Makefile": MAKE_SRC}, {"CLAUDE.md": team_claude})
    sb.sync(root)
    assert (
        root / "CLAUDE.md"
    ).read_text() == team_claude  # no CLAUDE.md source: agent layer off
    assert not (root / ".github").exists()  # presence of Makefile below proves sync ran
    assert (root / "Makefile").exists()


def test_markdown_block_uses_html_markers(tmp_path):
    root = project(
        tmp_path,
        {"PULL_REQUEST_TEMPLATE.md": PR_SRC},
        {".github/PULL_REQUEST_TEMPLATE.md": "## Team checklist\n"},
    )
    sb.sync(root)
    # a blank line inside each marker: prettier separates an html comment from a heading or a list
    assert (root / ".github/PULL_REQUEST_TEMPLATE.md").read_text() == (
        "## Team checklist\n\n<!-- >>> scaffold:core >>> -->\n\n- [ ] `make scaffold-ci` green\n\n<!-- <<< scaffold:core <<< -->\n"
    )


def test_block_bodies_reads_back_what_sync_wrote(tmp_path):
    root = project(tmp_path, {"gitignore": GITIGNORE_SRC})
    sb.sync(root)
    assert sb.block_bodies((root / ".gitignore").read_text(), "hash", ".gitignore") == {
        "core": ".review/",
        "python": ".venv/",
    }


@pytest.mark.parametrize(
    "bad",
    ["text before\n@@ core @@\nx\n", "@@ core @@\nx\n@@ core @@\ny\n", "no sections\n"],
)
def test_parse_source_refuses_bad_sources(bad):
    with pytest.raises(SystemExit, match="sync_blocks: src"):
        sb.parse_source(bad, "src")


PRECOMMIT_SRC = (
    "@@ preamble @@\nrepos:\n@@ core @@\n"
    '  - repo: https://github.com/gitleaks/gitleaks\n    rev: "abc"\n    hooks:\n      - id: gitleaks\n'
)
DEPENDABOT_SRC = (
    "@@ preamble @@\nversion: 2\nupdates:\n@@ core @@\n"
    "  - package-ecosystem: github-actions\n    directory: /\n    schedule: {interval: weekly}\n"
    "  - package-ecosystem: pre-commit\n    directory: /\n    schedule: {interval: weekly}\n"
)


def test_precommit_created_from_preamble_is_valid(tmp_path):
    root = project(tmp_path, {"pre-commit.yaml": PRECOMMIT_SRC})
    sb.sync(root)
    cfg = root / ".pre-commit-config.yaml"
    assert yaml.safe_load(cfg.read_text())["repos"][0]["repo"].endswith("/gitleaks")
    subprocess.run(["uv", "run", "pre-commit", "validate-config", str(cfg)], check=True)


@pytest.mark.parametrize("indent", ["", "  ", "    "])
def test_yaml_block_matches_the_first_item_indent(tmp_path, indent):
    team = f"repos:\n{indent}- repo: local\n{indent}  hooks:\n{indent}    - id: team\n{indent}      name: team\n{indent}      entry: 'true'\n{indent}      language: system\n"
    root = project(
        tmp_path, {"pre-commit.yaml": PRECOMMIT_SRC}, {".pre-commit-config.yaml": team}
    )
    sb.sync(root)
    text = (root / ".pre-commit-config.yaml").read_text()
    repos = yaml.safe_load(text)["repos"]
    assert [r["repo"] for r in repos] == [
        "https://github.com/gitleaks/gitleaks",
        "local",
    ]  # block first, team kept
    assert f"\n{indent}# >>> scaffold:core >>>\n" in text


@pytest.mark.matrix
def test_block_in_prettier_formatted_team_file_stays_stable(tmp_path):
    """v0.2.2: a 2-space team file (prettier's default) with the block added still passes prettier. A team at
    4 spaces gets the block at its top-level indent (test_yaml_block_matches_the_first_item_indent)."""
    team = "repos:\n  - repo: https://github.com/psf/black-pre-commit-mirror\n    rev: 24.1.0\n    hooks:\n      - id: black\n"
    root = project(
        tmp_path, {"pre-commit.yaml": PRECOMMIT_SRC}, {".pre-commit-config.yaml": team}
    )
    # the team file alone is clean
    subprocess.run([*PRETTIER, ".pre-commit-config.yaml"], cwd=root, check=True)
    sb.sync(root)
    assert (
        "\n  # >>> scaffold:core >>>\n"
        in (root / ".pre-commit-config.yaml").read_text()
    )
    subprocess.run([*PRETTIER, ".pre-commit-config.yaml"], cwd=root, check=True)


def test_flow_style_list_refused(tmp_path):
    root = project(
        tmp_path,
        {"pre-commit.yaml": PRECOMMIT_SRC},
        {".pre-commit-config.yaml": "repos: []\n"},
    )
    with pytest.raises(SystemExit, match="no block-style top-level 'repos:'"):
        sb.sync(root)
    assert (root / ".pre-commit-config.yaml").read_text() == "repos: []\n"


def test_dependabot_duplicate_entry_skipped_with_warning(tmp_path):
    team = "version: 2\nupdates:\n- package-ecosystem: github-actions\n  directory: /\n  schedule: {interval: daily}\n"
    root = project(
        tmp_path, {"dependabot.yml": DEPENDABOT_SRC}, {".github/dependabot.yml": team}
    )
    warnings = sb.sync(root)
    doc = yaml.safe_load((root / ".github/dependabot.yml").read_text())
    ecosystems = [u["package-ecosystem"] for u in doc["updates"]]
    assert sorted(ecosystems) == [
        "github-actions",
        "pre-commit",
    ]  # ours minus the duplicate, plus the team's
    assert next(
        u for u in doc["updates"] if u["package-ecosystem"] == "github-actions"
    )["schedule"] == {"interval": "daily"}
    assert any("github-actions" in w and "already has one" in w for w in warnings)
    first = (root / ".github/dependabot.yml").read_bytes()
    sb.sync(root)
    assert (
        root / ".github/dependabot.yml"
    ).read_bytes() == first  # idempotent, even with a skipped entry


def test_dependabot_part_with_only_duplicates_inserts_no_empty_block(tmp_path):
    team = (
        "version: 2\nupdates:\n- package-ecosystem: github-actions\n  directory: /\n  schedule: {interval: daily}\n"
        "- package-ecosystem: pre-commit\n  directory: /\n  schedule: {interval: daily}\n"
    )
    root = project(
        tmp_path, {"dependabot.yml": DEPENDABOT_SRC}, {".github/dependabot.yml": team}
    )
    warnings = sb.sync(root)
    assert len(warnings) == 2
    assert "scaffold:core" not in (root / ".github/dependabot.yml").read_text()


def test_dependabot_other_target_branch_is_not_a_duplicate(tmp_path):
    team = "version: 2\nupdates:\n  - package-ecosystem: github-actions\n    directory: /\n    target-branch: develop\n    schedule: {interval: daily}\n"
    root = project(
        tmp_path, {"dependabot.yml": DEPENDABOT_SRC}, {".github/dependabot.yml": team}
    )
    assert sb.sync(root) == []
    doc = yaml.safe_load((root / ".github/dependabot.yml").read_text())
    assert [u["package-ecosystem"] for u in doc["updates"]].count("github-actions") == 2


def test_invalid_yaml_result_writes_nothing(tmp_path):
    bad_src = "@@ preamble @@\nrepos:\n@@ core @@\n  - repo: [unclosed\n"
    team = "repos:\n  - repo: local\n    hooks: []\n"
    root = project(
        tmp_path, {"pre-commit.yaml": bad_src}, {".pre-commit-config.yaml": team}
    )
    with pytest.raises(SystemExit, match="would not be valid YAML"):
        sb.sync(root)
    assert (root / ".pre-commit-config.yaml").read_text() == team


RETIRED = "permissions.deny Bash(git commit *)\npermissions.ask Bash(git commit *)\n"


def _settings_project(tmp_path, current: str, existing: dict | None = None):
    root = project(tmp_path, {})
    (root / "scripts/scaffold/settings.lines").write_text(current)
    (root / "scripts/scaffold/settings.retired.lines").write_text(RETIRED)
    if existing is not None:
        (root / ".claude").mkdir()
        (root / ".claude/settings.json").write_text(json.dumps(existing))
    return root


def test_settings_created_from_lines(tmp_path):
    root = _settings_project(tmp_path, "permissions.deny Bash(git commit *)\n")
    sb.sync(root)
    assert json.loads((root / ".claude/settings.json").read_text()) == {
        "permissions": {"deny": ["Bash(git commit *)"]}
    }


def test_settings_switch_removes_the_retired_variant_and_keeps_team_entries(tmp_path):
    existing = {
        "model": "x",
        "permissions": {"deny": ["Bash(git commit *)"], "allow": ["Bash(dbt *)"]},
    }
    root = _settings_project(tmp_path, "permissions.ask Bash(git commit *)\n", existing)
    sb.sync(root)
    assert json.loads((root / ".claude/settings.json").read_text()) == {
        "model": "x",
        "permissions": {"allow": ["Bash(dbt *)"], "ask": ["Bash(git commit *)"]},
    }


def test_settings_unchanged_content_is_not_rewritten(tmp_path):
    existing = {"permissions": {"deny": ["Bash(git commit *)"]}}
    root = _settings_project(
        tmp_path, "permissions.deny Bash(git commit *)\n", existing
    )
    before = (
        root / ".claude/settings.json"
    ).read_bytes()  # compact json.dumps form, not indent=2
    sb.sync(root)
    assert (root / ".claude/settings.json").read_bytes() == before


# prettier's JSON layout (ruling S13): an array is one line when that line fits 80 columns, an object always expands.
# `    "allow": ["<n>"],` is 18 + n columns wide, its trailing comma included
FITS, OVERFLOWS = "a" * 62, "a" * 63


@pytest.mark.parametrize(
    "entry, allow",
    [
        (FITS, f'    "allow": ["{FITS}"],\n'),
        (OVERFLOWS, f'    "allow": [\n      "{OVERFLOWS}"\n    ],\n'),
    ],
    ids=["80-columns-one-line", "81-columns-expanded"],
)
def test_settings_are_written_the_way_prettier_writes_them(tmp_path, entry, allow):
    root = _settings_project(
        tmp_path, f"permissions.allow {entry}\npermissions.deny Bash(git commit *)\n"
    )
    sb.sync(root)
    assert (root / ".claude/settings.json").read_text() == (
        '{\n  "permissions": {\n'
        + allow
        + '    "deny": ["Bash(git commit *)"]\n  }\n}\n'
    )


@pytest.mark.matrix
@pytest.mark.parametrize("entry", [FITS, OVERFLOWS], ids=["80-columns", "81-columns"])
def test_settings_written_by_sync_pass_prettier(tmp_path, entry):
    team = {
        "model": "x",
        "env": {},
        "hooks": {
            "PreToolUse": [
                {"matcher": "Bash", "hooks": [{"type": "command", "command": "true"}]}
            ]
        },
        "permissions": {"allow": [], "ask": ["Bash(dbt *)", "Bash(uv run *)"]},
    }
    root = _settings_project(
        tmp_path,
        f"permissions.allow {entry}\npermissions.deny Bash(git commit *)\n",
        team,
    )
    sb.sync(root)
    settings = (root / ".claude/settings.json").read_text()
    assert '"deny": ["Bash(git commit *)"]' in settings  # sync wrote it
    subprocess.run([*PRETTIER, ".claude/settings.json"], cwd=root, check=True)


def test_no_settings_lines_no_settings_file(tmp_path):
    root = project(tmp_path, {"Makefile": MAKE_SRC})
    sb.sync(root)
    assert (root / "Makefile").exists() and not (root / ".claude").exists()


def test_empty_settings_lines_and_no_settings_file_writes_nothing(tmp_path):
    root = _settings_project(tmp_path, "")
    sb.sync(root)
    assert not (root / ".claude").exists()


def test_team_explicit_empty_permissions_is_kept(tmp_path):
    existing = {"model": "x", "permissions": {}}
    root = _settings_project(tmp_path, "", existing)
    before = (root / ".claude/settings.json").read_bytes()
    sb.sync(root)
    assert (root / ".claude/settings.json").read_bytes() == before


@pytest.mark.parametrize(
    "breakage",
    [
        pytest.param(
            {".gitignore": "# >>> scaffold:core >>>\nx/\n"}, id="malformed-gitignore"
        ),
        pytest.param(
            {"scripts/scaffold/settings.lines": "not-a-permission-line\n"},
            id="malformed-settings-lines",
        ),
    ],
)
def test_refusal_in_a_later_target_writes_no_earlier_target(tmp_path, breakage):
    team_make = "build:\n\t@true\n"
    root = project(
        tmp_path,
        {"Makefile": MAKE_SRC, "gitignore": GITIGNORE_SRC},
        {"Makefile": team_make, **breakage},
    )
    with pytest.raises(SystemExit, match="sync_blocks: "):
        sb.sync(root)
    assert (
        (root / "Makefile").read_bytes() == team_make.encode()
    )  # Makefile is synced first; a later refusal must undo nothing


def test_legacy_marker_text_in_a_makefile_is_not_rewritten(tmp_path):
    team_make = "# >>> scaffold >>>\nlegacy:\n\t@true\n# <<< scaffold <<<\n"
    root = project(tmp_path, {"Makefile": MAKE_SRC}, {"Makefile": team_make})
    sb.sync(root)
    text = (root / "Makefile").read_text()
    assert text.startswith(
        team_make
    )  # the v0.1.x rewrite is scoped to .gitignore (spec §5.1)
    assert text.count("# >>> scaffold:core >>>") == 1 and "legacy:" in text


@pytest.mark.parametrize(
    "existing",
    [
        pytest.param([], id="top-level-array"),
        pytest.param("text", id="top-level-string"),
        pytest.param({"permissions": []}, id="permissions-array"),
        pytest.param(
            {"permissions": {"deny": "Bash(git commit *)"}}, id="string-valued-list"
        ),
    ],
)
def test_settings_of_the_wrong_shape_refused_and_untouched(tmp_path, existing):
    root = _settings_project(tmp_path, "permissions.ask Bash(git commit *)\n", existing)
    before = (root / ".claude/settings.json").read_bytes()
    with pytest.raises(
        SystemExit, match="expected an object with list-valued permissions"
    ):
        sb.sync(root)
    assert (root / ".claude/settings.json").read_bytes() == before


def test_dependabot_skip_warning_names_the_directories_list(tmp_path):
    src = "@@ core @@\n  - package-ecosystem: pip\n    directories: [/svc-a, /svc-b]\n    schedule: {interval: weekly}\n"
    team = "version: 2\nupdates:\n  - package-ecosystem: pip\n    directory: /svc-b\n    schedule: {interval: daily}\n"
    root = project(tmp_path, {"dependabot.yml": src}, {".github/dependabot.yml": team})
    (warning,) = sb.sync(root)
    assert "/svc-a" in warning and "/svc-b" in warning


def test_invalid_yaml_in_a_dependabot_source_chunk_refused(tmp_path):
    src = "@@ core @@\n  - package-ecosystem: [unclosed\n"
    team = "version: 2\nupdates:\n  - package-ecosystem: pip\n    directory: /\n    schedule: {interval: daily}\n"
    root = project(tmp_path, {"dependabot.yml": src}, {".github/dependabot.yml": team})
    with pytest.raises(
        SystemExit,
        match="sync_blocks: .github/dependabot.yml: scaffold:core source is not valid YAML",
    ):
        sb.sync(root)
    assert (root / ".github/dependabot.yml").read_text() == team


G = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
V01X_GITIGNORE = "# >>> scaffold >>>\n.review/\n# <<< scaffold <<<\n"  # the v0.1.x tree the task meets


def _migrating_project(
    tmp_path,
    monkeypatch,
    marker: bool,
    gitignore: str = V01X_GITIGNORE,
    worktree: bool = False,
):
    root = project(tmp_path, {"Makefile": MAKE_SRC}, {".gitignore": gitignore})
    subprocess.run([*G, "init", "-q"], cwd=root, check=True)
    if (
        worktree
    ):  # a linked worktree: .git is a file, and the marker lives in its own git dir
        subprocess.run([*G, "add", "-A"], cwd=root, check=True)
        subprocess.run([*G, "commit", "-qm", "base"], cwd=root, check=True)
        subprocess.run(
            [*G, "worktree", "add", "-q", str(tmp_path / "wt")], cwd=root, check=True
        )
        root = tmp_path / "wt"
        assert (root / ".git").is_file()
    git_dir = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if marker:  # what migrate.py before writes for a v0.1.x update (migrate.git_dir: --absolute-git-dir)
        (Path(git_dir) / sb.MIGRATING).parent.mkdir(parents=True)
        (Path(git_dir) / sb.MIGRATING).write_text("")
    monkeypatch.chdir(root)
    return root


@pytest.mark.parametrize("worktree", [False, True], ids=["repo", "linked-worktree"])
def test_the_copier_task_defers_to_a_running_migration(
    tmp_path, monkeypatch, capsys, worktree
):
    """Task 14b B: on the v0.1.x tree the task's sync only warns; migrate.py after syncs itself."""
    # the task passes the flag: a user's own run never defers, even to a marker a crashed update left
    assert (
        f"scripts/scaffold/sync_blocks.py {sb.COPIER_TASK}\n"
        in (REPO / "copier.yml").read_text()
    )
    root = _migrating_project(tmp_path, monkeypatch, marker=True, worktree=worktree)
    assert sb.main([sb.COPIER_TASK]) == 0
    assert capsys.readouterr().out == "sync_blocks: deferred to the v0.2.0 migration\n"
    assert not (root / "Makefile").exists()


@pytest.mark.parametrize(
    ("marker", "argv", "gitignore"),
    [
        (False, ["--copier-task"], V01X_GITIGNORE),
        (True, [], V01X_GITIGNORE),
        (
            True,
            ["--copier-task"],
            "# >>> scaffold:core >>>\n.review/\n# <<< scaffold:core <<<\n",
        ),
    ],
    ids=[
        "task-without-marker",
        "user-run-with-a-stale-marker",
        "task-with-a-stale-marker-on-a-v0.2-tree",
    ],
)
def test_sync_runs_unless_the_copier_task_meets_the_marker(
    tmp_path, monkeypatch, capsys, marker, argv, gitignore
):
    """A stale marker is inert on a tree that no longer holds the v0.1.x .gitignore block (review minor 1b)."""
    root = _migrating_project(tmp_path, monkeypatch, marker, gitignore)
    assert sb.main(argv) == 0
    assert "deferred" not in capsys.readouterr().out
    assert "# >>> scaffold:core >>>" in (root / "Makefile").read_text()


@pytest.mark.parametrize("team", ["{not json", "[]", '{"permissions": []}'])
def test_with_the_agent_layer_off_the_team_settings_file_is_never_read(tmp_path, team):
    """R19 (I1 residual): without settings.lines and settings.retired.lines, the team's file is not ours."""
    root = project(tmp_path, {"Makefile": MAKE_SRC}, {".claude/settings.json": team})
    sb.sync(root)
    assert (root / ".claude/settings.json").read_text() == team
    assert (root / "Makefile").exists()  # presence sibling: the sync ran


def test_a_crlf_team_file_keeps_crlf_line_endings(tmp_path):
    """R18 (ledger 20): the first sync rewrote a CRLF team file to LF."""
    root = project(tmp_path, {"Makefile": MAKE_SRC, "gitignore": GITIGNORE_SRC})
    (root / "Makefile").write_bytes(b"build:\r\n\t@echo team\r\n")
    (root / ".gitignore").write_bytes(b"target/\r\n")
    sb.sync(root)
    for rel in ("Makefile", ".gitignore"):
        raw = (root / rel).read_bytes()
        assert b"# >>> scaffold:core >>>\r\n" in raw, rel
        assert b"\n" not in raw.replace(b"\r\n", b""), rel  # every line end is CRLF
    assert (root / "Makefile").read_bytes().startswith(b"build:\r\n\t@echo team\r\n")
    first = {rel: (root / rel).read_bytes() for rel in ("Makefile", ".gitignore")}
    sb.sync(root)
    again = {rel: (root / rel).read_bytes() for rel in first}
    assert again == first  # a rerun is byte-identical


def test_an_lf_team_file_stays_lf(tmp_path):  # sibling
    root = project(
        tmp_path, {"Makefile": MAKE_SRC}, {"Makefile": "build:\n\t@echo team\n"}
    )
    sb.sync(root)
    assert b"\r" not in (root / "Makefile").read_bytes()


def test_with_the_agent_layer_off_the_team_settings_file_is_never_opened(tmp_path):
    """R19, strengthened: a valid file can't tell 'validated' from 'not read'; an unreadable one can."""
    root = project(tmp_path, {"Makefile": MAKE_SRC}, {".claude/settings.json": "{}\n"})
    settings = root / ".claude/settings.json"
    settings.chmod(0)
    try:
        sb.sync(root)
    finally:
        settings.chmod(0o644)
    assert settings.read_text() == "{}\n"
    assert (root / "Makefile").exists()  # presence sibling: the sync ran


# Hardening 47 (c): the git hook types `make scaffold-hooks` installs besides the team's default
def _hook(stages_yaml: str) -> str:
    return f"repos:\n  - repo: local\n    hooks:\n      - id: a\n{stages_yaml}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (_hook("        stages: [pre-push]\n"), ["pre-commit", "pre-push"]),
        (
            _hook("        stages:\n          - commit-msg\n"),
            ["commit-msg", "pre-commit"],
        ),
        (
            _hook("        stages: [push, merge-commit, commit, manual]\n"),
            ["pre-commit", "pre-merge-commit", "pre-push"],
        ),
        ("default_stages: [pre-push]\nrepos: []\n", ["pre-commit", "pre-push"]),
        (
            "default_stages: [push]\n"
            + _hook("        stages: [pre-push, post-checkout]\n")
            + "      - id: b\n        stages:\n          - pre-push\n          - post-checkout\n",
            ["post-checkout", "pre-commit", "pre-push"],
        ),
    ],
    ids=["flow", "block", "legacy-and-manual", "default-stages", "duplicates"],
)
def test_hook_types_read_every_stage_form(text, expected):
    """Review Focus 2: flow and block style parse to the same list, so the test builds each from real YAML text."""
    assert sb.hook_types(yaml.safe_load(text)) == expected


def test_scaffold_hooks_always_installs_pre_commit():
    """Review Focus 1: a team default without pre-commit must not leave the scaffold's commit hooks uninstalled."""
    config = yaml.safe_load(
        "default_install_hook_types: [pre-push]\n"
        + _hook("        stages: [pre-push]\n")
    )
    assert sb.hook_types(config) == ["pre-commit", "pre-push"]
    assert sb.hook_types({"repos": []}) == ["pre-commit"]  # also with no stage anywhere


@pytest.mark.parametrize(
    "text",
    [
        "repos: [unclosed\n",
        "- just a list\n",
        "repos: [{hooks: [{id: a, stages: pre-push}]}]\n",
    ],
    ids=["not-yaml", "not-a-mapping", "stages-not-a-list"],
)
def test_hook_types_command_refuses_an_invalid_config(
    tmp_path, monkeypatch, capsys, text
):
    (tmp_path / ".pre-commit-config.yaml").write_text(text)
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as e:
        sb.main(["hook-types"])
    assert e.value.code not in (0, None)
    assert capsys.readouterr().out == ""  # nothing a recipe could take for a hook type


def test_hook_types_command_prints_one_type_per_line_and_never_syncs(
    tmp_path, monkeypatch, capsys
):
    (tmp_path / ".pre-commit-config.yaml").write_text(
        _hook("        stages: [pre-push]\n")
    )
    (tmp_path / sb.BLOCKS).mkdir(parents=True)
    (tmp_path / sb.BLOCKS / ("Makefile" + sb.SUFFIX)).write_text(MAKE_SRC)
    monkeypatch.chdir(tmp_path)
    assert sb.main(["hook-types"]) == 0
    assert capsys.readouterr().out == "pre-commit\npre-push\n"
    assert not (tmp_path / "Makefile").exists()  # sync() never ran


def test_hook_types_command_refuses_a_missing_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit) as e:
        sb.main(["hook-types"])
    assert e.value.code not in (0, None)


# Hardening 46 (a), fix round 1: retire by provenance. The previous render's settings.lines (git HEAD) names what
# the scaffold wrote; an entry it did not write is the team's and stays, under its own key.
SPELLINGS = [
    "Bash(git commit *)",
    "Bash(git -C * commit *)",
    "Bash(git -c * commit *)",
    "Bash(git merge *)",
    "Bash(git cherry-pick *)",
    "Bash(git revert *)",
    "Bash(git am *)",
    "Bash(git rebase *)",
]
LINES = "scripts/scaffold/settings.lines"


def _rendered_with_head(tmp_path, commits: str, head: str | None, team: dict):
    """A render of this checkout (its settings.lines and settings.retired.lines) whose git HEAD holds `head` as the
    previous render's settings.lines; `head=None` commits nothing."""
    root = render(tmp_path / "p", packs=[], claude_commits=commits)
    rendered = (root / LINES).read_text()
    subprocess.run([*G, "init", "-q"], cwd=root, check=True)
    if head is not None:
        (root / LINES).write_text(head)
        subprocess.run([*G, "add", LINES], cwd=root, check=True)
        subprocess.run([*G, "commit", "-qm", "previous render"], cwd=root, check=True)
    (root / LINES).write_text(rendered)  # the update's new render, not committed yet
    (root / ".claude/settings.json").write_text(json.dumps({"permissions": team}))
    return root


@pytest.mark.parametrize(
    ("commits", "head", "team", "expected"),
    [
        (
            "never",
            "permissions.deny Bash(git commit *)\n",
            {"deny": ["Bash(git commit *)", "Bash(git push *)"]},
            {"deny": ["Bash(git commit *)", "Bash(git push *)", *SPELLINGS[1:]]},
        ),
        (
            "ask",
            "permissions.ask Bash(git commit *)\n",
            {"ask": ["Bash(git commit *)"], "deny": ["Bash(git rebase *)"]},
            {"ask": SPELLINGS, "deny": ["Bash(git rebase *)"]},
        ),
        (
            "allowed",
            "",
            {"ask": ["Bash(git rebase *)", "Bash(git push *)"]},
            {"ask": ["Bash(git rebase *)", "Bash(git push *)"]},
        ),
    ],
)
def test_update_keeps_a_teams_own_entry_on_a_new_spelling(
    tmp_path, commits, head, team, expected
):
    """The v0.7.0 to v0.7.1 update: the team's own entry on a new spelling is kept, and a deny is never downgraded
    to ask."""
    root = _rendered_with_head(tmp_path, commits, head, team)
    assert sb.sync(root) == []  # nothing was removed, so nothing to warn about
    assert json.loads((root / ".claude/settings.json").read_text()) == {
        "permissions": expected
    }


def test_switching_commits_off_retires_the_previous_renders_entries(tmp_path):
    """Review Focus 5: `never` to `allowed` removes all eight entries the previous render wrote, and says so."""
    head = "".join(f"permissions.deny {s}\n" for s in SPELLINGS)
    root = _rendered_with_head(
        tmp_path, "allowed", head, {"deny": [*SPELLINGS, "Bash(git push *)"]}
    )
    assert (root / LINES).read_text() == ""  # the new render: allowed
    warnings = sb.sync(root)
    assert json.loads((root / ".claude/settings.json").read_text()) == {
        "permissions": {"deny": ["Bash(git push *)"]}
    }
    assert len(warnings) == len(SPELLINGS)
    for spelling in SPELLINGS:
        assert any(f"permissions.deny {spelling}" in w for w in warnings), spelling


@pytest.mark.parametrize("head", ["no-git", "no-commits", "no-file-in-head"])
def test_no_head_retires_nothing_new(tmp_path, head):
    """Without a previous render in HEAD, only settings.retired.lines (the two git commit lines) is retired."""
    root = render(tmp_path / "p", packs=[], claude_commits="allowed")
    if head != "no-git":
        subprocess.run([*G, "init", "-q"], cwd=root, check=True)
    if head == "no-file-in-head":
        subprocess.run(
            [*G, "commit", "-qm", "c", "--allow-empty"], cwd=root, check=True
        )
    (root / ".claude/settings.json").write_text(
        json.dumps({"permissions": {"deny": SPELLINGS}})
    )
    warnings = sb.sync(root)
    assert json.loads((root / ".claude/settings.json").read_text()) == {
        "permissions": {"deny": SPELLINGS[1:]}
    }
    assert len(warnings) == 1 and "permissions.deny Bash(git commit *)" in warnings[0]
