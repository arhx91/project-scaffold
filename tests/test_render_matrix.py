import itertools
import json
import re
import subprocess

import pytest
import yaml
from helpers import (
    ALLOWLIST,
    PERSONAL_MARKERS,
    REPO,
    ownership,
    render,
    rendered_files,
    spec_for,
)

TARGET = re.compile(r"^([A-Za-z0-9_.-]+):(?!=)", re.MULTILINE)


@pytest.fixture
def proj(tmp_path):
    return render(tmp_path / "p")


def test_no_duplicate_make_targets(proj):
    text = (proj / "Makefile").read_text()
    for mk in proj.glob("*.mk"):
        text += "\n" + mk.read_text()
    names = [m for m in TARGET.findall(text) if m != ".PHONY"]
    assert len(names) == len(set(names)), sorted(n for n in names if names.count(n) > 1)


def test_makefile_recipes_use_tabs(proj):
    for mk in [proj / "Makefile", *proj.glob("*.mk")]:
        for line in mk.read_text().splitlines():
            assert not line.startswith("    ") or line.strip().startswith("#"), (
                mk.name,
                line,
            )


def test_yaml_files_parse_and_lint(proj):
    files = [
        proj / ".pre-commit-config.yaml",
        proj / ".github/workflows/ci.yml",
        proj / ".github/dependabot.yml",
    ]
    for f in files:
        yaml.safe_load(f.read_text())
    subprocess.run(
        ["uv", "run", "yamllint", "-d", "relaxed", *map(str, files)], check=True
    )
    subprocess.run(
        ["uv", "run", "pre-commit", "validate-config", str(files[0])], check=True
    )


def test_workflow_linters(proj):
    wf = str(proj / ".github/workflows/ci.yml")
    subprocess.run(["uv", "run", "actionlint", wf], check=True)
    subprocess.run(
        [
            "uv",
            "run",
            "zizmor",
            "--offline",
            "--persona",
            "auditor",
            "--min-severity",
            "low",
            wf,
        ],
        check=True,
    )


def test_sync_gitignore_idempotent(proj):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sg", proj / "scripts/sync_gitignore.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    (proj / ".gitignore").write_text("node_modules/\n")
    mod.sync(proj)
    first = (proj / ".gitignore").read_text()
    mod.sync(proj)
    second = (proj / ".gitignore").read_text()
    assert first == second
    assert first.startswith("node_modules/\n") and ".review/" in first


def test_sync_gitignore_creates_missing_file(proj):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sg", proj / "scripts/sync_gitignore.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.sync(proj)
    assert "# >>> scaffold >>>" in (proj / ".gitignore").read_text()


def _sync_module(proj):
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "sg", proj / "scripts/sync_gitignore.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("a/\n# >>> scaffold >>>\nuser-added/\nb/\n", id="orphan-begin"),
        pytest.param("a/\n# <<< scaffold <<<\nuser-added/\n", id="orphan-end"),
        pytest.param(
            "a/\n# <<< scaffold <<<\nuser-added/\n# >>> scaffold >>>\nb/\n",
            id="reversed",
        ),
        pytest.param(
            "# >>> scaffold >>>\nx/\n# <<< scaffold <<<\n"
            "# >>> scaffold >>>\ny/\n# <<< scaffold <<<\n",
            id="duplicate-block",
        ),
    ],
)
def test_sync_gitignore_rejects_malformed_markers(proj, content):
    mod = _sync_module(proj)
    (proj / ".gitignore").write_text(content)
    with pytest.raises(SystemExit, match="malformed scaffold block"):
        mod.sync(proj)
    assert (proj / ".gitignore").read_text() == content


def test_constitution_rules_have_enforcement(proj):
    text = (proj / "docs/constitution.md").read_text()
    rules = text.split("## Rules", 1)[1].split("## Deliberate omissions", 1)[0]
    lines = [ln for ln in rules.splitlines() if ln.startswith("- **")]
    assert len(lines) >= 7
    assert all("Enforced by:" in ln for ln in lines)


def test_template_owned_rule_exempts_copier_update(proj):
    """copier update rewrites template-owned files; the rule must not forbid the update itself."""
    text = (proj / "docs/constitution.md").read_text()
    rule = [ln for ln in text.splitlines() if ln.startswith("- **Template-owned files")]
    assert len(rule) == 1  # presence sibling: the rule rendered
    assert "copier update" in rule[0]


def test_commit_rule_only_with_agent_layer(tmp_path):
    client_no = render(tmp_path / "a", audience="client", agent_layer=False)
    assert (
        "Claude does not commit" not in (client_no / "docs/constitution.md").read_text()
    )
    allowed = render(tmp_path / "b", claude_commits="allowed")
    assert (
        "Claude does not commit" not in (allowed / "docs/constitution.md").read_text()
    )
    never = render(tmp_path / "c", claude_commits="never")
    assert "Claude does not commit" in (never / "docs/constitution.md").read_text()


def test_scaffold_doc_names_commit(proj):
    answers = (proj / ".copier-answers.yml").read_text()
    commit = next(
        ln.split(":", 1)[1].strip()
        for ln in answers.splitlines()
        if ln.startswith("_commit:")
    )
    assert commit in (proj / "docs/scaffold.md").read_text()


def test_agent_layer_off_renders_no_agent_files(tmp_path):
    p = render(tmp_path / "c", audience="client", agent_layer=False)
    assert not (p / "CLAUDE.md").exists()
    assert not (p / ".claude").exists()


def test_agent_layer_on_renders_agent_files(tmp_path):  # presence sibling
    p = render(
        tmp_path / "c", audience="client", agent_layer=True, claude_commits="ask"
    )
    assert (p / "CLAUDE.md").exists() and (
        p / ".claude/skills/isolated-review/SKILL.md"
    ).exists()
    assert json.loads((p / ".claude/settings.json").read_text()) == {
        "permissions": {"ask": ["Bash(git commit *)"]}
    }


