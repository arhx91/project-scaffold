import itertools
import json
import re
import subprocess

import pytest
import yaml
from helpers import (
    ALLOWLIST,
    MANAGED,
    PERSONAL_MARKERS,
    REPO,
    ownership,
    remote_src_prefixes,
    render,
    rendered_files,
    spec_for,
    sync_blocks,
)

TARGET = re.compile(r"^([A-Za-z0-9_.-]+):(?!=)", re.MULTILINE)
SCAFFOLD_CI_PREREQS = [
    "scaffold-lint",
    "scaffold-typecheck",
    "scaffold-test",
    "scaffold-guard",
    "scaffold-audit",
]
ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)\s*[:+?]?=", re.MULTILINE)


@pytest.fixture
def proj(tmp_path):
    return render(tmp_path / "p", sync=True)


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


@pytest.fixture(scope="module")
def core_proj(tmp_path_factory):
    return render(tmp_path_factory.mktemp("core") / "p", sync=True, packs=[])


@pytest.mark.parametrize("which", ["proj", "core_proj"])
def test_yaml_files_parse_and_lint(which, request):
    project = request.getfixturevalue(which)
    files = [
        project / ".pre-commit-config.yaml",
        project / ".github/workflows/scaffold-ci.yml",
        project / ".github/dependabot.yml",
    ]
    for f in files:
        yaml.safe_load(f.read_text())
    subprocess.run(
        ["uv", "run", "yamllint", "-d", "relaxed", *map(str, files)], check=True
    )
    subprocess.run(
        ["uv", "run", "pre-commit", "validate-config", str(files[0])], check=True
    )


@pytest.mark.parametrize("which", ["proj", "core_proj"])
def test_workflow_linters(which, request):
    project = request.getfixturevalue(which)
    wf = str(project / ".github/workflows/scaffold-ci.yml")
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


def test_constitution_rules_have_enforcement(proj):
    text = (proj / "docs/scaffold/constitution.md").read_text()
    rules = text.split("## Rules", 1)[1].split("## Deliberate omissions", 1)[0]
    lines = [ln for ln in rules.splitlines() if ln.startswith("- **")]
    assert len(lines) >= 7
    assert all("Enforced by:" in ln for ln in lines)


def test_template_owned_rule_exempts_copier_update(proj):
    """copier update rewrites template-owned files; the rule must not forbid the update itself."""
    text = (proj / "docs/scaffold/constitution.md").read_text()
    rule = [ln for ln in text.splitlines() if ln.startswith("- **Owned scaffold files")]
    assert len(rule) == 1  # presence sibling: the rule rendered
    assert "copier update" in rule[0] and "Dependabot" in rule[0]


def test_commit_rule_only_with_agent_layer(tmp_path):
    client_no = render(tmp_path / "a", audience="client", agent_layer=False)
    assert (
        "Claude does not commit"
        not in (client_no / "docs/scaffold/constitution.md").read_text()
    )
    allowed = render(tmp_path / "b", claude_commits="allowed")
    assert (
        "Claude does not commit"
        not in (allowed / "docs/scaffold/constitution.md").read_text()
    )
    never = render(tmp_path / "c", claude_commits="never")
    assert (
        "Claude does not commit"
        in (never / "docs/scaffold/constitution.md").read_text()
    )


def test_scaffold_doc_names_commit(proj):
    answers = (proj / ".copier-answers.scaffold.yml").read_text()
    commit = next(
        ln.split(":", 1)[1].strip()
        for ln in answers.splitlines()
        if ln.startswith("_commit:")
    )
    assert commit in (proj / "docs/scaffold/about.md").read_text()


def test_agent_layer_off_renders_no_agent_files(tmp_path):
    p = render(tmp_path / "c", sync=True, audience="client", agent_layer=False)
    assert not (p / "CLAUDE.md").exists()
    assert not (p / ".claude").exists()


def test_agent_layer_on_renders_agent_files(tmp_path):  # presence sibling
    p = render(
        tmp_path / "c",
        sync=True,
        audience="client",
        agent_layer=True,
        claude_commits="ask",
    )
    assert (p / "CLAUDE.md").exists() and (
        p / ".claude/skills/isolated-review/SKILL.md"
    ).exists()
    assert json.loads((p / ".claude/settings.json").read_text()) == {
        "permissions": {"ask": ["Bash(git commit *)"]}
    }


