import fnmatch
import json
import re
import shutil
import subprocess
import textwrap
import tomllib
from pathlib import Path, PureWindowsPath

import jinja2
import pytest
import yaml
from copier._main import Worker
from helpers import (
    ALLOWLIST,
    BASE_ANSWERS,
    BILLED_ANSWERS,
    DBT_ANSWERS,
    FABRIC_BILLED_ANSWERS,
    PERSONAL_MARKERS,
    PLATFORM_ANSWERS,
    REPO,
    gate_contract_errors,
    load_module,
    load_yaml_docs,
    ownership,
    pack_questions,
    previous_tag,
    remote_src_prefixes,
    render,
    rendered_files,
    spec_for,
    version_tuple,
)

PACKS_DIR = REPO / "template/packs"
AGENT_DIR = REPO / "template/project/{% if agent_layer %}.claude{% endif %}"
SKILL_CMD = re.compile(r"!`([^`]+)`")
# framework pattern -> the packs whose pack.yml lists it; a pattern no pack lists is the core's
PACK_FRAMEWORK: dict[str, set[str]] = {}
for _pack_yml in PACKS_DIR.glob("*/pack.yml"):
    for _pat in yaml.safe_load(_pack_yml.read_text())["framework_owned"]:
        PACK_FRAMEWORK.setdefault(_pat, set()).add(_pack_yml.parent.name)
# framework patterns that scaffold.py writes only for the billed tier of the dbt pack (v0.4.0)
BILLED_FRAMEWORK = {
    "docs/decisions/*-scaffold-warehouse-egress.md",
    "docs/decisions/*-scaffold-fabric-ci-risk.md",
}
# of these, the patterns that scaffold.py writes only for the billed tier on fabric (v0.5.0)
FABRIC_FRAMEWORK = {"docs/decisions/*-scaffold-fabric-ci-risk.md"}
# the platform's egress record (v0.4.2)
PLATFORM_FRAMEWORK = {"docs/decisions/*-scaffold-platform-egress.md"}


def _skip_if_exists_union() -> set[str]:
    patterns: set[str] = set()
    for doc in load_yaml_docs(REPO / "copier.yml"):
        patterns |= set(doc.get("_skip_if_exists", []))
    for qfile in PACKS_DIR.glob("*/questions.yml"):
        for doc in load_yaml_docs(qfile):
            patterns |= set(doc.get("_skip_if_exists", []))
    return patterns


def test_ownership_invariant():
    """Nit (whole-spec review): ⋃ _skip_if_exists == seed, equality not subset."""
    own = ownership(decisions_dir=None)
    assert list(own) == ["owned", "managed", "seed", "framework", "local"]
    assert "README.md" in own["seed"]  # presence sibling
    assert _skip_if_exists_union() == set(own["seed"])


@pytest.mark.parametrize("answers", [{}, DBT_ANSWERS], ids=["python", "dbt"])
def test_slim_paths_seed_renders_comments_only(tmp_path, answers):
    """Slim paths: the seed lists no pattern, so a fresh project keeps the full rules everywhere. The text is the
    same for every pack (the pack examples live in docs/scaffold/testing.md)."""
    p = render(tmp_path / "p", **answers)
    lines = (p / "docs/scaffold/slim-paths.lines").read_text().splitlines()
    assert lines and all(not ln.strip() or ln.startswith("#") for ln in lines)
    assert any("**/*.md" in ln for ln in lines)  # the header shows the any-depth form


@pytest.mark.parametrize("answers", [{}, DBT_ANSWERS], ids=["python", "dbt"])
def test_mutate_runner_seed_renders_comments_only(tmp_path, answers):
    """The mutation runner seed holds no runner line, so the pack lines decide until the team adds one."""
    p = render(tmp_path / "p", **answers)
    lines = (p / "docs/scaffold/mutate-runner.lines").read_text().splitlines()
    assert lines and all(ln.startswith("#") for ln in lines)
    assert any(
        "{ids}" in ln and "{file}" in ln for ln in lines
    )  # the header names both tokens


def test_the_runner_file_holds_every_pack_fragment(tmp_path):
    """The owned runner file assembles the fragment of every selected pack, in a render with two packs: every line
    of each fragment, its comments and its runner line, reaches the file."""
    p = render(tmp_path / "p", **{**DBT_ANSWERS, "packs": ["python", "dbt"]})
    owned = (p / "scripts/scaffold/mutate-runner.lines").read_text().splitlines()
    checked = 0
    for pack in ("python", "dbt"):
        for line in (PACKS_DIR / pack / "mutate-runner.lines").read_text().splitlines():
            assert line in owned, (pack, line)
            checked += 1
    assert checked >= 4  # the comments and the runner line of each of the two packs


def test_scaffold_mk_has_the_mutate_targets(tmp_path):
    mk = (render(tmp_path / "p", base_branch="main") / "scaffold.mk").read_text()
    for line in (
        (
            "scaffold-mutate: ## Run the breaks SCAFFOLD_MUTATE names in .review/mutations.md and write their"
            " evidence blocks"
        ),
        (
            '\tuv run --script scripts/scaffold/mutate.py run --names "$(SCAFFOLD_MUTATE)"'
            ' --full "$(SCAFFOLD_MUTATE_FULL)" --timeout "$(SCAFFOLD_MUTATE_TIMEOUT)" --base-branch main'
        ),
        (
            "scaffold-mutate-restore: ## Put back a break that is still applied (SCAFFOLD_MUTATE_DROP=1 only"
            " clears the lock)"
        ),
        '\tuv run --script scripts/scaffold/mutate.py restore --drop "$(SCAFFOLD_MUTATE_DROP)"',
    ):
        assert line in mk.splitlines(), line
    phony = next(ln for ln in mk.splitlines() if ln.startswith(".PHONY: scaffold-help"))
    assert {"scaffold-mutate", "scaffold-mutate-restore"} <= set(phony.split())


