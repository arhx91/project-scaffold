# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6"]
# ///
"""Deterministic logic for /scaffold:new-project and /scaffold:update-project (spec §2.2).

The skills only interview and call this."""

from __future__ import annotations

import argparse
import json
import keyword
import os
import re
import subprocess
import sys
from pathlib import Path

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
# one source with docs/scaffold.md.jinja; tuple because str.startswith takes a tuple, not a list
REMOTE_PREFIXES = tuple(PINS["remote_src_prefixes"]["default"])
LOCAL_SRC_REFUSAL = (
    "client projects must be rendered from the published template (gh:…), not a local checkout"
    " — it would record your local path in .copier-answers.yml"
)
# answers the skill consumes itself; never passed to copier
SKILL_ONLY = frozenset({"personal_overlay", "run_ci"})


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
    elif not pkg.isidentifier() or keyword.iskeyword(pkg):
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
        f"cannot read the template version from _commit {commit!r} in .copier-answers.yml"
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


def update(dest: Path, ref: str | None, dry_run: bool) -> int:
    """Bring a project to the installed plugin's template version (or an explicit --ref)."""
    answers_file = dest / ".copier-answers.yml"
    if not answers_file.is_file():
        print(f"{answers_file} not found — not a scaffolded project", file=sys.stderr)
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
    cmd = ["uvx", COPIER, "update", "--trust", "--defaults", "--vcs-ref"]
    cmd.append(ref or f"v{PLUGIN_VERSION}")
    if dry_run:
        print(dest, " ".join(cmd))
        return 0
    return subprocess.run(cmd, cwd=dest, check=False).returncode


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    new = sub.add_parser("new")
    new.add_argument("--answers", type=Path, required=True)
    new.add_argument("--dest", type=Path, required=True)
    new.add_argument("--ref", help="template ref; default v<plugin version>")
    new.add_argument("--src", default=DEFAULT_SRC)
    new.add_argument("--dry-run", action="store_true")
    new.add_argument(
        "--allow-local-src",
        action="store_true",
        help="testing only: let a client render use a local --src (records the local path)",
    )
    upd = sub.add_parser("update")
    upd.add_argument("--dest", type=Path, required=True)
    upd.add_argument(
        "--ref",
        help="template ref; default v<plugin version>; does not override the"
        " project-newer-than-plugin refusal",
    )
    upd.add_argument("--dry-run", action="store_true")
    ps = sub.add_parser("personal-skill")
    ps.add_argument("--dest", type=Path, required=True)
    args = ap.parse_args(argv)
    args.dest = args.dest.resolve()
    if args.cmd == "personal-skill":
        model = json.loads((ROOT / "overlay/personal/config.json").read_text())[
            "review_model"
        ]
        write_overlay(args.dest, model)
        return 0
    if args.cmd == "update":
        return update(args.dest, args.ref, args.dry_run)

    answers = json.loads(args.answers.read_text())
    if errors := validate(answers):
        print("\n".join(errors), file=sys.stderr)
        return 2
    remote = args.src.startswith(REMOTE_PREFIXES)
    if answers.get("audience") == "client" and not remote and not args.allow_local_src:
        print(LOCAL_SRC_REFUSAL, file=sys.stderr)
        return 2
    # before git init / bootstrap: a missing tag must not leave a half-made destination
    if args.ref is None and remote and (err := missing_release(args.src)):
        print(err, file=sys.stderr)
        return 2
    ref = args.ref or f"v{PLUGIN_VERSION}"
    # steps run with cwd=dest.parent: a relative local --src must be anchored to the caller's cwd
    src = str(Path(args.src).resolve()) if Path(args.src).exists() else args.src
    steps: list[tuple[Path, list[str]]] = [
        (args.dest.parent, ["git", "init", str(args.dest)])
    ]
    steps += bootstrap_commands(answers, PACKS_DIR, args.dest)
    data_file = args.dest.parent / f".{args.dest.name}-answers.json"
    steps.append((args.dest.parent, copier_argv(data_file, args.dest, ref, src)))
    if args.dry_run:
        for cwd, cmd in steps:
            print(cwd, " ".join(cmd))
        return 0
    data_file.write_text(json.dumps(copier_data(answers)))
    try:
        for cwd, cmd in steps:
            subprocess.run(cmd, cwd=cwd, check=True)
    finally:
        data_file.unlink(missing_ok=True)
    wants = answers.get("audience") == "personal" or answers.get("personal_overlay")
    model = (
        json.loads((ROOT / "overlay/personal/config.json").read_text())["review_model"]
        if wants
        else None
    )
    write_overlay(args.dest, model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
