# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6"]
# ///
"""Structural migrations between template versions (spec §5.1), run by copier's `_migrations`.

`migrate.py before|after --version vX.Y.Z` runs with the project as cwd. The one list of paths is
template/migrations.yml. This script sits next to it in the template checkout, and copier reaches it through
`{{ _copier_conf.src_path }}`, because the new render does not exist yet in the before-stage. Migrations run
once, in the real project, never in copier's replay copies: no scaffold_real_dst guard here (spec §5.1).

The before-stage reads no copier answer (decision 0002 P3: they are undefined there): every move is gated on
the old path existing in the project, which already reflects the answers the project was rendered with."""

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from types import ModuleType

import yaml

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS = ROOT / "template/migrations.yml"
PRISTINE = "scaffold/pristine.json"  # under the git dir: outside the tree, invisible to copier's diff
# the legacy .gitignore block lines of the project's own old render: ours, never a team edit (same lifecycle)
PRISTINE_GITIGNORE = "scaffold/pristine-gitignore-lines"
LEGACY_TARGETS_FILE = "scaffold/legacy-targets"
# before() to after(): defers copier's _tasks sync on the v0.1.x tree (== sync_blocks.MIGRATING, parity test)
MIGRATING = "scaffold/migrating"
# managed files v0.1.x rendered; a kept (edited) one is reported for manual clean-up
REPORTED = (
    "Makefile",
    "CLAUDE.md",
    ".pre-commit-config.yaml",
    ".github/dependabot.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
)
PROJECT_MK_HEADER = (
    "# Project-owned: add your own targets here. Survives template updates."
)
LEGACY_MAKE_TARGETS = frozenset(
    {
        "help", "hooks", "lint", "typecheck", "test", "guard", "core-audit", "audit", "ci",
        "python-sync", "python-lint", "python-typecheck", "python-test", "python-audit",
    }
)  # fmt: skip
LEGACY_CLAUDE_REFS = (
    "@docs/constitution.md",
    "@docs/rules.project.md",
    "`make help`",
    "`make ci`",
    "docs/scaffold.md",
)
TARGET = re.compile(r"^([A-Za-z0-9_.-]+):(?!=)")
# v0.1.x targets the fresh Makefile preamble replaces with its own line, not with a scaffold- target alone
MAKE_PREAMBLE_ADVICE = {
    "ci": "the fresh form keeps only the alias 'ci: scaffold-ci'; replace yours with that alias",
    "help": "the fresh form sets '.DEFAULT_GOAL := scaffold-help'; replace yours with that line",
}
# a move source is parked here, a path no template renders, when its target already exists or when git does not
# track it (an untracked or ignored source renamed to a rendered target would be overwritten by copier's render)
COLLISION_SUFFIX = ".v0.1.x"
EXCLUDE = "info/exclude"  # under the git dir: local ignore rules, never committed
GITIGNORE_LINES = "scripts/gitignore.lines"
BASELINE = (
    ".scaffold/guard.baseline"  # == guard.BASELINE == scaffold.BASELINE (parity tests)
)
ADOPTION_RECORD = "adopt-project-scaffold"  # == scaffold.ADOPTION_RECORD
MIGRATION_RECORD = "scaffold-migration-record"  # == scaffold.MIGRATION_RECORD
# == scaffold.LEGACY_TARGETS_PREVIOUS: the list of the last v0.2.0 migration, kept by update (plan R10)
LEGACY_TARGETS_PREVIOUS = "scaffold/legacy-targets.previous"
RECORD_NUMBER = re.compile(r"^(\d{3,})-")


def entries(version: str, path: Path = MIGRATIONS) -> list[dict]:
    return [e for e in yaml.safe_load(path.read_text()) if e["version"] == version]


def _git(project: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=project, capture_output=True, text=True, check=False
    )


def git_dir(project: Path) -> Path:
    r = _git(project, "rev-parse", "--absolute-git-dir")
    if r.returncode:
        raise SystemExit(
            f"migrate: {project} is not a git repository: {r.stderr.strip()}"
        )
    return Path(r.stdout.strip())


