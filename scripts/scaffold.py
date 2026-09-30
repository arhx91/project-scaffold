# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6", "pathspec>=1.0"]
# ///
"""Deterministic logic for /scaffold:new-project, /scaffold:adopt and /scaffold:update-project (spec §2.2).

The skills only interview and call this."""

from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import keyword
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import pathspec
import yaml

ROOT = Path(__file__).resolve().parents[1]
PACKS_DIR = ROOT / "template/packs"
PINS = yaml.safe_load((ROOT / "template/pins.yml").read_text())
COPIER = "copier@" + PINS["copier_version"]["default"]
DEFAULT_SRC = "gh:arhx91/project-scaffold"
# plugin version = template version: the installed plugin renders and updates to its own tag
PLUGIN_VERSION = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())[
    "version"
]
GH_ALIAS = re.compile(r"gh:(?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?")
TEMPLATE_COMMIT = re.compile(
    r"v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-\d+-g[0-9a-f]+)?"
)
PLUGIN_UPDATE = "/plugin marketplace update arhx91-scaffold, then /plugin update scaffold@arhx91-scaffold"
# one source with docs/scaffold/about.md.jinja; tuple because str.startswith takes a tuple, not a list
REMOTE_PREFIXES = tuple(PINS["remote_src_prefixes"]["default"])
LOCAL_SRC_REFUSAL = (
    "client projects must be rendered from the published template (gh:…), not a local checkout"
    " — it would record your local path in .copier-answers.scaffold.yml"
)
# answers the skill consumes itself; never passed to copier
SKILL_ONLY = frozenset({"personal_overlay", "run_ci"})
DEFAULT_DECISIONS_DIR = "docs/decisions"
# where existing repos keep ADRs, in order of preference; the skill proposes the first that holds a record
DECISIONS_CANDIDATES = (
    "docs/decisions",
    "docs/adr",
    "doc/adr",
    "adr",
    "docs/architecture/decisions",
)


# scaffold-owned folders: a ledger inside one would turn its owned files into never-updated seeds
SCAFFOLD_OWNED_DIRS = ("docs/scaffold", "scripts/scaffold", ".claude", ".github")


def decisions_dir_error(value: str) -> str | None:
    """Mirror of copier.yml's decisions_dir validator (parity test)."""
    segments = value.split("/")
    if (
        len(value.split()) != 1
        or value.startswith("/")
        or value.endswith("/")
        or "." in segments
        or ".." in segments
        # the trailing "/" makes this a folder match: docs/scaffolding is not under docs/scaffold
        or (value + "/").startswith(tuple(d + "/" for d in SCAFFOLD_OWNED_DIRS))
        # a folder above one (docs, scripts): `{{ decisions_dir }}/**` would cover it too
        or any((d + "/").startswith(value + "/") for d in SCAFFOLD_OWNED_DIRS)
    ):
        return (
            "decisions_dir must be a relative path inside the repo, without a trailing slash, spaces or ./.. segments,"
            " and neither inside nor above docs/scaffold, scripts/scaffold, .claude and .github"
        )
    return None


def detect_decisions_dir(dest: Path) -> str:
    """Spec §2.2 practice 6 / C5: the first candidate folder holding at least one Markdown record."""
    for rel in DECISIONS_CANDIDATES:
        if (dest / rel).is_dir() and any((dest / rel).glob("*.md")):
            return rel
    return DEFAULT_DECISIONS_DIR


ANSWERS_FILE = ".copier-answers.scaffold.yml"  # D20
LEGACY_ANSWERS_FILE = ".copier-answers.yml"  # v0.1.x: means "migrate", never "adopt"


def platform_refusal(
    os_name: str = os.name, platform: str = sys.platform, which=shutil.which
) -> str | None:
    """Spec §5.3: WSL only in this chapter. Copier runs the template's sh tasks and migrations with
    shell=True, which is cmd.exe on native Windows, even from Git Bash."""
    if os_name != "posix" or platform in ("cygwin", "msys"):
        return "native Windows is not supported in this release: run the scaffold inside WSL"
    if which("make") is None:
        return "make not found: install make (every scaffold gate is a make target)"
    return None


def timestamp() -> str:
    # local time, tz-aware: the user reads it in the branch name
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M")


def git(dest: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=dest, capture_output=True, text=True, check=check
    )


def is_legacy_project(dest: Path) -> bool:
    f = dest / LEGACY_ANSWERS_FILE
    if not f.is_file():
        return False
    src = str((yaml.safe_load(f.read_text()) or {}).get("_src_path", ""))
    return src.rstrip("/").removesuffix(".git").endswith("project-scaffold")


