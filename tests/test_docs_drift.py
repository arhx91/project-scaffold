"""Docs drift guard (spec §6, R5-M3): every `make <target>` and `/scaffold:<cmd>` in the docs resolves."""

import re

from helpers import REPO, render

# inline: `make ci`, `make test ARGS=x` (arguments after the target allowed)
MAKE_INLINE = re.compile(r"`make ([a-z0-9-]+)(?:\s[^`]*)?`")
# fenced / shell lines: "make ci", "$ make ci"
MAKE_LINE = re.compile(r"^\s*\$?\s*make ([a-z0-9-]+)", re.MULTILINE)
SKILL_REF = re.compile(r"/scaffold:([a-z-]+)")


def make_targets(text: str) -> list[str]:
    return MAKE_INLINE.findall(text) + MAKE_LINE.findall(text)


def test_readme_and_scaffold_doc_references_resolve(tmp_path):
    p = render(tmp_path / "p")
    # the README documents both the rendered project's targets and this repo's own (make e2e, make audit)
    make_text = "\n".join(
        f.read_text() for f in [p / "Makefile", *p.glob("*.mk"), REPO / "Makefile"]
    )
    texts = {
        "README.md": (REPO / "README.md").read_text(),
        "docs/scaffold.md": (p / "docs/scaffold.md").read_text(),
    }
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
    # presence sibling: the guard saw the one target every doc names
    assert "ci" in checked


def test_make_patterns_cover_inline_args_and_fenced_lines():
    text = (
        "Run `make test ARGS=x`.\n```sh\n$ make lint\nmake ci\n```\nnot make-believe\n"
    )
    assert sorted(make_targets(text)) == ["ci", "lint", "test"]


def test_docs_name_the_isolated_review_skill(tmp_path):
    # Claude Code's bundled /review alias shadows a project skill named `review`; an old name
    # may appear only on a line that explains the rename (i.e. also names the new one)
    p = render(tmp_path / "p")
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
