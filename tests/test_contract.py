import importlib.util
import re

import pytest
import yaml
from helpers import ALLOWLIST, PERSONAL_MARKERS, REPO, load_yaml_docs, ownership, render

PACKS_DIR = REPO / "template/packs"
AGENT_DIR = REPO / "template/project/{% if agent_layer %}.claude{% endif %}"
SKILL_CMD = re.compile(r"!`([^`]+)`")


def _skip_if_exists_union() -> set[str]:
    patterns: set[str] = set()
    for doc in load_yaml_docs(REPO / "copier.yml"):
        patterns |= set(doc.get("_skip_if_exists", []))
    for qfile in PACKS_DIR.glob("*/questions.yml"):
        for doc in load_yaml_docs(qfile):
            patterns |= set(doc.get("_skip_if_exists", []))
    return patterns


def test_ownership_invariant():
    """⋃ _skip_if_exists == project ∪ framework (spec §2.4, equality not subset)."""
    own = ownership()
    assert _skip_if_exists_union() == set(own["project"]) | set(own["framework"])


def test_every_pin_is_computed_and_filled():
    pins = load_yaml_docs(REPO / "template/pins.yml")[0]
    for name, q in pins.items():
        assert q.get("when") is False, f"{name} must be when: false"
        assert "<" not in str(q.get("default")), f"{name} still has an unfilled marker"


def test_pins_are_included_as_own_document():
    docs = load_yaml_docs(REPO / "copier.yml")
    includes = [d["__include__"] for d in docs if "__include__" in d]
    assert "template/pins.yml" in includes


def test_no_tasks_in_pack_files():
    """copier merges _tasks last-document-wins; pack tasks would silently drop core tasks (decision 0001)."""
    for qfile in PACKS_DIR.glob("*/questions.yml"):
        assert all("_tasks" not in doc for doc in load_yaml_docs(qfile)), qfile


def test_ruff_pins_agree():
    pins = load_yaml_docs(REPO / "template/pins.yml")[0]
    assert pins["ruff_version"]["default"] == pins["ruff_pre_commit_version"][
        "default"
    ].lstrip("v")


def test_no_exclude_override():
    """If _exclude is ever set it must re-list copier defaults (spec §3.2)."""
    main = load_yaml_docs(REPO / "copier.yml")[0]
    if "_exclude" in main:
        assert {
            "copier.yml",
            "~*",
            "*.py[co]",
            "__pycache__",
            ".git",
            ".DS_Store",
            ".svn",
        } <= set(main["_exclude"])


def _frontmatter(text: str) -> dict:
    return yaml.safe_load(text.split("---", 2)[1])


def test_review_skill_commands_are_allowed():
    """L1 static proxy (spec §6): every `!` preprocessing command is pre-approved."""
    skill = (AGENT_DIR / "skills/isolated-review/SKILL.md").read_text()
    fm = _frontmatter(skill)
    allowed = [a.strip() for a in str(fm["allowed-tools"]).split(",")]
    for cmd in SKILL_CMD.findall(skill.split("---", 2)[2]):
        assert f"Bash({cmd})" in allowed, f"uncovered preprocessing command: {cmd}"
    assert fm["context"] == "fork" and fm["background"] is False
    assert fm["agent"] == "reviewer"
    # not `review`: Claude Code's bundled /review alias always wins over a project skill of that name
    assert fm["name"] == "isolated-review"


def test_reviewer_is_read_only():
    agent = (AGENT_DIR / "agents/reviewer.md").read_text()
    tools = {t.strip() for t in _frontmatter(agent)["tools"].split(",")}
    assert tools == {"Read", "Grep", "Glob"}
    assert "model" not in _frontmatter(agent)


INCLUDE_FRAGMENT = re.compile(
    r"\{%-?\s*include pathjoin\('template', 'packs', p, '([^']+)'\)\s*-?%\}"
)
# every fragment a core template includes per pack (no `ignore missing`), plus the pack's own config
INCLUDED = {
    "make.mk.jinja",
    "precommit.yml.jinja",
    "ci-setup.yml.jinja",
    "constitution-rules.md.jinja",
    "constitution-omissions.md.jinja",
    "doctrine.md.jinja",
    "dependabot.yml.jinja",
    "gitignore.lines",
}
REQUIRED = {"pack.yml", "questions.yml"} | INCLUDED


def test_required_fragments_match_core_includes():
    found = set()
    for f in (REPO / "template/project").rglob("*.jinja"):
        if "__pycache__" not in f.parts:
            found |= set(INCLUDE_FRAGMENT.findall(f.read_text()))
    assert found == INCLUDED


def test_every_pack_has_required_fragments():
    for pack in PACKS_DIR.iterdir():
        assert REQUIRED <= {p.name for p in pack.iterdir()}, pack.name


def test_pack_questions_are_gated():
    for qfile in PACKS_DIR.glob("*/questions.yml"):
        pack = qfile.parent.name
        for doc in load_yaml_docs(qfile):
            for name, q in doc.items():
                if not name.startswith("_"):
                    assert f"'{pack}' in packs" in str(q.get("when", "")), (
                        f"{pack}:{name}"
                    )


def test_python_tool_configs():
    t = REPO / "template/project"
    assert (
        'unused-ignore-comment = "error"'
        in (t / "{% if 'python' in packs %}ty.toml{% endif %}").read_text()
    )
    ruff = (t / "{% if 'python' in packs %}ruff.toml{% endif %}.jinja").read_text()
    for banned in (
        "logging.getLogger",
        "structlog.configure",
        "logfire.configure",
        "os.environ",
        "os.getenv",
    ):
        assert f'"{banned}"' in ruff