def test_skip_if_exists_rendered_without_answers_stays_narrow(tmp_path):
    """Critical (Task 15 e2e): copier 9.18.2 (unchanged in 9.19.1) caches Worker.match_skip on its first call, which in an update can
    come before the answers load (files_removed, _main.py:1455). A templated pattern then renders with no
    answers, and `{{ decisions_dir }}/**` became `/**`: `git apply` excluded every edited file, exit 0.

    The answer-less matcher must agree with the default-answers matcher on every path of a fresh default render
    and on synthetic paths, so a partial collapse (`{{ pkg }}/tests/**` -> `/tests/**`) fails too. Both are
    copier's own Worker, so the Jinja env, Undefined and path matcher are the real ones. The template is copied
    without .git, so copier reads it in place instead of cloning."""
    src = tmp_path / "src"
    shutil.copytree(REPO / "template", src / "template")
    shutil.copy2(REPO / "copier.yml", src / "copier.yml")
    fresh = tmp_path / "fresh"
    with Worker(
        src_path=str(src),
        dst_path=fresh,
        data=BASE_ANSWERS,
        defaults=True,
        skip_tasks=True,
        unsafe=True,
        quiet=True,
    ) as answered:
        answered.run_copy()
        assert answered.answers.combined["decisions_dir"] == "docs/decisions"
        # built afresh, after the answers loaded (not the cached property)
        with_answers = answered._path_matcher(
            map(answered._render_string, answered.all_skip_if_exists)
        )
    rendered_paths = rendered_files(fresh)
    # presence sibling: a seed and an owned file of the fresh render
    assert {"README.md", "docs/scaffold/constitution.md"} <= set(rendered_paths)
    paths = [
        *rendered_paths,
        "Makefile",  # written by the sync task, not rendered
        "tests/test_x.py",
        "src/pkg/x.py",
        "scripts/x.py",
        "docs/scaffold/constitution.md",
        "docs/decisions/0001-x.md",
        "x/docs/decisions/y.md",
    ]
    with Worker(
        src_path=str(src), dst_path=tmp_path / "dst", defaults=True, quiet=True
    ) as bare:
        assert (
            not bare.answers.user and not bare.answers.last
        )  # the early, answer-less state
        assert [
            p for p in bare.all_skip_if_exists if "{{" in p
        ]  # a templated entry exists
        rendered = [bare._render_string(p) for p in bare.all_skip_if_exists]
        differ = [
            p
            for p in paths
            if bool(bare.match_skip(Path(p))) != bool(with_answers(Path(p)))
        ]
    assert differ == [], (differ, rendered)
    assert with_answers(
        Path("docs/decisions/0001-x.md")
    )  # the default still protects records
    assert not with_answers(Path("docs/scaffold/constitution.md"))


def test_decisions_dir_fallback_is_the_question_default():
    """The answer-less fallback in _skip_if_exists names the same folder as decisions_dir's own default, in every
    place that spells it."""
    default = load_yaml_docs(REPO / "copier.yml")[0]["decisions_dir"]["default"]
    sc = load_module(REPO / "scripts/scaffold.py", "scaffold_fallback_parity")
    fallback = re.compile(r"decisions_dir \| default\('([^']*)', true\)")
    found = {
        name: fallback.findall(text)
        for name, text in {
            "copier.yml": (REPO / "copier.yml").read_text(),
            "template/ownership.yml": (REPO / "template/ownership.yml").read_text(),
            "scripts/scaffold.py DECISIONS_DIR_EXPR": sc.DECISIONS_DIR_EXPR,
        }.items()
    }
    assert all(found.values()), found  # presence sibling: each file spells the fallback
    assert {v for vals in found.values() for v in vals} == {default}, found
    assert sc.DEFAULT_DECISIONS_DIR == default


def test_every_task_is_replay_guarded():
    tasks = load_yaml_docs(REPO / "copier.yml")[0]["_tasks"]
    assert len(tasks) >= 3
    for t in tasks:
        assert "scaffold_real_dst" in str(t.get("when", "")), t


def _computed_questions() -> dict[str, dict]:
    docs = [
        *load_yaml_docs(REPO / "copier.yml"),
        *(d for q in PACKS_DIR.glob("*/questions.yml") for d in load_yaml_docs(q)),
    ]
    return {
        k: v
        for d in docs
        for k, v in d.items()
        if isinstance(v, dict) and v.get("when") is False
    }


def test_no_computed_question_starts_with_underscore():
    names = set(_computed_questions()) | set(
        load_yaml_docs(REPO / "template/pins.yml")[0]
    )
    assert "scaffold_real_dst" in names  # presence sibling
    assert [n for n in names if n.startswith("_")] == []


@pytest.mark.parametrize(
    ("dst", "real"),
    [
        ("/home/me/proj", "True"),
        ("/tmp/copier._main.old_copy.k3j2/", "False"),
        ("/tmp/copier._main.new_copy.a1b2/sub", "False"),
        (
            PureWindowsPath(
                r"C:\Users\me\AppData\Local\Temp\copier._main.old_copy.ab12"
            ),
            "False",
        ),
        (PureWindowsPath(r"C:\work\proj"), "True"),
    ],
)
def test_replay_guard_expression(dst, real):
    default = _computed_questions()["scaffold_real_dst"]["default"]
    assert jinja2.Template(default).render(_copier_conf={"dst_path": dst}) == real


@pytest.mark.parametrize(
    "answers",
    [
        {},
        {"audience": "client", "agent_layer": False},
        DBT_ANSWERS,
        BILLED_ANSWERS,
        FABRIC_BILLED_ANSWERS,
        PLATFORM_ANSWERS,
    ],
)
def test_about_names_every_path_class(tmp_path, answers):
    """v0.1.4 drift item: docs/scaffold/about.md lists every class path that applies to the render."""
    assert BILLED_FRAMEWORK <= set(ownership()["framework"])  # the carve-out is real
    assert PLATFORM_FRAMEWORK <= set(ownership()["framework"])
    p = render(tmp_path / "p", sync=True, **answers)
    about = (p / "docs/scaffold/about.md").read_text()
    files = rendered_files(p)
    full = {**BASE_ANSWERS, **answers}
    agent = full["audience"] == "personal" or full.get("agent_layer", True)
    checked = 0
    for cls, patterns in ownership().items():
        for pat in patterns:
            if (
                cls == "framework"
            ):  # never rendered: the pack's own files with the pack, the core's always
                owners = PACK_FRAMEWORK.get(pat)
                applies = bool(owners & set(full["packs"])) if owners else True
                if pat in BILLED_FRAMEWORK:
                    applies = bool(full.get("dbt_billed_tier")) and (
                        pat not in FABRIC_FRAMEWORK
                        or full.get("dbt_adapter") == "fabric"
                    )
                    # absence sibling: the record is named only with the billed tier
                    assert (f"`{pat}`" in about) == applies, (cls, pat)
                if pat in PLATFORM_FRAMEWORK:
                    applies = full.get("orchestration") == "platform"
                    assert (f"`{pat}`" in about) == applies, (cls, pat)
            elif (
                cls == "local"
            ):  # never rendered: the plugin writes it only with the agent layer
                applies = agent
            else:
                applies = any(spec_for([pat]).match_file(f) for f in files)
            if applies:
                assert f"`{pat}`" in about, (cls, pat)
                checked += 1
    assert checked > 15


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
    assert fm["agent"] == "scaffold-reviewer"
    # not `review`: Claude Code's bundled /review alias always wins over a project skill of that name
    assert fm["name"] == "isolated-review"