def _at_head(project: Path, rel: str) -> bytes | None:
    r = subprocess.run(
        ["git", "show", f"HEAD:{rel}"], cwd=project, capture_output=True, check=False
    )
    return r.stdout if r.returncode == 0 else None


def _tracked(project: Path, rel: str) -> bool:
    return _git(project, "ls-files", "--error-unmatch", "--", rel).returncode == 0


def _plan_moves(
    project: Path, version: str, pristine: dict[str, str] | None = None
) -> list[tuple[str, str | None, bool]]:
    """(source, destination, tracked) for every move; refuses before anything moves, so a refusal leaves the
    index clean. copier builds the user's side of its diff from the index after this stage (`git write-tree`),
    and then renders over the tree: a destination that is not a tracked, unrendered path would lose its edit.
    So an untracked or ignored source, and one whose target already exists, is parked at `<to>.v0.1.x`,
    a path no template renders, for a manual merge. It is never force-added (an ignored file may be a secret).
    A tracked source equal to its pristine hash is planned with destination None: it is left in place."""
    plan, refused = [], []
    for e in entries(version):
        if (
            e["action"] != "move"
            or e.get("performed_by")
            or not (project / e["path"]).exists()
        ):
            continue
        tracked = _tracked(project, e["path"])
        if tracked and _untouched(project, e["path"], pristine or {}):
            plan.append((e["path"], None, tracked))
            continue
        dst = e["to"]
        if (project / dst).exists() or not tracked:
            dst += COLLISION_SUFFIX
            if (project / dst).exists():
                refused.append(f"{e['path']} cannot be parked: {dst} already exists")
        plan.append((e["path"], dst, tracked))
    if refused:
        raise SystemExit(
            f"migrate {version}: nothing was moved. "
            + "; ".join(refused)
            + ". Merge each existing .v0.1.x file into its target by hand, delete it, and run the update again."
        )
    return plan


def _untouched(project: Path, rel: str, pristine: dict[str, str]) -> bool:
    """The file is byte-equal to the project's own old render (step 0's hash); no hash means unknown."""
    return pristine.get(rel) == hashlib.sha256((project / rel).read_bytes()).hexdigest()


def before(project: Path, version: str) -> list[str]:
    """Move every edited or unhashed source before copier's diff, so an edit is never lost silently.

    A tracked source that is byte-equal to the old render (pristine.json) stays in place: copier removes it as an
    old-render-only path and renders the new path clean. A source that is edited, or has no hash (a plain
    `copier update`, no step 0), is moved: safe, but noisy. copier has no base for the new path: it merges the
    moved file against an EMPTY file, so an owned file ends in a whole-file conflict (every region where the
    versions differ) that update reports, not a 3-way merge. A moved seed (rules.project.md) matches
    _skip_if_exists and is kept as it is, with no conflict.

    A tracked source whose target is free is `git mv`ed to it. A tracked source whose
    target exists is `git mv`ed to `<to>.v0.1.x`. An untracked or ignored source is renamed to `<to>.v0.1.x` and
    its new path is added to <git-dir>/info/exclude, so it stays out of `git add -A` (it may be a secret). Nothing
    is ever overwritten; see _plan_moves."""
    log = []
    pristine_file = git_dir(project) / PRISTINE
    pristine = json.loads(pristine_file.read_text()) if pristine_file.is_file() else {}
    for src, dst, tracked in _plan_moves(project, version, pristine):
        if dst is None:
            log.append(f"left {src} in place (untouched; copier replaces it)")
            continue
        (project / dst).parent.mkdir(parents=True, exist_ok=True)
        if not tracked:
            (project / src).rename(project / dst)
            _exclude(project, dst)
            log.append(
                f"parked untracked {src} at {dst} for a manual merge (excluded in .git/{EXCLUDE})"
            )
            continue
        r = _git(project, "mv", src, dst)
        if r.returncode:
            raise SystemExit(
                f"migrate {version}: git mv {src} {dst} failed: {r.stderr.strip()}"
            )
        parked = dst.endswith(COLLISION_SUFFIX)
        log.append(
            f"parked {src} at {dst} for a manual merge"
            if parked
            else f"moved {src} -> {dst}"
        )
    # only once every move is done: a refused or failed before() stops copier, so no _tasks run to defer
    marker = git_dir(project) / MIGRATING
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    return log


