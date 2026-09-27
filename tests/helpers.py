from pathlib import Path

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


class _Loader(yaml.SafeLoader):
    """Treat copier's `!include` as an opaque marker so plain YAML parsing works."""


_Loader.add_constructor(
    "!include", lambda loader, node: {"__include__": loader.construct_scalar(node)}
)


def load_yaml_docs(path: Path) -> list[dict]:
    return [d for d in yaml.load_all(path.read_text(), Loader=_Loader) if d]


def render(dst: Path, **answers) -> Path:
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
    return dst


def remote_src_prefixes() -> tuple[str, ...]:
    """pins.yml's remote_src_prefixes: the one list scaffold.py and docs/scaffold.md.jinja share."""
    pins = yaml.safe_load((REPO / "template/pins.yml").read_text())
    return tuple(pins["remote_src_prefixes"]["default"])


def ownership() -> dict[str, list[str]]:
    return yaml.safe_load((REPO / "template/ownership.yml").read_text())


def spec_for(patterns: list[str]) -> pathspec.PathSpec:
    return pathspec.PathSpec.from_lines("gitignore", patterns)


def rendered_files(root: Path) -> list[str]:
    return sorted(
        str(p.relative_to(root))
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    )
