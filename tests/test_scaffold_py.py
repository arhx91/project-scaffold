import importlib.util
import json
import subprocess

import pytest
from helpers import REPO, remote_src_prefixes, render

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


@pytest.mark.parametrize("prefix", remote_src_prefixes())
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
        remote_src_prefixes=remote_src_prefixes(),
    )
    assert f"`{src}`" in out


# --- v0.1.3: the plugin's own version decides the template version ---------------------------

PLUGIN_V = json.loads((REPO / ".claude-plugin/plugin.json").read_text())["version"]
# captured at import, before the autouse _no_network fixture replaces it
REAL_LS_REMOTE_TAG = sc.ls_remote_tag
MISSING_TAG = "has no template release yet"


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Unit tests never reach a remote: an un-faked ls-remote call fails the test."""

    def refuse(url, tag):
        raise AssertionError(f"unexpected ls-remote {url} {tag}")

    monkeypatch.setattr(sc, "ls_remote_tag", refuse)


def _fake_ls_remote(monkeypatch, rc: int) -> list[tuple[str, str]]:
    calls: list[tuple[str, str]] = []

    def fake(url, tag):
        calls.append((url, tag))
        return rc

    monkeypatch.setattr(sc, "ls_remote_tag", fake)
    return calls


def test_plugin_version_read_from_plugin_json():
    assert sc.PLUGIN_VERSION == PLUGIN_V


def test_new_without_ref_renders_the_plugin_version(tmp_path, monkeypatch, capsys):
    calls = _fake_ls_remote(monkeypatch, 0)
    af = _answers_file(tmp_path)
    argv = ["new", "--answers", str(af), "--dest", str(tmp_path / "d"), "--dry-run"]
    assert sc.main(argv) == 0
    copier_line = next(
        ln for ln in capsys.readouterr().out.splitlines() if "copier@" in ln
    )
    assert f" --vcs-ref v{PLUGIN_V} " in copier_line
    # presence sibling: the pre-check asked the published repo for exactly that tag
    assert calls == [
        ("https://github.com/arhx91/project-scaffold.git", f"refs/tags/v{PLUGIN_V}")
    ]


def test_scaffold_py_no_longer_asks_gh_for_the_latest_release():
    assert not hasattr(sc, "latest_release")


@pytest.mark.parametrize(
    ("commit", "want"),
    [
        ("v0.1.2", (0, 1, 2)),
        ("v0.1.1-3-gabc123", (0, 1, 1)),
        ("v10.20.30", (10, 20, 30)),
    ],
)
def test_parse_template_version(commit, want):
    assert sc.parse_template_version(commit) == want


@pytest.mark.parametrize(
    "commit", ["c94f9a5", "0.1.2", "v0.1", "v0.1.2rc1", "v0.1.2-dirty", "", "vX.Y.Z"]
)
def test_parse_template_version_refuses_garbage(commit):
    with pytest.raises(ValueError, match="cannot read the template version"):
        sc.parse_template_version(commit)


@pytest.mark.parametrize(
    ("src", "url"),
    [
        (
            "gh:arhx91/project-scaffold",
            "https://github.com/arhx91/project-scaffold.git",
        ),
        ("https://example.com/x/y.git", "https://example.com/x/y.git"),
        ("git@github.com:x/y.git", "git@github.com:x/y.git"),
    ],
)
def test_remote_url(src, url):
    assert sc.remote_url(src) == url


def test_new_missing_tag_stops_before_any_side_effect(tmp_path, monkeypatch, capsys):
    """V3-B1: a plugin installed from unreleased main must not half-make the destination."""
    calls = _fake_ls_remote(monkeypatch, 2)

    def spy(cmd, **kw):
        raise AssertionError(f"side effect attempted: {cmd}")

    monkeypatch.setattr(sc.subprocess, "run", spy)
    af = _answers_file(tmp_path)
    dest = tmp_path / "d"
    assert sc.main(["new", "--answers", str(af), "--dest", str(dest)]) == 2
    err = capsys.readouterr().err
    assert f"plugin v{PLUGIN_V} {MISSING_TAG}" in err and "release workflow" in err
    assert calls  # presence sibling: the check ran
    assert not dest.exists() and not (tmp_path / ".d-answers.json").exists()


def test_new_missing_tag_refused_in_dry_run_too(tmp_path, monkeypatch, capsys):
    _fake_ls_remote(monkeypatch, 2)
    af = _answers_file(tmp_path)
    argv = ["new", "--answers", str(af), "--dest", str(tmp_path / "d"), "--dry-run"]
    assert sc.main(argv) == 2
    captured = capsys.readouterr()
    assert MISSING_TAG in captured.err and "git init" not in captured.out


def test_new_unreachable_remote_is_not_reported_as_missing_tag(
    tmp_path, monkeypatch, capsys
):
    _fake_ls_remote(monkeypatch, 128)
    af = _answers_file(tmp_path)
    argv = ["new", "--answers", str(af), "--dest", str(tmp_path / "d"), "--dry-run"]
    assert sc.main(argv) == 2
    err = capsys.readouterr().err
    assert "could not check" in err and MISSING_TAG not in err


def test_new_explicit_ref_or_local_src_skips_the_tag_check(tmp_path, capsys):
    # the autouse _no_network fixture fails the test if ls-remote is called
    assert _run_new(tmp_path, OK, "gh:arhx91/project-scaffold") == 0  # --ref HEAD
    af = tmp_path / "answers.json"
    argv = ["new", "--answers", str(af), "--dest", str(tmp_path / "d2")]
    assert sc.main([*argv, "--src", str(REPO), "--dry-run"]) == 0
    assert f"--vcs-ref v{PLUGIN_V} {REPO}" in capsys.readouterr().out


def _project(tmp_path, commit: str, src: str = "gh:arhx91/project-scaffold"):
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".copier-answers.yml").write_text(
        f"# Changes here will be overwritten by Copier\n_commit: {commit}\n_src_path: {src}\n"
    )
    return proj


def _older(version: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    return f"v{major}.{minor}.{patch - 1}" if patch else f"v{major}.{minor - 1}.9"


def test_update_older_project_runs_copier_at_the_plugin_version(
    tmp_path, monkeypatch, capsys
):
    calls = _fake_ls_remote(monkeypatch, 0)
    proj = _project(tmp_path, _older(PLUGIN_V))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    out = capsys.readouterr().out.strip().splitlines()
    copier_cmd = f"uvx {sc.COPIER} update --trust --defaults --vcs-ref v{PLUGIN_V}"
    assert out == [f"{proj} {copier_cmd}"]  # cwd is the project
    assert calls == [
        ("https://github.com/arhx91/project-scaffold.git", f"refs/tags/v{PLUGIN_V}")
    ]


def test_update_describe_form_of_older_version_updates(tmp_path, monkeypatch, capsys):
    _fake_ls_remote(monkeypatch, 0)
    proj = _project(tmp_path, _older(PLUGIN_V) + "-2-gc94f9a5")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert f"--vcs-ref v{PLUGIN_V}" in capsys.readouterr().out


def test_update_equal_version_has_nothing_to_do(tmp_path, capsys):
    proj = _project(tmp_path, f"v{PLUGIN_V}")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert f"already at plugin version v{PLUGIN_V} — nothing to update" in captured.out
    assert (
        "/plugin marketplace update" in captured.out and "copier recopy" in captured.out
    )
    assert "copier@" not in captured.out


def test_update_newer_project_asks_to_update_the_plugin(tmp_path, capsys):
    proj = _project(tmp_path, "v999.0.0")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    captured = capsys.readouterr()
    assert (
        f"project is on template v999.0.0 but the installed plugin is v{PLUGIN_V}"
        in captured.err
    )
    assert "/plugin update scaffold@arhx91-scaffold" in captured.err
    assert "copier@" not in captured.out


def test_update_unparseable_commit_refused(tmp_path, capsys):
    proj = _project(tmp_path, "c94f9a5")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    assert "cannot read the template version" in capsys.readouterr().err


def test_update_without_answers_file_refused(tmp_path, capsys):
    (tmp_path / "proj").mkdir()
    assert sc.main(["update", "--dest", str(tmp_path / "proj"), "--dry-run"]) == 2
    assert ".copier-answers.yml" in capsys.readouterr().err


def test_update_missing_tag_refused(tmp_path, monkeypatch, capsys):
    _fake_ls_remote(monkeypatch, 2)
    proj = _project(tmp_path, _older(PLUGIN_V))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    captured = capsys.readouterr()
    assert MISSING_TAG in captured.err and "copier@" not in captured.out


def test_update_local_src_skips_the_tag_check(tmp_path, capsys):
    proj = _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert f"--vcs-ref v{PLUGIN_V}" in capsys.readouterr().out


def test_update_explicit_ref_runs_copier_at_that_ref_and_skips_the_tag_check(
    tmp_path, capsys
):
    proj = _project(tmp_path, f"v{PLUGIN_V}")
    argv = ["update", "--dest", str(proj), "--ref", "HEAD", "--dry-run"]
    assert sc.main(argv) == 0
    assert "--vcs-ref HEAD" in capsys.readouterr().out


def test_update_relative_dest_runs_copier_in_the_project(tmp_path, monkeypatch):
    proj = _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    ran = []

    def fake_run(cmd, **kw):
        ran.append((kw["cwd"], cmd))
        return subprocess.CompletedProcess(cmd, 3)

    monkeypatch.setattr(sc.subprocess, "run", fake_run)
    monkeypatch.chdir(proj)  # update-project calls it with --dest .
    assert (
        sc.main(["update", "--dest", "."]) == 3
    )  # copier's exit code is passed through
    assert ran and ran[0][0] == proj.resolve() and "update" in ran[0][1]


def _git(*args: str, cwd) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
        ]
        + ["-c", "tag.gpgsign=false", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_missing_tag_precheck_against_a_real_repo(tmp_path, monkeypatch):
    """V3-B1 with the real `git ls-remote` against a local tmp repo (offline; the other unit tests
    fake it): 0 tagged, 2 missing, other exit codes (unreachable) not reported as a missing release."""
    monkeypatch.setattr(sc, "ls_remote_tag", REAL_LS_REMOTE_TAG)
    tag = f"refs/tags/v{PLUGIN_V}"
    repo = tmp_path / "tmpl"
    _git("init", "-q", str(repo), cwd=tmp_path)
    _git("commit", "-q", "--allow-empty", "-m", "x", cwd=repo)
    assert sc.ls_remote_tag(str(repo), tag) == 2
    assert MISSING_TAG in sc.missing_release(str(repo))
    _git("tag", f"v{PLUGIN_V}", cwd=repo)
    assert sc.ls_remote_tag(str(repo), tag) == 0
    assert sc.missing_release(str(repo)) is None
    nowhere = str(tmp_path / "nowhere")
    assert sc.ls_remote_tag(nowhere, tag) not in (0, 2)
    assert "could not check" in sc.missing_release(nowhere)
