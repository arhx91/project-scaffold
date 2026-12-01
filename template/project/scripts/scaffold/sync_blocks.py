# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6"]
# ///
"""Insert or refresh the scaffold's managed blocks (spec §1.2-§1.3). Idempotent: a rerun is byte-identical.

Only the text between `>>> scaffold:<part>` markers belongs to the scaffold; everything else in a managed
file is the team's and is never reordered. Block sources live in scripts/scaffold/blocks/, one per managed
file, named `<name>.blocks`: the suffix goes last, so prettier, check-yaml and editors treat a source as text and
never parse it as YAML or markdown. A source holds `@@ <part> @@` sections; the optional `@@ preamble @@` is written
once, when the file is created. A source that was not rendered (agent layer off) is skipped, so no file is created
for it. `.claude/settings.json` has no comments, so it gets a structured merge from settings.lines instead
(spec §1.3b). A refusal is atomic: every target's new content is computed and validated before any file is written.

`sync_blocks.py hook-types` syncs nothing: it prints the git hook types `make scaffold-hooks` installs."""

import json
import re
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path

import yaml

BLOCKS = Path("scripts/scaffold/blocks")
SUFFIX = ".blocks"  # a source is BLOCKS / (Target.source + SUFFIX)
PREAMBLE = "preamble"
SECTION = re.compile(r"^@@ (?P<part>[a-z0-9-]+) @@[ \t]*$", re.MULTILINE)
LEGACY = ("# >>> scaffold >>>", "# <<< scaffold <<<")  # the v0.1.x .gitignore markers


@dataclass(frozen=True)
class _Style:
    """How one comment syntax spells a block's markers. The per-style seam: a new style is a new entry in _STYLES."""

    begin: str  # str.format template with {indent} and {part}
    end: str
    pattern: re.Pattern[str]  # matches either marker; groups: indent, dir (>>> or <<<), part
    pad: bool = False  # a blank line inside each marker: prettier separates an html comment from a heading or list


_HASH = _Style(
    "{indent}# >>> scaffold:{part} >>>",
    "{indent}# <<< scaffold:{part} <<<",
    re.compile(r"^(?P<indent>[ \t]*)# (?P<dir>>>>|<<<) scaffold:(?P<part>[a-z0-9-]+) (?P=dir)[ \t]*$"),
)
_STYLES: dict[str, _Style] = {
    "hash": _HASH,
    "yaml": _HASH,  # YAML comments are hash comments; what differs is where a block goes (_insert_yaml)
    "html": _Style(
        "<!-- >>> scaffold:{part} >>> -->",
        "<!-- <<< scaffold:{part} <<< -->",
        re.compile(r"^(?P<indent>)<!-- (?P<dir>>>>|<<<) scaffold:(?P<part>[a-z0-9-]+) (?P=dir) -->[ \t]*$"),
        pad=True,
    ),
}


@dataclass(frozen=True)
class Target:
    path: str
    source: str
    style: str  # hash | html | yaml
    key: str = ""  # yaml only: the top-level list the blocks live in


TARGETS: tuple[Target, ...] = (
    Target("Makefile", "Makefile", "hash"),
    Target(".gitignore", "gitignore", "hash"),
    Target(".pre-commit-config.yaml", "pre-commit.yaml", "yaml", "repos"),
    Target(".github/dependabot.yml", "dependabot.yml", "yaml", "updates"),
    Target(".github/PULL_REQUEST_TEMPLATE.md", "PULL_REQUEST_TEMPLATE.md", "html"),
    Target("CLAUDE.md", "CLAUDE.md", "html"),
)
LEGACY_TARGET = ".gitignore"  # the only file v0.1.x wrote LEGACY markers into (spec §5.1)
SETTINGS = Path(".claude/settings.json")
SETTINGS_LINES = Path("scripts/scaffold/settings.lines")
SETTINGS_RETIRED = Path("scripts/scaffold/settings.retired.lines")
# copier's _tasks entry passes this flag; a person's own run never does, so it is never deferred
COPIER_TASK = "--copier-task"
# under the git dir, written by the v0.2.0 migration's before-stage and removed by its after-stage (which syncs)
MIGRATING = "scaffold/migrating"


def _fail(msg: str) -> SystemExit:
    return SystemExit(f"sync_blocks: {msg}")


def _style(style: str) -> _Style:
    if style not in _STYLES:
        raise _fail(f"unknown marker style {style!r}")
    return _STYLES[style]