def test_reviewer_is_read_only():
    agent = (AGENT_DIR / "agents/scaffold-reviewer.md").read_text()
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
    "guard-evidence.lines",
    "guard-exempt.lines",
    "guard-suppressions.lines",
    "guard-test-paths.lines",
    "mutate-runner.lines",
    "secret-scan-skip.lines",
    "rubric.md",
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


def test_owned_ruff_ignores_carry_a_reason():
    # every exemption in the owned ruff.toml says why, on the line directly above its key
    ruff = (
        REPO / "template/project/{% if 'python' in packs %}ruff.toml{% endif %}.jinja"
    )
    lines = ruff.read_text().splitlines()
    start = lines.index("[lint.per-file-ignores]") + 1
    end = next(
        (i for i in range(start, len(lines)) if lines[i].startswith("[")), len(lines)
    )
    keys = [i for i in range(start, end) if lines[i].startswith('"')]
    assert len(keys) >= 3, keys
    missing = [lines[i] for i in keys if not lines[i - 1].startswith("#")]
    assert not missing, f"per-file-ignores without a reason comment above: {missing}"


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
PLUGIN_SKILLS = ("new-project", "update-project", "adopt")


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


def _load_scaffold_py():
    return load_module(REPO / "scripts/scaffold.py", "scaffold")


def test_plugin_skills_copier_pin_matches_pins_yml():
    """V3-I1: the copier pin's single source is scaffold.py's COPIER (read from pins.yml); the
    skills no longer name it, so docs may mention it but never a different one."""
    pin = f"copier@{load_yaml_docs(REPO / 'template/pins.yml')[0]['copier_version']['default']}"
    assert (
        _load_scaffold_py().COPIER == pin
    )  # presence sibling: the one source carries the pin
    texts = {
        name: (SKILLS_DIR / name / "SKILL.md").read_text() for name in PLUGIN_SKILLS
    }
    texts["README.md"] = (REPO / "README.md").read_text()
    for name, text in texts.items():
        assert set(re.findall(r"copier@[\w.]+", text)) <= {pin}, name


GH_RELEASE = re.compile(r"latest_release|gh release")
CODE_SPAN = re.compile(r"`([^`\n]+)`")
COPIER_UPDATE = re.compile(r"copier(?:@[\w.]+)?\s+update")


def _raw_copier_update(text: str) -> list[str]:
    """Code spans that call copier update; prose such as "copier refuses to update" is fine."""
    return [c for c in CODE_SPAN.findall(text) if COPIER_UPDATE.search(c)]


def test_template_ref_never_comes_from_the_latest_release():
    """Plugin version = template version: nothing asks GitHub for the newest release any more."""
    files = [*(REPO / "scripts").rglob("*.py"), *SKILLS_DIR.rglob("*.md")]
    assert len(files) >= 3
    for f in files:
        assert not GH_RELEASE.search(f.read_text()), f


def test_update_skill_updates_through_scaffold_py():
    """A raw `copier update` takes the newest template, whatever plugin is installed."""
    text = (SKILLS_DIR / "update-project/SKILL.md").read_text()
    assert "scripts/scaffold.py update --dest ." in text  # presence sibling
    assert _raw_copier_update(text) == []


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
    tmpl = (
        REPO / "template/project/.github/workflows/scaffold-ci.yml.jinja"
    ).read_text()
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
    updating = (p / "docs/scaffold/about.md").read_text().split("## Updating", 1)[1]
    updating = updating.split("\n## ", 1)[0]
    assert (
        "update --trust --defaults" in updating
    )  # presence sibling: the right section
    assert DOC_FIRST_COMMIT in updating


def test_remote_prefixes_have_one_source():
    """pins.yml owns the remote-prefix list; scaffold.py and scaffold.md.jinja both read it."""
    prefixes = remote_src_prefixes()
    assert "gh:" in prefixes  # presence sibling: the pin exists and carries the default
    assert _load_scaffold_py().REMOTE_PREFIXES == prefixes
    scanned = [
        REPO / "scripts/scaffold.py",
        *(p for p in (REPO / "template").rglob("*") if p.is_file()),
    ]
    scanned = [p for p in scanned if p != REPO / "template/pins.yml"]
    assert len(scanned) > 10
    for f in scanned:
        text = f.read_text(errors="ignore")
        # quote-bounded on purpose: it catches a re-hardcoded prefix literal ('gh:' / "gh:"), not
        # prose or a full source such as "gh:arhx91/project-scaffold" (DEFAULT_SRC, the docs)
        assert "'gh:'" not in text and '"gh:"' not in text, f


def _readme_section(heading: str) -> str:
    readme = (REPO / "README.md").read_text()
    return readme.split(f"\n## {heading}", 1)[1].split("\n## ", 1)[0]


def test_readme_documents_plugin_version_equals_template_version():
    """V3-I2: raw `copier update` without --vcs-ref reproduces the skew for plugin users."""
    update = _readme_section("`/scaffold:update-project` walkthrough")
    assert "scaffold.py update --dest ." in update
    assert "plugin version = template version" in update
    assert _raw_copier_update(update) == []
    readme = (REPO / "README.md").read_text()
    assert (
        "gh auth status" not in readme
    )  # `new` no longer asks gh for the latest release
    assert "gh auth setup-git" in _readme_section("Install and update the plugin")
    release = _readme_section("Release procedure").lower()
    assert "immediately after merging" in release
    assert "update the plugin first" in _readme_section("Troubleshooting")


@pytest.mark.parametrize("agent_layer", [True, False])
def test_scaffold_doc_updating_points_plugin_users_at_the_skill(tmp_path, agent_layer):
    p = render(tmp_path / "p", audience="client", agent_layer=agent_layer)
    updating = (p / "docs/scaffold/about.md").read_text().split("## Updating", 1)[1]
    updating = updating.split("\n## ", 1)[0]
    assert "update --trust --defaults" in updating  # projects without the plugin
    pinned = "pins the template to the plugin version"
    assert (pinned in updating) is agent_layer


def test_reviewer_judges_only_blocks_without_superseded():
    """Hardening 43 (d): a fix round retires a stale evidence block with superseded:, and the guard skips its ids."""
    agent = (AGENT_DIR / "agents/scaffold-reviewer.md").read_text()
    assert "**claims to falsify**" in agent  # presence: the evidence rule is there
    assert (
        "A block with `superseded:` is history, not a claim, so judge only the blocks without it."
        in agent
    )