def adopt_refusal(dest: Path, answers: dict, *, new: bool = False) -> str | None:
    """Adopt preconditions (spec §1.1), checked before any side effect; None means go.

    `new` (the adopt step of `new`, on a fresh git init + bootstrap) skips the clean-tree check, the
    pyproject refusal and the python-pack refusal; the top-folder, adopted and legacy refusals still apply."""
    top = git(dest, "rev-parse", "--show-toplevel", check=False)
    if top.returncode or Path(top.stdout.strip()).resolve() != dest.resolve():
        return f"{dest} is not the top folder of a git repository"
    if not new:
        if git(dest, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode:
            return (
                "the repository has no commit yet: adopt needs a clean, committed tree"
            )
        if git(dest, "status", "--porcelain").stdout.strip():
            return "the working tree is not clean: commit or stash first"
    if (dest / ANSWERS_FILE).exists():
        return f"already adopted ({ANSWERS_FILE} exists): use /scaffold:update-project"
    if is_legacy_project(dest):
        return "this is a v0.1.x scaffold project: run /scaffold:update-project to migrate it to the one-shape layout"
    # R3: `new` is the python pack's only path in this release
    if not new and "python" in answers.get("packs", []):
        if (dest / "pyproject.toml").exists():
            return (
                "the python pack refuses a repo that already has pyproject.toml"
                " (adopting existing Python repos is out of scope in this chapter)"
            )
        return "the python pack is for new projects only in this release: adopt with no packs (core only)"
    return None


class _Loader(yaml.SafeLoader):
    """copier's `!include` as an opaque marker, so copier.yml parses as plain YAML."""


_Loader.add_constructor(
    "!include", lambda loader, node: {"__include__": loader.construct_scalar(node)}
)


# how copier.yml's _skip_if_exists spells decisions_dir: narrow even when copier renders it with no answers
DECISIONS_DIR_EXPR = "{{ decisions_dir | default('docs/decisions', true) }}"


def skip_patterns(answers: dict) -> list[str]:
    """copier's _skip_if_exists (the seed class), with decisions_dir filled in as copier renders it."""
    files = [ROOT / "copier.yml", *sorted(PACKS_DIR.glob("*/questions.yml"))]
    raw = [
        p
        for f in files
        for d in yaml.load_all(f.read_text(), Loader=_Loader)
        if isinstance(d, dict)
        for p in d.get("_skip_if_exists", [])
    ]
    decisions = str(answers.get("decisions_dir", DEFAULT_DECISIONS_DIR))
    return [p.replace(DECISIONS_DIR_EXPR, decisions) for p in raw]


def _seed_spec(patterns: list[str]) -> pathspec.PathSpec:
    """The patterns are root-relative (as copier and ownership.yml mean them): anchor each one, or a
    slash-less seed like `README.md` would also match a scaffold-owned file of that name deeper down."""
    return pathspec.PathSpec.from_lines(
        "gitignore", [p if p.startswith("/") else f"/{p}" for p in patterns]
    )


def render_preview(data_file: Path, out: Path, ref: str, src: str) -> Path:
    """Spec §1.4: the same answers, ref and source as the real run, tasks skipped, into a temp dir."""
    subprocess.run(
        [
            "uvx",
            COPIER,
            "copy",
            "--trust",
            "--defaults",
            "--skip-tasks",  # decision 0002 P5
            "--quiet",
            "--data-file",
            str(data_file),
            "--vcs-ref",
            ref,
            src,
            str(out),
        ],
        check=True,
    )
    return out


def _files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    )


def owned_collisions(rendered: Path, dest: Path, patterns: list[str]) -> list[str]:
    """Owned = rendered minus seeds minus the answers file; any that already exists aborts the adopt."""
    seeds = _seed_spec(patterns)
    return [
        r
        for r in _files(rendered)
        if r != ANSWERS_FILE and not seeds.match_file(r) and (dest / r).exists()
    ]


def _load(path: Path, name: str):
    """Import the preview's sync_blocks.py by path, leaving no __pycache__ behind."""
    spec = importlib.util.spec_from_file_location(
        name, path, loader=importlib.machinery.SourceFileLoader(name, str(path))
    )
    mod = importlib.util.module_from_spec(spec)
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = before
    return mod


