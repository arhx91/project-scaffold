import hashlib
import json
import shutil
import subprocess

import pytest
from copier import run_copy
from helpers import (
    BASE_ANSWERS,
    REPO,
    load_module,
    ownership,
    render,
    rendered_files,
    spec_for,
)

mig = load_module(REPO / "scripts/migrate.py", "migrate")
V = "v0.2.0"
G = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
LEGACY_GITIGNORE = "# >>> scaffold >>>\n.review/\n.venv/\n# <<< scaffold <<<\n"
ANSWER_SETS = pytest.mark.parametrize(
    "answers",
    [{}, {"audience": "client", "agent_layer": False}],
    ids=["personal", "client-noagent"],
)
SEED = spec_for(
    ownership()["seed"]
)  # == copier's _skip_if_exists (test_ownership_invariant)


def _v013(
    tmp_path,
    name="proj",
    appends: dict[str, str] | None = None,
    answers: dict | None = None,
    gitignore: str = LEGACY_GITIGNORE,
    ref: str = "v0.1.3",
):
    proj = tmp_path / name
    run_copy(
        str(REPO),
        str(proj),
        data={**BASE_ANSWERS, **(answers or {})},
        vcs_ref=ref,
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    # what v0.1.3's sync_gitignore task wrote
    (proj / ".gitignore").write_text(gitignore)
    for rel, text in (appends or {}).items():
        f = proj / rel
        f.write_text(
            text + f.read_text() if rel == ".gitignore" else f.read_text() + text
        )
    subprocess.run([*G, "init", "-q"], cwd=proj, check=True)
    subprocess.run([*G, "add", "-A"], cwd=proj, check=True)
    subprocess.run([*G, "commit", "-qm", "v0.1.3"], cwd=proj, check=True)
    return proj


def _record_pristine(tmp_path, proj, answers: dict | None = None):
    """What scaffold.py step 0 records: hashes of the untouched v0.1.3 render of the same answers."""
    ref = _v013(tmp_path, "pristine-ref", answers=answers)
    # restore paths and move sources, as scaffold.write_pristine records them
    recorded = [
        e["path"]
        for e in mig.entries(V)
        if e["action"] == "restore"
        or (e["action"] == "move" and not e.get("performed_by"))
    ]
    hashes = {
        p: hashlib.sha256((ref / p).read_bytes()).hexdigest()
        for p in recorded
        if (ref / p).is_file() and p != ".gitignore"
    }
    target = mig.git_dir(proj) / mig.PRISTINE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(hashes))
    lines = (ref / "scripts/gitignore.lines").read_text().splitlines()
    (mig.git_dir(proj) / mig.PRISTINE_GITIGNORE).write_text(
        "".join(f"{ln.strip()}\n" for ln in lines if ln.strip())
    )


def _copier_between_the_stages(tmp_path, proj, answers: dict | None = None):
    """Copier after `before`: render HEAD over the project (seeds only if missing), then delete every path only
    the old render had — unconditionally, edited or not (spec §5.1, verified by probe). A move source that
    `before` left in place is such a path too."""
    new = render(tmp_path / "new", **(answers or {}))
    for rel in rendered_files(new):
        dst = proj / rel
        if SEED.match_file(rel) and dst.exists():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(new / rel, dst)
    for e in mig.entries(V):
        if e["action"] in {"restore", "fold", "delete"} or (
            e["action"] == "move" and not e.get("performed_by")
        ):
            (proj / e["path"]).unlink(missing_ok=True)


def _migrate(tmp_path, proj, answers: dict | None = None):
    mig.before(proj, V)
    _copier_between_the_stages(tmp_path, proj, answers)
    return mig.after(proj, V)


def _legacy(proj) -> str:
    return (mig.git_dir(proj) / mig.LEGACY_TARGETS_FILE).read_text()


def test_before_moves_owned_files_and_the_rules_file_with_git_mv(tmp_path):
    proj = _v013(tmp_path)
    mig.before(proj, V)
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    for old, new in [
        ("docs/constitution.md", "docs/scaffold/constitution.md"),
        ("scripts/guard.py", "scripts/scaffold/guard.py"),
        ("docs/rules.project.md", "docs/scaffold/rules.project.md"),
        (".claude/agents/reviewer.md", ".claude/agents/scaffold-reviewer.md"),
    ]:
        assert f"R  {old} -> {new}" in status, old
    # performed_by: scaffold.py — before() skips it
    assert (proj / ".copier-answers.yml").is_file()
    # C7: delete entries are left out of the moves
    assert (proj / "scripts/sync_gitignore.py").is_file()