MATRIX = [
    *[
        {"audience": a, "agent_layer": True, "claude_commits": c, "observability": o}
        for a, c, o in itertools.product(
            ["personal", "client"],
            ["never", "ask", "allowed"],
            ["none", "logfire", "otel"],
        )
    ],
    *[
        {"audience": "client", "agent_layer": False, "observability": o}
        for o in ["none", "logfire", "otel"]
    ],
]


def test_matrix_size():
    assert len(MATRIX) == 21


@pytest.mark.parametrize(
    "answers", MATRIX, ids=lambda a: "-".join(str(v) for v in a.values())
)
def test_matrix_render(tmp_path, answers):
    p = render(tmp_path / "p", **answers)
    own = ownership()
    classes = {k: spec_for(v) for k, v in own.items()}
    for rel in rendered_files(p):
        hits = [k for k, s in classes.items() if s.match_file(rel)]
        assert len(hits) == 1, f"{rel}: {hits}"
    assert not any(classes["framework"].match_file(r) for r in rendered_files(p))
    answers_text = (p / ".copier-answers.yml").read_text()
    for q in ("python_version", "observability"):
        assert f"{q}:" in answers_text, (
            f"pack question {q} missing (silent !include miss?)"
        )
    adr = p / "docs/decisions/0001-logfire-sub-processor.md"
    if answers["audience"] == "client" and answers["observability"] == "logfire":
        assert adr.exists(), "client + logfire must render the egress ADR"
        assert "sub-processor" in adr.read_text()
    else:
        assert not adr.exists(), (
            "egress ADR only for client + logfire"
        )  # absence sibling
    scaffold_doc = (p / "docs/scaffold.md").read_text()
    assert str(REPO) not in scaffold_doc, (
        "local template path leaked into docs/scaffold.md"
    )
    assert "a local checkout of project-scaffold" in scaffold_doc  # presence sibling
    assert "`.copier-answers.yml`" in scaffold_doc
    if answers["agent_layer"]:
        assert "/scaffold:update-project" in scaffold_doc
    else:
        assert "/scaffold:" not in scaffold_doc  # tool-neutral repo: no plugin commands
        assert "uvx copier@" in scaffold_doc
    if answers["audience"] == "client":
        for rel in rendered_files(p):
            if rel == ".copier-answers.yml":
                # tests render from the local checkout by construction; scaffold.py refuses that for real
                # client renders, so there _src_path is the public GitHub handle (spec §6, R5-I5)
                continue
            low = (p / rel).read_text(errors="ignore").lower()
            for a in ALLOWLIST:
                low = low.replace(a, "")
            assert not [m for m in PERSONAL_MARKERS if m in low], rel


def test_makefile_has_pinned_hooks_target(proj):
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())[
        "pre_commit_version"
    ]["default"]
    text = (proj / "Makefile").read_text()
    assert re.search(r"^hooks: .*## ", text, re.MULTILINE), (
        "hooks target missing or not in make help"
    )
    assert f"\tuvx pre-commit@{pin} install\n" in text


@pytest.mark.parametrize(
    ("src", "shown"),
    [
        ("gh:arhx91/project-scaffold", "`gh:arhx91/project-scaffold`"),
        (
            "https://github.com/arhx91/project-scaffold.git",
            "`https://github.com/arhx91/project-scaffold.git`",
        ),
        (
            "git@github.com:arhx91/project-scaffold.git",
            "`git@github.com:arhx91/project-scaffold.git`",
        ),
        ("/home/someone/src/project-scaffold", "a local checkout of project-scaffold"),
        # prefix, not substring: a local path containing "git@" stays local
        (
            "/home/someone/git@work/project-scaffold",
            "a local checkout of project-scaffold",
        ),
    ],
)
def test_scaffold_doc_src_path_only_when_remote(src, shown):
    import jinja2

    tmpl = jinja2.Template(
        (REPO / "template/project/docs/scaffold.md.jinja").read_text()
    )
    out = tmpl.render(
        _copier_answers={"_src_path": src, "_commit": "v1.0.0"},
        packs=["python"],
        agent_layer=True,
        claude_commits="never",
        copier_version="9.18.2",
        remote_src_prefixes=yaml.safe_load((REPO / "template/pins.yml").read_text())[
            "remote_src_prefixes"
        ]["default"],
    )
    assert shown in out
    assert "/home/someone" not in out


def test_scripts_ruff_format_stable_under_newer_project_python(proj):
    """PEP 723 scripts run under their own requires-python (>=3.11): a project on 3.14 must not
    make ruff rewrite them into 3.14-only syntax (PEP 758 unparenthesised except)."""
    pin = yaml.safe_load((REPO / "template/pins.yml").read_text())["ruff_version"][
        "default"
    ]
    (proj / "pyproject.toml").write_text(
        '[project]\nname = "p"\nversion = "0"\nrequires-python = ">=3.14"\n'
    )
    scripts = sorted(str(p.relative_to(proj)) for p in (proj / "scripts").glob("*.py"))
    assert "scripts/guard.py" in scripts  # presence sibling: the check saw guard.py
    r = subprocess.run(
        ["uvx", f"ruff@{pin}", "format", "--check", *scripts],
        cwd=proj,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout + r.stderr


def test_rendered_ci_uses_pinned_runner(proj):
    image = yaml.safe_load((REPO / "template/pins.yml").read_text())["runner_image"][
        "default"
    ]
    assert f"runs-on: {image}\n" in (proj / ".github/workflows/ci.yml").read_text()