def test_reviewer_rates_evidence_by_whether_the_test_was_seen_red():
    """Hardening 43 (h): a wrong detail on a test that was seen red is minor, so it starts no fix round. One red: line
    stands for every named test, because the mutation helper writes only the first one's message."""
    agent = (AGENT_DIR / "agents/scaffold-reviewer.md").read_text()
    for sentence in (
        "Evidence findings have a fixed severity.",
        (
            "A test was seen red when a block without `superseded:` names it, in `### test:` or in a `red:` line, and"
            " shows red output, and the break in"
            " `broken:` can turn that test red."
        ),
        "One `red:` line can stand for every test that the block names.",
        "If a new or changed test of code in the full class was not seen red, the finding is important.",
        (
            "If it was seen red, a wrong detail in its evidence is minor, for example a stale `red:` line or a message"
            " that does not match the break."
        ),
        (
            "All `red:` lines of a block belong to its one break, so report a line that comes from another break or an"
            " older run as minor."
        ),
    ):
        assert sentence in agent, sentence


def test_reviewer_stops_on_an_unresolved_base():
    script = (
        REPO / "template/project/scripts/scaffold/review-diff.sh.jinja"
    ).read_text()
    agent = (AGENT_DIR / "agents/scaffold-reviewer.md").read_text()
    assert (
        'echo "BASE UNRESOLVED: {{ base_branch }}"' in script
    )  # presence: the script emits it
    assert "BASE UNRESOLVED:" in agent and "DO NOT SHIP" in agent


def test_reviewer_stop_keys_on_the_review_diff_output():
    """C6: the skill puts an instruction before the script's output, so the stop must name that output."""
    cmd = "!`./scripts/scaffold/review-diff.sh`"
    skill = (AGENT_DIR / "skills/isolated-review/SKILL.md").read_text()
    body = skill.split("---", 2)[2]
    assert cmd in body  # presence: the skill injects the script's output
    assert body.split(cmd, 1)[
        0
    ].strip()  # ...after a preamble: the input's first line is never the script's
    agent = (AGENT_DIR / "agents/scaffold-reviewer.md").read_text()
    stop = [ln for ln in agent.splitlines() if "BASE UNRESOLVED:" in ln]
    assert len(stop) == 1 and "first line of the `review-diff.sh` output" in stop[0]
    assert "DO NOT SHIP" in stop[0]
    assert "the input's first line" not in agent


def test_evidence_texts_say_how_red_output_repeats(tmp_path):
    """Hardening 56: finance found by trial that each line of red output needs its own red: prefix."""
    p = render(tmp_path / "p", sync=True)
    for rel in ("docs/scaffold/testing.md", "CLAUDE.md"):
        text = (p / rel).read_text()
        assert "The line with the assertion is enough." in text, rel
        assert "If you copy more lines, start each one with `red:`." in text, rel