def _status(proj) -> list[str]:
    return subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()


def test_an_untouched_move_source_is_left_in_place_for_copier_to_replace(tmp_path):
    """Fix round 2 (P1): a git-mv'd target has no base in the old render, so copier merges it against an empty
    file and an untouched project gets whole-file conflicts. An untouched source stays: copier removes it as an
    old-render-only path and renders the new path clean."""
    proj = _v013(tmp_path)
    _record_pristine(tmp_path, proj)
    log = mig.before(proj, V)
    assert "left docs/constitution.md in place (untouched; copier replaces it)" in log
    assert (proj / "docs/constitution.md").is_file()
    assert not (proj / "docs/scaffold/constitution.md").exists()
    assert not [
        ln for ln in _status(proj) if not ln.startswith("?? ")
    ]  # nothing moved or staged
    # and the stages still end in the fresh form, with no missing-file error
    _copier_between_the_stages(tmp_path, proj)
    mig.after(proj, V)
    fresh = render(tmp_path / "fresh", sync=True)
    assert (proj / "docs/scaffold/constitution.md").read_text() == (
        fresh / "docs/scaffold/constitution.md"
    ).read_text()
    assert not (proj / "docs/constitution.md").exists()


def test_an_edited_move_source_is_moved_and_the_untouched_ones_stay(tmp_path):
    proj = _v013(tmp_path, appends={"docs/constitution.md": "- Team emphasis.\n"})
    _record_pristine(tmp_path, proj)
    log = mig.before(proj, V)
    assert "moved docs/constitution.md -> docs/scaffold/constitution.md" in log
    assert "R  docs/constitution.md -> docs/scaffold/constitution.md" in _status(proj)
    assert "left scripts/guard.py in place (untouched; copier replaces it)" in log
    assert (proj / "scripts/guard.py").is_file()


def test_without_pristine_hashes_every_move_source_is_moved(tmp_path):
    """A plain `copier update` (no step 0): moving is the safe side, conflicts and all."""
    proj = _v013(tmp_path)
    log = mig.before(proj, V)
    assert not [ln for ln in log if ln.startswith("left ")]
    assert "R  docs/constitution.md -> docs/scaffold/constitution.md" in _status(proj)
    assert "R  scripts/guard.py -> scripts/scaffold/guard.py" in _status(proj)


def test_move_collision_parks_the_edited_source_for_a_manual_merge(tmp_path):
    proj = _v013(
        tmp_path, appends={"docs/rules.project.md": "- Team rule: no Fridays.\n"}
    )
    (proj / "docs/scaffold").mkdir()
    (proj / "docs/scaffold/rules.project.md").write_text("# already here\n")
    _migrate(tmp_path, proj)
    assert (proj / "docs/scaffold/rules.project.md").read_text() == "# already here\n"
    parked = proj / "docs/scaffold/rules.project.md.v0.1.x"
    assert "Team rule: no Fridays." in parked.read_text()  # copier's deletion missed it
    assert not (proj / "docs/rules.project.md").exists()
    assert (
        "docs/scaffold/rules.project.md.v0.1.x: your v0.1.x docs/rules.project.md"
        in _legacy(proj)
    )


def test_a_second_collision_fails_loudly_before_moving_or_staging_anything(tmp_path):
    proj = _v013(tmp_path)
    (proj / "docs/scaffold").mkdir()
    (proj / "docs/scaffold/rules.project.md").write_text("# already here\n")
    (proj / "docs/scaffold/rules.project.md.v0.1.x").write_text("# earlier attempt\n")
    with pytest.raises(
        SystemExit,
        match="nothing was moved.*docs/rules.project.md cannot be parked: .*v0.1.x already exists",
    ):
        mig.before(proj, V)
    # docs/constitution.md comes earlier in migrations.yml: it must not be moved or staged either
    assert (proj / "docs/constitution.md").is_file()
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status.splitlines() and all(
        ln.startswith("?? ") for ln in status.splitlines()
    ), status
    assert (proj / "docs/rules.project.md").is_file()
    assert (
        proj / "docs/scaffold/rules.project.md.v0.1.x"
    ).read_text() == "# earlier attempt\n"