def _sync_blocks(project: Path) -> ModuleType:
    """The project's rendered sync_blocks.py, imported without leaving a __pycache__ in the project."""
    path = project / "scripts/scaffold/sync_blocks.py"
    loader = importlib.machinery.SourceFileLoader("project_sync_blocks", str(path))
    spec = importlib.util.spec_from_file_location(
        "project_sync_blocks", path, loader=loader
    )
    mod = importlib.util.module_from_spec(spec)
    was, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = was
    return mod


def _fold(project: Path, e: dict, sb: ModuleType) -> list[str]:
    mk = project / e["path"]
    if not mk.exists():
        return []
    extra = "\n".join(
        ln for ln in mk.read_text().splitlines() if ln.strip() != PROJECT_MK_HEADER
    ).strip("\n")
    log = []
    if extra:
        into = project / e["to"]
        text = into.read_text() if into.exists() else ""
        folded = (
            f"# folded from {e['path']} by the {e['version']} migration\n{extra}\n\n"
        )
        m = re.search(
            "^" + re.escape(sb.markers("hash", "core")[0]) + "$", text, re.MULTILINE
        )
        text = (
            text[: m.start()] + folded + text[m.start() :]
            if m
            else text + ("\n" if text else "") + folded
        )
        into.write_text(text)
        log.append(f"folded {e['path']} into {e['to']}")
    mk.unlink()
    return [*log, f"deleted {e['path']}"]


def _ignoring_patterns(project: Path) -> set[str]:
    """The root .gitignore patterns that ignore an existing untracked path right now, by git's own matching
    (globs, anchoring, dir-only slashes), not a path-exists guess. `--directory` lists a wholly ignored folder
    once, so a large .venv costs one line."""
    listed = _git(
        project,
        "ls-files",
        "-z",
        "--others",
        "--ignored",
        "--exclude-standard",
        "--directory",
    ).stdout
    if not listed:
        return set()
    r = subprocess.run(
        ["git", "check-ignore", "-v", "-z", "--stdin"],
        cwd=project,
        input=listed,
        capture_output=True,
        text=True,
        check=False,
    )
    f = r.stdout.split("\0")  # source, line number, pattern, path per record
    return {f[i + 2] for i in range(0, len(f) - 3, 4) if f[i] == ".gitignore"}