def adopt_plan(rendered: Path, dest: Path, patterns: list[str]) -> list[str]:
    """What the adopt will do, for the user's approval (spec §1.6 step 1)."""
    seeds = _seed_spec(patterns)
    lines = []
    for r in _files(rendered):
        if r == ANSWERS_FILE:
            continue
        if seeds.match_file(r):
            state = "keep (exists)" if (dest / r).exists() else "create       "
            lines.append(f"seed   {state}  {r}")
        else:
            lines.append(f"owned  add            {r}")
    sync_blocks = rendered / "scripts/scaffold/sync_blocks.py"
    if not sync_blocks.is_file():
        return lines
    sb = _load(sync_blocks, "preview_sync_blocks")
    for t in sb.TARGETS:
        source = rendered / sb.BLOCKS / t.source
        if not source.is_file():
            continue
        target = dest / t.path
        have = (
            sb.blocks_in(target.read_text(), t.style, t.path) if target.exists() else {}
        )
        parts = sb.parse_source(source.read_text(), t.source)
        preamble = parts.pop(sb.PREAMBLE, None)
        # dry run of the copier task's own merge, result discarded: its refusals come before any change
        sb.apply(
            target.read_text()
            if target.exists()
            else (preamble + "\n" if preamble else ""),
            t,
            parts,
        )
        for part in parts:
            action = (
                "create file"
                if not target.exists()
                else "refresh"
                if part in have
                else "insert"
            )
            lines.append(f"block  {action:<13}  {t.path} [scaffold:{part}]")
    if (rendered / "scripts/scaffold/settings.lines").is_file():
        # settings_text reads the lines and settings.json under one root: a scratch copy of both
        with tempfile.TemporaryDirectory() as tmp:
            for rel in (sb.SETTINGS_LINES, sb.SETTINGS_RETIRED):
                if (rendered / rel).is_file():
                    (Path(tmp) / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(rendered / rel, Path(tmp) / rel)
            if (dest / sb.SETTINGS).is_file():
                (Path(tmp) / sb.SETTINGS).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest / sb.SETTINGS, Path(tmp) / sb.SETTINGS)
            sb.settings_text(Path(tmp))
        action = "merge" if (dest / ".claude/settings.json").exists() else "create file"
        lines.append(
            f"block  {action:<13}  .claude/settings.json (scripts/scaffold/settings.lines)"
        )
    return lines


def overlay_model(answers: dict) -> str | None:
    wants = answers.get("audience") == "personal" or answers.get("personal_overlay")
    if not wants:
        return None
    return json.loads((ROOT / "overlay/personal/config.json").read_text())[
        "review_model"
    ]


def adopt(
    answers: dict,
    dest: Path,
    ref: str,
    src: str,
    *,
    new: bool = False,
    dry_run: bool = False,
) -> int:
    """The one code path of `adopt` and `new` (spec §1.1): pre-check, plan, branch, copier, overlay."""
    data_file = dest.parent / f".{dest.name}-answers.json"
    copy_cmd = copier_argv(data_file, dest, ref, src)
    if dry_run and new:  # nothing exists yet to check against
        print(dest.parent, " ".join(copy_cmd))
        return 0
    data_file.write_text(json.dumps(copier_data(answers)))
    try:
        with tempfile.TemporaryDirectory() as tmp:
            # network, bad ref: one line and exit 2, no traceback (for `new`, after git init + bootstrap)
            try:
                rendered = render_preview(data_file, Path(tmp) / "preview", ref, src)
            except subprocess.CalledProcessError as e:
                print(
                    f"the pre-check render failed with exit code {e.returncode}; no template file was written"
                    " (check network access and the template ref)",
                    file=sys.stderr,
                )
                return 2
            patterns = skip_patterns(answers)
            if hits := owned_collisions(rendered, dest, patterns):
                print(
                    "adopt refused before any change — these scaffold-owned paths already exist:",
                    *hits,
                    sep="\n  ",
                    file=sys.stderr,
                )
                return 2
            try:
                plan = adopt_plan(rendered, dest, patterns)
            except (
                SystemExit
            ) as e:  # a sync_blocks refusal, found here instead of inside copier's task
                print(f"adopt refused before any change — {e}", file=sys.stderr)
                return 2
            print("\n".join(plan))
        if dry_run:
            print(dest.parent, " ".join(copy_cmd))
            return 0
        branch = None
        if not new:  # R2: the adopt lands on its own branch, never on the team's
            branch = f"scaffold-adopt-{timestamp()}"
            if git(dest, "switch", "-c", branch, check=False).returncode:
                print(
                    f"could not create branch {branch} (it may already exist)",
                    file=sys.stderr,
                )
                return 2
            print(f"created branch {branch}")
        try:
            subprocess.run(copy_cmd, cwd=dest.parent, check=True)
        except subprocess.CalledProcessError as e:
            # like update: exit 2 stays "refused, nothing changed", whatever copier's own exit code was
            leave = (
                f" To leave: restore the tree, then `git switch -` and `git branch -D {branch}`"
                if branch
                else ""
            )
            where = f" after creating branch {branch}" if branch else ""
            print(
                f"copier failed (exit {e.returncode}){where}; its output is above. The tree may be partly written.{leave}",
                file=sys.stderr,
            )
            return COPIER_FAILED
    finally:
        data_file.unlink(missing_ok=True)
    write_overlay(dest, overlay_model(answers))
    return 0