def test_an_ignored_edited_move_source_survives_the_update_parked(tmp_path):
    """copier renders over the tree and takes the user's side from the index: a file renamed to its rendered
    target outside git would be overwritten with no hunk to restore the edit (fix round 2)."""
    proj = _v013(
        tmp_path,
        appends={
            ".gitignore": ".claude/agents/reviewer.md\n",
            ".claude/agents/reviewer.md": "\nTeam edit: review the SQL first.\n",
        },
    )
    assert subprocess.run(
        ["git", "ls-files", "--error-unmatch", ".claude/agents/reviewer.md"],
        cwd=proj,
        capture_output=True,
        check=False,
    ).returncode  # the fixture really leaves it untracked
    mig.before(proj, V)
    assert not _git_staged(
        proj, ".claude/agents/scaffold-reviewer.md.v0.1.x"
    )  # never force-added
    _copier_between_the_stages(tmp_path, proj)
    mig.after(proj, V)
    parked = proj / ".claude/agents/scaffold-reviewer.md.v0.1.x"
    assert "Team edit: review the SQL first." in parked.read_text()
    assert "Team edit" not in (proj / ".claude/agents/scaffold-reviewer.md").read_text()
    assert not (proj / ".claude/agents/reviewer.md").exists()
    assert (
        ".claude/agents/scaffold-reviewer.md.v0.1.x: your v0.1.x .claude/agents/reviewer.md"
        in _legacy(proj)
    )
    # it was gitignored, maybe a secret: still ignored at its new name, through the local exclude file only
    rel = ".claude/agents/scaffold-reviewer.md.v0.1.x"
    status = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=all"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status and rel not in status, status
    assert (
        subprocess.run(
            ["git", "check-ignore", "-q", rel], cwd=proj, check=False
        ).returncode
        == 0
    )
    assert "was gitignored or untracked" in _legacy(proj)
    assert "do not commit it" in _legacy(proj)
    exclude = mig.git_dir(proj) / "info/exclude"
    mig._exclude(proj, rel)  # a second run adds no duplicate line
    assert exclude.read_text().splitlines().count(f"/{rel}") == 1


