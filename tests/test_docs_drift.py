"""Docs drift guard (spec §6, R5-M3): every `make <target>` and `/scaffold:<cmd>` in the docs resolves."""

import re

from helpers import REPO, render

# inline: `make ci`, `make test ARGS=x` (arguments after the target allowed)
MAKE_INLINE = re.compile(r"`make ([a-z0-9-]+)(?:\s[^`]*)?`")
# fenced / shell lines: "make ci", "$ make ci"
MAKE_LINE = re.compile(r"^\s*\$?\s*make ([a-z0-9-]+)", re.MULTILINE)
SKILL_REF = re.compile(r"/scaffold:([a-z-]+)")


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


def test_readme_docs_and_scaffold_doc_references_resolve(tmp_path):
    p = render(tmp_path / "p", sync=True)
    # the README documents both the rendered project's targets and this repo's own (make e2e, make audit)
    make_text = "\n".join(
        f.read_text() for f in [p / "Makefile", *p.glob("*.mk"), REPO / "Makefile"]
    )
    texts = {
        "README.md": (REPO / "README.md").read_text(),
        "docs/scaffold/about.md (rendered)": (p / "docs/scaffold/about.md").read_text(),
        **{str(d.relative_to(REPO)): d.read_text() for d in DOCS},
        **{str(s.relative_to(REPO)): s.read_text() for s in SKILLS},
    }
    assert (
        "docs/packs/python.md" in texts
    )  # presence sibling: the pack guides are in scope
    assert (
        "skills/adopt/SKILL.md" in texts
    )  # presence sibling: the plugin skills are in scope
    checked: set[str] = set()
    for name, text in texts.items():
        for target in make_targets(text):
            assert re.search(rf"^{re.escape(target)}:(?!=)", make_text, re.MULTILINE), (
                f"{name}: make {target}"
            )
            checked.add(target)
        for skill in SKILL_REF.findall(text):
            assert (REPO / "skills" / skill / "SKILL.md").exists(), (
                f"{name}: /scaffold:{skill}"
            )
    assert {"ci", "scaffold-ci", "scaffold-python-typecheck"} <= checked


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