# one rule with the rendered scripts/scaffold/guard.py (parity test)
CONFLICT_PATTERN = "^(" + "<" * 7 + " before updating|" + ">" * 7 + " after updating)"


def conflict_scan(dest: Path) -> list[str]:
    """Spec §1.6 step 3: markers copier left (it exits 0 with them) plus unmerged paths.
    Mirrors the rendered guard's check_conflicts, failing closed when git cannot answer (parity test)."""
    grep = subprocess.run(
        ["git", "grep", "--untracked", "-nIE", CONFLICT_PATTERN],
        cwd=dest,
        capture_output=True,
        text=True,
        check=False,
    )
    if grep.returncode > 1:
        return [f"conflict-marker scan failed: {grep.stderr.strip()}"]
    found = [
        f"{p}:{n}: conflict marker left by a template update"
        for p, n, _ in (ln.split(":", 2) for ln in grep.stdout.splitlines())
    ]
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=dest,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff.returncode != 0:
        return [*found, f"conflict-marker scan failed: {diff.stderr.strip()}"]
    return found + [
        f"{p}: unmerged (git status UU) — resolve it, then git add"
        for p in diff.stdout.splitlines()
    ]


def derive_names(project_name: str) -> tuple[str, str]:
    # literally copier.yml's slug/pkg expressions, so bootstrap and render agree on src/<pkg>/
    slug = project_name.lower().replace(" ", "-").replace("_", "-")
    return slug, slug.replace("-", "_")


def _packs(packs_dir: Path) -> dict[str, dict]:
    return {
        p.name: yaml.safe_load((p / "pack.yml").read_text())
        for p in packs_dir.iterdir()
        if (p / "pack.yml").exists()
    }


def validate(answers: dict, packs_dir: Path = PACKS_DIR) -> list[str]:
    errors: list[str] = []
    name = answers.get("project_name", "")
    _, pkg = derive_names(name)
    if not name:
        errors.append("project_name is required")
    elif name != " ".join(name.split()):
        errors.append(
            "project_name: no leading/trailing whitespace, tabs or runs of spaces"
        )
    # R11: the package name only matters when the python pack makes src/<pkg>/
    elif "python" in answers.get("packs", []) and (
        not pkg.isidentifier() or keyword.iskeyword(pkg)
    ):
        errors.append(
            f"project_name {name!r} gives package {pkg!r}, not a valid Python identifier"
        )
    known = _packs(packs_dir)
    for p in answers.get("packs", []):
        if p not in known:
            errors.append(f"unknown pack: {p}")
    if (
        sum(
            1
            for p in answers.get("packs", [])
            if known.get(p, {}).get("mode") == "subdir"
        )
        > 1
    ):
        errors.append("at most one subdir pack")
    if answers.get("audience") == "personal" and answers.get("agent_layer") is False:
        errors.append("personal projects always have the agent layer")
    # copier.yml: agent_layer defaults to true
    agent = answers.get("audience") == "personal" or answers.get("agent_layer", True)
    if answers.get("personal_overlay") and not (
        answers.get("audience") == "client" and agent
    ):
        errors.append(
            "personal_overlay is only valid for audience=client with agent_layer=yes"
        )
    if not agent and "claude_commits" in answers:
        errors.append("claude_commits is only asked when agent_layer=yes")
    if "decisions_dir" in answers and (
        err := decisions_dir_error(str(answers["decisions_dir"]))
    ):
        errors.append(err)
    return errors


def bootstrap_commands(
    answers: dict, packs_dir: Path, dest: Path
) -> list[tuple[Path, list[str]]]:
    slug, pkg = derive_names(answers["project_name"])
    cmds = []
    for name in answers["packs"]:
        pack = _packs(packs_dir)[name]
        if (dest / pack["marker"]).exists():
            continue
        cwd = dest.parent if pack["mode"] == "subdir" else dest
        for cmd in pack["bootstrap"]:
            cmds.append((cwd, cmd.format(pkg=pkg, slug=slug, **answers).split()))
    return cmds


def copier_data(answers: dict) -> dict:
    return {k: v for k, v in answers.items() if k not in SKILL_ONLY}


def copier_argv(
    answers_file: Path, dest: Path, ref: str, src: str = DEFAULT_SRC
) -> list[str]:
    return [
        "uvx",
        COPIER,
        "copy",
        "--trust",
        "--defaults",
        "--data-file",
        str(answers_file),
        "--vcs-ref",
        ref,
        src,
        str(dest),
    ]