def _git_staged(proj, rel) -> bool:
    out = subprocess.run(
        ["git", "diff", "--cached", "--name-only"],
        cwd=proj,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return rel in out.splitlines()


def test_git_dir_outside_a_repository_fails_loudly(tmp_path):
    with pytest.raises(SystemExit, match="is not a git repository"):
        mig.git_dir(tmp_path)


@ANSWER_SETS
def test_untouched_project_ends_in_the_fresh_form(tmp_path, answers):
    proj = _v013(tmp_path, answers=answers)
    _record_pristine(tmp_path, proj, answers)
    _migrate(tmp_path, proj, answers)
    fresh = render(tmp_path / "fresh", sync=True, **answers)
    for rel in (
        "Makefile",
        "CLAUDE.md",
        ".pre-commit-config.yaml",
        ".github/dependabot.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
    ):
        assert (proj / rel).exists() == (fresh / rel).exists(), rel
        if (fresh / rel).exists():
            assert (proj / rel).read_text() == (fresh / rel).read_text(), rel
    settings = ".claude/settings.json"
    assert (proj / settings).exists() == (fresh / settings).exists()
    if (fresh / settings).exists():
        assert json.loads((proj / settings).read_text()) == json.loads(
            (fresh / settings).read_text()
        )
    gitignore = (proj / ".gitignore").read_text()
    assert "# >>> scaffold >>>" not in gitignore
    assert "# >>> scaffold:core >>>" in gitignore
    assert "# kept from" not in gitignore
    for gone in ("project.mk", "scripts/sync_gitignore.py", "scripts/gitignore.lines"):
        assert not (proj / gone).exists(), gone
    assert not (mig.git_dir(proj) / mig.LEGACY_TARGETS_FILE).exists()
    # importing the project's sync_blocks leaves no bytecode behind
    assert not list(proj.rglob("__pycache__"))


def test_edited_files_survive_and_legacy_targets_are_listed(tmp_path):
    proj = _v013(
        tmp_path,
        appends={
            "Makefile": "\nteam-target:\n\t@echo team\n",
            "CLAUDE.md": "- Team note: the nightly job owns the warehouse.\n",
            "project.mk": "\nmine:\n\t@echo mine\n",
            ".gitignore": "notes/\n",
        },
    )
    _record_pristine(tmp_path, proj)
    _migrate(tmp_path, proj)
    make = (proj / "Makefile").read_text()
    # the edited v0.1.x Makefile is kept, not replaced
    assert "team-target:" in make and "guard:" in make
    assert (
        "# folded from project.mk by the v0.2.0 migration\nmine:\n\t@echo mine\n"
        in make
    )
    # folded above the block
    assert make.index("mine:") < make.index("# >>> scaffold:core >>>")
    claude = (proj / "CLAUDE.md").read_text()
    assert "Team note" in claude and "<!-- >>> scaffold:core >>> -->" in claude
    assert (
        (proj / ".gitignore").read_text().startswith("notes/\n# >>> scaffold:core >>>")
    )
    legacy = _legacy(proj)
    assert "v0.1.x target 'guard'" in legacy and "'-include project.mk'" in legacy
    assert "CLAUDE.md:" in legacy and "@docs/constitution.md" in legacy
    # ci and help are replaced by preamble lines, not by a scaffold- target alone
    assert (
        "v0.1.x target 'ci' (the fresh form keeps only the alias 'ci: scaffold-ci'"
        in legacy
    )
    assert (
        "v0.1.x target 'help' (the fresh form sets '.DEFAULT_GOAL := scaffold-help'"
        in legacy
    )
    assert "'scaffold-ci' in scaffold.mk" not in legacy
    assert "'scaffold-help' in scaffold.mk" not in legacy
    assert not (proj / "project.mk").exists()


def test_team_lines_in_the_legacy_gitignore_block_are_kept_above_it(tmp_path):
    proj = _v013(
        tmp_path,
        appends={"scripts/gitignore.lines": "\n.env\n"},
        gitignore="# >>> scaffold >>>\n.review/\n.env\n.venv/\n# <<< scaffold <<<\n",
    )
    _migrate(tmp_path, proj)
    text = (proj / ".gitignore").read_text()
    kept = "# kept from scripts/gitignore.lines by the v0.2.0 migration\n.env\n\n# >>> scaffold:core >>>"
    assert text.startswith(kept)
    block = text[text.index("# >>> scaffold:core >>>") :]
    assert (
        ".env" not in block.splitlines() and ".review/" in block
    )  # outside the block, once
    assert _gitignore_reports(proj) == [_neutral(".env")]


REVIEW_PERSONAL = (
    ".claude/skills/review-personal/"  # v0.1.0 shipped it in the block; v0.2.0 does not
)
OLD_RENDER_BLOCK = f"# >>> scaffold >>>\n.review/\n{REVIEW_PERSONAL}\n.env\n.venv/\n# <<< scaffold <<<\n"


def _neutral(line: str) -> str:
    return f".gitignore: '{line}' is not in the v0.2.0 scaffold block; kept above it, delete it if unneeded"


def _gitignore_reports(proj) -> list[str]:
    return [ln for ln in _legacy(proj).splitlines() if ln.startswith(".gitignore:")]


def test_an_old_render_line_is_dropped_and_a_team_line_is_kept_neutrally(tmp_path):
    """Task 14b A: a legacy-block line the project's own old render shipped was ours, not the team's; v0.2.0
    dropped it, so it goes silently. A line the old render never had is kept, with no claim that it was edited."""
    proj = _v013(tmp_path, gitignore=OLD_RENDER_BLOCK)
    recorded = mig.git_dir(proj) / mig.PRISTINE_GITIGNORE
    recorded.parent.mkdir(parents=True, exist_ok=True)
    recorded.write_text(f".review/\n{REVIEW_PERSONAL}\n.venv/\n")
    _migrate(tmp_path, proj)
    text = (proj / ".gitignore").read_text()
    assert REVIEW_PERSONAL not in text
    assert text.startswith(
        "# kept from scripts/gitignore.lines by the v0.2.0 migration\n.env\n\n# >>> scaffold:core >>>"
    )
    assert _gitignore_reports(proj) == [_neutral(".env")]


def test_an_old_render_line_that_still_ignores_a_file_is_kept(tmp_path):
    """Review minor 2: a v0.1.0 project whose v0.1.1 rename was skipped (both skill dirs exist) still has files
    under review-personal/. Its old-render line is doing work, so it stays, reported neutrally."""
    proj = _v013(tmp_path, gitignore=OLD_RENDER_BLOCK, ref="v0.1.0")
    for skill in ("review-personal", "isolated-review-personal"):
        f = proj / ".claude/skills" / skill / "SKILL.md"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f"name: {skill}\n")
    recorded = mig.git_dir(proj) / mig.PRISTINE_GITIGNORE
    recorded.parent.mkdir(parents=True, exist_ok=True)
    recorded.write_text(f".review/\n{REVIEW_PERSONAL}\n.venv/\n")
    _migrate(tmp_path, proj)
    assert (
        (proj / ".gitignore")
        .read_text()
        .startswith(
            "# kept from scripts/gitignore.lines by the v0.2.0 migration\n"
            f"{REVIEW_PERSONAL}\n.env\n\n# >>> scaffold:core >>>"
        )
    )
    assert _gitignore_reports(proj) == [_neutral(REVIEW_PERSONAL), _neutral(".env")]
    for skill in ("review-personal", "isolated-review-personal"):
        rel = f".claude/skills/{skill}/SKILL.md"
        assert (
            subprocess.run(
                ["git", "check-ignore", "-q", rel], cwd=proj, check=False
            ).returncode
            == 0
        ), rel