def markers(style: str, part: str, indent: str = "") -> tuple[str, str]:
    s = _style(style)
    return s.begin.format(indent=indent, part=part), s.end.format(indent=indent, part=part)


def parse_source(text: str, name: str) -> dict[str, str]:
    """`@@ <part> @@` sections in file order -> body without surrounding blank lines."""
    found = list(SECTION.finditer(text))
    if not found or text[: found[0].start()].strip():
        raise _fail(f"{name}: must start with an '@@ <part> @@' line")
    parts: dict[str, str] = {}
    for i, m in enumerate(found):
        if m["part"] in parts:
            raise _fail(f"{name}: part {m['part']!r} appears twice")
        end = found[i + 1].start() if i + 1 < len(found) else len(text)
        parts[m["part"]] = text[m.end() : end].strip("\n")
    return parts


def blocks_in(text: str, style: str, path: str) -> dict[str, tuple[int, int, str]]:
    """part -> (begin line, end line, indent). Refuses malformed or duplicated markers."""
    pattern = _style(style).pattern
    out: dict[str, tuple[int, int, str]] = {}
    open_: tuple[str, int, str] | None = None
    for n, line in enumerate(text.splitlines()):
        m = pattern.match(line)
        if not m:
            continue
        part, begin = m["part"], m["dir"] == ">>>"
        if begin and open_ is None and part not in out:
            open_ = (part, n, m["indent"])
        elif not begin and open_ is not None and open_[0] == part:
            out[part] = (open_[1], n, open_[2])
            open_ = None
        else:
            raise _fail(f"{path}: malformed or duplicated scaffold:{part} markers at line {n + 1}; fix them and re-run")
    if open_ is not None:
        raise _fail(f"{path}: the scaffold:{open_[0]} block is never closed; fix it and re-run")
    return out


def block_bodies(text: str, style: str, path: str) -> dict[str, str]:
    """part -> dedented body: what an update must keep equal to a fresh adopt (spec §5.1)."""
    lines = text.splitlines()
    return {p: textwrap.dedent("\n".join(lines[b + 1 : e])) for p, (b, e, _) in blocks_in(text, style, path).items()}


def _rewrite_legacy(text: str, path: str) -> str:
    lines = text.split("\n")
    begins = [i for i, ln in enumerate(lines) if ln.rstrip() == LEGACY[0]]
    ends = [i for i, ln in enumerate(lines) if ln.rstrip() == LEGACY[1]]
    if not begins and not ends:
        return text
    if len(begins) != 1 or len(ends) != 1 or ends[0] < begins[0]:
        raise _fail(f"{path}: malformed v0.1.x scaffold block; fix the markers and re-run")
    lines[begins[0]], lines[ends[0]] = markers("hash", "core")
    return "\n".join(lines)


def _indented(body: str, indent: str) -> list[str]:
    return [indent + ln if ln.strip() else "" for ln in textwrap.dedent(body).splitlines()]


def _body(style: str, body: str, indent: str) -> list[str]:
    """The lines between a block's markers: the one place both writers (_append, the refresh in apply) get them."""
    lines = _indented(body, indent)
    return ["", *lines, ""] if _style(style).pad else lines


def _append(lines: list[str], style: str, missing: list[str], parts: dict[str, str]) -> list[str]:
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    for part in missing:
        begin, end = markers(style, part)
        lines = [*lines, *([""] if lines else []), begin, *_body(style, parts[part], ""), end]
    return lines


def _insert_yaml(lines: list[str], target: Target, missing: list[str], parts: dict[str, str], found: dict) -> list[str]:
    key = re.compile(rf"^{re.escape(target.key)}:[ \t]*(#.*)?$")
    k = next((i for i, ln in enumerate(lines) if key.match(ln)), None)
    if k is None:
        raise _fail(
            f"{target.path}: no block-style top-level '{target.key}:' line (flow style such as"
            f" '{target.key}: []' is not supported); add one and re-run"
        )
    indent = "  "
    for ln in lines[k + 1 :]:
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        item = re.match(r"^([ \t]*)- ", ln)
        indent = item[1] if item else "  "
        break
    at = max((end for _, end, _ in found.values()), default=k) + 1
    new: list[str] = []
    for part in missing:
        begin, end = markers("yaml", part, indent)
        new += [begin, *_body("yaml", parts[part], indent), end]
    return [*lines[:at], *new, *lines[at:]]


