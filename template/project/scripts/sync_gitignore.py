# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Rewrite the scaffold block in .gitignore from scripts/gitignore.lines (idempotent)."""

from pathlib import Path

BEGIN, END = "# >>> scaffold >>>", "# <<< scaffold <<<"


def sync(root: Path) -> None:
    lines = [ln for ln in (root / "scripts/gitignore.lines").read_text().splitlines() if ln.strip()]
    target = root / ".gitignore"
    text = target.read_text() if target.exists() else ""
    block = "\n".join([BEGIN, *lines, END])
    n_begin, n_end = text.count(BEGIN), text.count(END)
    if (n_begin, n_end) not in {(0, 0), (1, 1)} or text.find(END) < text.find(BEGIN):
        raise SystemExit(
            "scripts/sync_gitignore.py: .gitignore has a malformed scaffold block; fix the markers and re-run"
        )
    if n_begin:
        head, rest = text.split(BEGIN, 1)
        _, tail = rest.split(END, 1)
        text = head + block + tail
    else:
        text = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block + "\n"
    target.write_text(text)


if __name__ == "__main__":
    sync(Path.cwd())