def test_without_a_recorded_old_render_every_legacy_line_is_kept(tmp_path):
    """Task 14b A3: no recorded set (a plain `copier update`): losing an ignore rule could expose a secret."""
    proj = _v013(tmp_path, gitignore=OLD_RENDER_BLOCK)
    _migrate(tmp_path, proj)
    assert (
        (proj / ".gitignore")
        .read_text()
        .startswith(
            "# kept from scripts/gitignore.lines by the v0.2.0 migration\n"
            f"{REVIEW_PERSONAL}\n.env\n\n# >>> scaffold:core >>>"
        )
    )
    assert _gitignore_reports(proj) == [_neutral(REVIEW_PERSONAL), _neutral(".env")]


def test_before_marks_the_migration_and_after_ends_it(tmp_path):
    """Task 14b B: the marker defers copier's _tasks sync on the v0.1.x tree; after() runs its own sync."""
    proj = _v013(tmp_path)
    marker = mig.git_dir(proj) / mig.MIGRATING
    mig.before(proj, V)
    assert marker.is_file()
    _copier_between_the_stages(tmp_path, proj)
    mig.after(proj, V)
    assert not marker.exists()
    assert "# >>> scaffold:core >>>" in (proj / ".gitignore").read_text()  # step 4 ran


@pytest.mark.parametrize(
    "gitignore",
    [
        "# <<< scaffold:core <<<\n# >>> scaffold >>>\n.review/\n.env\n# <<< scaffold <<<\n",
        "# >>> scaffold >>>\n.env\n# <<< scaffold <<<\n# >>> scaffold >>>\n.review/\n# <<< scaffold <<<\n",
    ],
    ids=["stray-core-marker", "duplicated-legacy-block"],
)
def test_a_malformed_gitignore_is_refused_with_nothing_written(tmp_path, gitignore):
    proj = _v013(tmp_path, gitignore=gitignore)
    mig.before(proj, V)
    _copier_between_the_stages(tmp_path, proj)
    assert (mig.git_dir(proj) / mig.MIGRATING).is_file()
    with pytest.raises(SystemExit, match=r"\.gitignore: malformed"):
        mig.after(proj, V)
    assert (proj / ".gitignore").read_text() == gitignore
    # a failed after() still ends the migration: the copier task's sync is never left deferred
    assert not (mig.git_dir(proj) / mig.MIGRATING).exists()


def test_without_pristine_hashes_every_restored_file_is_kept(
    tmp_path,
):  # a plain `copier update`
    proj = _v013(tmp_path)
    _migrate(tmp_path, proj)
    assert "guard:" in (proj / "Makefile").read_text()
    assert (mig.git_dir(proj) / mig.LEGACY_TARGETS_FILE).is_file()