def ls_remote_tag(url: str, ref: str) -> int:
    """Exit code of `git ls-remote --exit-code`: 0 found, 2 no such ref, else unreachable.

    Module-level so the unit tests replace it and never touch the network."""
    return subprocess.run(
        ["git", "ls-remote", "--exit-code", "--tags", url, ref],
        capture_output=True,
        # never hang on a credential prompt; a private repo without HTTPS auth fails fast instead
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=False,
    ).returncode


def remote_url(src: str) -> str:
    """copier's `gh:owner/repo` alias as the URL git itself understands; other remotes pass through."""
    if m := GH_ALIAS.fullmatch(src):
        return f"https://github.com/{m['repo']}.git"
    return src


def missing_release(src: str) -> str | None:
    """V3-B1: the marketplace serves main, so a plugin version can be installed before its tag
    exists. Checked before any side effect; returns the refusal, or None when the tag exists."""
    tag = f"v{PLUGIN_VERSION}"
    url = remote_url(src)
    rc = ls_remote_tag(url, f"refs/tags/{tag}")
    if rc == 0:
        return None
    if rc == 2:
        return (
            f"plugin {tag} has no template release yet (tag {tag} missing at {url}) — it was"
            " installed from an unreleased main; run the release workflow, or reinstall the"
            " released plugin"
        )
    return (
        f"could not check {url} for tag {tag} (git ls-remote exit {rc}) — check network access"
        " and HTTPS git credentials (e.g. `gh auth setup-git`)"
    )


def parse_template_version(commit: str) -> tuple[int, int, int]:
    """`_commit` as copier records it: `v0.1.2`, or the describe form `v0.1.2-2-gc94f9a5` of an
    untagged render (→ its base version). Anything else is refused, never guessed."""
    if m := TEMPLATE_COMMIT.fullmatch(commit):
        return int(m["major"]), int(m["minor"]), int(m["patch"])
    raise ValueError(
        f"cannot read the template version from _commit {commit!r} in the answers file"
        " (expected vX.Y.Z or vX.Y.Z-N-g<hash>)"
    )


def personal_review_skill(rendered: str, model: str) -> str:
    _, fm, body = rendered.split("---", 2)
    fm = (
        fm.replace("name: isolated-review\n", "name: isolated-review-personal\n")
        + f"model: {model}\n"
    )
    if "name: isolated-review-personal" not in fm:
        raise ValueError(
            "could not derive isolated-review-personal skill:"
            " frontmatter 'name: isolated-review' not found"
        )
    return f"---{fm}---{body}"


def write_overlay(dest: Path, model: str | None) -> list[Path]:
    if model is None:
        return []
    src = dest / ".claude/skills/isolated-review/SKILL.md"
    if not src.exists():
        raise SystemExit(
            f"cannot write personal overlay: {src} not found (agent layer off?)"
        )
    target = dest / ".claude/skills/isolated-review-personal/SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(personal_review_skill(src.read_text(), model))
    return [target]


PRISTINE = "scaffold/pristine.json"  # one rule with scripts/migrate.py (parity test)
PRISTINE_GITIGNORE = "scaffold/pristine-gitignore-lines"  # same lifecycle as PRISTINE
GITIGNORE_LINES = "scripts/gitignore.lines"  # the v0.1.x legacy block's source
LEGACY_TARGETS_FILE = "scaffold/legacy-targets"
# neutral: the list can hold a parked collision or a gitignore line the team never edited
LEFTOVERS_HEADER = "review these v0.1.x leftovers by hand; nothing was lost:"
MIGRATING = "scaffold/migrating"  # migrate.py before/after; a crashed run's marker is removed as stale
RENAME_COMMIT_MSG = "chore(scaffold): rename .copier-answers.yml to .copier-answers.scaffold.yml (v0.2.0 migration, step 0)"
# synced by blocks, never a copier-rendered file in v0.1.x: no pristine form to compare against
NOT_PRISTINE = frozenset({".gitignore"})
# the one-shape layout starts here: a project below it gets the v0.1.x migration (pristine hashes, R1)
ONE_SHAPE = (0, 2, 0)
COPIER_FAILED = 3  # distinct from 1 (conflicts left): copier itself exits 1 on a failed migration task


def restore_paths() -> list[str]:
    """The managed paths a v0.1.x update restores (template/migrations.yml)."""
    return [
        e["path"]
        for e in yaml.safe_load((ROOT / "template/migrations.yml").read_text())
        if e["action"] == "restore"
    ]