def _keep_gitignore_lines(project: Path, sb: ModuleType) -> list[str]:
    """Lines a team added to v0.1.x's scripts/gitignore.lines live only in the legacy block, and sync replaces
    that block's body: move the ones no current block part provides above the block, so they stay ignored.

    A line the project's own old render put in the block (PRISTINE_GITIGNORE) was the scaffold's, and v0.2.0
    dropped it: it goes silently, unless it still ignores an existing file (a v0.1.0 review-personal/ whose
    rename was skipped), because dropping it would expose that file to `git add -A`. Without the record every
    line is kept, because a lost ignore rule could expose a secret. A kept line may still be ours from a version the record misses, so the report never
    claims the team edited it."""
    path = project / ".gitignore"
    # a sync_blocks.py rendered before v0.2.2 has no SUFFIX: its sources have none
    source = project / sb.BLOCKS / ("gitignore" + getattr(sb, "SUFFIX", ""))
    if not path.exists() or not source.is_file():
        return []
    text = path.read_text()
    # validate first, write nothing on a malformed file: sync then refuses it with every file untouched
    sb.blocks_in(text, "hash", ".gitignore")
    lines = text.split("\n")
    stripped = [ln.rstrip() for ln in lines]
    begins = [i for i, ln in enumerate(stripped) if ln == sb.LEGACY[0]]
    ends = [i for i, ln in enumerate(stripped) if ln == sb.LEGACY[1]]
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        return []
    begin, end = begins[0], ends[0]
    parts = sb.parse_source(source.read_text(), str(source))
    provided = {ln.strip() for body in parts.values() for ln in body.splitlines()}
    outside = {ln.strip() for i, ln in enumerate(lines) if not begin <= i <= end}
    recorded = git_dir(project) / PRISTINE_GITIGNORE
    old_render = (
        set(recorded.read_text().splitlines()) - _ignoring_patterns(project)
        if recorded.is_file()
        else set()
    )
    extra = [
        ln.strip()
        for ln in lines[begin + 1 : end]
        if ln.strip() and ln.strip() not in provided | outside | old_render
    ]
    if not extra:
        return []
    kept = [f"# kept from {GITIGNORE_LINES} by the v0.2.0 migration", *extra, ""]
    path.write_text("\n".join([*lines[:begin], *kept, *lines[begin:]]))
    return [
        f".gitignore: '{ln}' is not in the v0.2.0 scaffold block; kept above it, delete it if unneeded"
        for ln in extra
    ]


def _exclude_file(project: Path) -> Path:
    """info/exclude as git reads it: in the common git dir, also from a linked worktree."""
    git_dir(project)  # fails loudly outside a repository
    return project / _git(project, "rev-parse", "--git-path", EXCLUDE).stdout.strip()


def _exclude_lines(project: Path) -> list[str]:
    path = _exclude_file(project)
    return path.read_text().splitlines() if path.is_file() else []


def _exclude(project: Path, rel: str) -> None:
    """Keep a parked untracked file out of `git add -A` in its new place, without a committed .gitignore edit."""
    line = f"/{rel}"
    if line in _exclude_lines(project):
        return
    path = _exclude_file(project)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = path.read_text() if path.is_file() else ""
    path.write_text(
        text + ("" if not text or text.endswith("\n") else "\n") + line + "\n"
    )


def _collisions(project: Path, version: str) -> list[str]:
    excluded, out = set(_exclude_lines(project)), []
    for e in entries(version):
        if e["action"] != "move":
            continue
        parked = e["to"] + COLLISION_SUFFIX
        if not (project / parked).exists():
            continue
        why = (
            f"git did not track it (it was gitignored or untracked), so it is excluded in .git/{EXCLUDE};"
            " do not commit it"
            if f"/{parked}" in excluded
            else f"{e['to']} already existed"
        )
        out.append(
            f"{parked}: your v0.1.x {e['path']}, parked because {why}; merge it into {e['to']} by hand, then delete it"
        )
    return out


def legacy_lines(project: Path, kept: list[str]) -> list[str]:
    out = []
    for rel in kept:
        lines = (project / rel).read_text().splitlines()
        if rel == "Makefile":
            for n, ln in enumerate(lines, 1):
                m = TARGET.match(ln)
                if m and m[1] in MAKE_PREAMBLE_ADVICE:
                    out.append(
                        f"Makefile:{n}: v0.1.x target '{m[1]}' ({MAKE_PREAMBLE_ADVICE[m[1]]})"
                    )
                elif m and m[1] in LEGACY_MAKE_TARGETS:
                    out.append(
                        f"Makefile:{n}: v0.1.x target '{m[1]}' (the scaffold's is 'scaffold-{m[1]}' in scaffold.mk);"
                        " remove yours"
                    )
                elif ln.strip() == "-include project.mk":
                    out.append(
                        f"Makefile:{n}: '-include project.mk' (project.mk was folded into this Makefile); remove the line"
                    )
        elif rel == "CLAUDE.md":
            out += [
                f"CLAUDE.md:{n}: v0.1.x reference: {ln.strip()}"
                for n, ln in enumerate(lines, 1)
                if any(ref in ln for ref in LEGACY_CLAUDE_REFS)
            ]
        else:
            out.append(
                f"{rel}: your edited v0.1.x file was kept, and the scaffold blocks were added where their entries"
                " were not already present; remove the v0.1.x content they now provide"
            )
    return out