def _entry_chunks(body: str) -> list[str]:
    chunks: list[list[str]] = []
    for ln in textwrap.dedent(body).splitlines():
        if ln.startswith("- ") or not chunks:
            chunks.append([ln])
        else:
            chunks[-1].append(ln)
    return ["\n".join(c) for c in chunks]


def _keys(entry: dict) -> set[tuple]:
    # spec §1.3a: (package-ecosystem, directory, target-branch); verified against GitHub's docs in decision 0002 P7
    dirs = entry.get("directories") or [entry.get("directory", "/")]
    return {(entry.get("package-ecosystem"), str(d).rstrip("/") or "/", entry.get("target-branch")) for d in dirs}


def _dedupe(text: str, found: dict, parts: dict[str, str], target: Target, warnings: list[str]) -> dict[str, str]:
    lines = text.splitlines()
    inside = {i for b, e, _ in found.values() for i in range(b, e + 1)}
    try:
        team_doc = yaml.safe_load("\n".join(ln for i, ln in enumerate(lines) if i not in inside)) or {}
    except yaml.YAMLError as e:
        raise _fail(f"{target.path}: not valid YAML before the update ({e}); fix it and re-run") from e
    entries = team_doc.get(target.key) or [] if isinstance(team_doc, dict) else []
    team = set().union(*(_keys(e) for e in entries if isinstance(e, dict)))
    out: dict[str, str] = {}
    for part, body in parts.items():
        kept = []
        for chunk in _entry_chunks(body):
            try:
                loaded = yaml.safe_load(chunk)
            except yaml.YAMLError as e:
                raise _fail(f"{target.path}: scaffold:{part} source is not valid YAML ({e}); nothing written") from e
            entry = loaded[0] if isinstance(loaded, list) and loaded else None
            if isinstance(entry, dict) and _keys(entry) & team:
                warnings.append(
                    f"{target.path}: skipped a scaffold:{part} entry for {entry.get('package-ecosystem')} in"
                    f" {entry.get('directories') or entry.get('directory', '/')}: the file already has one"
                    " (one per ecosystem, directory and target branch)"
                )
            else:
                kept.append(chunk)
        if kept or part in found:  # a new part whose entries are all duplicates inserts no empty block
            out[part] = "\n".join(kept)
    return out


def apply(text: str, target: Target, parts: dict[str, str]) -> tuple[str, list[str]]:
    """The file's new text and any warnings; `parts` excludes the preamble."""
    warnings: list[str] = []
    if target.path == LEGACY_TARGET:
        text = _rewrite_legacy(text, target.path)
    found = blocks_in(text, target.style, target.path)
    if target.style == "yaml" and target.key == "updates":
        parts = _dedupe(text, found, parts, target, warnings)
    lines = text.splitlines()
    missing = [p for p in parts if p not in found]
    if missing:  # inserted after every existing block, so the line numbers in `found` stay valid
        if target.style == "yaml":
            lines = _insert_yaml(lines, target, missing, parts, found)
        else:
            lines = _append(lines, target.style, missing, parts)
    for part, (begin, end, indent) in sorted(found.items(), key=lambda kv: -kv[1][0]):
        if part in parts:
            lines[begin + 1 : end] = _body(target.style, parts[part], indent)
    new = "\n".join(lines) + "\n" if lines else ""
    if target.style == "yaml":
        try:
            yaml.safe_load(new)
        except yaml.YAMLError as e:
            raise _fail(f"{target.path}: the result would not be valid YAML ({e}); nothing written") from e
    return new, warnings


def _parse_entries(text: str, where: object) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for ln in text.splitlines():
        if not ln.strip():
            continue
        key, _, entry = ln.strip().partition(" ")
        if not key.startswith("permissions.") or not entry:
            raise _fail(f"{where}: expected 'permissions.<list> <entry>', got {ln!r}")
        out.append((key.split(".", 1)[1], entry))
    return out


def _setting_entries(path: Path) -> list[tuple[str, str]]:
    return _parse_entries(path.read_text(), path) if path.is_file() else []