def test_project_mk_folds_into_the_fresh_makefile_above_the_block(tmp_path):
    """An untouched Makefile gives way to the fresh form first; the fold lands between its preamble and the block."""
    proj = _v013(tmp_path, appends={"project.mk": "\nmine:\n\t@echo mine\n"})
    _record_pristine(tmp_path, proj)
    _migrate(tmp_path, proj)
    begin = "# >>> scaffold:core >>>"
    head, block = (
        (render(tmp_path / "fresh", sync=True) / "Makefile").read_text().split(begin)
    )
    folded = "# folded from project.mk by the v0.2.0 migration\nmine:\n\t@echo mine\n\n"
    assert (proj / "Makefile").read_text() == head + folded + begin + block


def test_a_kept_dependabot_file_is_reported_without_claiming_blocks(tmp_path):
    """M3: sync_blocks skips every entry that duplicates a team entry, so a block can be missing."""
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/dependabot.yml").write_text("version: 2\nupdates: []\n")
    assert mig.legacy_lines(tmp_path, [".github/dependabot.yml"]) == [
        (
            ".github/dependabot.yml: your edited v0.1.x file was kept, and the scaffold blocks were added where their"
            " entries were not already present; remove the v0.1.x content they now provide"
        )
    ]


def test_exclude_lands_in_the_common_git_dir_of_a_linked_worktree(tmp_path):
    """Ledger 133: git reads info/exclude from the common git dir, also in a linked worktree."""
    main = tmp_path / "main"
    subprocess.run([*G, "init", "-q", str(main)], check=True)
    subprocess.run(
        [*G, "commit", "-q", "--allow-empty", "-m", "base"], cwd=main, check=True
    )
    wt = tmp_path / "wt"
    subprocess.run(
        [*G, "worktree", "add", "-q", "--detach", str(wt)], cwd=main, check=True
    )
    (wt / "parked.v0.1.x").write_text("secret\n")
    mig._exclude(wt, "parked.v0.1.x")
    assert "/parked.v0.1.x" in (main / ".git/info/exclude").read_text()
    assert (
        subprocess.run(
            ["git", "check-ignore", "-q", "parked.v0.1.x"], cwd=wt, check=False
        ).returncode
        == 0
    )


V021 = "v0.2.1"


@pytest.fixture(scope="module")
def _v021_render(tmp_path_factory):
    return render(
        tmp_path_factory.mktemp("v021") / "p",
        sync=True,
        packs=[],
        audience="client",
        agent_layer=False,
    )


@pytest.fixture
def at_v020(tmp_path, _v021_render):
    """A committed core-only project as the practices step meets it: the new render is in place, no baseline yet,
    and one bare suppression that the baseline must record."""
    p = tmp_path / "proj"
    shutil.copytree(_v021_render, p)
    (p / "scripts/legacy.py").write_text("x = 1  # no" + "qa\n")
    subprocess.run([*G, "init", "-q", "-b", "main"], cwd=p, check=True)
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "at v0.2.0"], cwd=p, check=True)
    return p


def _records(p):
    return sorted(
        f.name for f in (p / "docs/decisions").glob("*-scaffold-migration-record.md")
    )


def test_practices_writes_the_baseline_and_a_migration_record(at_v020, monkeypatch):
    monkeypatch.setattr(mig, "today", lambda: "2026-10-01")
    log = mig.practices(at_v020, V021, "docs/decisions", "main")
    assert f"wrote {mig.BASELINE}" in log
    assert "scripts/legacy.py\tsuppression\t" in (at_v020 / mig.BASELINE).read_text()
    record = (at_v020 / "docs/decisions/0001-scaffold-migration-record.md").read_text()
    assert record.startswith(
        "# 0001 — project-scaffold v0.2.1 migration record (2026-10-01, migrate.py)"
    )
    for fact in (
        "Base branch: `main`",
        "1 baselined suppression(s), taken by this update",
        "required status check on `main`",
        "None recorded on this machine.",
    ):
        assert fact in record, fact


def test_practices_keeps_an_existing_baseline(at_v020):
    (at_v020 / ".scaffold").mkdir()
    f = at_v020 / mig.BASELINE
    f.write_text("# guard baseline (kept)\n")
    log = mig.practices(at_v020, V021, "docs/decisions", "main")
    assert (
        f.read_text() == "# guard baseline (kept)\n" and f"kept {mig.BASELINE}" in log
    )
    assert (
        "already present"
        in (at_v020 / "docs/decisions/0001-scaffold-migration-record.md").read_text()
    )