def move_sources() -> list[str]:
    """The old paths migrate.py `before` moves (template/migrations.yml; scaffold.py's own rename excluded)."""
    return [
        e["path"]
        for e in yaml.safe_load((ROOT / "template/migrations.yml").read_text())
        if e["action"] == "move" and not e.get("performed_by")
    ]


def git_dir(dest: Path) -> Path:
    return Path(git(dest, "rev-parse", "--absolute-git-dir").stdout.strip())


def write_pristine(dest: Path, recorded: dict, src: str) -> Path:
    """Spec §5.1 step 0 (R1): sha256 of every managed file the project's own `_commit` rendered, so the
    migration can tell an untouched v0.1.x file from an edited one. Outside the tree: invisible to copier.

    Keys: the restore paths and the move sources (at their OLD paths) of template/migrations.yml that exist in
    that old render, minus NOT_PRISTINE. The after-stage replaces an untouched restore path with the fresh form;
    the before-stage leaves an untouched move source in place, so copier removes it and renders the new path
    clean (a moved file has no base in the old render, and copier merges it against an empty file).
    Beside it, PRISTINE_GITIGNORE: the lines v0.1.x's sync_gitignore task wrote into the legacy .gitignore
    block, which are the non-blank lines of the old render's scripts/gitignore.lines (the render skips tasks,
    so it has no .gitignore). The after-migration drops those lines silently instead of reporting them.
    `_commit` goes to --vcs-ref unchanged, describe form included (decision 0002 P9); `src` is update's
    resolved source (`_src_path`, or the default when the answers file lacks it)."""
    answers = {k: v for k, v in recorded.items() if not str(k).startswith("_")}
    with tempfile.TemporaryDirectory() as tmp:
        data_file = Path(tmp) / "answers.json"
        data_file.write_text(json.dumps(answers))
        old = render_preview(
            data_file,
            Path(tmp) / "old",
            str(recorded["_commit"]),
            src,
        )
        hashes = {
            p: hashlib.sha256((old / p).read_bytes()).hexdigest()
            for p in [*restore_paths(), *move_sources()]
            if p not in NOT_PRISTINE and (old / p).is_file()
        }
        lines_file = old / GITIGNORE_LINES
        block = (
            [ln.strip() for ln in lines_file.read_text().splitlines() if ln.strip()]
            if lines_file.is_file()
            else None
        )
    target = git_dir(dest) / PRISTINE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(hashes, indent=2, sort_keys=True) + "\n")
    # no record: the after-migration keeps every legacy line (a lost ignore rule may expose a secret)
    if block is not None:
        (git_dir(dest) / PRISTINE_GITIGNORE).write_text(
            "".join(f"{ln}\n" for ln in block)
        )
    return target


def _drop_pristine(dest: Path) -> None:
    for rel in (PRISTINE, PRISTINE_GITIGNORE):
        (git_dir(dest) / rel).unlink(missing_ok=True)


def update_argv(ref: str, data: dict[str, str]) -> list[str]:
    cmd = ["uvx", COPIER, "update", "--trust", "--defaults", "-a", ANSWERS_FILE]
    for key, value in data.items():
        cmd += ["--data", f"{key}={value}"]
    return [*cmd, "--vcs-ref", ref]


def _rollback(dest: Path, branch: str) -> None:
    """Back to the state before `update` ran. The tree was verified clean on this same commit just before the
    branch was created, so a hard reset to HEAD drops only the staged rename and whatever a fixer hook rewrote.
    check=False: a rollback hiccup must never turn into a traceback."""
    git(dest, "reset", "-q", "--hard", "HEAD", check=False)
    _drop_pristine(dest)
    git(dest, "switch", "-q", "-", check=False)
    git(dest, "branch", "-D", branch, check=False)


