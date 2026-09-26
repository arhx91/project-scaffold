import importlib.util
import json
import subprocess

import pytest
from helpers import REPO, render

spec = importlib.util.spec_from_file_location("scaffold", REPO / "scripts/scaffold.py")
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)
PACKS = REPO / "template/packs"
OK = {
    "project_name": "My Demo_Proj",
    "packs": ["python"],
    "audience": "personal",
    "python_version": "3.12",
    "observability": "none",
}


def test_derive_names():
    assert sc.derive_names("My Demo_Proj") == ("my-demo-proj", "my_demo_proj")


def test_valid_answers_pass():
    assert sc.validate(OK, PACKS) == []


def test_unknown_pack_refused():
    assert sc.validate({**OK, "packs": ["cobol"]}, PACKS)


def test_overlay_requires_agent_layer():
    bad = {**OK, "audience": "client", "agent_layer": False, "personal_overlay": True}
    assert any("agent_layer" in e for e in sc.validate(bad, PACKS))
    good = {
        **OK,
        "audience": "client",
        "agent_layer": True,
        "claude_commits": "never",
        "personal_overlay": True,
    }
    assert sc.validate(good, PACKS) == []


def test_claude_commits_only_with_agent_layer():
    assert sc.validate(
        {**OK, "audience": "client", "agent_layer": False, "claude_commits": "never"},
        PACKS,
    )


def test_bootstrap_command_and_marker_gate(tmp_path):
    cmds = sc.bootstrap_commands(OK, PACKS, tmp_path)
    assert cmds == [
        (
            tmp_path,
            [
                "uv",
                "init",
                "--package",
                "--bare",
                "--name",
                "my_demo_proj",
                "--python",
                "3.12",
            ],
        ),
        (tmp_path, ["uv", "python", "pin", "3.12"]),
        (tmp_path, ["mkdir", "-p", "src/my_demo_proj"]),
        (tmp_path, ["touch", "src/my_demo_proj/__init__.py"]),
    ]
    (tmp_path / "pyproject.toml").write_text("")
    assert sc.bootstrap_commands(OK, PACKS, tmp_path) == []


def test_copier_argv_exact(tmp_path):
    argv = sc.copier_argv(
        tmp_path / "a.json",
        tmp_path / "d",
        ref="v0.1.0",
        src="gh:arhx91/project-scaffold",
    )
    assert argv == [
        "uvx",
        "copier@9.18.2",
        "copy",
        "--trust",
        "--defaults",
        "--data-file",
        str(tmp_path / "a.json"),
        "--vcs-ref",
        "v0.1.0",
        "gh:arhx91/project-scaffold",
        str(tmp_path / "d"),
    ]
    assert "--overwrite" not in argv


def test_personal_review_skill_derived_from_rendered(tmp_path):
    p = render(tmp_path / "p")
    text = (p / ".claude/skills/isolated-review/SKILL.md").read_text()
    out = sc.personal_review_skill(text, "some-model")
    assert "name: isolated-review-personal" in out and "model: some-model" in out
    assert out.split("---", 2)[2] == text.split("---", 2)[2]


def test_overlay_only_written_when_requested(tmp_path):
    p = render(
        tmp_path / "p", audience="client", agent_layer=True, claude_commits="never"
    )
    assert sc.write_overlay(p, None) == []
    written = sc.write_overlay(p, "some-model")
    assert written == [p / ".claude/skills/isolated-review-personal/SKILL.md"]


BAD_NAMES = ["My.Proj", "3d-app", "", "My  Demo", "My Demo ", "my\tproj", "class"]


@pytest.mark.parametrize("name", BAD_NAMES)
def test_bad_project_names_refused(name):
    assert sc.validate({**OK, "project_name": name}, PACKS)


def test_good_project_name_accepted():
    assert sc.validate({**OK, "project_name": "My Demo_Proj"}, PACKS) == []
    assert sc.validate({**OK, "project_name": "my-proj"}, PACKS) == []


def test_derive_names_matches_copier_expression():
    # copier.yml: project_name | lower | replace(' ', '-') | replace('_', '-')
    assert sc.derive_names("My  Demo") == ("my--demo", "my__demo")
    assert sc.derive_names("My Demo ") == ("my-demo-", "my_demo_")


def test_personal_review_skill_crlf_raises():
    with pytest.raises(ValueError, match="isolated-review-personal"):
        sc.personal_review_skill("---\r\nname: isolated-review\r\n---\r\nbody\r\n", "m")


def test_personal_audience_refuses_agent_layer_false():
    errs = sc.validate({**OK, "agent_layer": False}, PACKS)
    assert any("agent layer" in e for e in errs)
    assert sc.validate({**OK, "agent_layer": True}, PACKS) == []


def test_client_agent_layer_defaults_true():
    assert (
        sc.validate({**OK, "audience": "client", "claude_commits": "never"}, PACKS)
        == []
    )


def test_write_overlay_missing_skill_exits(tmp_path):
    with pytest.raises(SystemExit, match="agent layer off"):
        sc.write_overlay(tmp_path, "some-model")


def test_copier_data_strips_skill_only_keys():
    data = sc.copier_data({**OK, "personal_overlay": True, "run_ci": True})
    assert "personal_overlay" not in data and "run_ci" not in data
    assert data == OK