def test_rendered_block_sources_sync_cleanly(tmp_path):
    p = render(tmp_path / "p")
    assert [
        m for m in MANAGED if (p / m).exists()
    ] == []  # copier renders no managed file
    assert sync_blocks(p) == []
    first = {m: (p / m).read_bytes() for m in MANAGED}
    assert (
        sync_blocks(p) == [] and {m: (p / m).read_bytes() for m in MANAGED} == first
    )  # idempotent
    make = (p / "Makefile").read_text()
    assert (
        "ci: scaffold-ci" in make
        and "# >>> scaffold:core >>>\n-include scaffold.mk\n" in make
    )
    gitignore = (p / ".gitignore").read_text()
    assert (
        "# >>> scaffold:core >>>" in gitignore
        and "# >>> scaffold:python >>>\n.venv/" in gitignore
    )
    dry = subprocess.run(
        ["make", "-n", "ci"], cwd=p, capture_output=True, text=True, check=True
    ).stdout
    assert (
        "uv run --script scripts/scaffold/guard.py" in dry
    )  # the alias reaches scaffold.mk through the block


def test_agent_layer_off_keeps_a_team_claude_md(tmp_path):
    p = render(tmp_path / "c", audience="client", agent_layer=False)
    (p / "CLAUDE.md").write_text("# Team notes\n")
    sync_blocks(p)
    assert (p / "CLAUDE.md").read_text() == "# Team notes\n"
    assert not (p / ".claude").exists()
    assert (p / "Makefile").exists()  # presence sibling: sync ran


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
    *[
        {
            "packs": [],
            "audience": "client",
            "agent_layer": a,
            **({"claude_commits": "never"} if a else {}),
        }
        for a in (True, False)
    ],
]


def test_matrix_size():
    assert len(MATRIX) == 23


