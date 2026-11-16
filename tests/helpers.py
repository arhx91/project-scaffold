import importlib.machinery
import importlib.util
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pathspec
import yaml
from copier import run_copy

REPO = Path(__file__).resolve().parents[1]

PERSONAL_MARKERS = [
    "fable",
    "second_brain",
    "~/coding/plans",
    "teaching mode",
    "📌",
    "🧩",
    "ruben",
    "huidekoper",
]
ALLOWLIST = ["key vault"]

BASE_ANSWERS: dict = {
    "project_name": "demo proj",
    "packs": ["python"],
    "audience": "personal",
    "agent_layer": True,
    "claude_commits": "never",
    "python_version": "3.12",
    "observability": "none",
}

DBT_ANSWERS: dict = {
    "packs": ["dbt"],
    "dbt_projects": ["."],
    "orchestration": "self-hosted",
    "engine": "v1",
    "dbt_adapter": "duckdb",
    "dbt_version": "1.12.5",
    "dbt_adapter_version": "1.11.0",
    "dbt_bouncer_version": "4.0.0",
    "sql_formatter": "sqlfluff",
    "sql_formatter_version": "4.3.0",
}
# the billed tier (v0.4.0): a valid set of answers on bigquery, for one dbt project at the root
BILLED_ANSWERS: dict = {
    **DBT_ANSWERS,
    "dbt_adapter": "bigquery",
    "dbt_adapter_version": "1.12.1",
    "dbt_billed_tier": True,
    "dbt_ci_database": "acme-ci",
    "dbt_prod_targets": {".": {"database": "acme-prod", "schema": "analytics"}},
    "bigquery_location": "EU",
    "bigquery_billing": "on-demand",
    "bigquery_maximum_bytes_billed": 10_000_000_000,
}
# the billed tier on fabric (v0.5.0): a valid set of answers, for one dbt project at the root
FABRIC_BILLED_ANSWERS: dict = {
    **DBT_ANSWERS,
    "dbt_adapter": "fabric",
    "dbt_adapter_version": "1.12.0",
    "engine": "v1",
    "dbt_billed_tier": True,
    "dbt_ci_database": "acme_ci_wh",
    "dbt_prod_targets": {".": {"database": "acme_prod_wh", "schema": "analytics"}},
    "fabric_sql_host": "abc-def.datawarehouse.fabric.microsoft.com",
    "fabric_query_timeout": 1200,
}
# dbt platform orchestration (v0.4.2): a valid set of answers for one dbt project at the root, sync in a workflow
PLATFORM_ANSWERS: dict = {
    **DBT_ANSWERS,
    "dbt_adapter": "bigquery",
    "dbt_adapter_version": "1.12.1",
    "orchestration": "platform",
    "dbt_platform_plan": "starter",
    "dbt_platform_host": "ab123.us1.dbt.com",
    "dbt_jobs_sync": "workflow",
}
DBT_TOKENS = [
    r"dbt_gates",
    r"dbt-bouncer",
    r"sqlfluff",
    r"sqlfmt",
    r"dbt_project",
    r"dbt_packages",
]


class _Loader(yaml.SafeLoader):
    """Treat copier's `!include` as an opaque marker so plain YAML parsing works."""


_Loader.add_constructor(
    "!include", lambda loader, node: {"__include__": loader.construct_scalar(node)}
)


def load_yaml_docs(path: Path) -> list[dict]:
    return [d for d in yaml.load_all(path.read_text(), Loader=_Loader) if d]


MANAGED = [
    "Makefile",
    ".gitignore",
    ".pre-commit-config.yaml",
    ".github/dependabot.yml",
    ".github/PULL_REQUEST_TEMPLATE.md",
    "CLAUDE.md",
    ".claude/settings.json",
]
# the version seen in the field (mirrors-prettier v3.1.0)
PRETTIER = ["npx", "--yes", "prettier@3.1.0", "--check"]
# the managed files prettier formats by default: it has no parser for a Makefile or a .gitignore
MANAGED_PRETTIER = [f for f in MANAGED if f not in ("Makefile", ".gitignore")]


def load_module(path: Path, name: str) -> ModuleType:
    """Import a file by path without leaving a __pycache__ behind: a rendered project must hold only
    what copier and its tasks write (the .pyc would also carry this machine's paths). The explicit loader
    also imports a template source whose name ends in `{% endif %}` rather than `.py`."""
    spec = importlib.util.spec_from_file_location(
        name, path, loader=importlib.machinery.SourceFileLoader(name, str(path))
    )
    mod = importlib.util.module_from_spec(spec)
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    # @dataclass looks its module up in sys.modules while the class body runs; register it for that window
    previous = sys.modules.get(name)
    sys.modules[name] = mod
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = before
        if previous is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = previous
    return mod