def after(project: Path, version: str) -> list[str]:
    """Ends the migration on every exit path, failure included: a left marker would defer copier's sync task."""
    marker = git_dir(project) / MIGRATING
    try:
        return _after(project, version)
    finally:
        marker.unlink(missing_ok=True)


def _after(project: Path, version: str) -> list[str]:
    es, log = entries(version), []
    for e in es:
        if e["action"] == "delete" and (project / e["path"]).exists():
            (project / e["path"]).unlink()
            log.append(f"deleted {e['path']}")
    # 1. restore what copier deleted (spec §5.1: even edited files are deleted, with exit 0)
    for e in es:
        p = project / e["path"]
        if (
            e["action"] in {"restore", "fold"}
            and not p.exists()
            and (data := _at_head(project, e["path"])) is not None
        ):
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            log.append(f"restored {e['path']} from HEAD")
    pristine_file = git_dir(project) / PRISTINE
    pristine = json.loads(pristine_file.read_text()) if pristine_file.is_file() else {}
    kept = []
    # 2. legacy content: untouched v0.1.x forms give way to the fresh form (R1)
    for e in es:
        p = project / e["path"]
        if e["action"] != "restore" or not p.exists():
            continue
        if pristine.get(e["path"]) == hashlib.sha256(p.read_bytes()).hexdigest():
            p.unlink()
            log.append(
                f"{e['path']}: untouched since v0.1.x, replaced by the fresh form"
            )
        elif e["path"] in REPORTED:
            kept.append(e["path"])
    sb = _sync_blocks(project)
    # 3. team lines in the legacy .gitignore block move above it, before sync replaces its body
    gitignore = _keep_gitignore_lines(project, sb)
    # 4. every managed block; legacy markers become core. sync() directly, not main(): never deferred
    log += [f"sync_blocks: {w}" for w in sb.sync(project)]
    # 5. project.mk into the team's Makefile, above the block
    for e in es:
        if e["action"] == "fold":
            log += _fold(project, e, sb)
    # 6. what the user merges or removes by hand
    if legacy := [
        *legacy_lines(project, kept),
        *_collisions(project, version),
        *gitignore,
    ]:
        target = git_dir(project) / LEGACY_TARGETS_FILE
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(legacy) + "\n")
        log += legacy
    return log


def next_record_number(folder: Path) -> str:
    """== scaffold.next_record_number (parity test, plan R8)."""
    names = [f.name for f in folder.glob("*.md")] if folder.is_dir() else []
    found = [m[1] for n in names if (m := RECORD_NUMBER.match(n))]
    width = max([4, *(len(n) for n in found)])
    return str(max([0, *(int(n) for n in found)]) + 1).zfill(width)


def today() -> str:
    return datetime.now().astimezone().date().isoformat()


def _baseline_entries(path: Path) -> int:
    lines = path.read_text().splitlines() if path.is_file() else []
    return sum(
        int(ln.split("\t")[3]) for ln in lines if ln.strip() and not ln.startswith("#")
    )


def _last_leftovers(project: Path) -> list[str]:
    """This run's v0.2.0 list (a v0.1.x update), else the one the last update kept (plan R10)."""
    for rel in (LEGACY_TARGETS_FILE, LEGACY_TARGETS_PREVIOUS):
        f = git_dir(project) / rel
        if f.is_file():
            return [ln for ln in f.read_text().splitlines() if ln.strip()]
    return []


