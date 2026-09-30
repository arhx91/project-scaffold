import subprocess

import pytest
from helpers import REPO, load_module

bt = load_module(
    REPO
    / "template/project/scripts/scaffold/{% if 'python' in packs %}bump_tools.py{% endif %}",
    "bump_tools",
)
LOCK = 'version = 1\n\n[[package]]\nname = "ruff"\nversion = "{ruff}"\n\n[[package]]\nname = "ty"\nversion = "{ty}"\n'


@pytest.mark.parametrize(
    ("locked", "pin", "want"),
    [
        ("0.16.9", "0.17.0", ["ruff==0.17.0"]),
        ("0.16.9", "0.16.9", []),
        ("0.18.0", "0.17.0", []),
    ],
    ids=["below-bumps", "equal-skips", "hand-bumped-never-downgraded"],
)
def test_plan_bumps_only_upward(locked, pin, want):
    assert bt.plan(LOCK.format(ruff=locked, ty="0.0.84"), {"ruff": pin}) == want


def test_a_tool_missing_from_the_lock_is_not_re_added():
    assert bt.plan("version = 1\n", {"ty": "0.0.90"}) == []


def test_main_runs_uv_add_for_the_bumps_only(tmp_path, monkeypatch, capsys):
    (tmp_path / "uv.lock").write_text(LOCK.format(ruff="0.16.9", ty="0.1.0"))
    monkeypatch.chdir(tmp_path)
    ran = []
    monkeypatch.setattr(
        bt.subprocess,
        "run",
        lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0),
    )
    assert bt.main(["ruff==0.17.0", "ty==0.0.84"]) == 0
    assert ran == [["uv", "add", "--dev", "ruff==0.17.0"]]
    assert "ty: locked 0.1.0 >= pin 0.0.84, not downgraded" in capsys.readouterr().out


def test_unknown_tool_refused(capsys):
    assert bt.main(["black==24.1.0"]) == 2
    assert "unknown tool" in capsys.readouterr().err