def test_rules_texts_name_slim_paths(tmp_path):
    p = render(tmp_path / "p", sync=True, pr_template_block=True)
    assert (
        "- [ ] Mutation evidence attached for every new or changed test of code outside the slim paths"
        " (what was broken, the red output)"
    ) in (p / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    assert (
        "- Tests carry mutation evidence that is plausible against the diff, except for code in slim paths."
        in (p / ".claude/rubric.project.md").read_text()
    )
    assert (
        "Code in the slim paths of `docs/scaffold/slim-paths.lines` needs none."
        in (p / "docs/scaffold/constitution.md").read_text()
    )
    assert "**Slim paths.**" in (p / "docs/scaffold/testing.md").read_text()
    assert "slim-paths.lines" in (p / "CLAUDE.md").read_text()
    assert "full class" in (p / ".claude/agents/scaffold-reviewer.md").read_text()


def test_pack_doctrine_names_slim_path_candidates(tmp_path):
    """Slim paths: each pack's doctrine gives its candidates. The dbt line names the analyses folder of every dbt
    project, so a second project gets its own path."""
    py = (render(tmp_path / "py") / "docs/scaffold/testing.md").read_text()
    assert "for example `src/demo_proj/charts/**  why: presentation only`" in py
    dbt = (
        render(tmp_path / "dbt", **{**DBT_ANSWERS, "dbt_projects": [".", "marts/core"]})
        / "docs/scaffold/testing.md"
    ).read_text()
    assert (
        "- A model computes figures, so models keep the full rules. The `analyses/**` folder of a dbt project is a"
        " slim-path candidate: `analyses/**`, `marts/core/analyses/**`."
    ) in dbt
    # each pack shows only its own candidates
    assert "charts/**" not in dbt and "analyses/**" not in py


def test_the_dbt_doctrine_explains_the_helper(tmp_path):
    """Hardening 60 (a) and 61 (a), (c), (d): what finance had to find out on its first dbt mutation."""
    text = (
        render(tmp_path / "p", **DBT_ANSWERS) / "docs/scaffold/testing.md"
    ).read_text()
    for sentence in (
        "A break in a model can also turn tests red that are not dbt tests.",
        "name only the dbt tests in the block.",
        "In a project with the Python pack, the guard refuses the block otherwise.",
        "A data test reads the table or view that an earlier run built, so it does not see a break in that model.",
        "Or write the block by hand, in a development target only:",
        "build the model after the break, and build it again after the restore.",
        "If dbt finds no profile, the helper prints a `hint:` line.",
        "Set both variables to the same folder.",
        "dbt-core 1.12 and dbt-oss read `DBT_ENGINE_PROFILES_DIR` first.",
        "dbt-core 1.10 and 1.11 read only `DBT_PROFILES_DIR`.",
    ):
        assert sentence in text, sentence
    # this advice sent a data test into "stayed green with the break"
    assert "name a data test in `tests:`, and the named run selects it" not in text


def _block_entries(p, source: str) -> list[dict]:
    sb = load_module(p / "scripts/scaffold/sync_blocks.py", "sb_contract")
    parts = sb.parse_source((p / sb.BLOCKS / (source + sb.SUFFIX)).read_text(), source)
    parts.pop(sb.PREAMBLE, None)
    return [
        e
        for body in parts.values()
        for e in (yaml.safe_load(textwrap.dedent(body)) or [])
    ]


def test_secret_scan_hook_calls_the_owned_script(tmp_path):
    """v0.5.3: `gitleaks dir .` also scanned generated folders (dbt_packages/). The hook calls the owned script, which
    skips the folders of the skip list. The repo's own hook calls the same script, so it runs what teams get."""
    p = render(tmp_path / "p")
    hooks = {
        h["id"]: h
        for r in _block_entries(p, "pre-commit.yaml")
        for h in r.get("hooks", [])
    }
    tree = hooks["gitleaks-tree"]
    assert tree["entry"] == "scripts/scaffold/secret-scan.sh"
    assert tree["language"] == "golang" and tree["additional_dependencies"]
    script = (p / tree["entry"]).read_text()
    assert "skip_list=scripts/scaffold/secret-scan-skip.lines" in script
    assert "gitleaks dir . --redact" in script
    rel = "template/project/scripts/scaffold/secret-scan.sh"
    # copier update takes the mode from the template's git index (decision 0003 P3); an untracked file is red too
    out = subprocess.run(
        ["git", "ls-files", "-s", "--", rel],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.split()[:1] == ["100755"], out.stdout
    own = yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text())
    own_hooks = {h["id"]: h for r in own["repos"] for h in r["hooks"]}
    assert own_hooks["gitleaks-tree"]["entry"].split()[0] == rel


def _skip_entries(p: Path) -> list[str]:
    text = (p / "scripts/scaffold/secret-scan-skip.lines").read_text()
    return [
        ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("#")
    ]


def test_secret_scan_skip_list_holds_the_generated_folders_per_pack(tmp_path):
    """v0.5.3 (Ruben's ruling): only tool-generated folders are skipped. git-ignored files such as .env stay in.
    The core names match at any depth. The dbt folders are anchored at each dbt project root (a leading /), as in
    the dbt gitignore fragment, so a team's own logs/ or target/ folder elsewhere is scanned."""
    core = [".venv/", "node_modules/", "__pycache__/"]
    py = render(tmp_path / "py")
    assert _skip_entries(py) == core
    dbt = _skip_entries(render(tmp_path / "dbt", **DBT_ANSWERS))
    per_project = ["dbt_packages/", "dbt_internal_packages/", "target/", "logs/"]
    assert dbt == [*core, "/.scaffold/dbt/", *(f"/{d}" for d in per_project)]
    assert ".env" not in " ".join(dbt)
    projects = ["projects/core", "projects/mkt"]
    mesh = _skip_entries(
        render(tmp_path / "mesh", **{**DBT_ANSWERS, "dbt_projects": projects})
    )
    assert mesh[len(core) + 1 :] == [f"/{p}/{d}" for p in projects for d in per_project]
    # about.md names each folder of the skip list (single-project render), so the doc cannot drift from the list
    for p, entries in ((py, core), (tmp_path / "dbt", dbt)):
        about = (p / "docs/scaffold/about.md").read_text()
        assert [e for e in entries if e.lstrip("/") not in about] == [], p.name


def test_every_rev_in_a_managed_block_is_dependabot_ignored(tmp_path):
    """C3/D22: a managed block is refreshed on every update, so a Dependabot bump inside it would be undone."""
    p = render(tmp_path / "p")
    revs = [r["repo"] for r in _block_entries(p, "pre-commit.yaml") if "rev" in r]
    assert revs  # presence sibling: gitleaks carries a rev
    ignored = [
        i["dependency-name"]
        for e in _block_entries(p, "dependabot.yml")
        if e["package-ecosystem"] == "pre-commit"
        for i in e.get("ignore", [])
    ]
    for repo in revs:
        assert any(fnmatch.fnmatch(repo, pat) for pat in ignored), (
            f"{repo}: rev in a managed block, not ignored"
        )


def test_every_uv_ignored_tool_has_a_bump_migration(tmp_path):
    p = render(tmp_path / "p")
    bump = load_module(p / "scripts/scaffold/bump_tools.py", "bump_contract")
    ignored = {
        i["dependency-name"]
        for e in _block_entries(p, "dependabot.yml")
        if e["package-ecosystem"] == "uv"
        for i in e.get("ignore", [])
    }
    assert ignored == {"ty", "ruff"}  # presence sibling
    assert set(bump.TOOLS) == ignored
    pins = load_yaml_docs(REPO / "template/pins.yml")[0]
    assert all(key in pins for key in bump.TOOLS.values())
    runs = [
        m
        for m in load_yaml_docs(REPO / "copier.yml")[0]["_migrations"]
        if "bump_tools.py" in str(m.get("command"))
    ]
    assert runs
    for m in runs:
        for tool, key in bump.TOOLS.items():
            assert f'"{tool}=={{{{ {key} }}}}"' in m["command"], (tool, m)
        # after-stage: bump_tools.py is in the new render; only a Python project has it and a uv lock
        assert m.get("when") == "{{ _stage == 'after' and 'python' in packs }}", m


def test_a_changed_tool_pin_ships_a_bump_migration():
    """C3 mutation: bump ruff_version in pins.yml without the migration → red. The migration must carry
    the upcoming release (v<plugin.json version>, R15): a later version would never fire on this update."""
    prev = previous_tag()
    upcoming = (
        "v" + json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
    )
    old = yaml.safe_load(
        subprocess.run(
            ["git", "show", f"{prev}:template/pins.yml"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    new = load_yaml_docs(REPO / "template/pins.yml")[0]
    bump = load_module(
        REPO
        / "template/project/scripts/scaffold/{% if 'python' in packs %}bump_tools.py{% endif %}",
        "bump_src",
    )
    assert set(bump.TOOLS.values()) <= set(new)  # presence sibling
    changed = [
        k
        for k in bump.TOOLS.values()
        if old.get(k, {}).get("default") != new[k]["default"]
    ]
    shipped = [
        m
        for m in load_yaml_docs(REPO / "copier.yml")[0]["_migrations"]
        if "bump_tools.py" in str(m.get("command")) and m["version"] == upcoming
    ]
    for key in changed:
        # a pin changed before the version bump: a migration at the previous release never fires again
        assert version_tuple(upcoming) > version_tuple(prev), (
            f"{key} changed since {prev} but plugin.json is still {upcoming}; bump the version first"
        )
        assert shipped, (
            f"{key} changed since {prev} but no {upcoming} _migrations entry runs bump_tools.py"
        )


def test_update_skill_leaves_branch_and_rename_to_scaffold_py():
    text = (SKILLS_DIR / "update-project/SKILL.md").read_text()
    assert "scripts/scaffold.py update --dest ." in text  # presence sibling
    assert "git switch -c" not in text and "scaffold-update-$(date" not in text
    assert "exits 1" in text  # conflicts left by the update
    # copier failed: the user is left on the update branch and must be told how to leave it
    assert "exits 3" in text and "git branch -D" in text


def test_adopt_skill_previews_before_it_writes():
    text = (SKILLS_DIR / "adopt/SKILL.md").read_text()
    preview = text.index("scaffold.py adopt --answers <file> --dest . --dry-run")
    real = text.index("scaffold.py adopt --answers <file> --dest .`")
    assert (
        preview < real
    )  # the plan is shown and approved before anything is written (spec §1.6 step 1)
    assert "scaffold.py detect --dest ." in text and "make scaffold-hooks" in text
    assert "Never commit" in text and "`packs` is `[]`" in text


def _skill_step(text, number):
    """The text of one numbered top-level step of a skill, up to the next step."""
    start = text.index(f"\n{number}. ")
    end = text.find(f"\n{number + 1}. ", start)
    return text[start : end if end != -1 else len(text)]


def test_skills_offer_slim_paths():
    entry = "`<pattern>  why: <reason>`"
    for skill in ("skills/new-project/SKILL.md", "skills/adopt/SKILL.md"):
        text = (REPO / skill).read_text()
        assert "docs/scaffold/slim-paths.lines" in text and "why:" in text
    # new: the question comes after the render, so it sits in step 3 with the write
    new_step3 = _skill_step((REPO / "skills/new-project/SKILL.md").read_text(), 3)
    assert "`docs/scaffold/slim-paths.lines` (optional)" in new_step3
    assert entry in new_step3
    # adopt: ask in step 3, say the preview omits them in step 5, write after copier in step 7
    adopt = (REPO / "skills/adopt/SKILL.md").read_text()
    adopt_step3 = _skill_step(adopt, 3)
    assert "Propose entries from the existing top-level folders" in adopt_step3
    assert "The preview does not show slim paths" in _skill_step(adopt, 5)
    adopt_step7 = _skill_step(adopt, 7)
    assert "`docs/scaffold/slim-paths.lines`: add each slim path" in adopt_step7
    assert entry in adopt_step7


def test_skills_use_the_scaffold_targets():
    for name in PLUGIN_SKILLS:
        text = (SKILLS_DIR / name / "SKILL.md").read_text()
        assert not re.findall(r"`make (hooks|guard|help|audit|typecheck)`", text), name
        assert "make scaffold-" in text, name  # presence sibling


def test_update_skill_keys_on_the_leftovers_header():
    """scaffold.py update prints the v0.1.x leftovers under one header; the skill and the e2e proof key on it."""
    header = _load_scaffold_py().LEFTOVERS_HEADER
    assert (
        "nothing was lost" in header
    )  # neutral: a listed line is not necessarily a team edit
    assert header.rstrip(":") in (SKILLS_DIR / "update-project/SKILL.md").read_text()
    e2e = (REPO / "tests/e2e/test_migrate_v020.py").read_text()
    assert f'LEFTOVERS_HEADER = "{header}"' in e2e


def test_every_pack_has_a_guide():
    packs = sorted(p.name for p in PACKS_DIR.iterdir() if p.is_dir())
    assert "python" in packs  # presence sibling
    for name in packs:
        assert (REPO / "docs/packs" / f"{name}.md").is_file(), (
            f"docs/packs/{name}.md missing"
        )


def test_add_a_pack_checklist_requires_the_guide():
    assert "docs/packs/<name>.md" in _readme_section("Add-a-pack checklist")


def test_readme_names_the_five_file_classes():
    own = _readme_section("Ownership and extension points")
    for cls in ("Owned", "Managed", "Seed", "Framework", "Local"):
        assert f"| {cls} |" in own, cls


def test_readme_documents_adopt_and_the_timestamped_update_branch():
    adopt = _readme_section("`/scaffold:adopt` walkthrough")
    assert "--dry-run" in adopt and "scaffold-adopt-<YYYYMMDD-HHMM>" in adopt
    update = _readme_section("`/scaffold:update-project` walkthrough")
    assert (
        "scaffold-update-<YYYYMMDD-HHMM>" in update
        and "scaffold-update-<YYYYMMDD>`" not in update
    )
    assert "BASE UNRESOLVED" in _readme_section("Troubleshooting")


V01X_NAMES = ("scripts/guard.py", "sync_gitignore", "# >>> scaffold >>>")


def test_readme_uses_v01x_names_only_in_the_migration_section():
    """The v0.1.x layout is gone; its names belong only where the README explains the migration."""
    readme = (REPO / "README.md").read_text()
    migration = readme.split("\n### Updating a v0.1.x project", 1)[1].split("\n## ", 1)[
        0
    ]
    assert "project.mk" in migration  # presence sibling: the section that may name them
    rest = readme.replace(migration, "")
    assert [n for n in V01X_NAMES if n in rest] == []
    assert "project.mk" not in rest


def test_readme_quotes_the_leftovers_header_exactly():
    header = _load_scaffold_py().LEFTOVERS_HEADER.rstrip(":")
    quoted = re.findall(
        r'"([^"]*v0\.1\.x leftovers[^"]*)"', (REPO / "README.md").read_text()
    )
    assert quoted  # presence sibling
    assert set(quoted) == {header}


def _mk(*gates: str) -> str:
    return "".join(f"SCAFFOLD_{g.upper()}_TARGETS += scaffold-x-{g}\n" for g in gates)


def test_every_pack_meets_the_gate_contract():
    packs = sorted(p for p in PACKS_DIR.iterdir() if (p / "pack.yml").is_file())
    assert [p.name for p in packs] == [
        "dbt",
        "python",
    ]  # presence sibling; extend it with each new pack
    for pack in packs:
        assert gate_contract_errors(pack) == [], pack.name


@pytest.mark.parametrize(
    ("make_mk", "gates_na", "error"),
    [
        (
            _mk("lint", "test", "audit"),
            {},
            "x: gate typecheck has neither a real target nor a gates_na entry",
        ),
        (
            _mk("lint", "typecheck", "test", "audit")
            + "scaffold-x-style-na:\n\t@true\n",
            {},
            "x: hand-written -na target scaffold-x-style-na (list the gate under gates_na in pack.yml)",
        ),
        (
            _mk("lint", "test", "audit")
            + "SCAFFOLD_TYPECHECK_TARGETS += scaffold-x-typecheck-na\n",
            {"typecheck": {"reason": "r", "trigger": "t"}},
            "x: hand-written -na target scaffold-x-typecheck-na (list the gate under gates_na in pack.yml)",
        ),
        (
            _mk("lint", "typecheck", "test", "audit"),
            {"typecheck": {"reason": "r", "trigger": "t"}},
            "x: gate typecheck has a real target and a gates_na entry",
        ),
        (
            _mk("lint", "test", "audit"),
            {"typecheck": {"reason": "r"}},
            "x: gates_na.typecheck needs a reason and a trigger",
        ),
        (
            _mk("lint", "typecheck", "test", "audit"),
            {"style": {"reason": "r", "trigger": "t"}},
            "x: gates_na has an unknown gate 'style'",
        ),
    ],
    ids=[
        "missing",
        "hand-written-target",
        "hand-written-list-entry",
        "both",
        "no-trigger",
        "unknown-gate",
    ],
)
def test_the_gate_contract_refuses(tmp_path, make_mk, gates_na, error):
    pack = tmp_path / "x"
    pack.mkdir()
    (pack / "pack.yml").write_text(yaml.safe_dump({"name": "x", "gates_na": gates_na}))
    (pack / "make.mk.jinja").write_text(make_mk)
    assert error in gate_contract_errors(pack)


PACK_TOOL = re.compile(r"\buv add\b|\bty\b|\bruff\b|\bpytest\b|\bdeptry\b")


def test_every_core_task_naming_a_pack_tool_is_copy_time_and_pack_gated():
    """Spec §2.1 row e: such a task carries scaffold_real_dst, the copy check and the pack check, so it never
    reruns on an update."""
    tasks = load_yaml_docs(REPO / "copier.yml")[0]["_tasks"]
    packs = [p.name for p in PACKS_DIR.iterdir() if (p / "pack.yml").is_file()]
    named = [t for t in tasks if PACK_TOOL.search(t["command"])]
    assert len(named) == 2  # presence sibling: the two python `uv add` tasks
    for t in named:
        assert (
            "scaffold_real_dst" in t["when"]
            and "_copier_operation == 'copy'" in t["when"]
        ), t
        assert any(f"'{p}' in packs" in t["when"] for p in packs), t


def test_pack_questions_lists_the_python_questions():
    assert pack_questions("python") == ["python_version", "observability"]


def test_the_decision_records_are_framework_inside_the_seed_folder():
    """R7: the only paths in two classes. copier never renders them, so the seed rule never applies to them."""
    classes = {k: spec_for(v) for k, v in ownership().items()}
    for rel in (
        "docs/decisions/0002-adopt-project-scaffold.md",
        "docs/decisions/0003-scaffold-migration-record.md",
        "docs/decisions/0005-scaffold-add-pack-dbt.md",  # v0.3.0 Task 10
        "docs/decisions/0009-scaffold-warehouse-egress.md",  # v0.4.0, the billed tier
        "docs/decisions/0010-scaffold-platform-egress.md",  # v0.4.2, the platform
        "docs/decisions/0011-scaffold-fabric-ci-risk.md",  # v0.5.0, the billed tier on fabric
    ):
        assert [k for k, s in classes.items() if s.match_file(rel)] == [
            "seed",
            "framework",
        ], rel
    assert [
        k for k, s in classes.items() if s.match_file(".scaffold/guard.baseline")
    ] == ["framework"]
    assert [
        k for k, s in classes.items() if s.match_file("docs/decisions/0004-team.md")
    ] == ["seed"]  # sibling


def test_the_skills_describe_the_v021_practices():
    adopt = (SKILLS_DIR / "adopt/SKILL.md").read_text()
    update = (SKILLS_DIR / "update-project/SKILL.md").read_text()
    new = (SKILLS_DIR / "new-project/SKILL.md").read_text()
    for fact in (
        "`base_branch`",
        "adopt-project-scaffold.md",
        ".scaffold/guard.baseline",
        "not valid JSON",
    ):
        assert fact in adopt, fact
    for fact in (
        "--base-branch",
        "scaffold-migration-record.md",
        ".scaffold/guard.baseline",
    ):
        assert fact in update, fact
    assert "rolled back" in new and "Delete the destination directory" not in new


def test_the_add_a_pack_checklist_names_every_required_fragment():
    checklist = _readme_section("Add-a-pack checklist")
    assert [f for f in sorted(REQUIRED) if f"`{f}`" not in checklist] == []
    assert "`gates_na`" in checklist and "inputs.py" in checklist


def test_about_explains_the_baseline(tmp_path):
    about = (render(tmp_path / "p") / "docs/scaffold/about.md").read_text()
    for fact in (
        "`make scaffold-guard-baseline`",
        "`make scaffold-guard-prune`",
        "`.scaffold/guard.baseline`",
    ):
        assert fact in about, fact
    # I1: `--defaults` records `main` for a missing base_branch; both Updating branches name the flag
    for agent_layer in (True, False):
        rendered = (
            about
            if agent_layer
            else (
                render(tmp_path / "core", agent_layer=False) / "docs/scaffold/about.md"
            ).read_text()
        )
        updating = rendered.split("## Updating\n", 1)[1].split("\n## ", 1)[0]
        assert (
            "update --trust --defaults" in updating
        )  # presence sibling: the plugin-less command
        assert "`-d base_branch=<branch>`" in updating, agent_layer


def test_the_adopt_skill_describes_the_dbt_pack():
    text = (SKILLS_DIR / "adopt/SKILL.md").read_text()
    for fact in (
        "dbt_projects",
        "team pin",
        "scaffold-dbt-bouncer-baseline",
        "sql_formatter",
    ):
        assert fact in text, fact


def test_platform_skills_name_the_branch_rule_order_and_one_jobs_source():
    # v0.4.2 release check findings 1 and 2: an agent tells the user both
    for name in ("adopt", "update-project"):
        text = (SKILLS_DIR / name / "SKILL.md").read_text()
        assert "before the secret" in text, name
        assert "one jobs source" in text, name


DBT_GUIDE = REPO / "docs/packs/dbt.md"
# v0.5.0 Task 7, design §6.6: the warehouse script's stop messages and the rendered records name these sections
FABRIC_SECTIONS = (
    "The CI identity on Fabric",
    "Hardening on GitHub Enterprise",
    "The Fabric CI risk record",
)


def _guide_section(title: str) -> str:
    """The text under one heading of the dbt guide, up to the next heading of the same or a higher level."""
    text = DBT_GUIDE.read_text()
    m = re.search(rf"^(#+) {re.escape(title)}\n", text, re.MULTILINE)
    assert m, title
    rest = text[m.end() :]
    end = re.search(rf"^#{{1,{len(m[1])}}} ", rest, re.MULTILINE)
    return rest[: end.start()] if end else rest


@pytest.mark.parametrize("title", FABRIC_SECTIONS)
def test_the_dbt_guide_has_the_fabric_sections(title):
    assert _guide_section(title).strip()


def test_the_dbt_guide_deny_lists_every_name_of_the_deny_set():
    """P3: the DENY statement in the guide comes from the scaffold.py mirror of the warehouse script's DENY_SET."""
    deny_set = _load_scaffold_py().DENY_SET
    assert len(deny_set) >= 7  # presence sibling: the F10 set
    blocks = re.findall(
        r"^```sql\n(.*?)^```",
        _guide_section("The CI identity on Fabric"),
        re.MULTILINE | re.DOTALL,
    )
    [deny] = [
        b for b in blocks if re.search(r"^deny ", b, re.MULTILINE | re.IGNORECASE)
    ]
    names = deny.lower().split(" on database::", 1)[0].removeprefix("deny ")
    assert [n.strip().upper() for n in names.split(",")] == [n for n in deny_set]


def test_the_dbt_guide_holds_the_lakehouse_deny_of_the_records():
    """v0.5.1 review M1, M2: the egress record and the risk record name the lakehouse DENY in the words of the
    guide. It names CREATE SCHEMA next to ALTER, as the warehouse set does, and it says that it is untested."""
    text = _load_scaffold_py().LAKEHOUSE_DENY
    assert (
        "`DENY ALTER, CREATE SCHEMA, CREATE VIEW ON DATABASE::<lakehouse> TO [<CI app>]`"
        in text
    )
    assert "The scaffold did not test a DENY on a lakehouse SQL endpoint." in text
    assert text in _guide_section("The CI identity on Fabric")


def test_the_duckdb_pin_matches_the_lock():
    """R-AC: every rendered DuckDB run installs pins.yml's duckdb_pin. The e2e harness reads the warehouse files
    with the DuckDB of this repository's uv.lock. So the two must be the same version."""
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())["duckdb_pin"][
        "default"
    ]
    lock = tomllib.loads((REPO / "uv.lock").read_text())
    [locked] = [p["version"] for p in lock["package"] if p["name"] == "duckdb"]
    assert pin == locked


# the guide's name for each dbt tool pin of pins.yml (Hardening 48 (g))
GUIDE_PIN_NAMES = {
    "dbt_core_pin": "dbt-core",
    "dbt_oss_pin": "dbt-oss",
    "dbt_bouncer_pin": "dbt-bouncer",
    "sqlfluff_pin": "sqlfluff",
    "sqlfmt_pin": "sqlfmt",
    "dbt_loom_pin": "dbt-loom",
    "dbt_jobs_as_code_pin": "dbt-jobs-as-code",
    "duckdb_pin": "DuckDB",
    "mssql_python_pin": "mssql-python",
    "azure_identity_pin": "azure-identity",
}


def test_the_guide_names_the_warehouse_client_pins():
    """Hardening 25 and 48 (g): the guide's pins sentence names every `*_pin` of pins.yml with its version, and its
    `uv run --with` sentence names the two Fabric client versions. So a bump in pins.yml without the guide fails here,
    and so does a new pin that the sentence does not name."""
    pins = yaml.safe_load((REPO / "template/pins.yml").read_text())
    assert {k for k in pins if k.endswith("_pin")} == set(GUIDE_PIN_NAMES)
    text = DBT_GUIDE.read_text()
    [sentence] = [
        ln for ln in text.splitlines() if ln.startswith("The scaffold pins are ")
    ]
    # one version in the sentence for each pin, so the sentence names no version that no pin backs
    assert len(re.findall(r"\d+\.\d+\.\d+", sentence)) == len(GUIDE_PIN_NAMES)
    for key, name in GUIDE_PIN_NAMES.items():
        pin = pins[key]["default"]
        # the version is not the start of a longer one: 2.0.1 must not match 2.0.11
        assert re.search(
            rf"(?<![\w-]){re.escape(name)} {re.escape(pin)}(?!\d)", sentence
        ), (name, pin)
    mssql, azure = (
        pins[k]["default"] for k in ("mssql_python_pin", "azure_identity_pin")
    )
    assert f"--with 'mssql-python=={mssql}' --with 'azure-identity=={azure}'" in text


SCAFFOLD_SCRIPTS = REPO / "template/project/scripts/scaffold"
# the owned scripts a project's ty gate could read, with the extra ty arguments of each
OWNED_SCRIPTS = {
    "guard": ("guard.py", []),
    "inputs": ("inputs.py", []),
    "sync_blocks": ("sync_blocks.py", []),
    "mutate": ("mutate.py", []),
    "dbt_gates": ("{% if 'dbt' in packs %}dbt_gates.py{% endif %}", []),
    # the warehouse clients are not in the dev environment; every other rule still applies
    "dbt_warehouse": (
        "{% if 'dbt' in packs and (dbt_billed_tier | default(false)) %}dbt_warehouse.py{% endif %}",
        ["--ignore", "import-not-found"],
    ),
    "dbt_jobs": (
        "{% if 'dbt' in packs and (orchestration | default('self-hosted')) == 'platform' %}dbt_jobs.py{% endif %}",
        [],
    ),
    "bump_tools": ("{% if 'python' in packs %}bump_tools.py{% endif %}", []),
}


@pytest.mark.matrix
@pytest.mark.parametrize(
    ("name", "args"), OWNED_SCRIPTS.items(), ids=list(OWNED_SCRIPTS)
)
def test_owned_scripts_pass_ty(name, args):
    """Hardening 47 (b): the template ships these scripts, so they pass the type checker it pins for projects."""
    script, extra = args
    path = SCAFFOLD_SCRIPTS / script
    assert path.is_file(), name
    ty = yaml.safe_load((REPO / "template/pins.yml").read_text())["ty_version"][
        "default"
    ]
    # FileNotFoundError without uvx: red, never skipped
    r = subprocess.run(
        ["uvx", f"ty@{ty}", "check", "--python", ".venv", *extra, str(path)],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def _is_subsequence(old: list[str], new: list[str]) -> bool:
    rest = iter(new)
    return all(p in rest for p in old)


def test_owned_patterns_are_append_only():
    """Review Minor 2 of v0.6.0 group B: a plain update rebuilds the adopt-day exclude of an older project from
    the owned list of this release, filtered to the paths of the old render (owned_exclude_regex). That rebuild
    equals the adopt-day line only if each owned pattern of the last release keeps its text and its order. An
    edited, removed or moved pattern makes every refresh say "not refreshed". A new pattern can go anywhere,
    because it matches no file of an older render."""
    prev = previous_tag()
    old = yaml.safe_load(
        subprocess.run(
            ["git", "show", f"{prev}:template/ownership.yml"],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )["owned"]
    new = ownership(None)["owned"]
    assert "scripts/scaffold/**" in old  # presence sibling: the released list is read
    assert [p for p in old if p not in new] == [], f"owned patterns of {prev} missing"
    assert _is_subsequence(old, new), f"owned patterns of {prev} changed order"


def test_the_update_skill_previews_before_it_updates():
    """Hardening 51: a person sees what changes, and says yes, before the update makes a branch."""
    text = (REPO / "skills/update-project/SKILL.md").read_text()
    step = text.split("\n8. ", 1)[1].split("\n9. ", 1)[0]
    command = "scaffold.py update --dest ."
    preview = step.index(f"{command} --dry-run`")
    question = step.index("Run this update?")
    real = step.index(f"{command}`")
    assert preview < step.index("nothing to update") < question < real