def test_an_adoption_record_means_no_migration_record(at_v020):
    """Spec §2.3 "Adoption ADR": written once by adopt; the update leaves it alone."""
    adr = at_v020 / "docs/decisions/0001-adopt-project-scaffold.md"
    adr.write_text("# 0001 — Adopt\n")
    mig.practices(at_v020, V021, "docs/decisions", "main")
    assert adr.read_text() == "# 0001 — Adopt\n"
    assert _records(at_v020) == []


def test_a_rerun_writes_no_second_record(at_v020):
    mig.practices(at_v020, V021, "docs/decisions", "main")
    mig.practices(at_v020, V021, "docs/decisions", "main")
    assert _records(at_v020) == ["0001-scaffold-migration-record.md"]


@pytest.mark.parametrize("this_run", [False, True])
def test_the_record_lists_the_last_leftovers(at_v020, this_run):
    """R10: this run's v0.2.0 list (a v0.1.x update) wins; else the list the last update kept."""
    state = mig.git_dir(at_v020) / "scaffold"
    state.mkdir()
    (state / "legacy-targets.previous").write_text(
        "Makefile:3: v0.1.x target 'guard' (previous)\n"
    )
    if this_run:
        (state / "legacy-targets").write_text(
            "Makefile:4: v0.1.x target 'lint' (this run)\n"
        )
    mig.practices(at_v020, V021, "docs/decisions", "main")
    record = (at_v020 / "docs/decisions/0001-scaffold-migration-record.md").read_text()
    assert ("(this run)" in record) is this_run and (
        "(previous)" in record
    ) is not this_run


def test_practices_warns_about_an_ignored_baseline(at_v020):
    """Review Focus 5: the migration cannot refuse halfway through copier, so it warns."""
    gi = at_v020 / ".gitignore"
    gi.write_text(".scaffold/\n" + gi.read_text())
    log = mig.practices(at_v020, V021, "docs/decisions", "main")
    assert any(
        line.startswith(f"WARNING: {mig.BASELINE} is ignored by git") for line in log
    )


def test_a_failing_baseline_step_stops_the_migration(at_v020):
    (at_v020 / "scaffold.mk").write_text("# no targets\n")
    with pytest.raises(SystemExit, match="make scaffold-guard-baseline failed"):
        mig.practices(at_v020, V021, "docs/decisions", "main")


def test_a_missing_make_stops_the_migration_with_a_clean_message(at_v020, monkeypatch):
    """Fix round 1 (m1): no traceback inside copier's output, the same `migrate <version>:` failure."""
    real = subprocess.run

    def no_make(cmd, *a, **kw):
        if cmd[0] == "make":
            raise FileNotFoundError(2, "No such file or directory", "make")
        return real(cmd, *a, **kw)

    monkeypatch.setattr(mig.subprocess, "run", no_make)
    with pytest.raises(
        SystemExit,
        match=r"^migrate v0\.2\.1: make scaffold-guard-baseline failed: make was not found",
    ):
        mig.practices(at_v020, V021, "docs/decisions", "main")


# --- v0.2.2: block sources renamed to <name>.blocks (template/migrations.yml delete entries) ---------------------
V022 = "v0.2.2"


def test_the_v022_migration_removes_old_block_sources_even_when_edited(
    tmp_path, _v021_render
):
    """copier removes an old-render-only path itself (_remove_old_files); these delete entries are D17's record and
    the fallback. An old source a team hook edited goes too: it is scaffold-owned, and git history keeps it."""
    p = tmp_path / "proj"
    shutil.copytree(_v021_render, p)
    blocks = p / "scripts/scaffold/blocks"
    new = {f.name: f.read_bytes() for f in blocks.iterdir()}
    assert new and all(n.endswith(".blocks") for n in new), sorted(new)
    for name, data in new.items():
        (blocks / name.removesuffix(".blocks")).write_bytes(data)
    old = blocks / "gitignore"
    # what end-of-file-fixer did in the field
    old.write_text(old.read_text().rstrip("\n") + "\n")
    subprocess.run([*G, "init", "-q", "-b", "main"], cwd=p, check=True)
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "v0.2.1 sources"], cwd=p, check=True)
    log = mig.after(p, V022)
    for name in new:
        assert (
            f"deleted scripts/scaffold/blocks/{name.removesuffix('.blocks')}" in log
        ), log
    assert {f.name: f.read_bytes() for f in blocks.iterdir()} == new