def _previous_entries(root: Path) -> list[tuple[str, str]]:
    """The entries the previous render wrote: its settings.lines in git HEAD. Update and adopt need a clean,
    committed tree, so HEAD holds the previous render. No git, no commit or no such file in HEAD gives none."""
    try:
        r = subprocess.run(
            ["git", "show", f"HEAD:./{SETTINGS_LINES.as_posix()}"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:  # git is not installed
        return []
    return _parse_entries(r.stdout, f"HEAD:{SETTINGS_LINES}") if r.returncode == 0 else []


def _json(value: object, depth: int = 0, used: int = 0, tail: int = 0) -> str:
    """JSON laid out the way prettier lays it out, so a team's prettier hook never rewrites what sync wrote: an object
    always expands; an array of scalars stays on one line when that line fits 80 columns. `used` counts the columns
    before the value on its line, `tail` those after it (a comma)."""
    pad = "  " * (depth + 1)
    if isinstance(value, dict) and value:
        rows = [(f"{pad}{json.dumps(k)}: ", v) for k, v in value.items()]
        lines = [head + _json(v, depth + 1, len(head), i < len(rows) - 1) for i, (head, v) in enumerate(rows)]
        return "{\n" + ",\n".join(lines) + "\n" + "  " * depth + "}"
    if isinstance(value, list) and value:
        flat = json.dumps(value)
        if not any(isinstance(v, dict | list) and v for v in value) and used + len(flat) + tail <= 80:
            return flat
        lines = [pad + _json(v, depth + 1, len(pad), i < len(value) - 1) for i, v in enumerate(value)]
        return "[\n" + ",\n".join(lines) + "\n" + "  " * depth + "]"
    return json.dumps(value)


def settings_text(root: Path, warnings: list[str] | None = None) -> str | None:
    """The new `.claude/settings.json` text, or None when it must not be written (spec §1.3b).

    Structured merge: drop retired entries, add current ones, touch nothing else. Computes only; `sync` writes.
    Retired are the entries the scaffold wrote and no longer writes: those of settings.retired.lines (projects
    older than v0.7.1) and those of the previous render's settings.lines (git HEAD), minus the current ones. An
    entry the scaffold never wrote is the team's, so it stays under its own key. Each removal is reported in
    `warnings`."""
    if not (root / SETTINGS_LINES).is_file() and not (root / SETTINGS_RETIRED).is_file():
        return None  # agent layer off: the scaffold never reads or writes the team's settings.json (plan R19)
    target = root / SETTINGS
    current = _setting_entries(root / SETTINGS_LINES)
    retired = [
        e
        for e in dict.fromkeys(_setting_entries(root / SETTINGS_RETIRED) + _previous_entries(root))
        if e not in current
    ]
    if not current and not target.exists():
        return None  # nothing to add and nothing to clean: never create an empty settings.json
    old = target.read_text() if target.exists() else None
    try:
        data = json.loads(old) if old else {}
    except json.JSONDecodeError as e:
        raise _fail(f"{SETTINGS}: not valid JSON ({e}); fix it and re-run") from e
    team_perms = data.get("permissions", {}) if isinstance(data, dict) else None
    if not isinstance(team_perms, dict) or any(
        not isinstance(team_perms.get(lst, []), list) for lst, _ in retired + current
    ):
        raise _fail(f"{SETTINGS}: expected an object with list-valued permissions; fix it and re-run")
    team_empty = data.get("permissions") == {}  # a team's explicit "permissions": {} is theirs; keep it
    perms = data.setdefault("permissions", {})
    for lst, entry in retired:
        if entry in perms.get(lst, []):
            perms[lst].remove(entry)
            if warnings is not None:
                warnings.append(
                    f"{SETTINGS}: removed permissions.{lst} {entry}, which an earlier scaffold version wrote;"
                    " if your team wants it, add it back after you commit this change"
                )
    for lst, entry in current:
        if entry not in perms.setdefault(lst, []):
            perms[lst].append(entry)
    for lst in {lst for lst, _ in retired + current}:
        if perms.get(lst) == []:
            del perms[lst]
    if not perms and not team_empty:  # only drop the key when this sync emptied (or added) it
        del data["permissions"]
    if old is not None and json.loads(old) == data:
        return None
    return _json(data) + "\n"


def _read(path: Path) -> tuple[str | None, bool]:
    """The file's text with LF line ends, and whether it used CRLF: a team's CRLF file stays CRLF (plan R18)."""
    if not path.exists():
        return None, False
    raw = path.read_bytes().decode()
    return raw.replace("\r\n", "\n"), "\r\n" in raw


def _write(path: Path, text: str, crlf: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((text.replace("\n", "\r\n") if crlf else text).encode())


def sync(root: Path) -> list[str]:
    """Compute and validate every target first, then write: a refusal anywhere leaves every file untouched."""
    warnings: list[str] = []
    writes: list[tuple[Path, str, bool]] = []
    for target in TARGETS:
        source = root / BLOCKS / (target.source + SUFFIX)
        if not source.is_file():
            continue
        parts = parse_source(source.read_text(), str(BLOCKS / (target.source + SUFFIX)))
        preamble = parts.pop(PREAMBLE, None)
        path = root / target.path
        old, crlf = _read(path)
        base = old if old is not None else (preamble + "\n" if preamble else "")
        new, warns = apply(base, target, parts)
        warnings += warns
        if new != old:
            writes.append((path, new, crlf))
    settings = settings_text(root, warnings)
    if settings is not None:
        writes.append((root / SETTINGS, settings, _read(root / SETTINGS)[1]))
    for path, text, crlf in writes:
        _write(path, text, crlf)
    return warnings


def _migrating(root: Path) -> bool:
    """The v0.2.0 migration is mid-run: its marker exists AND the tree still has the v0.1.x .gitignore block. A
    marker a crashed run left behind is inert on a v0.2.x tree, so it can never defer a later update's sync."""
    gitignore = root / ".gitignore"
    if not gitignore.is_file() or LEGACY[0] not in (ln.rstrip() for ln in gitignore.read_text().splitlines()):
        return False
    r = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"], cwd=root, capture_output=True, text=True, check=False
    )
    return r.returncode == 0 and (Path(r.stdout.strip()) / MIGRATING).is_file()


PRECOMMIT_CONFIG = Path(".pre-commit-config.yaml")
HOOK_TYPES_COMMAND = "hook-types"
# the git hook types pre-commit installs; a stage outside this set (`manual`) installs nothing
HOOK_TYPES = (
    "pre-commit",
    "pre-merge-commit",
    "pre-push",
    "prepare-commit-msg",
    "commit-msg",
    "post-checkout",
    "post-commit",
    "post-merge",
    "post-rewrite",
    "pre-rebase",
)
LEGACY_STAGES = {"commit": "pre-commit", "merge-commit": "pre-merge-commit", "push": "pre-push"}


def _stages(value: object, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
        raise _fail(f"{PRECOMMIT_CONFIG}: {where} must be a list of stage names")
    return value


def hook_types(config: dict) -> list[str]:
    """Every git hook type that a hook's `stages` or `default_stages` names, plus `pre-commit`, sorted.

    The plain `pre-commit install` installs only the team's `default_install_hook_types`; the scaffold's own hooks
    run on `pre-commit`, so that type is always included. A hook a remote repository's manifest gives a stage is
    not seen here: only the config's own text is read."""
    if not isinstance(config, dict):
        raise _fail(f"{PRECOMMIT_CONFIG}: expected a mapping at the top level")
    stages = list(_stages(config.get("default_stages"), "default_stages"))  # a copy: the config stays as read
    repos = config.get("repos") or []
    if not isinstance(repos, list):
        raise _fail(f"{PRECOMMIT_CONFIG}: repos must be a list")
    for repo in repos:
        hooks = repo.get("hooks") if isinstance(repo, dict) else None
        if not isinstance(hooks, list) or not all(isinstance(h, dict) for h in hooks):
            raise _fail(f"{PRECOMMIT_CONFIG}: every repo needs a list of hooks")
        for hook in hooks:
            stages += _stages(hook.get("stages"), f"the stages of hook {hook.get('id')!r}")
    named = {LEGACY_STAGES.get(s, s) for s in stages}
    return sorted((named & set(HOOK_TYPES)) | {"pre-commit"})


def _print_hook_types(root: Path) -> int:
    f = root / PRECOMMIT_CONFIG
    if not f.is_file():
        raise _fail(f"{PRECOMMIT_CONFIG}: not found; run make scaffold-hooks at the repository root")
    try:
        config = yaml.safe_load(f.read_text())
    except yaml.YAMLError as e:
        raise _fail(f"{PRECOMMIT_CONFIG}: not valid YAML ({e}); fix it and re-run") from e
    for hook_type in hook_types(config):
        print(hook_type)
    return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path.cwd()
    # make scaffold-hooks: print the hook types to install and nothing else; it never syncs
    if args[:1] == [HOOK_TYPES_COMMAND]:
        return _print_hook_types(root)
    # copier runs _tasks between the v0.2.0 migration's stages, on the v0.1.x tree: syncing there only warns,
    # and the after-stage throws that work away and syncs itself
    if COPIER_TASK in args and _migrating(root):
        print("sync_blocks: deferred to the v0.2.0 migration")
        return 0
    for warning in sync(root):
        print(f"sync_blocks: {warning}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