def migration_record(
    number: str,
    version: str,
    base_branch: str,
    entries: int,
    taken: bool,
    legacy: list[str],
    date: str,
) -> str:
    return "\n".join(
        [
            f"# {number} — project-scaffold {version} migration record ({date}, migrate.py)",
            "**Status:** proposed — the team confirms the open decisions below",
            "**Supersedes:** —",
            "**Spec:** project-scaffold, `docs/scaffold/about.md`",
            "",
            "## Context",
            (
                f"This project was scaffolded before {version}, which added the guard baseline and its ratchet."
                " It has no adoption record, so this record takes its place."
            ),
            "",
            "## Choice",
            f"- Base branch: `{base_branch}`. The reviewer, the guard ratchet and `scaffold-ci.yml` compare with it.",
            (
                f"- Guard baseline: `{BASELINE}`, {entries} baselined suppression(s),"
                f" {'taken by this update' if taken else 'already present'}. It never grows;"
                " `make scaffold-guard-prune` removes fixed debt."
            ),
            "",
            "## Open team decisions",
            (
                f"- Whether `scaffold-ci` becomes a required status check on `{base_branch}` (branch protection)."
                " Open. Branch protection needs a public repository, or a paid GitHub plan for a private one:"
                " GitHub Pro (personal account), or GitHub Team or Enterprise (organization). Check the"
                " visibility in the repository settings on GitHub."
            ),
            "",
            "## Legacy targets from the v0.2.0 migration",
            *([f"- {ln}" for ln in legacy] or ["None recorded on this machine."]),
            "",
        ]
    )


def practices(
    project: Path, version: str, decisions_dir: str, base_branch: str
) -> list[str]:
    """Spec §5.1 v0.2.1 migration, for every project at v0.2.0 (migrated from v0.1.x or adopted at v0.2.0)."""
    log = []
    baseline = project / BASELINE
    taken = not baseline.exists()
    if taken:
        try:
            r = subprocess.run(
                ["make", "scaffold-guard-baseline"],
                cwd=project,
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError as e:
            # inside copier's output a traceback hides the cause: the same clean, non-zero failure as a failed make
            raise SystemExit(
                f"migrate {version}: make scaffold-guard-baseline failed: make was not found ({e})"
            ) from None
        if r.returncode:
            raise SystemExit(
                f"migrate {version}: make scaffold-guard-baseline failed:\n{r.stdout}{r.stderr}"
            )
        log.append(f"wrote {BASELINE}")
    else:
        log.append(f"kept {BASELINE}")
    if _git(project, "check-ignore", "-q", "--no-index", BASELINE).returncode == 0:
        log.append(
            f"WARNING: {BASELINE} is ignored by git (git check-ignore -v --no-index {BASELINE}): stop ignoring it"
            " and commit it, or every pull request fails the ratchet"
        )
    folder = project / decisions_dir
    if any(folder.glob(f"*-{ADOPTION_RECORD}.md")) or any(
        folder.glob(f"*-{MIGRATION_RECORD}.md")
    ):
        log.append("kept the existing adoption or migration record")
        return log
    number = next_record_number(folder)
    rel = f"{decisions_dir}/{number}-{MIGRATION_RECORD}.md"
    (project / rel).parent.mkdir(parents=True, exist_ok=True)
    text = migration_record(
        number,
        version,
        base_branch,
        _baseline_entries(baseline),
        taken,
        _last_leftovers(project),
        today(),
    )
    (project / rel).write_text(text)
    log.append(f"wrote {rel}")
    return log


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("stage", choices=["before", "after", "practices"])
    ap.add_argument("--version", required=True)
    ap.add_argument("--decisions-dir")
    ap.add_argument("--base-branch")
    a = ap.parse_args(argv)
    if a.stage == "practices":
        if not (a.decisions_dir and a.base_branch):
            ap.error("practices needs --decisions-dir and --base-branch")
        lines = practices(Path.cwd(), a.version, a.decisions_dir, a.base_branch)
    else:
        lines = (before if a.stage == "before" else after)(Path.cwd(), a.version)
    for line in lines:
        print(f"migrate {a.version} {a.stage}: {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