def test_template_and_skills_have_no_personal_markers():
    for base in (REPO / "template", REPO / "skills"):
        for f in base.rglob("*"):
            # copier's default _exclude never renders __pycache__ (local test-run bytecode)
            if f.is_file() and "__pycache__" not in f.parts:
                low = f.read_text(errors="ignore").lower()
                for a in ALLOWLIST:
                    low = low.replace(a, "")
                assert not [m for m in PERSONAL_MARKERS if m in low], f


SKILLS_DIR = REPO / "skills"
PLUGIN_SCRIPT = re.compile(r"\$\{CLAUDE_PLUGIN_ROOT\}/(scripts/[\w./-]+)")
PLUGIN_SKILLS = ("new-project", "update-project")


def test_plugin_skills_have_frontmatter():
    for name in PLUGIN_SKILLS:
        fm = _frontmatter((SKILLS_DIR / name / "SKILL.md").read_text())
        assert fm["name"] == name and fm["description"], name


def test_plugin_skill_script_paths_exist():
    found = 0
    for name in PLUGIN_SKILLS:
        for rel in PLUGIN_SCRIPT.findall((SKILLS_DIR / name / "SKILL.md").read_text()):
            assert (REPO / rel).is_file(), f"{name}: {rel}"
            found += 1
    assert found  # presence sibling: the check examined at least one path


def test_plugin_skills_copier_pin_matches_pins_yml():
    pin = f"copier@{load_yaml_docs(REPO / 'template/pins.yml')[0]['copier_version']['default']}"
    update = (SKILLS_DIR / "update-project/SKILL.md").read_text()
    assert pin in update
    readme = (REPO / "README.md").read_text()
    assert pin in readme  # presence sibling for the README
    files = {
        name: (SKILLS_DIR / name / "SKILL.md").read_text() for name in PLUGIN_SKILLS
    }
    for name, text in {**files, "README.md": readme}.items():
        assert set(re.findall(r"copier@[\w.]+", text)) <= {pin}, name


def test_runner_image_pinned_everywhere():
    """A floating runner label moves under you; the image is pinned (pins.yml runner_image) and
    bumped by hand, since Dependabot does not bump `runs-on`."""
    image = load_yaml_docs(REPO / "template/pins.yml")[0]["runner_image"]["default"]
    files = [*(REPO / ".github/workflows").glob("*.yml")]
    files += [f for f in (REPO / "template").rglob("*") if f.is_file()]
    assert len(files) > 2
    for f in files:
        assert "-latest" not in f.read_text(errors="ignore"), f
    labels = []
    for wf in (REPO / ".github/workflows").glob("*.yml"):
        labels += re.findall(r"runs-on:\s*(\S+)", wf.read_text())
    assert labels and set(labels) == {image}  # presence sibling: repo jobs use the pin
    tmpl = (REPO / "template/project/.github/workflows/ci.yml.jinja").read_text()
    assert "runs-on: {{ runner_image }}" in tmpl


def test_new_project_ends_by_pointing_at_a_session_in_the_project():
    """Project skills load from the session's start directory (and parents), not the one it was
    rendered from; without this hint /isolated-review looks missing after /scaffold:new-project."""
    text = (SKILLS_DIR / "new-project/SKILL.md").read_text()
    last = [ln for ln in text.splitlines() if ln.strip()][-1]
    assert "cd <dir> && claude" in last and "/isolated-review" in last


def test_readme_install_covers_reload_and_https_auth():
    readme = (REPO / "README.md").read_text()
    install = readme.split("## Install and update the plugin", 1)[1].split("\n## ", 1)[
        0
    ]
    assert "/plugin install" in install  # presence sibling: the right section
    assert "/reload-plugins" in install
    assert "gh auth setup-git" in install


SKILL_FIRST_COMMIT = (
    "Never commit. Tell the user to make the initial commit now — copier refuses to update a dirty"
    " tree, and before the first commit every file counts as dirty — and hand them a suggested"
    " first commit message."
)
DOC_FIRST_COMMIT = "Updates need a clean, committed tree — commit the initial render before the first update."


def test_new_project_tells_user_to_commit_the_initial_render():
    """copier refuses to update a dirty tree; before the first commit every file is dirty."""
    assert SKILL_FIRST_COMMIT in (SKILLS_DIR / "new-project/SKILL.md").read_text()


@pytest.mark.parametrize("agent_layer", [True, False])
def test_scaffold_doc_updating_needs_committed_tree(tmp_path, agent_layer):
    p = render(tmp_path / "p", audience="client", agent_layer=agent_layer)
    updating = (p / "docs/scaffold.md").read_text().split("## Updating", 1)[1]
    updating = updating.split("\n## ", 1)[0]
    assert (
        "update --trust --defaults" in updating
    )  # presence sibling: the right section
    assert DOC_FIRST_COMMIT in updating


def _remote_prefixes() -> tuple[str, ...]:
    return tuple(
        load_yaml_docs(REPO / "template/pins.yml")[0]["remote_src_prefixes"]["default"]
    )


def test_remote_prefixes_have_one_source():
    """pins.yml owns the remote-prefix list; scaffold.py and scaffold.md.jinja both read it."""
    prefixes = _remote_prefixes()
    assert "gh:" in prefixes  # presence sibling: the pin exists and carries the default
    spec = importlib.util.spec_from_file_location(
        "scaffold", REPO / "scripts/scaffold.py"
    )
    sc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sc)
    assert sc.REMOTE_PREFIXES == prefixes
    scanned = [
        REPO / "scripts/scaffold.py",
        *(p for p in (REPO / "template").rglob("*") if p.is_file()),
    ]
    scanned = [p for p in scanned if p != REPO / "template/pins.yml"]
    assert len(scanned) > 10
    for f in scanned:
        text = f.read_text(errors="ignore")
        assert "'gh:'" not in text and '"gh:"' not in text, f
