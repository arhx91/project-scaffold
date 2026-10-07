"""Docs drift guard (spec §6, R5-M3): every `make <target>` and `/scaffold:<cmd>` in the docs resolves."""

import re

from helpers import BILLED_ANSWERS, DBT_ANSWERS, PLATFORM_ANSWERS, REPO, render

# inline: `make ci`, `make test ARGS=x` (arguments after the target allowed)
MAKE_INLINE = re.compile(r"`make ([a-z0-9-]+)(?:\s[^`]*)?`")
# fenced / shell lines: "make ci", "$ make ci"
MAKE_LINE = re.compile(r"^\s*\$?\s*make ([a-z0-9-]+)", re.MULTILINE)
SKILL_REF = re.compile(r"/scaffold:([a-z-]+)")


TARGET_DEF = re.compile(r"^([a-z0-9-]+):(?!=)", re.MULTILINE)
FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.MULTILINE | re.DOTALL)
DOCS = sorted(
    p
    for p in (REPO / "docs").rglob("*.md")
    if "decisions" not in p.relative_to(REPO / "docs").parts
)

SKILLS = sorted((REPO / "skills").glob("*/SKILL.md"))


def make_targets(text: str) -> list[str]:
    """Inline `make x` anywhere; bare `make x` lines only inside fenced code, so prose ("make sure") is no target."""
    return MAKE_INLINE.findall(text) + MAKE_LINE.findall("\n".join(FENCE.findall(text)))


# the texts that describe the dbt pack: their targets resolve against the union of a billed render and a platform
# render (v0.4.2): the two tiers exclude each other, and together their targets are a superset of the free render's;
# every other text against the core (python) render, so a core-only doc that names a dbt-only target fails
DBT_TEXTS = {
    "docs/packs/dbt.md",
    "skills/adopt/SKILL.md",
    "skills/update-project/SKILL.md",
}


def _targets(root, *extra) -> str:
    return "\n".join(
        f.read_text() for f in [root / "Makefile", *root.glob("*.mk"), *extra]
    )


def test_readme_docs_and_scaffold_doc_references_resolve(tmp_path):
    p = render(tmp_path / "p", sync=True)
    dbt = render(tmp_path / "d", sync=True, **BILLED_ANSWERS)
    # the README documents both the rendered project's targets and this repo's own (make e2e, make audit)
    core_make = _targets(p, REPO / "Makefile")
    platform = render(tmp_path / "pl", sync=True, **PLATFORM_ANSWERS)
    billed_make = _targets(dbt, REPO / "Makefile")
    dbt_make = billed_make + "\n" + _targets(platform)
    assert "scaffold-dbt-jobs-plan" in set(TARGET_DEF.findall(_targets(platform)))
    assert not re.search(
        r"^scaffold-dbt-bouncer-baseline:", core_make, re.MULTILINE
    )  # the lists differ
    free = _targets(render(tmp_path / "f", sync=True, **DBT_ANSWERS))
    free_targets = set(TARGET_DEF.findall(free))
    assert "scaffold-dbt-typecheck" in free_targets  # presence sibling
    assert free_targets <= set(TARGET_DEF.findall(billed_make))  # billed is a superset
    texts = {
        "README.md": (REPO / "README.md").read_text(),
        "docs/scaffold/about.md (rendered)": (p / "docs/scaffold/about.md").read_text(),
        **{str(d.relative_to(REPO)): d.read_text() for d in DOCS},
        **{str(s.relative_to(REPO)): s.read_text() for s in SKILLS},
    }
    assert (
        "docs/packs/python.md" in texts
    )  # presence sibling: the pack guides are in scope
    assert DBT_TEXTS <= set(
        texts
    )  # presence sibling: the dbt texts and the plugin skills are in scope
    checked: dict[str, set[str]] = {"core": set(), "dbt": set()}
    for name, text in texts.items():
        kind, make_text = (
            ("dbt", dbt_make) if name in DBT_TEXTS else ("core", core_make)
        )
        for target in make_targets(text):
            assert re.search(rf"^{re.escape(target)}:(?!=)", make_text, re.MULTILINE), (
                f"{name}: make {target} ({kind} render)"
            )
            checked[kind].add(target)
        for skill in SKILL_REF.findall(text):
            assert (REPO / "skills" / skill / "SKILL.md").exists(), (
                f"{name}: /scaffold:{skill}"
            )
    assert {"ci", "scaffold-ci", "scaffold-python-typecheck"} <= checked["core"]
    assert {
        "scaffold-guard",
        "scaffold-dbt-bouncer-baseline",
        "scaffold-dbt-guard",
        "scaffold-dbt-warehouse",
        "scaffold-dbt-jobs-plan",
        "scaffold-dbt-jobs-sync",
    } <= checked["dbt"]


def test_make_patterns_cover_inline_args_and_fenced_lines_but_not_prose():
    text = "Run `make test ARGS=x`.\n```sh\n$ make lint\nmake ci\n```\nmake sure it works\nnot make-believe\n"
    assert sorted(make_targets(text)) == ["ci", "lint", "test"]


def test_docs_name_the_isolated_review_skill(tmp_path):
    # Claude Code's bundled /review alias shadows a project skill named `review`; an old name
    # may appear only on a line that explains the rename (i.e. also names the new one)
    p = render(tmp_path / "p", sync=True)
    texts = {
        "CLAUDE.md": (p / "CLAUDE.md").read_text(),
        "README.md": (REPO / "README.md").read_text(),
        "update-project": (REPO / "skills/update-project/SKILL.md").read_text(),
    }
    old = ("`/review`", "skills/review/", "skills/review-personal/")
    for name, text in texts.items():
        assert "isolated-review" in text, name  # presence sibling
        for line in text.splitlines():
            if any(o in line for o in old):
                assert "isolated-review" in line, f"{name}: {line}"