@pytest.mark.parametrize(
    "answers", MATRIX, ids=lambda a: "-".join(str(v) for v in a.values())
)
def test_matrix_render(tmp_path, answers):
    p = render(tmp_path / "p", **answers)
    classes = {k: spec_for(v) for k, v in ownership().items()}

    def hits(rel):
        return [k for k, s in classes.items() if s.match_file(rel)]

    copier_files = rendered_files(p)
    for rel in copier_files:
        assert hits(rel) in (["owned"], ["seed"]), (
            f"{rel}: {hits(rel)}"
        )  # copier renders owned and seed only
    assert {h for rel in copier_files for h in hits(rel)} == {"owned", "seed"}
    sync_blocks(p)
    for rel in rendered_files(p):
        assert len(hits(rel)) == 1, f"{rel}: {hits(rel)}"
    assert any(
        hits(rel) == ["managed"] for rel in rendered_files(p)
    )  # presence: sync wrote managed files
    answers_text = (p / ".copier-answers.scaffold.yml").read_text()
    if "python" in answers.get("packs", ["python"]):
        for q in ("python_version", "observability"):
            assert f"{q}:" in answers_text, (
                f"pack question {q} missing (silent !include miss?)"
            )
    adr = p / "docs/decisions/0001-logfire-sub-processor.md"
    if answers["audience"] == "client" and answers.get("observability") == "logfire":
        assert adr.exists(), "client + logfire must render the egress ADR"
        assert "sub-processor" in adr.read_text()
    else:
        assert not adr.exists(), (
            "egress ADR only for client + logfire"
        )  # absence sibling
    scaffold_doc = (p / "docs/scaffold/about.md").read_text()
    assert str(REPO) not in scaffold_doc, (
        "local template path leaked into docs/scaffold/about.md"
    )
    assert "a local checkout of project-scaffold" in scaffold_doc  # presence sibling
    assert "`.copier-answers.scaffold.yml`" in scaffold_doc
    if answers["agent_layer"]:
        assert "/scaffold:update-project" in scaffold_doc
    else:
        assert "/scaffold:" not in scaffold_doc  # tool-neutral repo: no plugin commands
        assert "uvx copier@" in scaffold_doc
    if answers["audience"] == "client":
        for rel in rendered_files(p):
            if rel == ".copier-answers.scaffold.yml":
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
    text = (proj / "scaffold.mk").read_text()
    assert re.search(r"^scaffold-hooks: .*## ", text, re.MULTILINE), (
        "scaffold-hooks target missing or not in make scaffold-help"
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
        (REPO / "template/project/docs/scaffold/about.md.jinja").read_text()
    )
    out = tmpl.render(
        _copier_answers={"_src_path": src, "_commit": "v1.0.0"},
        packs=["python"],
        agent_layer=True,
        claude_commits="never",
        copier_version="9.18.2",
        remote_src_prefixes=remote_src_prefixes(),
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
    scripts = sorted(
        str(p.relative_to(proj)) for p in (proj / "scripts/scaffold").glob("*.py")
    )
    assert (
        "scripts/scaffold/guard.py" in scripts
    )  # presence sibling: the check saw guard.py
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
    assert (
        f"runs-on: {image}\n"
        in (proj / ".github/workflows/scaffold-ci.yml").read_text()
    )


def test_scaffold_mk_targets_and_variables_are_namespaced(proj):
    text = (proj / "scaffold.mk").read_text()
    targets = [t for t in TARGET.findall(text) if t != ".PHONY"]
    assert (
        "scaffold-python-lint" in targets
    )  # presence sibling: the pack fragment was included
    assert [t for t in targets if not t.startswith("scaffold-")] == []
    assert [v for v in ASSIGN.findall(text) if not v.startswith("SCAFFOLD_")] == []
    ci = next(ln for ln in text.splitlines() if ln.startswith("scaffold-ci:"))
    assert ci.split(":", 1)[1].split("##")[0].split() == SCAFFOLD_CI_PREREQS


def test_answers_file_is_namespaced(proj):
    assert (proj / ".copier-answers.scaffold.yml").is_file()
    assert not (proj / ".copier-answers.yml").exists()


def test_wording_names_scaffold_targets(proj):
    constitution = (proj / "docs/scaffold/constitution.md").read_text()
    assert (
        "gate(make scaffold-ci)" in constitution
        and "gate(make scaffold-guard)" in constitution
    )
    assert "`make ci`" not in constitution and "gate(make ci)" not in constitution
    claude = (proj / "CLAUDE.md").read_text()
    assert "`make scaffold-help`" in claude and "`make scaffold-ci`" in claude
    assert "@docs/scaffold/constitution.md" in claude
    assert (
        "`make scaffold-ci`" in (proj / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    )


def test_decisions_dir_moves_the_ledger_and_its_references(tmp_path):
    p = render(
        tmp_path / "p",
        sync=True,
        decisions_dir="docs/adr",
        audience="client",
        agent_layer=True,
        claude_commits="never",
        observability="logfire",
    )
    assert (p / "docs/adr/_template.md").is_file() and (
        p / "docs/adr/0001-logfire-sub-processor.md"
    ).is_file()
    assert not (p / "docs/decisions").exists()
    assert (
        "**Decisions go in `docs/adr/`;"
        in (p / "docs/scaffold/constitution.md").read_text()
    )
    assert "`docs/adr/` updated" in (p / ".github/PULL_REQUEST_TEMPLATE.md").read_text()
    assert "decisions_dir: docs/adr" in (p / ".copier-answers.scaffold.yml").read_text()


def test_existing_team_adr_template_survives_a_copy(tmp_path):
    dst = tmp_path / "team"
    (dst / "docs/adr").mkdir(parents=True)
    (dst / "docs/adr/_template.md").write_text("mine\n")
    render(dst, decisions_dir="docs/adr")
    assert (dst / "docs/adr/_template.md").read_text() == "mine\n"
    assert (
        dst / "docs/handovers/_template.md"
    ).is_file()  # presence sibling: the copy ran


CORE_NA = [
    "scaffold-core-lint-na",
    "scaffold-core-typecheck-na",
    "scaffold-core-test-na",
]


def test_zero_pack_render_has_the_core_na_stubs(tmp_path):
    p = render(tmp_path / "p", sync=True, packs=[])
    mk = (p / "scaffold.mk").read_text()
    for t in CORE_NA:
        assert re.search(rf"^{t}: .*## ", mk, re.MULTILINE), t
    out = subprocess.run(
        ["make", "scaffold-lint", "scaffold-typecheck", "scaffold-test"],
        cwd=p,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.count("no stack pack selected") == 3
    omissions = (
        (p / "docs/scaffold/constitution.md")
        .read_text()
        .split("## Deliberate omissions", 1)[1]
    )
    assert all(f"`{t}`" in omissions for t in CORE_NA)
    assert "packs: none (core only)" in (p / "docs/scaffold/about.md").read_text()


def test_python_render_has_no_core_na_stubs(proj):  # absence sibling
    mk = (proj / "scaffold.mk").read_text()
    assert "scaffold-python-lint" in mk  # presence: this is a python render
    assert [t for t in CORE_NA if t in mk] == []
    assert "-na`" not in (proj / "docs/scaffold/constitution.md").read_text()


def test_zero_pack_render_passes_the_guard(tmp_path):
    p = render(tmp_path / "p", sync=True, packs=[])
    subprocess.run(["git", "init", "-q"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    r = subprocess.run(
        ["uv", "run", "--script", "scripts/scaffold/guard.py"],
        cwd=p,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == 0, r.stdout