def sync_blocks(root: Path) -> list[str]:
    """What copier's first task does in a real destination: write the managed blocks."""
    return load_module(
        root / "scripts/scaffold/sync_blocks.py", "rendered_sync_blocks"
    ).sync(root)


def render(dst: Path, sync: bool = False, **answers) -> Path:
    data = {**BASE_ANSWERS, **answers}
    run_copy(
        str(REPO),
        str(dst),
        data=data,
        vcs_ref="HEAD",
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    if sync:
        sync_blocks(dst)
    return dst


def remote_src_prefixes() -> tuple[str, ...]:
    """pins.yml's remote_src_prefixes: the one list scaffold.py and docs/scaffold/about.md.jinja share."""
    pins = yaml.safe_load((REPO / "template/pins.yml").read_text())
    return tuple(pins["remote_src_prefixes"]["default"])


def ownership(decisions_dir: str | None = "docs/decisions") -> dict[str, list[str]]:
    """The five file classes; `None` returns the raw patterns (still templated where the template is)."""
    raw = yaml.safe_load((REPO / "template/ownership.yml").read_text())
    if decisions_dir is None:
        return raw
    return {
        k: [
            p.replace(
                "{{ decisions_dir | default('docs/decisions', true) }}", decisions_dir
            )
            for p in v
        ]
        for k, v in raw.items()
    }


def spec_for(patterns: list[str]) -> pathspec.PathSpec:
    """ownership.yml lists root-relative paths: anchor each one, or a slash-less `Makefile` or `CLAUDE.md`
    would also match a file of that name deeper down (gitignore semantics float it)."""
    return pathspec.PathSpec.from_lines(
        "gitignore", [p if p.startswith("/") else f"/{p}" for p in patterns]
    )


def rendered_files(root: Path) -> list[str]:
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    )


def previous_tag() -> str:
    """The latest release tag reachable from HEAD (the checkout must have tags: CI uses fetch-depth 0)."""
    return subprocess.run(
        ["git", "describe", "--tags", "--abbrev=0", "--match", "v[0-9]*", "HEAD"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in v.lstrip("v").split("."))


GATES = ("lint", "typecheck", "test", "audit")
REAL_GATE = re.compile(
    r"^SCAFFOLD_(?P<var>[A-Z]+)_TARGETS \+= scaffold-(?P<pack>[a-z0-9]+)-(?P<gate>[a-z]+)\s*$",
    re.MULTILINE,
)
HAND_NA = re.compile(
    r"^(scaffold-[\w-]+-na)\s*:|_TARGETS \+= (scaffold-[\w-]+-na)\b", re.MULTILINE
)


def gate_contract_errors(pack_dir: Path) -> list[str]:
    """Spec §2.1a: each gate has a real target or a gates_na entry, never both; -na targets are never hand-written."""
    name = pack_dir.name
    na = (yaml.safe_load((pack_dir / "pack.yml").read_text()) or {}).get(
        "gates_na"
    ) or {}
    mk = (pack_dir / "make.mk.jinja").read_text()
    real = {
        m["gate"]
        for m in REAL_GATE.finditer(mk)
        if m["pack"] == name and m["var"] == m["gate"].upper()
    }
    errors = [
        f"{name}: hand-written -na target {a or b} (list the gate under gates_na in pack.yml)"
        for a, b in HAND_NA.findall(mk)
    ]
    errors += [
        f"{name}: gates_na has an unknown gate {g!r}" for g in na if g not in GATES
    ]
    for g in GATES:
        if g in real and g in na:
            errors.append(f"{name}: gate {g} has a real target and a gates_na entry")
        elif g not in real and g not in na:
            errors.append(
                f"{name}: gate {g} has neither a real target nor a gates_na entry"
            )
        elif g in na and not (
            isinstance(na[g], dict) and na[g].get("reason") and na[g].get("trigger")
        ):
            errors.append(f"{name}: gates_na.{g} needs a reason and a trigger")
    return errors


def pack_questions(pack: str) -> list[str]:
    """The questions a pack adds: the keys of its questions.yml, without copier's `_` settings."""
    docs = load_yaml_docs(REPO / "template/packs" / pack / "questions.yml")
    return [k for d in docs for k in d if not k.startswith("_")]


def pack_question_specs(pack: str) -> dict[str, dict]:
    """The questions a pack adds, with their specs (`when`, `default`, ...), keyed by name."""
    docs = load_yaml_docs(REPO / "template/packs" / pack / "questions.yml")
    return {k: v for d in docs for k, v in d.items() if not k.startswith("_")}