def update(dest: Path, ref: str | None, dry_run: bool) -> int:
    """Bring a project to the installed plugin's template version (or an explicit --ref).

    Exit 0 ok, 1 conflicts left, 2 refused or rolled back (nothing changed), 3 copier failed."""
    current = dest / ANSWERS_FILE
    if current.is_file():
        answers_file, legacy = current, False
    # another template's .copier-answers.yml is never renamed
    elif is_legacy_project(dest):
        answers_file, legacy = dest / LEGACY_ANSWERS_FILE, True
    else:
        print(
            f"neither {ANSWERS_FILE} nor a project-scaffold {LEGACY_ANSWERS_FILE} found in {dest}"
            " — not a scaffolded project",
            file=sys.stderr,
        )
        return 2
    recorded = yaml.safe_load(answers_file.read_text()) or {}
    try:
        project = parse_template_version(str(recorded.get("_commit", "")))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    plugin = parse_template_version(f"v{PLUGIN_VERSION}")
    project_v = "v" + ".".join(map(str, project))
    if project > plugin:
        print(
            f"project is on template {project_v} but the installed plugin is v{PLUGIN_VERSION}"
            f" — update the plugin first: {PLUGIN_UPDATE}",
            file=sys.stderr,
        )
        return 2
    if project == plugin and ref is None:
        print(
            f"already at plugin version v{PLUGIN_VERSION} — nothing to update. Update the plugin"
            f" to get a newer template ({PLUGIN_UPDATE}); to redo a bad update use"
            " `copier recopy` or the abandon steps"
        )
        return 0
    src = str(recorded.get("_src_path", DEFAULT_SRC))
    if (
        ref is None
        and src.startswith(REMOTE_PREFIXES)
        and (err := missing_release(src))
    ):
        print(err, file=sys.stderr)
        return 2
    # C5: without --data, `--defaults` silently takes the default for an answer the file lacks.
    # The detected folder is a best guess (the first candidate holding a *.md record), never a certainty.
    data = (
        {}
        if "decisions_dir" in recorded
        else {"decisions_dir": detect_decisions_dir(dest)}
    )
    cmd = update_argv(ref or f"v{PLUGIN_VERSION}", data)
    # by version, not by answers-file name: a rerun after an aborted run already has the rename committed
    migrating = project < ONE_SHAPE
    if dry_run:
        if legacy:
            print(
                dest,
                f"(v0.1.x step 0) record pristine hashes; git mv {LEGACY_ANSWERS_FILE} {ANSWERS_FILE}; git commit",
            )
        if data:
            print(
                f"decisions_dir is not in the answers file; detected {data['decisions_dir']} (a best guess)"
            )
        print(dest, " ".join(cmd))
        return 0
    top = git(dest, "rev-parse", "--absolute-git-dir", check=False)
    if top.returncode:
        print(f"{dest} is not a git repository: {top.stderr.strip()}", file=sys.stderr)
        return 2
    # the rollback switches back by name (`switch -`), which a detached HEAD does not have
    if git(dest, "symbolic-ref", "-q", "HEAD", check=False).returncode:
        print(
            "HEAD is detached: switch to a branch first (the update branch starts from it)",
            file=sys.stderr,
        )
        return 2
    # early: a dirty tree is refused before the slow render (the late check below is for the reset window)
    if git(dest, "status", "--porcelain").stdout.strip():
        print(
            "the working tree is not clean: commit or stash first (copier refuses to update a dirty tree)",
            file=sys.stderr,
        )
        return 2
    # an aborted earlier run may have left these; after() must see only this run's hashes and list, and a left
    # marker would defer copier's sync task on a later update
    for stale in (PRISTINE, PRISTINE_GITIGNORE, LEGACY_TARGETS_FILE, MIGRATING):
        (git_dir(dest) / stale).unlink(missing_ok=True)
    if data:
        print(
            f"decisions_dir is not in the answers file; passing the detected {data['decisions_dir']} (a best guess)"
        )
    if migrating:
        # before the branch: a failed render (network, bad ref) then leaves nothing to undo
        try:
            write_pristine(dest, recorded, src)
        except subprocess.CalledProcessError as e:
            print(
                f"rendering the project's own template version {recorded['_commit']} failed with exit code"
                f" {e.returncode}; nothing was changed (check network access and the template ref)",
                file=sys.stderr,
            )
            return 2
    # just before the branch (after the slow render): the rollback's reset --hard relies on this check
    if git(dest, "status", "--porcelain").stdout.strip():
        _drop_pristine(dest)
        print(
            "the working tree is not clean: commit or stash first (copier refuses to update a dirty tree)",
            file=sys.stderr,
        )
        return 2
    branch = f"scaffold-update-{timestamp()}"
    if git(dest, "switch", "-c", branch, check=False).returncode:
        _drop_pristine(dest)
        print(
            f"could not create branch {branch} (it may already exist)", file=sys.stderr
        )
        return 2
    print(f"created branch {branch}")
    if legacy:
        # The one commit the tooling makes (spec §5.1 step 0): copier refuses a dirty tree, and a staged rename
        # counts as dirty. The team's hooks run normally (R2); a failing hook rolls everything back.
        moved = git(dest, "mv", LEGACY_ANSWERS_FILE, ANSWERS_FILE, check=False)
        commit = (
            git(dest, "commit", "-q", "-m", RENAME_COMMIT_MSG, check=False)
            if moved.returncode == 0
            else moved
        )
        if commit.returncode:
            _rollback(dest, branch)
            print(
                f"the v0.1.x answers-file rename was refused; nothing was changed:\n{commit.stdout}{commit.stderr}",
                file=sys.stderr,
            )
            return 2
        print(f"committed on {branch}: {RENAME_COMMIT_MSG}")
    rc = subprocess.run(cmd, cwd=dest, check=False).returncode
    if rc:
        renamed = " (it holds the answers-file rename commit)" if legacy else ""
        print(
            f"copier failed (exit {rc}) after creating branch {branch}{renamed}; its output is above."
            f" The tree may be partly written. To leave: restore the tree, then `git switch -` and"
            f" `git branch -D {branch}`",
            file=sys.stderr,
        )
        return COPIER_FAILED
    # after() wrote this list (the stale one is gone): shown even when conflicts are left
    if (legacy_targets := git_dir(dest) / LEGACY_TARGETS_FILE).is_file():
        print(f"{LEFTOVERS_HEADER}\n{legacy_targets.read_text()}")
    if hits := conflict_scan(dest):
        print(
            "the update left conflicts; resolve them, then run make scaffold-guard:",
            *hits,
            sep="\n  ",
        )
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("new", "adopt"):
        p = sub.add_parser(name)
        p.add_argument("--answers", type=Path, required=True)
        p.add_argument("--dest", type=Path, required=True)
        p.add_argument("--ref", help="template ref; default v<plugin version>")
        p.add_argument("--src", default=DEFAULT_SRC)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument(
            "--allow-local-src",
            action="store_true",
            help="testing only: let a client render use a local --src (records the local path)",
        )
    sub.choices["adopt"].add_argument(
        "--new",
        action="store_true",
        help="the adopt step of `new`: no clean-tree check, pyproject refusal or branch",
    )
    upd = sub.add_parser("update")
    upd.add_argument("--dest", type=Path, required=True)
    upd.add_argument(
        "--ref",
        help="template ref; default v<plugin version>; does not override the"
        " project-newer-than-plugin refusal",
    )
    upd.add_argument("--dry-run", action="store_true")
    for name in ("personal-skill", "detect"):
        sub.add_parser(name).add_argument("--dest", type=Path, required=True)
    args = ap.parse_args(argv)
    args.dest = args.dest.resolve()
    if args.cmd == "personal-skill":
        write_overlay(
            args.dest,
            json.loads((ROOT / "overlay/personal/config.json").read_text())[
                "review_model"
            ],
        )
        return 0
    if args.cmd == "detect":
        print(json.dumps({"decisions_dir": detect_decisions_dir(args.dest)}))
        return 0
    # spec §5.3: before update, adopt or new touch anything
    if err := platform_refusal():
        print(err, file=sys.stderr)
        return 2
    if args.cmd == "update":
        return update(args.dest, args.ref, args.dry_run)

    answers = json.loads(args.answers.read_text())
    if errors := validate(answers):
        print("\n".join(errors), file=sys.stderr)
        return 2
    if args.cmd == "new" and not answers.get("packs"):  # C1
        print(
            "new needs at least one pack; a core-only scaffold is an adopt (/scaffold:adopt)",
            file=sys.stderr,
        )
        return 2
    remote = args.src.startswith(REMOTE_PREFIXES)
    if answers.get("audience") == "client" and not remote and not args.allow_local_src:
        print(LOCAL_SRC_REFUSAL, file=sys.stderr)
        return 2
    # before any side effect: a missing tag must not leave a half-made destination
    if args.ref is None and remote and (err := missing_release(args.src)):
        print(err, file=sys.stderr)
        return 2
    ref = args.ref or f"v{PLUGIN_VERSION}"
    # steps run with cwd=dest.parent: a relative local --src must be anchored to the caller's cwd
    src = str(Path(args.src).resolve()) if Path(args.src).exists() else args.src
    if args.cmd == "adopt":
        if err := adopt_refusal(args.dest, answers, new=args.new):
            print(err, file=sys.stderr)
            return 2
        return adopt(answers, args.dest, ref, src, new=args.new, dry_run=args.dry_run)
    if args.dest.exists() and any(args.dest.iterdir()):
        print(
            f"{args.dest} is not empty: new needs a missing or empty directory"
            " (use /scaffold:adopt for an existing repo)",
            file=sys.stderr,
        )
        return 2
    steps = [(args.dest.parent, ["git", "init", str(args.dest)])]
    steps += bootstrap_commands(answers, PACKS_DIR, args.dest)
    if args.dry_run:
        for cwd, cmd in steps:
            print(cwd, " ".join(cmd))
        return adopt(answers, args.dest, ref, src, new=True, dry_run=True)
    for cwd, cmd in steps:
        subprocess.run(cmd, cwd=cwd, check=True)
    return adopt(answers, args.dest, ref, src, new=True)


if __name__ == "__main__":
    sys.exit(main())