def _answers_file(tmp_path):
    f = tmp_path / "answers.json"
    f.write_text(json.dumps(OK))
    return f


def test_failed_step_removes_answers_file(tmp_path, monkeypatch):
    def boom(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(sc.subprocess, "run", boom)
    dest = tmp_path / "proj"
    with pytest.raises(subprocess.CalledProcessError):
        sc.main(
            [
                "new",
                "--answers",
                str(_answers_file(tmp_path)),
                "--dest",
                str(dest),
                "--ref",
                "HEAD",
            ]
        )
    assert not (tmp_path / ".proj-answers.json").exists()


def test_relative_dest_is_resolved(tmp_path, monkeypatch, capsys):
    (tmp_path / "proj").mkdir()
    monkeypatch.chdir(tmp_path / "proj")
    af = _answers_file(tmp_path)
    assert (
        sc.main(
            ["new", "--answers", str(af), "--dest", ".", "--ref", "HEAD", "--dry-run"]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert f"{tmp_path.resolve()}/.proj-answers.json" in out
    assert ".-answers.json" not in out


def test_relative_local_src_is_resolved(tmp_path, monkeypatch, capsys):
    # copier runs with cwd=dest.parent, so a relative --src must be made absolute first
    (tmp_path / "work/tmpl").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "work")
    af = _answers_file(tmp_path)
    dest = tmp_path / "elsewhere/proj"
    argv = ["new", "--answers", str(af), "--dest", str(dest), "--ref", "HEAD"]
    assert sc.main([*argv, "--src", "tmpl", "--dry-run"]) == 0
    copier_line = next(
        ln for ln in capsys.readouterr().out.splitlines() if "copier@" in ln
    )
    assert f" {(tmp_path / 'work/tmpl').resolve()} " in copier_line
    assert " tmpl " not in copier_line


def test_personal_skill_subcommand_writes_overlay(tmp_path, monkeypatch):
    p = render(
        tmp_path / "p", audience="client", agent_layer=True, claude_commits="never"
    )
    target = p / ".claude/skills/isolated-review-personal/SKILL.md"
    assert not target.exists()
    monkeypatch.chdir(p)  # update-project calls it with --dest .
    assert sc.main(["personal-skill", "--dest", "."]) == 0
    model = json.loads((REPO / "overlay/personal/config.json").read_text())[
        "review_model"
    ]
    assert f"model: {model}" in target.read_text()


CLIENT = {**OK, "audience": "client", "agent_layer": True, "claude_commits": "never"}


def _run_new(tmp_path, answers: dict, src: str, *extra: str) -> int:
    af = tmp_path / "answers.json"
    af.write_text(json.dumps(answers))
    argv = ["new", "--answers", str(af), "--dest", str(tmp_path / "d"), "--ref", "HEAD"]
    return sc.main([*argv, "--src", src, "--dry-run", *extra])


def test_client_render_from_local_src_refused(tmp_path, capsys):
    assert _run_new(tmp_path, CLIENT, str(REPO)) == 2
    assert (
        "client projects must be rendered from the published template"
        in capsys.readouterr().err
    )


def test_personal_render_from_local_src_accepted(
    tmp_path, capsys
):  # sibling: only client is refused
    assert _run_new(tmp_path, OK, str(REPO)) == 0
    assert str(REPO) in capsys.readouterr().out


def test_client_render_from_published_src_accepted(
    tmp_path, capsys
):  # sibling: remote src is fine
    assert _run_new(tmp_path, CLIENT, "gh:arhx91/project-scaffold") == 0
    assert "gh:arhx91/project-scaffold" in capsys.readouterr().out


def test_client_render_from_local_src_allowed_with_flag(tmp_path, monkeypatch, capsys):
    # testing escape hatch; sibling test_client_render_from_local_src_refused covers no flag
    (tmp_path / "work/tmpl").mkdir(parents=True)
    monkeypatch.chdir(tmp_path / "work")
    assert _run_new(tmp_path, CLIENT, "tmpl", "--allow-local-src") == 0
    copier_line = next(
        ln for ln in capsys.readouterr().out.splitlines() if "copier@" in ln
    )
    assert f" {(tmp_path / 'work/tmpl').resolve()} " in copier_line


def _pinned_remote_prefixes() -> list[str]:
    import yaml

    return yaml.safe_load((REPO / "template/pins.yml").read_text())[
        "remote_src_prefixes"
    ]["default"]


@pytest.mark.parametrize("prefix", _pinned_remote_prefixes())
def test_every_pinned_prefix_is_remote_on_both_sides(tmp_path, capsys, prefix):
    """scaffold.py and docs/scaffold.md.jinja must classify every pinned prefix as remote."""
    import jinja2

    src = f"{prefix}example/project-scaffold"
    assert _run_new(tmp_path, CLIENT, src) == 0, capsys.readouterr().err
    out = jinja2.Template(
        (REPO / "template/project/docs/scaffold.md.jinja").read_text()
    ).render(
        _copier_answers={"_src_path": src, "_commit": "v1.0.0"},
        packs=["python"],
        agent_layer=True,
        claude_commits="never",
        copier_version="9.18.2",
        remote_src_prefixes=_pinned_remote_prefixes(),
    )
    assert f"`{src}`" in out
