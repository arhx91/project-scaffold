import hashlib
import json
import re
import signal
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from copier import run_copy
from helpers import (
    BASE_ANSWERS,
    BILLED_ANSWERS,
    DBT_ANSWERS,
    FABRIC_BILLED_ANSWERS,
    PLATFORM_ANSWERS,
    PRETTIER,
    REPO,
    load_module,
    load_yaml_docs,
    ownership,
    remote_src_prefixes,
    render,
    rendered_files,
    spec_for,
)

sc = load_module(REPO / "scripts/scaffold.py", "scaffold")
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
        "copier@9.19.1",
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
    data = sc.copier_data(
        {**OK, "personal_overlay": True, "run_ci": True, "exclude_owned": True}
    )
    assert "personal_overlay" not in data and "run_ci" not in data
    assert "exclude_owned" not in data
    assert data == OK


def _answers_file(tmp_path):
    f = tmp_path / "answers.json"
    f.write_text(json.dumps(OK))
    return f


def test_a_failed_setup_step_rolls_new_back(tmp_path, monkeypatch, capsys):
    """R9 (build report): a failed bootstrap command left a traceback and a half-made destination."""
    monkeypatch.setattr(
        sc, "bootstrap_commands", lambda answers, packs_dir, dest: [(dest, ["false"])]
    )
    dest = tmp_path / "proj"
    argv = [
        "new",
        "--answers",
        str(_answers_file(tmp_path)),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
    ]
    assert sc.main(argv) == 2
    assert not dest.exists()
    assert "new rolled back" in capsys.readouterr().err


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
    # the copier step runs in dest.parent (the resolved "."'s parent), never in "."'s own parent ""
    assert out.splitlines()[-1].startswith(f"{tmp_path.resolve()} uvx ")
    assert f" {tmp_path.resolve() / 'proj'}" in out.splitlines()[-1]
    assert f"{tmp_path.resolve()}/" not in out.split("--data-file ")[1].split()[0]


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
    """scaffold.py and docs/scaffold/about.md.jinja must classify every pinned prefix as remote."""
    import jinja2

    src = f"{prefix}example/project-scaffold"
    assert _run_new(tmp_path, CLIENT, src) == 0, capsys.readouterr().err
    out = jinja2.Template(
        (REPO / "template/project/docs/scaffold/about.md.jinja").read_text()
    ).render(
        _copier_answers={"_src_path": src, "_commit": "v1.0.0"},
        packs=["python"],
        agent_layer=True,
        claude_commits="never",
        copier_version="9.19.1",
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
    # R1: the dbt pin check resolves through uvx; here every pin resolves, and a test that needs a failure fakes one
    monkeypatch.setattr(
        sc, "PIN_RUN", lambda argv, cwd: subprocess.CompletedProcess(argv, 0, "", "")
    )


# captured at import, before the autouse _no_gh fixture replaces it
REAL_REPO_VISIBILITY = sc.repo_visibility


@pytest.fixture(autouse=True)
def _no_gh(monkeypatch):
    """Unit tests never call gh: write_framework reads the visibility through the module global, so here the
    visibility is unknown unless a test fakes it."""
    monkeypatch.setattr(sc, "repo_visibility", lambda dest: None)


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


def _project(
    tmp_path,
    commit: str,
    src: str = "gh:arhx91/project-scaffold",
    legacy: bool = False,
    base_branch: str | None = "main",
):
    proj = tmp_path / "proj"
    proj.mkdir()
    name = ".copier-answers.yml" if legacy else ".copier-answers.scaffold.yml"
    text = f"# Changes here will be overwritten by Copier\n_commit: {commit}\n_src_path: {src}\ndecisions_dir: docs/decisions\n"
    if base_branch is not None:
        text += f"base_branch: {base_branch}\n"
    (proj / name).write_text(text)
    return proj


def _older(version: str) -> str:
    major, minor, patch = (int(x) for x in version.split("."))
    return f"v{major}.{minor}.{patch - 1}" if patch else f"v{major}.{minor - 1}.9"


PRE_ONE_SHAPE = "v0.1.9"


def test_update_older_project_runs_copier_at_the_plugin_version(
    tmp_path, monkeypatch, copier_spy
):
    calls = _fake_ls_remote(monkeypatch, 0)
    proj = _committed(_project(tmp_path, _older(PLUGIN_V)))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    copier_cmd = f"uvx {sc.COPIER} update --trust --defaults -a .copier-answers.scaffold.yml --vcs-ref v{PLUGIN_V}"
    assert [" ".join(c) for c in copier_spy] == [copier_cmd]
    assert calls == [
        ("https://github.com/arhx91/project-scaffold.git", f"refs/tags/v{PLUGIN_V}")
    ]


def test_update_describe_form_of_older_version_updates(
    tmp_path, monkeypatch, copier_spy
):
    _fake_ls_remote(monkeypatch, 0)
    proj = _committed(_project(tmp_path, _older(PLUGIN_V) + "-2-gc94f9a5"))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert copier_spy == [sc.update_argv(f"v{PLUGIN_V}", {})]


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
    err = capsys.readouterr().err
    assert ".copier-answers.yml" in err and ".copier-answers.scaffold.yml" in err


def test_update_missing_tag_refused(tmp_path, monkeypatch, capsys):
    _fake_ls_remote(monkeypatch, 2)
    proj = _project(tmp_path, _older(PLUGIN_V))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    captured = capsys.readouterr()
    assert MISSING_TAG in captured.err and "copier@" not in captured.out


def test_update_local_src_skips_the_tag_check(tmp_path, copier_spy):
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert copier_spy == [sc.update_argv(f"v{PLUGIN_V}", {})]


def test_update_explicit_ref_runs_copier_at_that_ref_and_skips_the_tag_check(
    tmp_path, copier_spy
):
    proj = _committed(_project(tmp_path, f"v{PLUGIN_V}"))
    argv = ["update", "--dest", str(proj), "--ref", "HEAD", "--dry-run"]
    assert sc.main(argv) == 0
    assert copier_spy == [sc.update_argv("HEAD", {})]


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


DECISIONS_DIR_ACCEPTED = [
    "docs/adr",
    "adr",
    "docs/architecture/decisions",
    "docs/scaffolding",
    "decisions",
]


@pytest.mark.parametrize(
    "value",
    [
        "docs/adr",
        "adr",
        "docs/architecture/decisions",
        "",
        "/abs",
        "docs/adr/",
        "../x",
        "docs/../x",
        "my adr",
        ".",
        "./adr",
        "docs/../adr",
        "docs/scaffold",
        "docs/scaffold/adr",
        "scripts/scaffold/x",
        ".claude/adr",
        ".github/adr",
        "docs/scaffolding",
        "decisions",
        # the owned roots themselves
        ".claude",
        ".github",
        "scripts/scaffold",
        # ancestors of an owned root: `{{ decisions_dir }}/**` would cover docs/scaffold/** or scripts/scaffold/**
        "docs",
        "scripts",
    ],
)
def test_decisions_dir_validation_matches_copier(tmp_path, value):
    """Parity: scaffold.py refuses exactly what copier's validator refuses."""
    try:
        render(tmp_path / "p", decisions_dir=value)
        copier_ok = True
    # copier's non-interactive validator failure; anything else is a real error
    except ValueError as e:
        assert "Validation error for question 'decisions_dir'" in str(e)
        copier_ok = False
    # absolute expectation too: parity alone stays green if both validators drift together
    assert copier_ok == (value in DECISIONS_DIR_ACCEPTED)
    assert (sc.decisions_dir_error(value) is None) == copier_ok
    assert (sc.validate({**OK, "decisions_dir": value}, PACKS) == []) == copier_ok


def test_default_decisions_dir_matches_copier_yml():
    from helpers import load_yaml_docs

    assert (
        load_yaml_docs(REPO / "copier.yml")[0]["decisions_dir"]["default"]
        == sc.DEFAULT_DECISIONS_DIR
    )


BASE_BRANCH_ACCEPTED = ["main", "develop", "release/2026", "1.0", "feat_x-y.z"]


@pytest.mark.parametrize(
    "value",
    [
        *BASE_BRANCH_ACCEPTED,
        "",
        "bad name",
        "-x",
        "/x",
        "x/",
        "x..y",
        "x//y",
        "x.",
        "x.lock",
        "x;id",
        "$(id)",
        "main\n",  # copier's regex_search is re.search: a `$` anchor accepts a trailing newline
        "\nmain",
    ],
)
def test_base_branch_validation_matches_copier(tmp_path, value):
    """R6 parity: scaffold.py refuses exactly what copier's validator refuses."""
    try:
        render(tmp_path / "p", base_branch=value)
        copier_ok = True
    except (
        ValueError
    ) as e:  # copier's non-interactive validator failure; anything else is a real error
        assert "Validation error for question 'base_branch'" in str(e)
        copier_ok = False
    assert copier_ok == (
        value in BASE_BRANCH_ACCEPTED
    )  # absolute: parity alone stays green on a shared drift
    assert (sc.base_branch_error(value) is None) == copier_ok
    assert (sc.validate({**OK, "base_branch": value}, PACKS) == []) == copier_ok


@pytest.mark.parametrize(
    ("change", "error"),
    [
        (
            {"engine": "v2-oss", "dbt_adapter": "postgres", "dbt_version": "2.0.5"},
            "engine v2-oss has no postgres adapter",
        ),
        (
            {"engine": "v2-oss", "dbt_adapter": "fabric", "dbt_version": "2.0.5"},
            "engine v2-oss has no fabric adapter",
        ),
        (
            {"orchestration": "dbt-platform"},
            (
                "Invalid choice for 'orchestration': 'dbt-platform'"
                " is not in ['self-hosted', 'platform']"
            ),
        ),
        (
            {"dbt_projects": ["../x"]},
            "dbt_projects entries are relative folders inside the repo",
        ),
        (
            {"dbt_projects": ["/abs"]},
            "dbt_projects entries are relative folders inside the repo",
        ),
        (
            {"dbt_projects": ["a/../b"]},
            "dbt_projects entries are relative folders inside the repo",
        ),
        ({"dbt_projects": [".", "."]}, "dbt_projects lists '.' twice"),
        ({"dbt_projects": []}, "dbt_projects needs at least one folder"),
        (
            {"dbt_projects": ["-x"]},
            "dbt_projects entries cannot start with - (a command would read the folder as an option)",
        ),
        ({"dbt_version": "1.12"}, "dbt_version must be an exact version X.Y.Z"),
        (
            {"dbt_adapter_version": ""},
            "dbt_adapter_version must be an exact version X.Y.Z",
        ),
        (
            {"dbt_bouncer_version": "4.0"},
            "dbt_bouncer_version must be an exact version X.Y.Z",
        ),
        (
            {"sql_formatter_version": "latest"},
            "sql_formatter_version must be an exact version X.Y.Z",
        ),
        # S18: the engine and the dbt major version agree
        (
            {"engine": "v2-oss", "dbt_version": "1.12.5", "dbt_adapter_version": ""},
            "engine v2-oss needs a 2.x dbt_version, not 1.12.5",
        ),
        ({"dbt_version": "2.0.5"}, "engine v1 needs a 1.x dbt_version, not 2.0.5"),
    ],
)
def test_validate_refuses_bad_dbt_answers(change, error):
    assert error in sc.validate({**BASE_ANSWERS, **DBT_ANSWERS, **change})


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"engine": "v2-oss", "dbt_version": "2.0.5", "dbt_adapter_version": ""},
        {"engine": "v2-oss", "dbt_adapter": "databricks", "dbt_version": "2.0.5"},
        {"dbt_projects": ["transform", "projects/core"]},
    ],
)
def test_validate_accepts_the_dbt_answers(change):  # presence sibling
    assert sc.validate({**BASE_ANSWERS, **DBT_ANSWERS, **change}) == []


BILLED = {k: v for k, v in BILLED_ANSWERS.items()}
PROD_TARGET_ROOT = (
    "dbt_prod_targets.. needs a database (letters, digits, _ . -)"
    " and a schema (letters, digits, _)"
)
# (question, change, message): validate() and copier's validator of the question refuse each with the message
BILLED_CASES = [
    (
        "dbt_billed_tier",
        {"dbt_adapter": "snowflake", "dbt_adapter_version": "1.12.0"},
        "the billed tier supports bigquery and fabric in this release (duckdb for tests), not snowflake",
    ),
    (
        "dbt_ci_database",
        {"dbt_ci_database": ""},
        "dbt_ci_database is needed for the billed tier",
    ),
    (
        "dbt_prod_targets",
        {"dbt_prod_targets": {}},
        "dbt_prod_targets has no entry for .",
    ),
    (
        "dbt_prod_targets",
        {"dbt_prod_targets": {".": {"database": "acme-prod"}}},
        PROD_TARGET_ROOT,
    ),
    (
        "dbt_prod_targets",  # a YAML `database:` with no value is None, not "None"
        {"dbt_prod_targets": {".": {"database": None, "schema": "analytics"}}},
        PROD_TARGET_ROOT,
    ),
    (
        "dbt_prod_targets",
        {
            "dbt_prod_targets": {
                ".": {"database": "p", "schema": "s"},
                "x": {"database": "p", "schema": "s"},
            }
        },
        "dbt_prod_targets names x, which is not in dbt_projects",
    ),
    (
        "bigquery_location",
        {"bigquery_location": "eu west"},
        (
            "bigquery_location must name the location of the production datasets,"
            " for example EU or us-east1"
        ),
    ),
    (
        "bigquery_maximum_bytes_billed",
        {"bigquery_maximum_bytes_billed": 0},
        "bigquery_maximum_bytes_billed must be a positive number of bytes",
    ),
    (
        "fabric_sql_host",
        {**FABRIC_BILLED_ANSWERS, "fabric_sql_host": ""},
        "fabric_sql_host must be the SQL endpoint of the workspace, <name>.datawarehouse.fabric.microsoft.com",
    ),
    (
        "fabric_query_timeout",
        {**FABRIC_BILLED_ANSWERS, "fabric_query_timeout": 0},
        "fabric_query_timeout must be between 1 and 1200 seconds",
    ),
    (
        "fabric_query_timeout",
        {**FABRIC_BILLED_ANSWERS, "fabric_query_timeout": 1201},
        "fabric_query_timeout must be between 1 and 1200 seconds",
    ),
    (
        "dbt_prod_targets",
        {**FABRIC_BILLED_ANSWERS, "dbt_ci_database": "acme_prod_wh"},
        "on fabric, dbt_ci_database must not be a production warehouse of dbt_prod_targets",
    ),
    (
        # the check sits on the dbt_billed_tier validator: copier asks dbt_adapter_version before the tier
        "dbt_billed_tier",
        {**FABRIC_BILLED_ANSWERS, "dbt_adapter_version": "1.11.1"},
        "the billed tier on fabric needs dbt_adapter_version 1.12.0 or later",
    ),
    (
        # numbers, not strings: as text, "1.9.9" sorts after "1.12.0"
        "dbt_billed_tier",
        {**FABRIC_BILLED_ANSWERS, "dbt_adapter_version": "1.9.9"},
        "the billed tier on fabric needs dbt_adapter_version 1.12.0 or later",
    ),
]


CAP_ERROR = "bigquery_maximum_bytes_billed must be a positive number of bytes"
# (question, change, message): copier refuses each answer by its type before any validator runs (R13), so its
# error is a type error, not a validator message. A hidden question's answer in --data is typed too.
BILLED_TYPE_CASES = [
    (
        "dbt_billed_tier",
        {"dbt_billed_tier": None},
        "dbt_billed_tier must be true or false",
    ),
    (
        "bigquery_maximum_bytes_billed",
        {"bigquery_maximum_bytes_billed": None},
        CAP_ERROR,
    ),
    (
        "bigquery_maximum_bytes_billed",
        {"bigquery_billing": "editions", "bigquery_maximum_bytes_billed": None},
        CAP_ERROR,
    ),
    (
        "bigquery_maximum_bytes_billed",
        {"bigquery_billing": "editions", "bigquery_maximum_bytes_billed": "ten"},
        CAP_ERROR,
    ),
    (
        "bigquery_maximum_bytes_billed",
        {"dbt_billed_tier": False, "bigquery_maximum_bytes_billed": None},
        CAP_ERROR,
    ),
    (
        "fabric_query_timeout",  # hidden on bigquery, and still typed (R13)
        {"fabric_query_timeout": "abc"},
        "fabric_query_timeout must be between 1 and 1200 seconds",
    ),
]


@pytest.mark.parametrize(
    ("change", "message"), [c[1:] for c in BILLED_CASES + BILLED_TYPE_CASES]
)
def test_billed_errors_name_each_bad_answer(change, message):
    assert message in sc.validate({**BASE_ANSWERS, **BILLED, **change})


def test_billed_errors_pass_valid_answers_and_an_off_tier():
    assert sc.billed_errors(BILLED) == []
    off = {**BILLED, "dbt_billed_tier": False, "dbt_adapter": "snowflake"}
    assert sc.billed_errors(off) == []  # presence sibling


def test_orchestration_platform_passes_validate():
    assert sc.validate({**BASE_ANSWERS, **PLATFORM_ANSWERS}) == []


def test_platform_errors_skip_a_self_hosted_repo():
    """D2: the platform answers are asked only under the platform, so they are not checked without it."""
    hidden = {**DBT_ANSWERS, "dbt_platform_plan": "", "dbt_platform_host": ""}
    assert sc.platform_errors(hidden) == []
    assert sc.platform_errors({**hidden, "orchestration": "platform"})  # sibling


def test_platform_errors_refuse_an_unknown_sync_mode():
    answers = {**PLATFORM_ANSWERS, "dbt_jobs_sync": "nightly"}
    assert SYNC_ERROR in sc.platform_errors(answers)


def test_v2_oss_adapters_are_dbt_adapters():
    """0005 P6: dbt-oss 2.0.5 parses these four; postgres and fabric stay v1-only."""
    assert sc.V2_OSS_ADAPTERS == {"bigquery", "snowflake", "duckdb", "databricks"}
    assert sc.V2_OSS_ADAPTERS < sc.DBT_ADAPTERS


def test_dbt_adapters_match_the_copier_choices():
    from helpers import load_yaml_docs

    docs = load_yaml_docs(PACKS / "dbt/questions.yml")
    assert set(docs[0]["dbt_adapter"]["choices"]) == sc.DBT_ADAPTERS


# (engine, dbt_version): the X.Y.Z form, and S18's major version per engine
DBT_VERSION_ACCEPTED = [("v1", "1.12.5"), ("v2-oss", "2.0.5")]


@pytest.mark.parametrize(
    ("engine", "value"),
    [
        *DBT_VERSION_ACCEPTED,
        ("v1", "1.12"),
        (
            "v1",
            "1.12.5\n",
        ),  # regex_search is re.search: `$` would accept a trailing newline
        ("v1", "v1.12.5"),
        ("v1", "2.0.5"),
        ("v2-oss", "1.12.5"),
    ],
)
def test_dbt_version_validation_matches_copier(tmp_path, engine, value):
    """Parity: scaffold.py refuses exactly what copier's dbt_version validator refuses."""
    answers = {
        **DBT_ANSWERS,
        "engine": engine,
        "dbt_version": value,
        "dbt_adapter_version": "" if engine == "v2-oss" else "1.11.0",
    }
    try:
        render(tmp_path / "p", **answers)
        copier_ok = True
    except ValueError as e:  # copier's non-interactive validator failure
        assert "Validation error for question 'dbt_version'" in str(e)
        copier_ok = False
    assert copier_ok == ((engine, value) in DBT_VERSION_ACCEPTED)
    assert (sc.validate({**BASE_ANSWERS, **answers}) == []) == copier_ok


@pytest.mark.parametrize(
    ("engine", "value", "ok"),
    [
        ("v1", "1.11.0", True),
        ("v2-oss", "", True),
        ("v1", "", False),
        ("v2-oss", "1.11", False),
    ],
)
def test_dbt_adapter_version_validation_matches_copier(tmp_path, engine, value, ok):
    """Parity: an empty adapter version passes only on v2-oss, where dbt-oss ships its adapters."""
    answers = {
        **DBT_ANSWERS,
        "engine": engine,
        "dbt_version": "2.0.5" if engine == "v2-oss" else "1.12.5",
        "dbt_adapter_version": value,
    }
    try:
        render(tmp_path / "p", **answers)
        copier_ok = True
    except ValueError as e:
        assert "Validation error for question 'dbt_adapter_version'" in str(e)
        copier_ok = False
    assert copier_ok == ok
    assert (sc.validate({**BASE_ANSWERS, **answers}) == []) == copier_ok


def _dbt_parity(tmp_path, question: str, change: dict, ok: bool) -> None:
    """H1 parity: copier refuses (so a plain `copier update -d` cannot bypass validate()) exactly what validate()
    refuses, with the same message."""
    answers = {**DBT_ANSWERS, **change}
    errors = sc.validate({**BASE_ANSWERS, **answers})
    try:
        render(tmp_path / "p", **answers)
        copier_error = None
    except ValueError as e:  # copier's non-interactive validator or choice failure
        copier_error = str(e)
        assert (
            f"Validation error for question '{question}'" in copier_error
            or f"Invalid choice for '{question}'" in copier_error
        )
    # absolute expectation too: parity alone stays green if both validators drift together
    assert (copier_error is None) == ok
    assert (errors == []) == ok
    if not ok:
        assert any(err in copier_error for err in errors), (errors, copier_error)


V2_OSS = {"engine": "v2-oss", "dbt_version": "2.0.5", "dbt_adapter_version": ""}


@pytest.mark.parametrize(
    ("change", "ok"),
    [
        ({**V2_OSS, "dbt_adapter": "postgres"}, False),
        ({**V2_OSS, "dbt_adapter": "fabric"}, False),
        ({**V2_OSS, "dbt_adapter": "databricks"}, True),
        ({**V2_OSS, "dbt_adapter": "bigquery"}, True),
        ({"dbt_adapter": "postgres"}, True),  # v1 has every adapter
    ],
)
def test_dbt_adapter_validation_matches_copier(tmp_path, change, ok):
    _dbt_parity(tmp_path, "dbt_adapter", change, ok)


@pytest.mark.parametrize(
    ("projects", "ok"),
    [
        (["."], True),
        (["transform", "projects/core", "my.proj", "a_b-c"], True),
        ([".", "transform"], True),
        (["/abs"], False),  # absolute
        (["../x"], False),  # `..` segment
        (["a/../b"], False),
        (["transform/"], False),  # trailing slash
        (["a//b"], False),  # empty segment
        (["./x"], False),  # `.` only as the whole entry
        ([".", "."], False),  # duplicate
        (["x", "y", "x"], False),
        (["a b"], False),  # bad character
        (["x'y"], False),
        (["x(y)"], False),
        (["-x"], False),  # a leading `-` reads as an option on a command line
        (["transform", "--help"], False),
        (["a/-b"], True),  # sibling: only the first character
        ([], False),
    ],
)
def test_dbt_projects_validation_matches_copier(tmp_path, projects, ok):
    _dbt_parity(tmp_path, "dbt_projects", {"dbt_projects": projects}, ok)


@pytest.mark.parametrize(
    ("question", "value", "ok"),
    [
        ("dbt_bouncer_version", "4.0.0", True),
        ("dbt_bouncer_version", "4.0", False),
        ("dbt_bouncer_version", "4.0.0\n", False),
        ("sql_formatter_version", "4.3.0", True),
        ("sql_formatter_version", "latest", False),
        ("sql_formatter_version", "v4.3.0", False),
    ],
)
def test_tool_version_validation_matches_copier(tmp_path, question, value, ok):
    _dbt_parity(tmp_path, question, {question: value}, ok)


@pytest.mark.parametrize(("question", "change", "message"), BILLED_CASES)
def test_billed_validation_matches_copier(tmp_path, question, change, message):
    _dbt_parity(tmp_path, question, {**BILLED, **change}, False)
    assert message in sc.validate({**BASE_ANSWERS, **BILLED, **change})


@pytest.mark.parametrize(("question", "change", "message"), BILLED_TYPE_CASES)
def test_billed_answer_types_match_copier(tmp_path, question, change, message):
    """R13 parity: copier reads every --data answer by its type, so validate() refuses what copier cannot read."""
    with pytest.raises((TypeError, ValueError)) as e:
        render(tmp_path / "p", **{**BILLED, **change})
    assert "Validation error" not in str(e.value)  # a type error, before the validators
    # int("ten") fails in copier without the question's name
    if change[question] is None:
        assert f'to question "{question}"' in str(e.value)
    assert message in sc.validate({**BASE_ANSWERS, **BILLED, **change})


@pytest.mark.parametrize(
    "change",
    [
        {},  # presence sibling: the valid billed answers
        # R8: a hidden question's answer in --data still meets its validator in copier,
        # so each validator repeats its `when`, as billed_errors does
        {"dbt_billed_tier": False, "dbt_ci_database": ""},
        {"bigquery_billing": "editions", "bigquery_maximum_bytes_billed": 0},
        {
            "dbt_adapter": "duckdb",
            "dbt_adapter_version": "1.10.0",
            "bigquery_location": "",
        },
        # copier's bool and int types read these strings
        {"dbt_billed_tier": "false", "dbt_adapter": "snowflake"},
        {"bigquery_maximum_bytes_billed": "10000000000"},
        FABRIC_BILLED_ANSWERS,
        # numbers, not strings: 1.12.0 is above 1.9.9
        {**FABRIC_BILLED_ANSWERS, "dbt_adapter_version": "1.13.0"},
        {**FABRIC_BILLED_ANSWERS, "dbt_adapter_version": "2.0.0"},
        # as text, "1.100.0" sorts before "1.12.0"
        {**FABRIC_BILLED_ANSWERS, "dbt_adapter_version": "1.100.0"},
        # D1 is fabric only: a bigquery team keeps its current rule
        {"dbt_ci_database": "acme-prod"},
        # hidden fabric answers meet no fabric validator on bigquery (R8)
        {"fabric_sql_host": "", "fabric_query_timeout": 0},
        {**FABRIC_BILLED_ANSWERS, "fabric_query_timeout": "600"},
    ],
)
def test_billed_answers_pass_copier(tmp_path, change):
    _dbt_parity(tmp_path, "dbt_billed_tier", {**BILLED, **change}, True)


@pytest.mark.parametrize(
    ("answers", "host", "timeout"),
    [
        (FABRIC_BILLED_ANSWERS, "abc-def.datawarehouse.fabric.microsoft.com", 600),
        (BILLED_ANSWERS, "", 1200),  # P2: every adapter gets the defaults
    ],
)
def test_billed_dbt_yml_carries_the_fabric_keys(tmp_path, answers, host, timeout):
    change = {"fabric_query_timeout": 600} if answers is FABRIC_BILLED_ANSWERS else {}
    p = render(tmp_path / "p", **{**answers, **change, "decisions_dir": "adr"})
    cfg = yaml.safe_load((p / "scripts/scaffold/dbt.yml").read_text())
    assert cfg["fabric_sql_host"] == host
    assert cfg["fabric_query_timeout"] == timeout
    assert cfg["decisions_dir"] == "adr"


def test_billed_query_timeout_reads_its_default():
    """R18, as maximum_bytes_billed: an answer left out is the question's default."""
    assert (
        sc.query_timeout({}) == sc.DEFAULT_QUERY_TIMEOUT == sc.MAX_QUERY_TIMEOUT == 1200
    )
    assert sc.query_timeout({"fabric_query_timeout": "600"}) == 600
    assert sc.query_timeout({"fabric_query_timeout": "abc"}) is None
    assert sc.BILLED_ADAPTERS == ("bigquery", "fabric", "duckdb")


def test_billed_fabric_answers_are_change_answers():
    assert {"fabric_sql_host", "fabric_query_timeout"} <= sc.CHANGE_ANSWERS
    assert sc.CHANGE_ANSWERS <= sc.pack_questions("dbt")


PLATFORM = {k: v for k, v in PLATFORM_ANSWERS.items()}
SYNC_ERROR = (
    "Invalid choice for 'dbt_jobs_sync': 'nightly' is not in ['workflow', 'manual']"
)
HOST_ERROR = (
    "dbt_platform_host must be a lower-case host name such as ab123.us1.dbt.com,"
    " without https:// or a path"
)
PLATFORM_CASES = [
    # copier checks the choices of a hidden --data answer too, so validate() checks them under self-hosted as well
    ("dbt_jobs_sync", {"dbt_jobs_sync": "nightly"}, SYNC_ERROR),
    (
        "dbt_jobs_sync",
        {
            "orchestration": "self-hosted",
            "dbt_platform_plan": "",
            "dbt_platform_host": "",
            "dbt_jobs_sync": "nightly",
        },
        SYNC_ERROR,
    ),
    (
        "orchestration",
        {"orchestration": "dbt-platform"},
        (
            "Invalid choice for 'orchestration': 'dbt-platform'"
            " is not in ['self-hosted', 'platform']"
        ),
    ),
    (
        "dbt_platform_plan",
        {"dbt_platform_plan": ""},
        "dbt_platform_plan must be starter or enterprise (the Developer plan has no API)",
    ),
    (
        "dbt_platform_plan",
        {"dbt_platform_plan": "developer"},
        "dbt_platform_plan must be starter or enterprise (the Developer plan has no API)",
    ),
    (
        "dbt_platform_plan",
        {"dbt_projects": ["core", "mkt"]},
        (
            "dbt platform Starter allows one project, and dbt_projects lists 2:"
            " use Enterprise, or one dbt project"
        ),
    ),
    ("dbt_platform_host", {"dbt_platform_host": ""}, HOST_ERROR),
    (
        "dbt_platform_host",
        {"dbt_platform_host": "https://ab123.us1.dbt.com"},
        HOST_ERROR,
    ),
    ("dbt_platform_host", {"dbt_platform_host": "ab123.us1.dbt.com/"}, HOST_ERROR),
    ("dbt_platform_host", {"dbt_platform_host": "AB123.us1.dbt.com"}, HOST_ERROR),
    ("dbt_platform_host", {"dbt_platform_host": "ab123.us1.dbt.com\n"}, HOST_ERROR),
    ("dbt_platform_host", {"dbt_platform_host": "localhost"}, HOST_ERROR),
    (
        "dbt_platform_host",
        {"dbt_platform_host": "cloud.getdbt.com"},
        (
            "dbt_platform_host cloud.getdbt.com is a getdbt.com address, which dbt Labs"
            " turns off on 2027-02-03: use the access URL in your account settings,"
            " for example ab123.us1.dbt.com"
        ),
    ),
    (
        "dbt_billed_tier",
        {k: v for k, v in BILLED_ANSWERS.items() if k not in DBT_ANSWERS},
        (
            "orchestration platform runs the billed build in the dbt platform's own CI"
            " job: answer dbt_billed_tier false"
        ),
    ),
]


@pytest.mark.parametrize(("question", "change", "message"), PLATFORM_CASES)
def test_platform_validation_matches_copier(tmp_path, question, change, message):
    _dbt_parity(tmp_path, question, {**PLATFORM, **change}, False)
    assert message in sc.validate({**BASE_ANSWERS, **PLATFORM, **change})


@pytest.mark.parametrize(
    "change",
    [
        {},  # presence sibling: the valid platform answers
        {"dbt_platform_plan": "enterprise", "dbt_projects": ["core", "mkt"]},
        {"dbt_jobs_sync": "manual"},
        {"dbt_platform_host": "emea.dbt.com"},
        # a hidden answer in --data still meets its validator in copier, so each validator repeats its `when`
        {
            "orchestration": "self-hosted",
            "dbt_platform_plan": "",
            "dbt_platform_host": "",
        },
    ],
)
def test_platform_answers_pass_copier(tmp_path, change):
    _dbt_parity(tmp_path, "dbt_platform_plan", {**PLATFORM, **change}, True)


def test_new_refuses_the_dbt_pack(tmp_path, capsys):
    answers = tmp_path / "a.json"
    answers.write_text(json.dumps({**BASE_ANSWERS, **DBT_ANSWERS}))
    assert (
        sc.main(
            [
                "new",
                "--answers",
                str(answers),
                "--dest",
                str(tmp_path / "p"),
                "--ref",
                "HEAD",
                "--src",
                str(REPO),
                "--allow-local-src",
            ]
        )
        == 2
    )
    assert (
        "new dbt projects: not yet; adopt an existing dbt repo"
        in capsys.readouterr().err
    )
    assert not (tmp_path / "p").exists()


@pytest.mark.parametrize(
    ("dirs", "want"),
    [
        ([], "docs/decisions"),
        (["docs/adr"], "docs/adr"),
        (["adr", "docs/decisions"], "docs/decisions"),
    ],
)
def test_detect_decisions_dir(tmp_path, dirs, want):
    for d in dirs:
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "0001-x.md").write_text("# x\n")
    assert sc.detect_decisions_dir(tmp_path) == want


def test_detect_ignores_an_empty_candidate(tmp_path):
    (tmp_path / "adr").mkdir()
    assert sc.detect_decisions_dir(tmp_path) == "docs/decisions"


def test_detect_subcommand_prints_json(tmp_path, capsys):
    (tmp_path / "adr").mkdir()
    (tmp_path / "adr/0001-x.md").write_text("# x\n")
    assert sc.main(["detect", "--dest", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "decisions_dir": "adr",
        "base_branch": None,
        "formatter_hooks": [],
        "precommit_hooks": [],
        "precommit_exclude": None,
        "dbt": None,
        "pr_templates": [],
    }


def test_conflict_pattern_is_one_rule_in_two_places():
    guard = load_module(
        REPO / "template/project/scripts/scaffold/guard.py", "guard_parity"
    )
    assert sc.CONFLICT_PATTERN == guard.CONFLICT_PATTERN
    assert "before updating" in sc.CONFLICT_PATTERN  # presence sibling


def test_conflict_scan_finds_a_marker(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "a.md").write_text(">" * 7 + " after updating\n")
    assert sc.conflict_scan(tmp_path) == [
        "a.md:1: conflict marker left by a template update"
    ]
    (tmp_path / "a.md").write_text("fine\n")
    assert sc.conflict_scan(tmp_path) == []


def test_conflict_scan_reports_a_path_with_a_colon_whole(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "we:ird.md").write_text(">" * 7 + " after updating\n")
    assert sc.conflict_scan(tmp_path) == [
        "we:ird.md:1: conflict marker left by a template update"
    ]


def test_conflict_scan_fails_closed_outside_a_repo(tmp_path):
    (tmp_path / "a.md").write_text("fine\n")
    found = sc.conflict_scan(tmp_path)  # no git repo: git grep exits 128
    assert len(found) == 1 and found[0].startswith("conflict-marker scan failed: ")


def _conflict_git(cwd, *args, check=True):
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=cwd,
        capture_output=True,
        check=check,
    )


def _fixture(kind, root, monkeypatch):
    if kind != "non-repo":
        _conflict_git(root, "init", "-q", "-b", "main")
    (root / "a.md").write_text("fine\n")
    if kind == "marker":
        (root / "b.md").write_text(
            "x\n" + "<" * 7 + " before updating\ny\n" + ">" * 7 + " after updating\n"
        )
    if kind == "unmerged":
        _conflict_git(root, "add", "-A")
        _conflict_git(root, "commit", "-qm", "base")
        _conflict_git(root, "switch", "-qc", "side")
        (root / "a.md").write_text("side\n")
        _conflict_git(root, "commit", "-qam", "side")
        _conflict_git(root, "switch", "-q", "main")
        (root / "a.md").write_text("main\n")
        _conflict_git(root, "commit", "-qam", "main")
        _conflict_git(root, "merge", "-q", "side", check=False)
    if kind == "diff-fails":
        real = subprocess.run

        def fake(argv, *a, **kw):
            if argv[:2] == ["git", "diff"]:
                return subprocess.CompletedProcess(argv, 128, "", "fatal: diff broke\n")
            return real(argv, *a, **kw)

        monkeypatch.setattr(subprocess, "run", fake)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("clean", []),
        (
            "marker",
            [
                "b.md:2: conflict marker left by a template update",
                "b.md:4: conflict marker left by a template update",
            ],
        ),
        ("unmerged", ["a.md: unmerged (git status UU) — resolve it, then git add"]),
        ("non-repo", ["conflict-marker scan failed: "]),
        ("diff-fails", ["conflict-marker scan failed: fatal: diff broke"]),
    ],
)
def test_conflict_scan_and_guard_agree(kind, expected, tmp_path, monkeypatch):
    """One rule in two places (spec §1.6): the same fixture gives the same messages from both."""
    guard = load_module(
        REPO / "template/project/scripts/scaffold/guard.py", "guard_agree"
    )
    _fixture(kind, tmp_path, monkeypatch)
    ours, theirs = sc.conflict_scan(tmp_path), guard.check_conflicts(tmp_path)
    assert ours == theirs
    if kind == "non-repo":  # git's own wording varies by version: pin the prefix only
        assert len(ours) == 1 and ours[0].startswith(expected[0])
    else:
        assert ours == expected


# --- v0.2.0: adopt (spec §1.1, §1.4, §1.6 steps 1-2, §5.3) ------------------------------------

ADOPT = {
    "project_name": "team repo",
    "packs": [],
    "audience": "client",
    "agent_layer": False,
    "base_branch": "main",
}


def _team_repo(tmp_path, files: dict[str, str] | None = None, commit: bool = True):
    repo = tmp_path / "team"
    repo.mkdir()
    for rel, text in (files or {"README.md": "# team\n"}).items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git("init", "-q", "-b", "main", str(repo), cwd=tmp_path)
    if commit:
        _git("add", "-A", cwd=repo)
        _git("commit", "-qm", "team", cwd=repo)
    return repo


@pytest.fixture
def offline_preview(monkeypatch):
    """The pre-check render, offline: the local checkout at HEAD with the same answers."""
    monkeypatch.setattr(
        sc,
        "render_preview",
        lambda data_file, out, ref, src: render(
            out, **json.loads(data_file.read_text())
        ),
    )
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")


class _CopierCalls(list):
    """The commands, and an optional hook that stands in for copier: it gets the folder and the environment, and can
    return its own result."""

    on_call = None


@pytest.fixture
def copier_spy(monkeypatch):
    real, calls = subprocess.run, _CopierCalls()

    def spy(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            calls.append([str(c) for c in cmd])
            ran = calls.on_call and calls.on_call(Path(kw["cwd"]), dict(sc.os.environ))
            return ran or subprocess.CompletedProcess(cmd, 0)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", spy)
    # the copier stand-in renders nothing, so there is no scaffold.mk to run the baseline target
    monkeypatch.setattr(sc, "write_guard_baseline", lambda dest: 0)
    return calls


@pytest.mark.parametrize(
    ("os_name", "platform", "has_make", "fragment"),
    [
        ("nt", "win32", True, "WSL"),
        ("posix", "cygwin", True, "WSL"),
        ("posix", "linux", False, "make not found"),
        ("posix", "linux", True, None),
    ],
)
def test_platform_refusal(os_name, platform, has_make, fragment):
    got = sc.platform_refusal(
        os_name, platform, lambda name: "/usr/bin/make" if has_make else None
    )
    assert (got is None) if fragment is None else (fragment in got)


def test_native_windows_refused_before_any_side_effect(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        sc,
        "platform_refusal",
        lambda: (
            "native Windows is not supported in this release: run the scaffold inside WSL"
        ),
    )
    monkeypatch.setattr(
        sc.subprocess, "run", lambda cmd, **kw: pytest.fail(f"side effect: {cmd}")
    )
    af = tmp_path / "a.json"
    af.write_text(json.dumps(ADOPT))
    for cmd in (
        ["adopt", "--answers", str(af), "--dest", str(tmp_path)],
        ["update", "--dest", str(tmp_path)],
    ):
        assert sc.main(cmd) == 2
        # per command: update here would also exit 2 (no answers file), just without the WSL refusal
        assert "WSL" in capsys.readouterr().err, cmd


@pytest.mark.parametrize(
    ("setup", "fragment"),
    [
        ("dirty", "not clean"),
        ("no-commit", "no commit yet"),
        ("adopted", "already adopted"),
        ("legacy", "run /scaffold:update-project to migrate"),
        ("python-pyproject", "already has pyproject.toml"),
        ("python", "new projects only"),
        ("subdir", "not the top folder"),
    ],
)
def test_adopt_preconditions(tmp_path, setup, fragment):
    answers = {**ADOPT, "packs": ["python"]} if setup.startswith("python") else ADOPT
    files = {"README.md": "# team\n"}
    if setup == "adopted":
        files[".copier-answers.scaffold.yml"] = "_commit: v0.2.0\n"
    if setup == "legacy":
        files[".copier-answers.yml"] = (
            "_commit: v0.1.3\n_src_path: gh:arhx91/project-scaffold\n"
        )
    if setup == "python-pyproject":
        files["pyproject.toml"] = "[project]\nname = 'x'\n"
    repo = _team_repo(tmp_path, files, commit=setup != "no-commit")
    if setup == "dirty":
        (repo / "wip.txt").write_text("x\n")
    dest = repo / "sub" if setup == "subdir" else repo
    dest.mkdir(exist_ok=True)
    assert fragment in sc.adopt_refusal(dest, answers)


def test_other_templates_answers_file_is_not_legacy(
    tmp_path,
):  # sibling of the legacy refusal
    repo = _team_repo(
        tmp_path, {".copier-answers.yml": "_src_path: gh:someone/other-template\n"}
    )
    assert sc.adopt_refusal(repo, ADOPT) is None


def test_skip_patterns_are_the_seed_class():
    assert set(sc.skip_patterns({})) == set(ownership()["seed"])
    assert "docs/adr/**" in sc.skip_patterns({"decisions_dir": "docs/adr"})


def test_seed_patterns_are_root_anchored(tmp_path):
    """ownership.yml paths are root-relative (helpers.spec_for): the seed `README.md` is the top README only,
    so an owned file of the same name deeper down still counts as a collision."""
    rendered, dest = tmp_path / "r", tmp_path / "d"
    for root in (rendered, dest):
        for rel in ("README.md", "scripts/scaffold/blocks/README.md"):
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text("x\n")
    assert sc.owned_collisions(rendered, dest, ["README.md"]) == [
        "scripts/scaffold/blocks/README.md"
    ]
    plan = sc.adopt_plan(rendered, dest, ["README.md"])
    assert "owned  add            scripts/scaffold/blocks/README.md" in plan
    assert (
        "seed   keep (exists)  README.md" in plan
    )  # sibling: the top one is still a seed


def test_precheck_refuses_an_existing_owned_path_before_any_change(
    tmp_path, offline_preview, copier_spy, capsys
):
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", "scaffold.mk": "# team file\n"}
    )
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 2
    assert "scaffold.mk" in capsys.readouterr().err
    assert copier_spy == []
    assert _git_out(repo, "branch", "--show-current") == "main"
    assert _git_out(repo, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("team", "agent_layer", "fragment"),
    [
        (
            {".github/dependabot.yml": "version: 2\nupdates:\n  - {\n"},
            False,
            ".github/dependabot.yml: not valid YAML",
        ),
        (
            {".pre-commit-config.yaml": "repos: []\n"},
            False,
            "no block-style top-level 'repos:' line",
        ),
        (
            {".github/dependabot.yml": "version: 2\n"},
            False,
            "no block-style top-level 'updates:' line",
        ),
        ({".claude/settings.json": "[]\n"}, True, "expected an object"),
        ({".claude/settings.json": "{not json\n"}, True, "not valid JSON"),
        ({"Makefile": "# >>> scaffold:core >>>\n"}, False, "never closed"),
    ],
    ids=[
        "invalid-yaml",
        "flow-repos",
        "no-updates",
        "settings-not-object",
        "settings-invalid-json",
        "open-marker",
    ],
)
def test_managed_file_refusals_come_before_any_change(
    tmp_path, offline_preview, copier_spy, capsys, team, agent_layer, fragment
):
    """Final review I1: every refusal sync_blocks would raise inside copier's task is found by the pre-check."""
    repo = _team_repo(tmp_path, {"README.md": "# team\n", **team})
    answers = {**ADOPT, "agent_layer": agent_layer}
    assert sc.adopt(answers, repo, "HEAD", str(REPO)) == 2
    err = capsys.readouterr().err
    assert "adopt refused before any change" in err and fragment in err
    assert copier_spy == []
    assert _git_out(repo, "branch", "--show-current") == "main"
    assert _git_out(repo, "status", "--porcelain") == ""


def test_seeds_and_managed_files_are_expected_to_exist(
    tmp_path, offline_preview, copier_spy, capsys
):
    team = {
        "README.md": "# team\n",
        "Makefile": "build:\n\t@true\n",
        ".gitignore": "target/\n",
        "docs/decisions/0001-x.md": "# x\n",
    }
    repo = _team_repo(tmp_path, team)
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    out = capsys.readouterr().out
    assert "seed   keep (exists)  README.md" in out
    assert "owned  add            scaffold.mk" in out
    assert "block  insert         Makefile [scaffold:core]" in out
    assert "block  create file    .pre-commit-config.yaml [scaffold:core]" in out
    assert _git_out(repo, "branch", "--show-current") == "scaffold-adopt-20260930-1200"
    [cmd] = copier_spy
    data_file = Path(cmd[cmd.index("--data-file") + 1])
    assert cmd == sc.copier_argv(data_file, repo, "HEAD", str(REPO))
    assert repo.parent not in data_file.parents and not data_file.exists()


@pytest.mark.parametrize("copier_rc", [1, 2])
def test_adopt_copier_failure_exits_3_and_names_the_branch(
    tmp_path, offline_preview, monkeypatch, capsys, copier_rc
):
    """Exit 2 means "refused, nothing changed"; a copier failure after the branch exists must not read as that."""
    repo = _team_repo(tmp_path)
    real = subprocess.run

    def copier_fails(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            raise subprocess.CalledProcessError(copier_rc, cmd)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", copier_fails)
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == sc.COPIER_FAILED == 3
    err = capsys.readouterr().err
    assert (
        f"copier failed (exit {copier_rc}) after creating branch scaffold-adopt-20260930-1200"
        in err
    )
    assert "git branch -D scaffold-adopt-20260930-1200" in err
    assert _git_out(repo, "branch", "--show-current") == "scaffold-adopt-20260930-1200"


def test_adopt_dry_run_changes_nothing(tmp_path, offline_preview, copier_spy, capsys):
    repo = _team_repo(tmp_path)
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO), dry_run=True) == 0
    out = capsys.readouterr().out
    assert (
        "owned  add            scaffold.mk" in out and "copier@" in out
    )  # the plan, then the command
    assert copier_spy == [] and _git_out(repo, "branch", "--show-current") == "main"


def test_adopt_new_skips_the_clean_tree_check_and_the_branch(
    tmp_path, offline_preview, copier_spy
):
    repo = _team_repo(
        tmp_path, {"pyproject.toml": "[project]\nname = 'x'\n"}, commit=False
    )  # a fresh bootstrap
    af = tmp_path / "a.json"
    af.write_text(
        json.dumps(
            {
                **ADOPT,
                "packs": ["python"],
                "python_version": "3.12",
                "observability": "none",
            }
        )
    )
    argv = [
        "adopt",
        "--new",
        "--answers",
        str(af),
        "--dest",
        str(repo),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
        "--allow-local-src",
    ]
    assert sc.main(argv) == 0
    assert len(copier_spy) == 1
    assert _git_out(repo, "branch", "--show-current") == "main"


def test_new_refuses_zero_packs_before_any_side_effect(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        sc.subprocess, "run", lambda cmd, **kw: pytest.fail(f"side effect: {cmd}")
    )
    assert _run_new(tmp_path, {**OK, "packs": []}, str(REPO)) == 2
    assert (
        "at least one pack" in capsys.readouterr().err and not (tmp_path / "d").exists()
    )


def test_new_refuses_a_non_empty_destination(tmp_path, capsys):
    (tmp_path / "d").mkdir()
    (tmp_path / "d/keep.txt").write_text("x\n")
    assert _run_new(tmp_path, OK, str(REPO)) == 2
    assert "not empty" in capsys.readouterr().err


def test_new_goes_through_adopt_with_new(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(
        sc, "adopt", lambda answers, dest, ref, src, **kw: seen.update(kw) or 0
    )
    monkeypatch.setattr(
        sc.subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0)
    )
    monkeypatch.setattr(sc, "adopt_refusal", lambda dest, answers, new=False: None)
    af = tmp_path / "answers.json"
    af.write_text(json.dumps(OK))
    assert (
        sc.main(
            [
                "new",
                "--answers",
                str(af),
                "--dest",
                str(tmp_path / "d"),
                "--ref",
                "HEAD",
                "--src",
                str(REPO),
            ]
        )
        == 0
    )
    assert seen == {"new": True}


def test_project_name_identifier_rule_only_with_python():
    core = {
        "project_name": "my.dbt-repo",
        "packs": [],
        "audience": "client",
        "agent_layer": False,
    }
    assert sc.validate(core, PACKS) == []
    assert sc.validate(
        {**core, "packs": ["python"]}, PACKS
    )  # sibling: still refused for python


def _git_out(repo, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, capture_output=True, text=True, check=True
    ).stdout.strip()


def _adopt_argv(af, dest, *extra: str) -> list[str]:
    return [
        "adopt",
        *extra,
        "--answers",
        str(af),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
        "--allow-local-src",
    ]


def test_adopt_cli_checks_the_preconditions(
    tmp_path, offline_preview, copier_spy, capsys
):
    repo = _team_repo(tmp_path)
    (repo / "wip.txt").write_text("x\n")
    af = tmp_path / "a.json"
    af.write_text(json.dumps(ADOPT))
    assert sc.main(_adopt_argv(af, repo)) == 2
    assert "not clean" in capsys.readouterr().err
    assert copier_spy == [] and _git_out(repo, "branch", "--show-current") == "main"


@pytest.mark.parametrize(
    ("answers_file", "fragment"),
    [
        (".copier-answers.scaffold.yml", "already adopted"),
        (".copier-answers.yml", "run /scaffold:update-project to migrate"),
    ],
)
def test_adopt_new_keeps_the_adopted_and_legacy_refusals(
    tmp_path, offline_preview, copier_spy, capsys, answers_file, fragment
):
    """Spec §1.1: --new skips only the clean-tree check, the pyproject refusal and the branch."""
    text = "_commit: v0.1.3\n_src_path: gh:arhx91/project-scaffold\n"
    repo = _team_repo(tmp_path, {answers_file: text}, commit=False)
    af = tmp_path / "a.json"
    af.write_text(
        json.dumps(
            {
                **ADOPT,
                "packs": ["python"],
                "python_version": "3.12",
                "observability": "none",
            }
        )
    )
    assert sc.main(_adopt_argv(af, repo, "--new")) == 2
    assert fragment in capsys.readouterr().err
    assert copier_spy == []


def test_preview_render_failure_is_one_clean_line(tmp_path, monkeypatch, capsys):
    real = subprocess.run

    def fail(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            raise subprocess.CalledProcessError(1, cmd)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", fail)
    repo = _team_repo(tmp_path)
    assert sc.adopt(ADOPT, repo, "v9.9.9", "gh:example/project-scaffold") == 2
    assert "the pre-check render failed with exit code 1" in capsys.readouterr().err
    assert not (tmp_path / ".team-answers.json").exists()
    assert _git_out(repo, "branch", "--show-current") == "main"


def _committed(proj):
    _git("init", "-q", "-b", "main", str(proj), cwd=proj.parent)
    _git("add", "-A", cwd=proj)
    _git("commit", "-qm", "project", cwd=proj)
    return proj


def test_update_passes_a_detected_decisions_dir_only_when_the_answers_lack_it(
    tmp_path, copier_spy
):
    proj = _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    (proj / ".copier-answers.scaffold.yml").write_text(
        f"_commit: {_older(PLUGIN_V)}\n_src_path: {tmp_path / 'clone'}\nbase_branch: main\n"
    )
    (proj / "adr").mkdir()
    (proj / "adr/0001-x.md").write_text("# x\n")
    _committed(proj)
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert "decisions_dir=adr" in copier_spy.pop()
    (proj / ".copier-answers.scaffold.yml").write_text(
        f"_commit: {_older(PLUGIN_V)}\n_src_path: {tmp_path / 'clone'}\ndecisions_dir: adr\nbase_branch: main\n"
    )
    _git("commit", "-qam", "record it", cwd=proj)
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert (
        "--data" not in copier_spy.pop()
    )  # sibling: a recorded answer is never overridden


def test_legacy_dry_run_announces_step_0(tmp_path, copier_spy, stub_render, capsys):
    src = str(tmp_path / "project-scaffold")
    proj = _committed(_project(tmp_path, PRE_ONE_SHAPE, src=src, legacy=True))
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert f"the update makes one commit: {sc.RENAME_COMMIT_MSG}" in out
    assert len(copier_spy) == 1
    assert (proj / ".copier-answers.yml").is_file()  # dry run: nothing moved


@pytest.fixture
def stub_render(monkeypatch):
    """write_pristine's render of the project's own `_commit`, offline: a Makefile and gitignore.lines only."""
    calls = []

    def fake(data_file, out, ref, src):
        calls.append((ref, src))
        (out / "scripts").mkdir(parents=True)
        (out / "Makefile").write_text("old makefile\n")
        (out / "scripts/gitignore.lines").write_text(".review/\n")
        return out

    monkeypatch.setattr(sc, "render_preview", fake)
    return calls


def test_update_refuses_a_dirty_tree_before_any_change(tmp_path, monkeypatch, capsys):
    def no_render(data_file, out, ref, src):
        raise AssertionError("a dirty tree is refused before the pristine render")

    monkeypatch.setattr(sc, "render_preview", no_render)
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))
    (proj / "wip.txt").write_text("x\n")
    assert sc.main(["update", "--dest", str(proj)]) == 2
    assert "not clean" in capsys.readouterr().err
    assert _git_out(proj, "branch", "--show-current") == "main"
    assert not (sc.git_dir(proj) / sc.PRISTINE).exists()


def test_a_tree_dirtied_during_the_render_is_refused_before_the_branch(
    tmp_path, monkeypatch, capsys
):
    """m1: the late check, just before `switch -c`, keeps the rollback's reset --hard window small."""
    proj = _committed(_project(tmp_path, PRE_ONE_SHAPE, src=str(tmp_path / "clone")))

    def render_while_the_user_edits(data_file, out, ref, src):
        (proj / "wip.txt").write_text("x\n")
        (out / "scripts").mkdir(parents=True)
        (out / "scripts/gitignore.lines").write_text(".review/\n")
        return out

    monkeypatch.setattr(sc, "render_preview", render_while_the_user_edits)
    assert sc.main(["update", "--dest", str(proj)]) == 2
    assert "not clean" in capsys.readouterr().err
    assert _git_out(proj, "branch", "--show-current") == "main"
    assert not (
        sc.git_dir(proj) / sc.PRISTINE
    ).exists()  # the late check takes the hashes back
    assert not (sc.git_dir(proj) / sc.PRISTINE_GITIGNORE).exists()


def test_update_runs_copier_in_the_project_on_a_new_branch(
    tmp_path, monkeypatch, copier_spy, stub_render
):
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))
    monkeypatch.chdir(proj)  # update-project calls it with --dest .
    assert sc.main(["update", "--dest", "."]) == 0
    assert _git_out(proj, "branch", "--show-current") == "scaffold-update-20260930-1200"
    assert copier_spy == [sc.update_argv(f"v{PLUGIN_V}", {})]


def test_free_branch_adds_a_number_when_the_minute_is_taken(tmp_path, monkeypatch):
    """Review Focus 4 (v0.2.0 item): a second run in the same minute took exit 2 on `git switch -c`."""
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    repo = _team_repo(tmp_path)
    assert sc.free_branch(repo, "scaffold-update") == "scaffold-update-20260930-1200"
    _git("branch", "scaffold-update-20260930-1200", cwd=repo)
    assert sc.free_branch(repo, "scaffold-update") == "scaffold-update-20260930-1200-2"
    _git("branch", "scaffold-update-20260930-1200-2", cwd=repo)
    assert sc.free_branch(repo, "scaffold-update") == "scaffold-update-20260930-1200-3"


def test_update_takes_a_free_branch_after_an_abandoned_run(
    tmp_path, monkeypatch, copier_spy, stub_render
):
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))
    _git(
        "branch", "scaffold-update-20260930-1200", cwd=proj
    )  # the first run's branch, kept by the user
    monkeypatch.chdir(proj)
    assert sc.main(["update", "--dest", "."]) == 0
    assert (
        _git_out(proj, "branch", "--show-current") == "scaffold-update-20260930-1200-2"
    )


def test_legacy_update_records_pristine_and_commits_the_rename_on_the_branch(
    tmp_path, monkeypatch, copier_spy, capsys
):
    monkeypatch.setattr(sc, "PLUGIN_VERSION", "0.2.0")
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")

    def offline_render(
        data_file, out, ref, src
    ):  # the project's own `_commit`, rendered from the local tags
        run_copy(
            str(REPO),
            str(out),
            data=json.loads(data_file.read_text()),
            vcs_ref=ref,
            defaults=True,
            unsafe=True,
            skip_tasks=True,
            quiet=True,
        )
        return out

    monkeypatch.setattr(sc, "render_preview", offline_render)
    proj = tmp_path / "proj"
    run_copy(
        str(REPO),
        str(proj),
        data=BASE_ANSWERS,
        vcs_ref="v0.1.3",
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    _committed(proj)
    _origin_head(
        proj, "main"
    )  # a v0.1.3 answers file has no base_branch: a clone's origin/HEAD supplies it
    assert sc.update(proj, None, False) == 0
    assert _git_out(proj, "branch", "--show-current") == "scaffold-update-20260930-1200"
    assert _git_out(proj, "log", "-1", "--format=%s") == sc.RENAME_COMMIT_MSG
    assert (proj / ".copier-answers.scaffold.yml").is_file() and not (
        proj / ".copier-answers.yml"
    ).exists()
    pristine = json.loads((sc.git_dir(proj) / sc.PRISTINE).read_text())
    assert set(pristine) == {p for p in sc.restore_paths() if p != ".gitignore"} | set(
        sc.move_sources()
    )  # .gitignore was never rendered
    assert (
        "docs/constitution.md" in pristine
    )  # presence sibling: a move source, at its OLD path
    assert (
        pristine["docs/constitution.md"]
        == hashlib.sha256((proj / "docs/constitution.md").read_bytes()).hexdigest()
    )
    assert (
        pristine["Makefile"]
        == hashlib.sha256((proj / "Makefile").read_bytes()).hexdigest()
    )
    # Task 14b A: the old render's legacy-block lines are what v0.1.3's sync_gitignore task wrote into it
    old_lines = (proj / "scripts/gitignore.lines").read_text().splitlines()
    recorded = (sc.git_dir(proj) / sc.PRISTINE_GITIGNORE).read_text().splitlines()
    assert ".review/" in recorded  # presence sibling
    assert recorded == [ln.strip() for ln in old_lines if ln.strip()]
    assert copier_spy[-1][:7] == [
        "uvx",
        sc.COPIER,
        "update",
        "--trust",
        "--defaults",
        "-a",
        ".copier-answers.scaffold.yml",
    ]


def test_legacy_update_rolls_back_when_a_hook_refuses_the_rename(
    tmp_path, monkeypatch, copier_spy, capsys
):
    monkeypatch.setattr(sc, "PLUGIN_VERSION", "0.2.0")
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")

    def old_render(
        data_file, out, ref, src
    ):  # no network render; hashes of a near-empty dir are fine here
        (out / "scripts").mkdir(parents=True)
        (out / "scripts/gitignore.lines").write_text(".review/\n")
        return out

    monkeypatch.setattr(sc, "render_preview", old_render)
    proj = tmp_path / "proj"
    run_copy(
        str(REPO),
        str(proj),
        data=BASE_ANSWERS,
        vcs_ref="v0.1.3",
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    _committed(proj)
    _origin_head(
        proj, "main"
    )  # a v0.1.3 answers file has no base_branch: a clone's origin/HEAD supplies it
    _git_out(
        proj, "config", "core.hooksPath", ".git/hooks"
    )  # a developer's global hooksPath must not bypass the fixture hook
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho refused by fixture hook >&2\nexit 1\n")
    hook.chmod(0o755)
    before = _git_out(proj, "branch", "--show-current")
    assert sc.update(proj, None, False) == 2
    assert "refused by fixture hook" in capsys.readouterr().err
    assert (proj / ".copier-answers.yml").is_file() and not (
        proj / ".copier-answers.scaffold.yml"
    ).exists()
    assert not (sc.git_dir(proj) / sc.PRISTINE).exists()
    assert not (sc.git_dir(proj) / sc.PRISTINE_GITIGNORE).exists()
    assert _git_out(proj, "branch", "--show-current") == before
    assert "scaffold-update-" not in _git_out(proj, "branch", "--list")
    assert _git_out(proj, "status", "--porcelain") == ""
    assert copier_spy == []


def test_update_reports_conflicts_with_exit_1(
    tmp_path, monkeypatch, stub_render, capsys
):
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))
    real = subprocess.run

    def copier_leaves_a_conflict(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            (proj / "scaffold.mk").write_text("<" * 7 + " before updating\nx\n")
            return subprocess.CompletedProcess(
                cmd, 0
            )  # copier exits 0 with conflicts (spec §1.6)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", copier_leaves_a_conflict)
    assert sc.update(proj, None, False) == 1
    assert (
        "scaffold.mk:1: conflict marker left by a template update"
        in capsys.readouterr().out
    )


def test_pristine_and_legacy_paths_are_one_rule_with_migrate_py():
    mig = load_module(REPO / "scripts/migrate.py", "migrate_parity")
    sb = load_module(
        REPO / "template/project/scripts/scaffold/sync_blocks.py", "sb_parity"
    )
    assert (
        sc.PRISTINE,
        sc.PRISTINE_GITIGNORE,
        sc.LEGACY_TARGETS_FILE,
        sc.MIGRATING,
        sc.GITIGNORE_LINES,
    ) == (
        mig.PRISTINE,
        mig.PRISTINE_GITIGNORE,
        mig.LEGACY_TARGETS_FILE,
        mig.MIGRATING,
        mig.GITIGNORE_LINES,
    )
    assert sb.MIGRATING == mig.MIGRATING
    assert "Makefile" in sc.restore_paths()  # presence sibling
    assert sc.LEGACY_TARGETS_PREVIOUS == mig.LEGACY_TARGETS_PREVIOUS
    assert (sc.BASELINE, sc.ADOPTION_RECORD, sc.MIGRATION_RECORD) == (
        mig.BASELINE,
        mig.ADOPTION_RECORD,
        mig.MIGRATION_RECORD,
    )


def test_update_removes_stale_migration_state_and_prints_legacy_targets(
    tmp_path, monkeypatch, stub_render, capsys
):
    """Carried from the Task 12 review: an aborted earlier run must not feed after() stale hashes or a stale
    clean-up list, and the clean-up list this run's after() writes is shown to the user."""
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    proj = _committed(_project(tmp_path, PRE_ONE_SHAPE, src=str(tmp_path / "clone")))
    state = sc.git_dir(proj) / "scaffold"
    state.mkdir()
    (state / "pristine.json").write_text('{"Makefile": "stale"}\n')
    (state / "pristine-gitignore-lines").write_text("stale\n")
    (state / "legacy-targets").write_text("stale line\n")
    (state / "migrating").write_text(
        ""
    )  # a crashed run's marker would defer copier's sync task
    seen = []
    real = subprocess.run

    def copier_runs_after(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            seen.append({p.name: p.read_text() for p in state.iterdir()})
            (state / "legacy-targets").write_text(
                "docs/scaffold/constitution.md.v0.1.x: parked\n"
            )
            return subprocess.CompletedProcess(cmd, 0)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", copier_runs_after)
    assert sc.update(proj, None, False) == 0
    # before copier (and so migrate.py after) ran: no stale list, and this run's hashes, not the stale ones
    assert len(seen) == 1
    assert set(seen[0]) == {"pristine.json", "pristine-gitignore-lines"}
    assert "stale" not in seen[0]["pristine.json"]
    assert "stale" not in seen[0]["pristine-gitignore-lines"]
    out = capsys.readouterr().out
    assert (
        "docs/scaffold/constitution.md.v0.1.x: parked" in out
        and "stale line" not in out
    )
    assert sc.LEFTOVERS_HEADER in out  # the header the update skill keys on


def test_legacy_update_render_failure_is_one_clean_line_and_changes_nothing(
    tmp_path, monkeypatch, copier_spy, capsys
):
    monkeypatch.setattr(sc, "PLUGIN_VERSION", "0.2.0")

    def fail(data_file, out, ref, src):
        raise subprocess.CalledProcessError(1, ["uvx"])

    monkeypatch.setattr(sc, "render_preview", fail)
    proj = _committed(
        _project(
            tmp_path, "v0.1.3", src=str(tmp_path / "project-scaffold"), legacy=True
        )
    )
    assert sc.update(proj, None, False) == 2
    assert "render" in capsys.readouterr().err
    assert (
        _git_out(proj, "branch", "--show-current") == "main"
        and _git_out(proj, "status", "--porcelain") == ""
    )
    assert (proj / ".copier-answers.yml").is_file() and copier_spy == []


def _v013(tmp_path, monkeypatch, *, legacy: bool):
    """A committed project on template v0.1.3, updated by a v0.2.0 plugin from a local source."""
    monkeypatch.setattr(sc, "PLUGIN_VERSION", "0.2.0")
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    return _committed(
        _project(
            tmp_path, "v0.1.3", src=str(tmp_path / "project-scaffold"), legacy=legacy
        )
    )


def test_rerun_after_a_committed_rename_still_records_pristine(
    tmp_path, monkeypatch, stub_render, copier_spy
):
    """I1: an aborted earlier run already committed the rename; _commit is still v0.1.3."""
    proj = _v013(tmp_path, monkeypatch, legacy=False)
    assert sc.update(proj, None, False) == 0
    pristine = json.loads((sc.git_dir(proj) / sc.PRISTINE).read_text())
    assert pristine == {"Makefile": hashlib.sha256(b"old makefile\n").hexdigest()}
    assert stub_render == [("v0.1.3", str(tmp_path / "project-scaffold"))]
    assert len(copier_spy) == 1


def test_update_at_the_one_shape_records_no_pristine(
    tmp_path, monkeypatch, stub_render, copier_spy
):
    """I1 sibling: a v0.2.x project is past the migration; no render, no hashes."""
    monkeypatch.setattr(sc, "PLUGIN_VERSION", "0.2.1")
    proj = _committed(_project(tmp_path, "v0.2.0", src=str(tmp_path / "clone")))
    # a crashed earlier run's state, which no new render overwrites here
    stale = [sc.PRISTINE, sc.PRISTINE_GITIGNORE, sc.MIGRATING]
    (sc.git_dir(proj) / "scaffold").mkdir()
    for rel in stale:
        (sc.git_dir(proj) / rel).write_text("stale\n")
    assert sc.update(proj, None, False) == 0
    assert stub_render == []
    assert [rel for rel in stale if (sc.git_dir(proj) / rel).exists()] == []


def test_copier_failure_exits_3_and_names_the_branch(
    tmp_path, monkeypatch, stub_render, capsys
):
    """I2: copier exits 1 on a failed migration task; that must not read as "conflicts left" (1)."""
    proj = _v013(tmp_path, monkeypatch, legacy=True)
    real = subprocess.run

    def copier_fails(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            return subprocess.CompletedProcess(cmd, 1)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", copier_fails)
    assert sc.update(proj, None, False) == sc.COPIER_FAILED == 3
    err = capsys.readouterr().err
    assert (
        "copier failed (exit 1) after creating branch scaffold-update-20260930-1200"
        in err
    )
    assert (
        "rename commit" in err and "git branch -D scaffold-update-20260930-1200" in err
    )


def test_update_refuses_a_detached_head(
    tmp_path, monkeypatch, stub_render, copier_spy, capsys
):
    """m2: the rollback's `git switch -` needs a branch to go back to."""
    proj = _v013(tmp_path, monkeypatch, legacy=True)
    _git("switch", "-q", "--detach", cwd=proj)
    assert sc.update(proj, None, False) == 2
    assert "detached" in capsys.readouterr().err
    assert stub_render == [] and copier_spy == []
    assert "scaffold-update-" not in _git_out(proj, "branch", "--list")


def test_another_templates_answers_file_is_never_renamed(
    tmp_path, monkeypatch, copier_spy, capsys
):
    """m3: a .copier-answers.yml from a different template is not a v0.1.x scaffold project."""
    proj = _v013(tmp_path, monkeypatch, legacy=True)
    answers = proj / ".copier-answers.yml"
    answers.write_text(
        answers.read_text().replace("project-scaffold", "other-template")
    )
    _git("commit", "-qam", "other", cwd=proj)
    assert sc.update(proj, None, False) == 2
    assert "not a scaffolded project" in capsys.readouterr().err
    assert answers.is_file() and _git_out(proj, "branch", "--show-current") == "main"
    assert copier_spy == []


def test_pristine_renders_from_the_default_src_when_the_answers_lack_it(
    tmp_path, monkeypatch, stub_render, copier_spy
):
    """m4: write_pristine takes update's resolved src, so a missing _src_path is no KeyError."""
    _fake_ls_remote(monkeypatch, 0)
    proj = _v013(tmp_path, monkeypatch, legacy=False)
    af = proj / ".copier-answers.scaffold.yml"
    af.write_text("_commit: v0.1.3\ndecisions_dir: docs/decisions\nbase_branch: main\n")
    _git("commit", "-qam", "no src", cwd=proj)
    assert sc.update(proj, None, False) == 0
    assert stub_render == [("v0.1.3", sc.DEFAULT_SRC)]


def test_git_mv_failure_rolls_back(
    tmp_path, monkeypatch, stub_render, copier_spy, capsys
):
    """m6: an ignored, untracked answers file cannot be git-mv'd; the same rollback applies."""
    proj = _v013(tmp_path, monkeypatch, legacy=True)
    (proj / ".gitignore").write_text(".copier-answers.yml\n")
    _git("rm", "-q", "--cached", ".copier-answers.yml", cwd=proj)
    _git("add", ".gitignore", cwd=proj)
    _git("commit", "-qm", "ignore answers", cwd=proj)
    assert sc.update(proj, None, False) == 2
    assert "rename was refused" in capsys.readouterr().err
    assert (proj / ".copier-answers.yml").is_file()
    assert not (proj / ".copier-answers.scaffold.yml").exists()
    assert not (sc.git_dir(proj) / sc.PRISTINE).exists()
    assert not (sc.git_dir(proj) / sc.PRISTINE_GITIGNORE).exists()
    assert _git_out(proj, "branch", "--show-current") == "main"
    assert "scaffold-update-" not in _git_out(proj, "branch", "--list")
    assert copier_spy == []


def test_a_fixer_hooks_rewrites_are_rolled_back(
    tmp_path, monkeypatch, stub_render, copier_spy, capsys
):
    """m6: why the rollback is reset --hard: a fixer hook rewrites and re-stages files, then fails."""
    proj = _v013(tmp_path, monkeypatch, legacy=True)
    (proj / "notes.md").write_text("team notes\n")
    _git("add", "notes.md", cwd=proj)
    _git("commit", "-qm", "notes", cwd=proj)
    _git_out(proj, "config", "core.hooksPath", ".git/hooks")
    hook = proj / ".git" / "hooks" / "pre-commit"
    hook.write_text(
        "#!/bin/sh\n"
        "echo '# fixed' >> .copier-answers.scaffold.yml\n"
        "echo fixed >> notes.md\n"
        "git add .copier-answers.scaffold.yml notes.md\n"
        "echo fixer hook rewrote files >&2\nexit 1\n"
    )
    hook.chmod(0o755)
    before = (proj / ".copier-answers.yml").read_text()
    assert sc.update(proj, None, False) == 2
    assert "fixer hook rewrote files" in capsys.readouterr().err
    assert (proj / ".copier-answers.yml").read_text() == before
    assert (proj / "notes.md").read_text() == "team notes\n"
    assert not (proj / ".copier-answers.scaffold.yml").exists()
    assert _git_out(proj, "status", "--porcelain") == ""
    assert _git_out(proj, "branch", "--show-current") == "main"
    assert copier_spy == []


# --- v0.2.1: base_branch (spec §2.2 practice 5, C5, plan R5) ------------------------------------

ADOPT_NO_BASE = {k: v for k, v in ADOPT.items() if k != "base_branch"}


def _cloned(tmp_path, default="develop"):
    """A team repo cloned from an origin whose default branch is `default`: origin/HEAD is set."""
    origin = tmp_path / "origin"
    _git("init", "-q", "-b", default, str(origin), cwd=tmp_path)
    (origin / "README.md").write_text("# team\n")
    _git("add", "-A", cwd=origin)
    _git("commit", "-qm", "team", cwd=origin)
    clone = tmp_path / "team"
    _git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    return clone


def _origin_head(proj, branch):
    _git("update-ref", f"refs/remotes/origin/{branch}", "HEAD", cwd=proj)
    _git(
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        f"refs/remotes/origin/{branch}",
        cwd=proj,
    )


@pytest.fixture
def copier_data(monkeypatch):
    """The JSON data file adopt hands to copier, read at the moment copier would run."""
    real, seen = subprocess.run, []

    def spy(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            seen.append(json.loads(Path(cmd[cmd.index("--data-file") + 1]).read_text()))
            return subprocess.CompletedProcess(cmd, 0)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", spy)
    # the copier stand-in renders nothing, so there is no scaffold.mk to run the baseline target
    monkeypatch.setattr(sc, "write_guard_baseline", lambda dest: 0)
    return seen


def test_detect_base_branch_reads_origin_head(tmp_path):
    assert sc.detect_base_branch(_cloned(tmp_path)) == "develop"
    alone = tmp_path / "alone"
    _git("init", "-q", "-b", "main", str(alone), cwd=tmp_path)
    assert sc.detect_base_branch(alone) is None  # sibling: no remote, nothing detected


def test_adopt_takes_the_detected_base_branch(
    tmp_path, offline_preview, copier_data, capsys
):
    clone = _cloned(tmp_path)
    assert sc.adopt(ADOPT_NO_BASE, clone, "HEAD", str(REPO)) == 0
    assert copier_data[0]["base_branch"] == "develop"
    assert "base_branch: develop (detected from origin/HEAD)" in capsys.readouterr().out


def test_adopt_without_origin_head_needs_the_answer(
    tmp_path, offline_preview, copier_spy, capsys
):
    repo = _team_repo(tmp_path)
    assert sc.adopt(ADOPT_NO_BASE, repo, "HEAD", str(REPO)) == 2
    assert 'add "base_branch" to the answers' in capsys.readouterr().err
    assert copier_spy == [] and _git_out(repo, "branch", "--show-current") == "main"
    assert (
        sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    )  # sibling: the answer alone is enough


def test_new_takes_the_unborn_branch_of_its_own_git_init(
    tmp_path, offline_preview, copier_data
):
    repo = tmp_path / "fresh"
    _git("init", "-q", "-b", "trunk", str(repo), cwd=tmp_path)
    # agent layer off: a personal answer set would need the overlay's source skill, which the spy never writes
    assert sc.adopt(ADOPT_NO_BASE, repo, "HEAD", str(REPO), new=True) == 0
    assert copier_data[0]["base_branch"] == "trunk"


def test_update_passes_a_detected_base_branch_only_when_the_answers_lack_it(
    tmp_path, copier_spy
):
    proj = _committed(
        _project(
            tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"), base_branch=None
        )
    )
    _origin_head(proj, "develop")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert "base_branch=develop" in copier_spy.pop()
    af = proj / ".copier-answers.scaffold.yml"
    af.write_text(af.read_text() + "base_branch: main\n")
    _git("commit", "-qam", "record it", cwd=proj)
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert "--data" not in copier_spy.pop()  # sibling: a recorded answer is kept


def test_update_without_a_base_branch_names_the_flag(tmp_path, copier_spy, capsys):
    proj = _committed(
        _project(
            tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"), base_branch=None
        )
    )
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    assert "--base-branch" in capsys.readouterr().err
    assert (
        sc.main(["update", "--dest", str(proj), "--dry-run", "--base-branch", "main"])
        == 0
    )  # sibling


def test_update_base_branch_flag_overrides_the_recorded_answer(tmp_path, copier_spy):
    """Review Focus 4: the team renamed its default branch after adoption."""
    proj = _committed(
        _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    )  # records base_branch: main
    assert (
        sc.main(["update", "--dest", str(proj), "--dry-run", "--base-branch", "trunk"])
        == 0
    )
    assert "base_branch=trunk" in copier_spy.pop()
    assert (
        sc.main(["update", "--dest", str(proj), "--dry-run", "--base-branch", "main"])
        == 0
    )
    assert "--data" not in copier_spy.pop()  # sibling: an equal answer passes nothing
    assert (
        sc.main(
            ["update", "--dest", str(proj), "--dry-run", "--base-branch", "bad name"]
        )
        == 2
    )


def test_update_records_the_base_branch_the_answers_file_lacked(tmp_path, monkeypatch):
    """C5: a real copier update writes the passed answer; it never falls back to copier.yml's `default: main`."""
    from e2e.support import (
        commit_working_tree,
        sh,
    )  # a throwaway clone: the working tree's template, committed

    monkeypatch.setattr(sc, "timestamp", lambda: "20261001-1200")
    clone = tmp_path / "project-scaffold"
    sh(["git", "clone", "-q", str(REPO), str(clone)], tmp_path)
    commit_working_tree(clone)
    proj = tmp_path / "proj"
    run_copy(
        str(clone),
        str(proj),
        data=ADOPT_NO_BASE,
        vcs_ref="HEAD",
        defaults=True,
        unsafe=True,
        quiet=True,
    )
    af = proj / ".copier-answers.scaffold.yml"
    assert (
        "base_branch: main\n" in af.read_text()
    )  # presence sibling: the line removed below exists
    af.write_text(af.read_text().replace("base_branch: main\n", ""))
    _committed(proj)
    _origin_head(proj, "develop")
    assert sc.update(proj, "HEAD", False) == 0
    assert yaml.safe_load(af.read_text())["base_branch"] == "develop"
    assert (
        'branches: ["develop"]'
        in (proj / ".github/workflows/scaffold-ci.yml").read_text()
    )


@pytest.mark.parametrize("recorded", ["1.10", "true", "bad name"])
def test_update_refuses_a_recorded_base_branch_that_is_not_a_branch_name(
    tmp_path, copier_spy, capsys, recorded
):
    """An unquoted 1.10 in hand-edited YAML loads as the float 1.1: never pass on a changed name."""
    src = str(tmp_path / "clone")
    proj = _committed(
        _project(tmp_path, _older(PLUGIN_V), src=src, base_branch=recorded)
    )
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    assert "--base-branch" in capsys.readouterr().err
    # sibling: the flag repairs it, and the answer it passes keeps the name exactly
    assert (
        sc.main(["update", "--dest", str(proj), "--dry-run", "--base-branch", "1.10"])
        == 0
    )
    assert "base_branch=1.10" in copier_spy.pop()


# --- v0.2.1: framework files — guard baseline and adoption record (spec §2.2 practices 2 and 6, R7-R9, R17) ---


@pytest.mark.parametrize(
    ("names", "want"),
    [
        ([], "0001"),
        (
            ["_template.md", "notes.md", "12-two-digits.md"],
            "0001",
        ),  # R8: 3+ digits, then "-"
        (["0001-a.md", "0012-b.md"], "0013"),
        (["001-a.md"], "0002"),
        (["12345-x.md"], "12346"),
    ],
)
def test_next_record_number(tmp_path, names, want):
    for n in names:
        (tmp_path / n).write_text("# x\n")
    assert sc.next_record_number(tmp_path) == want


ORIGIN = "git@github.com:acme/shop.git"
GIT_ORIGIN = ["git", "remote", "get-url", "origin"]
# I1: the origin URL names the repository, so an `upstream` remote cannot win
GH_VISIBILITY = [
    "gh",
    "repo",
    "view",
    ORIGIN,
    "--json",
    "visibility",
    "--jq",
    ".visibility",
]


def _has_gh(_: str) -> str:
    return "/usr/bin/gh"


def test_repo_visibility_reads_gh(tmp_path):
    """Hardening 52: a required check needs branch protection, which a private repository on GitHub Free lacks."""
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        out = f"{ORIGIN}\n" if argv[0] == "git" else "PRIVATE\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    assert REAL_REPO_VISIBILITY(tmp_path, run=run, which=_has_gh) == "PRIVATE"
    kwargs = {"cwd": tmp_path, "capture_output": True, "text": True, "timeout": 20}
    assert calls == [(GIT_ORIGIN, kwargs), (GH_VISIBILITY, kwargs)]
    assert ORIGIN in calls[1][0]


@pytest.mark.parametrize("failure", ["exit 2", "timeout", "OSError"])
def test_repo_visibility_is_none_without_an_origin(tmp_path, failure):
    """I1: with no `origin` remote the script asks gh nothing, so gh cannot pick another remote."""
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[0] != "git":
            raise AssertionError(f"there is no origin, yet {argv} ran")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "OSError":
            raise OSError("git vanished")
        return subprocess.CompletedProcess(
            argv, 2, "", "error: No such remote 'origin'\n"
        )

    assert REAL_REPO_VISIBILITY(tmp_path, run=run, which=_has_gh) is None
    assert calls == [GIT_ORIGIN]


@pytest.mark.parametrize(
    ("url", "asks_gh"),
    [
        ("https://github.com/acme/shop.git", True),
        ("https://github.com/acme/shop", True),
        ("git@github.com:acme/shop.git", True),
        ("ssh://git@github.com/acme/shop.git", True),
        ("https://gitlab.com/o/r.git", False),
        ("git@github-work:o/r.git", False),
        ("https://github.example.com/o/r.git", False),
        ("https://github.com.example.com/o/r.git", False),
    ],
)
def test_repo_visibility_asks_gh_only_for_github_com(tmp_path, url, asks_gh):
    """The ruling on I1: gh sends a request to the host in the URL. The script asks only github.com, so adopt
    sends nothing to a host it does not know (another forge, an intranet host, GitHub Enterprise, an ssh alias)."""
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        out = f"{url}\n" if argv[0] == "git" else "PUBLIC\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    got = REAL_REPO_VISIBILITY(tmp_path, run=run, which=_has_gh)
    if asks_gh:
        assert got == "PUBLIC"
        assert calls == [GIT_ORIGIN, ["gh", "repo", "view", url, *GH_VISIBILITY[4:]]]
    else:
        assert got is None
        assert calls == [GIT_ORIGIN]


def test_repo_visibility_is_none_without_gh(tmp_path):
    """gh is optional: without it the script runs nothing and the record gets the generic sentence."""

    def run(argv, **kwargs):
        raise AssertionError(f"gh is missing, yet {argv} ran")

    assert REAL_REPO_VISIBILITY(tmp_path, run=run, which=lambda _: None) is None


@pytest.mark.parametrize("failure", ["exit 1", "timeout", "OSError", "weird output"])
def test_repo_visibility_is_none_when_gh_fails(tmp_path, failure):
    """A non-GitHub origin, no login, offline or slow: adopt continues with the generic sentence."""

    def run(argv, **kwargs):
        if argv[0] == "git":  # the origin exists: only gh fails
            return subprocess.CompletedProcess(argv, 0, f"{ORIGIN}\n", "")
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if failure == "OSError":
            raise OSError("gh vanished")
        # a valid stdout too: only the exit code may refuse it
        if failure == "exit 1":
            return subprocess.CompletedProcess(argv, 1, "PRIVATE\n", "no remotes\n")
        return subprocess.CompletedProcess(argv, 0, "weird\n", "")

    assert REAL_REPO_VISIBILITY(tmp_path, run=run, which=_has_gh) is None


def test_open_decisions_names_the_branch_protection_precondition():
    answers = {"base_branch": "main"}
    assert set(sc.BRANCH_PROTECTION) == {"PUBLIC", "PRIVATE", "INTERNAL", None}
    for visibility, sentence in sc.BRANCH_PROTECTION.items():
        first, *rest = sc.open_decisions(answers, visibility)
        assert first.startswith(
            "Whether `scaffold-ci` becomes a required status check on `main`"
        )
        assert first.endswith(sentence), visibility
        assert rest == sc.open_decisions(answers)[1:]  # the other decisions stay
    assert sc.open_decisions(answers) == sc.open_decisions(answers, None)
    assert "HTTP 403" in sc.open_decisions(answers, "PRIVATE")[0]
    assert "HTTP 403" not in sc.open_decisions(answers, "PUBLIC")[0]  # sibling


def test_adopt_dry_run_reads_no_visibility(
    tmp_path, offline_preview, copier_spy, monkeypatch
):
    """A dry run changes nothing and asks no remote: gh would reach the network."""

    def refuse(dest):
        raise AssertionError("a dry run reads no visibility")

    monkeypatch.setattr(sc, "repo_visibility", refuse)
    repo = _team_repo(tmp_path)
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO), dry_run=True) == 0


def test_adopt_writes_the_baseline_and_the_adoption_record(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    monkeypatch.setattr(sc, "write_guard_baseline", lambda dest: 3)
    monkeypatch.setattr(sc, "today", lambda: "2026-10-01")
    asked: list[Path] = []
    monkeypatch.setattr(
        sc, "repo_visibility", lambda dest: asked.append(dest) or "PRIVATE"
    )
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", "docs/adr/0007-x.md": "# x\n"}
    )
    assert (
        sc.adopt({**ADOPT, "decisions_dir": "docs/adr"}, repo, "HEAD", str(REPO)) == 0
    )
    out = capsys.readouterr().out
    assert "framework create  .scaffold/guard.baseline" in out
    assert "framework create  docs/adr/0008-adopt-project-scaffold.md" in out
    record = (repo / "docs/adr/0008-adopt-project-scaffold.md").read_text()
    assert record.startswith(
        "# 0008 — Adopt project-scaffold (2026-10-01, scaffold.py)"
    )
    for fact in (
        "**Status:** proposed",
        "Packs: none (core only).",
        "Base branch: `main`",
        "3 baselined suppression(s)",
        "required status check on `main`",
        "project-scaffold was adopted into this existing repository.",
        # Hardening 52: the sentence for the visibility of the adopted repository
        sc.BRANCH_PROTECTION["PRIVATE"],
    ):
        assert fact in record, fact
    assert asked == [repo]


@pytest.mark.matrix
@pytest.mark.parametrize("visibility", ["PUBLIC", "PRIVATE", "INTERNAL", None])
@pytest.mark.parametrize("new", [True, False])
@pytest.mark.parametrize(
    "case",
    ["not needed", "added", "combined", "manual-add", "manual-replace", "manual-merge"],
)
def test_the_adoption_record_is_prettier_stable(tmp_path, new, case, visibility):
    """v0.2.2: the record is not owned, so a team's prettier hook sees it in the adopt commit. Each form of the
    exclude line counts, the three manual instructions too. Each branch-protection sentence counts: the PRIVATE
    one carries parentheses."""
    answers = {"packs": ["python"], "base_branch": "main"}
    rx, pc = sc.owned_exclude_regex(), "repos: []\n"
    teams = {  # the team file each manual instruction is written for
        "manual-add": pc,
        "manual-replace": 'exclude: "\\\\.csv$"\n' + pc,
        "manual-merge": "exclude: |\n  (?x)^a/\n" + pc,
    }
    exclude = f"manual: {sc.manual_exclude(teams[case], rx)}" if case in teams else case
    (tmp_path / "0001-adopt.md").write_text(
        sc.adoption_record(
            answers,
            "0001",
            2,
            "2026-10-01",
            new=new,
            exclude=exclude,
            visibility=visibility,
        )
    )
    # FileNotFoundError without npx: red, never skipped
    subprocess.run([*PRETTIER, "0001-adopt.md"], cwd=tmp_path, check=True)


def test_adopt_new_records_a_new_project(
    tmp_path, offline_preview, copier_data, monkeypatch
):
    # OK is personal: the overlay needs the rendered isolated-review skill, which the copier stand-in never writes
    monkeypatch.setattr(sc, "write_overlay", lambda dest, model: [])
    repo = tmp_path / "fresh"
    _git("init", "-q", "-b", "main", str(repo), cwd=tmp_path)
    assert sc.adopt(OK, repo, "HEAD", str(REPO), new=True) == 0
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "This project was started from project-scaffold." in record
    assert "Packs: python." in record


def test_the_previewed_record_number_counts_the_records_copier_renders(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """R8 (pre-flight finding): a client+logfire `new` renders 0001-logfire-sub-processor.md, so the plan and the
    write both say 0002. The copier stand-in renders the same tree the preview did."""
    real = subprocess.run

    def copier_renders(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            data = json.loads(Path(cmd[cmd.index("--data-file") + 1]).read_text())
            render(Path(cmd[-1]), **data)
            return subprocess.CompletedProcess(cmd, 0)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", copier_renders)
    monkeypatch.setattr(sc, "write_guard_baseline", lambda dest: 0)
    repo = tmp_path / "fresh"
    _git("init", "-q", "-b", "main", str(repo), cwd=tmp_path)
    answers = {**OK, "audience": "client", "observability": "logfire"}
    assert sc.adopt(answers, repo, "HEAD", str(REPO), new=True) == 0
    out = capsys.readouterr().out
    assert (
        repo / "docs/decisions/0001-logfire-sub-processor.md"
    ).is_file()  # presence: copier rendered one
    assert "framework create  docs/decisions/0002-adopt-project-scaffold.md" in out
    assert "framework wrote   docs/decisions/0002-adopt-project-scaffold.md" in out
    assert (repo / "docs/decisions/0002-adopt-project-scaffold.md").is_file()


def test_adopt_refuses_an_existing_baseline(tmp_path):
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", ".scaffold/guard.baseline": "# left over\n"}
    )
    assert "already exists" in sc.adopt_refusal(repo, ADOPT)


@pytest.mark.parametrize("how", ["team-gitignore", "global-excludes"])
def test_adopt_refuses_a_baseline_git_would_ignore(tmp_path, how):
    """Review Focus 5: an ignored baseline is never committed, and every pull request then fails the ratchet."""
    files = {
        "README.md": "# team\n",
        **({".gitignore": ".*/\n"} if how == "team-gitignore" else {}),
    }
    repo = _team_repo(tmp_path, files)
    if how == "global-excludes":
        (tmp_path / "global-ignore").write_text(".scaffold/\n")
        _git("config", "core.excludesFile", str(tmp_path / "global-ignore"), cwd=repo)
    for new in (False, True):
        reason = sc.adopt_refusal(repo, ADOPT, new=new)
        assert (
            reason is not None and "git would ignore .scaffold/guard.baseline" in reason
        ), new
    other = tmp_path / "other"
    other.mkdir()
    assert (
        sc.adopt_refusal(_team_repo(other), ADOPT) is None
    )  # sibling: a plain repo passes


def test_a_failed_baseline_after_copier_exits_3(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    def fails(dest):
        raise subprocess.CalledProcessError(
            2, ["make", "scaffold-guard-baseline"], stderr="make: *** No rule\n"
        )

    monkeypatch.setattr(sc, "write_guard_baseline", fails)
    repo = _team_repo(tmp_path)
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == sc.COPIER_FAILED
    err = capsys.readouterr().err
    assert (
        "writing the framework files failed after copier ran" in err
        and "No rule" in err
    )
    assert "git branch -D scaffold-adopt-20260930-1200" in err


def test_the_baseline_path_is_one_rule_with_the_guard():
    guard = load_module(
        REPO / "template/project/scripts/scaffold/guard.py", "guard_baseline_parity"
    )
    assert sc.BASELINE == guard.BASELINE.as_posix() == ".scaffold/guard.baseline"


def test_adopt_new_refuses_a_tracked_baseline_git_would_ignore(tmp_path):
    """R17: `--no-index`, so a tracked-but-ignored path still counts. The baseline is tracked and then removed from
    the tree (only `new` skips the clean-tree check), so the exists check cannot be what refuses."""
    repo = _team_repo(tmp_path, {"README.md": "# team\n", ".gitignore": ".scaffold/\n"})
    (repo / ".scaffold").mkdir()
    (repo / ".scaffold/guard.baseline").write_text("# x\n")
    _git(
        "add", "-f", ".scaffold/guard.baseline", cwd=repo
    )  # a throwaway repo: force-tracking an ignored path
    _git("commit", "-qm", "tracked", cwd=repo)
    (repo / ".scaffold/guard.baseline").unlink()
    reason = sc.adopt_refusal(repo, ADOPT, new=True)
    assert reason is not None and "git would ignore .scaffold/guard.baseline" in reason


# --- v0.2.2: a pre-commit exclude for owned files when the team's hooks reformat them (Task 4) -----------

TEAM_PC = "repos:\n  - repo: https://github.com/psf/black-pre-commit-mirror\n    rev: 24.1.0\n    hooks:\n      - id: black\n"


def test_detect_prints_the_team_formatter_hooks_and_exclude(tmp_path, capsys):
    (tmp_path / ".pre-commit-config.yaml").write_text("exclude: '\\.csv$'\n" + TEAM_PC)
    assert sc.main(["detect", "--dest", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["formatter_hooks"] == ["black"]
    assert out["precommit_exclude"] == "\\.csv$"


LOCAL_FMT_PC = (
    "repos:\n  - repo: local\n    hooks:\n      - id: fmt\n        name: fmt\n        entry: ./fmt.sh\n"
    "        language: script\n  - repo: https://github.com/pre-commit/pre-commit-hooks\n    rev: v5.0.0\n"
    "    hooks:\n      - id: check-yaml\n      - id: black\n"
)


def test_detect_prints_every_team_hook_id(tmp_path, capsys):
    """Hardening 5: the skill can ask about a formatter that FORMATTER_HOOKS does not know, such as a local `fmt`."""
    (tmp_path / ".pre-commit-config.yaml").write_text(
        LOCAL_FMT_PC
        + "  # >>> scaffold:core >>>\n  - repo: local\n    hooks:\n      - id: gitleaks\n  # <<< scaffold:core <<<\n"
    )
    assert sc.main(["detect", "--dest", str(tmp_path)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["formatter_hooks"] == ["black"]  # the key and its format stay
    assert out["precommit_hooks"] == [
        "black",
        "check-yaml",
        "fmt",
    ]  # no scaffold block hook


def test_adopt_adds_the_exclude_for_an_unknown_local_formatter_when_approved(
    tmp_path, offline_preview, copier_data, capsys, monkeypatch
):
    """Hardening 5: `exclude_owned: true` counts as approved without a hook from FORMATTER_HOOKS."""
    built = _adopt_regex(monkeypatch)
    team = LOCAL_FMT_PC.replace("      - id: black\n", "")
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", ".pre-commit-config.yaml": team}
    )
    assert sc.team_formatter_hooks(repo) == []  # presence sibling: no known formatter
    assert sc.adopt({**ADOPT, "exclude_owned": True}, repo, "HEAD", str(REPO)) == 0
    assert (
        repo / ".pre-commit-config.yaml"
    ).read_text() == f"exclude: '{built[0]}'\n" + team
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "- Pre-commit exclude for scaffold-owned files: added\n" in record


def test_team_formatter_hooks_ignores_scaffold_blocks(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text(
        TEAM_PC
        + "  # >>> scaffold:core >>>\n  - repo: local\n    hooks:\n      - id: prettier\n  # <<< scaffold:core <<<\n"
    )
    assert sc.team_formatter_hooks(tmp_path) == ["black"]
    assert sc.team_formatter_hooks(tmp_path / "missing") == []


def test_owned_exclude_regex_covers_owned_and_spares_team_files(tmp_path):
    proj = render(tmp_path / "p", sync=True, packs=[])
    rx = re.compile(sc.owned_exclude_regex())
    owned = [
        f for f in rendered_files(proj) if spec_for(ownership()["owned"]).match_file(f)
    ]
    others = [f for f in rendered_files(proj) if f not in owned]
    assert owned and others
    assert [f for f in owned if not rx.search(f)] == []
    assert [f for f in others if rx.search(f)] == []


def test_owned_exclude_regex_covers_only_the_owned_files_of_this_project(tmp_path):
    """S17: a core-only adopt must not hide a team's own ruff.toml, pytest.ini or tests/canary/ from its hooks."""
    team_paths = [
        "ruff.toml",
        "ty.toml",
        "pytest.ini",
        "tests/canary/x",
        "src/pkg/_scaffold/x.py",
    ]
    core = render(tmp_path / "core", sync=True, packs=[])
    py = render(tmp_path / "py", sync=True)  # python pack, agent layer on
    for proj, hidden in ((core, False), (py, True)):
        files = rendered_files(proj)
        rx = re.compile(sc.owned_exclude_regex(files))
        owned = [f for f in files if spec_for(ownership()["owned"]).match_file(f)]
        assert len(owned) > 5  # it examined the rendered owned files
        assert [
            f for f in owned if not rx.search(f)
        ] == []  # still covers every owned file it rendered
        assert [f for f in files if f not in owned and rx.search(f)] == []
        assert rx.search(".copier-answers.scaffold.yml")
        assert {p: bool(rx.search(p)) for p in team_paths} == dict.fromkeys(
            team_paths, hidden
        )
    with pytest.raises(ValueError):
        sc.owned_exclude_regex([])  # never `^(?:)`, which matches every path


@pytest.mark.parametrize(
    ("text", "outcome", "expect"),
    [
        (TEAM_PC, "added", "exclude: '^(?:"),
        ("exclude: '\\.csv$'\n" + TEAM_PC, "combined", "exclude: '(?:\\.csv$)|^(?:"),
        ("exclude: |\n  (?x)^(\n    a/\n  )\n" + TEAM_PC, "manual", None),
    ],
    ids=["added", "combined", "manual"],
)
def test_add_precommit_exclude(text, outcome, expect):
    rx = sc.owned_exclude_regex()
    new, got = sc.add_precommit_exclude(text, rx)
    assert got == outcome
    if expect is None:
        assert new == text
    else:
        assert expect in new
        loaded = yaml.safe_load(new)
        assert (
            loaded["repos"] == yaml.safe_load(TEAM_PC)["repos"]
        )  # team hooks untouched
        assert re.compile(loaded["exclude"]).search("scripts/scaffold/guard.py")
        if outcome == "combined":
            assert re.compile(loaded["exclude"]).search(
                "seeds/x.csv"
            )  # the team's pattern survives


def _adopt_regex(monkeypatch) -> list[str]:
    """The regexes adopt built: S17 wants the rendered file list passed, never the whole owned class."""
    built, real = [], sc.owned_exclude_regex

    def spy(rendered=None):
        assert rendered, "adopt must pass the rendered file list"
        built.append(real(rendered))
        return built[-1]

    monkeypatch.setattr(sc, "owned_exclude_regex", spy)
    return built


@pytest.mark.parametrize(
    ("exclude_owned", "outcome"), [(False, "declined"), (True, "added")]
)
def test_adopt_applies_the_exclude_only_when_approved(
    tmp_path, offline_preview, copier_data, capsys, monkeypatch, exclude_owned, outcome
):
    """The one approved team edit outside a block: the plan names it, the record says what happened."""
    built = _adopt_regex(monkeypatch)
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", ".pre-commit-config.yaml": TEAM_PC}
    )
    answers = {**ADOPT, "exclude_owned": exclude_owned}
    assert sc.adopt(answers, repo, "HEAD", str(REPO)) == 0
    assert "exclude_owned" not in copier_data[0]
    planned = (
        "edit .pre-commit-config.yaml: top-level exclude for scaffold-owned files (approved): added"
        in capsys.readouterr().out
    )
    assert planned == exclude_owned
    text = (repo / ".pre-commit-config.yaml").read_text()
    if exclude_owned:
        assert (
            len(built) == 1 and "ruff" not in built[0]
        )  # core only: no python-pack paths
        assert text == f"exclude: '{built[0]}'\n" + TEAM_PC
    else:
        assert (
            text == TEAM_PC
        )  # byte-identical: the copier stand-in writes no block either
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert f"- Pre-commit exclude for scaffold-owned files: {outcome}\n" in record


@pytest.mark.parametrize(
    ("team", "outcome"),
    [
        (TEAM_PC, "added"),
        ("exclude: '\\.csv$'\n" + TEAM_PC, "combined"),
        (
            'exclude: "\\\\.csv$"\n' + TEAM_PC,
            "manual",
        ),  # double quotes: the team's own form
    ],
)
def test_adopt_dry_run_prints_the_real_exclude_outcome(
    tmp_path, offline_preview, copier_data, capsys, monkeypatch, team, outcome
):
    """Hardening 6: the plan runs the exclude edit in memory, on the text the copier task's sync will leave, and
    names the outcome that the real run then records. Never the constant "(approved)" of v0.2.2."""
    built = _adopt_regex(monkeypatch)
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", ".pre-commit-config.yaml": team}
    )
    answers = {**ADOPT, "exclude_owned": True}
    assert sc.adopt(answers, repo, "HEAD", str(REPO), dry_run=True) == 0
    out = capsys.readouterr().out
    assert (repo / ".pre-commit-config.yaml").read_text() == team  # a dry run
    planned = [ln for ln in out.splitlines() if "top-level exclude" in ln]
    head = ".pre-commit-config.yaml: top-level exclude for scaffold-owned files (approved): "
    if outcome == "manual":
        how = sc.manual_exclude(team, built[0])
        assert f"{head}manual, the script does not change the file: {how}" in out
        assert planned == [
            head + "manual, the script does not change the file: " + how.splitlines()[0]
        ]
    else:
        assert planned == [f"edit {head}{outcome}"]
    # the real run records the outcome that the plan named
    assert sc.adopt(answers, repo, "HEAD", str(REPO)) == 0
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert f"- Pre-commit exclude for scaffold-owned files: {outcome}" in record


def test_adopt_without_team_formatter_hooks_needs_no_exclude(
    tmp_path, offline_preview, copier_data, capsys
):
    repo = _team_repo(tmp_path)
    assert sc.adopt({**ADOPT, "exclude_owned": True}, repo, "HEAD", str(REPO)) == 0
    assert "top-level exclude" not in capsys.readouterr().out
    assert not (repo / ".pre-commit-config.yaml").exists()
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "- Pre-commit exclude for scaffold-owned files: not needed\n" in record


def _suggested(instruction: str) -> str:
    """The pattern of the line a manual instruction suggests, as pre-commit would load it."""
    return yaml.safe_load(instruction.split("`")[1])["exclude"]


@pytest.mark.parametrize(
    ("team", "team_path"),
    [
        ('exclude: "\\\\.csv$"\n', "seeds/x.csv"),  # double quotes
        ("exclude: \\.csv$  # data files\n", "seeds/x.csv"),  # a trailing comment
        # a block scalar: the value ends in a newline, which single quotes cannot carry
        ("exclude: |\n  ^vendor/\n", "vendor/\n"),
    ],
    ids=["double-quoted", "comment", "block-scalar"],
)
def test_a_manual_exclude_replacement_line_keeps_the_team_pattern(team, team_path):
    """Ruling S15: the line to apply by hand combines the team's pattern; it never replaces or duplicates it."""
    rx = sc.owned_exclude_regex()
    assert sc.add_precommit_exclude(team + TEAM_PC, rx) == (team + TEAM_PC, "manual")
    instruction = sc.manual_exclude(team + TEAM_PC, rx)
    assert instruction.startswith("replace the top-level exclude with the line below")
    team_pattern = yaml.safe_load(team)["exclude"]
    assert (
        _suggested(instruction) == f"(?:{team_pattern})|{rx}"
    )  # loads back as written
    pattern = re.compile(_suggested(instruction))
    assert re.search(team_pattern, team_path) and pattern.search(team_path)
    assert pattern.search("scripts/scaffold/guard.py")


@pytest.mark.parametrize(
    ("team", "fragment"),
    [
        # inline flags: a (?:...) wrap would move them off the start of the pattern
        ("exclude: |\n  (?x)^(\n    a/\n  )\n", '`"(?x)^(\\n  a/\\n)\\n"`'),
        ("exclude: null\n", "`null`"),  # not a string
        # duplicate keys: YAML keeps the last, so each one is named
        (
            "exclude: '^a/'\nexclude: '^b/'\n",
            "2 top-level exclude keys (`'^a/'`, `'^b/'`)",
        ),
    ],
    ids=["inline-flags", "null", "duplicate-keys"],
)
def test_a_manual_exclude_merge_instruction_names_both_patterns(team, fragment):
    rx = sc.owned_exclude_regex()
    assert sc.add_precommit_exclude(team + TEAM_PC, rx)[1] == "manual"
    instruction = sc.manual_exclude(team + TEAM_PC, rx)
    assert instruction.startswith("merge by hand")
    assert f"`{rx}`" in instruction and fragment in instruction


def test_a_manual_exclude_with_no_team_exclude_adds_the_line():
    rx = sc.owned_exclude_regex()
    instruction = sc.manual_exclude(TEAM_PC, rx)
    assert instruction.startswith("add the line below by hand")
    assert _suggested(instruction) == rx


def test_adopt_records_and_prints_the_manual_line_with_the_team_pattern(
    tmp_path, offline_preview, copier_data, capsys, monkeypatch
):
    built = _adopt_regex(monkeypatch)
    team = 'exclude: "\\\\.csv$"\n' + TEAM_PC
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", ".pre-commit-config.yaml": team}
    )
    assert sc.adopt({**ADOPT, "exclude_owned": True}, repo, "HEAD", str(REPO)) == 0
    assert (repo / ".pre-commit-config.yaml").read_text() == team  # manual: untouched
    assert len(built) == 1
    line = f"manual: {sc.manual_exclude(team, built[0])}"
    assert f".pre-commit-config.yaml: {line}" in capsys.readouterr().out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert f"- Pre-commit exclude for scaffold-owned files: {line}\n" in record
    assert re.compile(_suggested(line)).search("seeds/x.csv")


# --- v0.2.1 Task 15: new rolls back, a temporary data file, OSError, the legacy signal (R9, R17, M2, M7, M8) ---


def test_a_copier_failure_in_new_empties_an_existing_destination(
    tmp_path, offline_preview, monkeypatch, capsys
):
    dest = tmp_path / "proj"
    dest.mkdir()
    real = subprocess.run

    def copier_fails(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            raise subprocess.CalledProcessError(1, cmd)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", copier_fails)
    monkeypatch.setattr(sc, "bootstrap_commands", lambda answers, packs_dir, dest: [])
    argv = [
        "new",
        "--answers",
        str(_answers_file(tmp_path)),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
    ]
    assert sc.main(argv) == 2
    assert (
        dest.is_dir() and list(dest.iterdir()) == []
    )  # it existed empty, so it stays, empty


def test_adopt_works_under_a_read_only_parent(tmp_path, offline_preview, copier_spy):
    """M7: the data file went into dest.parent, and a read-only parent gave a traceback."""
    repo = _team_repo(tmp_path)
    tmp_path.chmod(0o555)
    try:
        assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    finally:
        tmp_path.chmod(0o755)


def test_a_missing_uvx_in_the_pristine_render_changes_nothing(
    tmp_path, monkeypatch, copier_spy, capsys
):
    """M8: FileNotFoundError is an OSError, not a CalledProcessError."""

    def no_uvx(data_file, out, ref, src):
        raise FileNotFoundError(2, "No such file or directory", "uvx")

    monkeypatch.setattr(sc, "render_preview", no_uvx)
    proj = _v013(tmp_path, monkeypatch, legacy=True)
    assert sc.update(proj, None, False) == 2
    assert "nothing was changed" in capsys.readouterr().err
    assert copier_spy == [] and _git_out(proj, "branch", "--show-current") == "main"


def test_a_missing_uvx_for_the_update_exits_3(
    tmp_path, monkeypatch, stub_render, capsys
):
    real = subprocess.run

    def no_uvx(cmd, **kw):
        if cmd[0] == "uvx":
            raise FileNotFoundError(2, "No such file or directory", "uvx")
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", no_uvx)
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    proj = _committed(_project(tmp_path, "v0.1.9", src=str(tmp_path / "clone")))
    assert sc.update(proj, None, False) == sc.COPIER_FAILED
    err = capsys.readouterr().err
    assert (
        "could not run uvx" in err
        and "git branch -D scaffold-update-20260930-1200" in err
    )


def test_a_v01x_project_from_a_fork_is_still_legacy(tmp_path):
    """M2: a mirror or fork under another name; the v0.1.x layout is the second signal."""
    proj = tmp_path / "proj"
    for rel in ("docs/scaffold.md", "scripts/guard.py"):
        (proj / rel).parent.mkdir(parents=True, exist_ok=True)
        (proj / rel).write_text("x\n")
    (proj / ".copier-answers.yml").write_text(
        "_commit: v0.1.3\n_src_path: gh:someone/our-fork\n"
    )
    assert sc.is_legacy_project(proj)
    (proj / "scripts/guard.py").unlink()
    assert not sc.is_legacy_project(proj)  # sibling: one file alone is not the layout


def test_a_v01x_project_rendered_from_a_local_clone_under_another_name_is_legacy(
    tmp_path, monkeypatch, copier_spy, capsys
):
    """Carry 4 (live repro): the serial gate ran from a clone in a folder named `gate`, so `_src_path` ended in
    `gate` and the update said "not a scaffolded project". A real v0.1.3 render is recognized by its layout."""
    monkeypatch.setattr(sc, "PLUGIN_VERSION", "0.2.0")
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    monkeypatch.setattr(
        sc, "write_pristine", lambda dest, recorded, src: dest
    )  # no second render
    proj = tmp_path / "proj"
    run_copy(
        str(REPO),
        str(proj),
        data=BASE_ANSWERS,
        vcs_ref="v0.1.3",
        defaults=True,
        unsafe=True,
        skip_tasks=True,
        quiet=True,
    )
    answers = proj / ".copier-answers.yml"
    answers.write_text(
        answers.read_text().replace(
            f"_src_path: {REPO}", f"_src_path: {tmp_path / 'gate'}"
        )
    )
    assert f"_src_path: {tmp_path / 'gate'}" in answers.read_text()  # the edit landed
    _committed(proj)
    _origin_head(proj, "main")
    assert sc.update(proj, None, False) == 0
    assert _git_out(proj, "log", "-1", "--format=%s") == sc.RENAME_COMMIT_MSG


def test_new_refuses_a_baseline_git_would_ignore_and_rolls_back(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    """R17 for `new`: a global excludes file that ignores .scaffold/ is refused after git init, and rolled back."""
    monkeypatch.setattr(sc, "bootstrap_commands", lambda answers, packs_dir, dest: [])
    # the copier stand-in renders no review skill: without the refusal, `new` must reach exit 0, not a SystemExit
    monkeypatch.setattr(sc, "write_overlay", lambda dest, model: [])
    (tmp_path / "global-ignore").write_text(".scaffold/\n")
    (tmp_path / "gitconfig").write_text(
        f"[core]\n\texcludesFile = {tmp_path / 'global-ignore'}\n"
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    dest = tmp_path / "proj"
    argv = [
        "new",
        "--answers",
        str(_answers_file(tmp_path)),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
    ]
    assert sc.main(argv) == 2
    assert "git would ignore .scaffold/guard.baseline" in capsys.readouterr().err
    assert not dest.exists() and copier_spy == []


def test_adopt_new_keeps_the_top_folder_refusal(tmp_path):
    """Ledger 133: under --new, only the clean-tree, pyproject and branch steps are skipped."""
    repo = _team_repo(tmp_path, commit=False)
    (repo / "sub").mkdir()
    assert "not the top folder" in sc.adopt_refusal(repo / "sub", ADOPT, new=True)


@pytest.mark.parametrize("value", [True, 1.1, 10, None, ["main"]])
def test_a_base_branch_that_is_not_a_string_is_refused(value):
    """Task 7 minor: str(True) is "True" and str(1.10) is "1.1"; copier would store the wrong branch name."""
    errors = sc.validate({**ADOPT, "base_branch": value})
    assert any("base_branch" in e for e in errors)


def test_a_string_base_branch_still_validates():  # sibling of the type refusal
    assert sc.validate({**ADOPT, "base_branch": "1.10"}) == []


def test_new_names_an_unusable_init_default_branch(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    """Task 7 minor: git accepts `feat+x` as init.defaultBranch, the template does not; say so, not "check
    network access"."""
    monkeypatch.setattr(sc, "bootstrap_commands", lambda answers, packs_dir, dest: [])
    (tmp_path / "gitconfig").write_text("[init]\n\tdefaultBranch = feat+x\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    dest = tmp_path / "proj"
    argv = [
        "new",
        "--answers",
        str(_answers_file(tmp_path)),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
    ]
    assert sc.main(argv) == 2
    err = capsys.readouterr().err
    assert "'feat+x'" in err and "init.defaultBranch" in err
    assert "check network access" not in err
    assert not dest.exists() and copier_spy == []


def test_adopt_with_the_agent_layer_off_ignores_a_malformed_team_settings_json(
    tmp_path, offline_preview, copier_spy
):
    """R19 end to end (Task 13 carry): the team's settings.json is not ours, so its content cannot refuse."""
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", ".claude/settings.json": "{ not json"}
    )
    assert ADOPT["agent_layer"] is False
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    assert len(copier_spy) == 1
    assert (repo / ".claude/settings.json").read_text() == "{ not json"


def test_the_precheck_reads_managed_files_as_strictly_as_the_sync(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    """Task 13 carry: the copier task's sync reads a managed file as strict UTF-8 (sync_blocks._read). Under a
    non-UTF-8 locale, read_text() decodes anything, so a pre-check on read_text() would pass a file the sync then
    fails on, after the branch exists. Simulated: read_text() of the team's Makefile decodes as Latin-1."""
    repo = _team_repo(tmp_path)
    (repo / "Makefile").write_bytes(b"build:\n\t@echo caf\xe9\n")
    _git("add", "-A", cwd=repo)
    _git("commit", "-qm", "latin-1 makefile", cwd=repo)
    real_read_text = Path.read_text

    def latin1_locale(self, encoding=None, errors=None):
        if encoding is None and self == repo / "Makefile":
            return self.read_bytes().decode("latin-1")
        return real_read_text(self, encoding, errors)

    monkeypatch.setattr(Path, "read_text", latin1_locale)
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 2
    assert "Makefile is not UTF-8 text" in capsys.readouterr().err
    assert copier_spy == [] and _git_out(repo, "branch", "--show-current") == "main"


def test_a_system_exit_after_copier_rolls_new_back(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    """R9 (fix round 1): write_overlay exits with SystemExit after copier ran; `new` still rolls back."""
    monkeypatch.setattr(sc, "bootstrap_commands", lambda answers, packs_dir, dest: [])

    def overlay_exits(dest, model):
        raise SystemExit("cannot write personal overlay: stand-in")

    monkeypatch.setattr(sc, "write_overlay", overlay_exits)
    dest = tmp_path / "proj"
    argv = [
        "new",
        "--answers",
        str(_answers_file(tmp_path)),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
    ]
    assert sc.main(argv) == 2
    err = capsys.readouterr().err
    assert "cannot write personal overlay: stand-in" in err and "new rolled back" in err
    assert (
        len(copier_spy) == 1 and not dest.exists()
    )  # it got past copier, then was undone


def test_adopt_plan_reads_managed_files_without_an_older_refs_read(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    """Fix round 1: `adopt --ref v0.2.0` loads a sync_blocks.py with no _read; the plan reads the same way."""
    real_load = sc._load

    def without_read(path, name):
        mod = real_load(path, name)
        del mod._read
        return mod

    monkeypatch.setattr(sc, "_load", without_read)
    repo = _team_repo(
        tmp_path, {"README.md": "# team\n", "Makefile": "build:\r\n\t@true\r\n"}
    )
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    assert "block  insert         Makefile [scaffold:core]" in capsys.readouterr().out
    assert len(copier_spy) == 1


def test_the_fallback_reader_is_as_strict_as_sync_blocks(tmp_path):
    """The fallback spells sync_blocks._read's rule: same text for CRLF, same refusal for non-UTF-8."""
    sb = load_module(
        REPO / "template/project/scripts/scaffold/sync_blocks.py", "sb_fr1"
    )

    class NoRead:
        pass

    for raw in (b"a\r\nb\r\r\nc\rd\n", b"plain\n"):
        f = tmp_path / "f"
        f.write_bytes(raw)
        assert sc._read_managed(NoRead(), f) == sb._read(f)[0]
    assert sc._read_managed(NoRead(), tmp_path / "missing") is None
    (tmp_path / "f").write_bytes(b"caf\xe9\n")
    with pytest.raises(UnicodeDecodeError):
        sc._read_managed(NoRead(), tmp_path / "f")


def _new_argv(tmp_path, dest) -> list[str]:
    return [
        "new",
        "--answers",
        str(_answers_file(tmp_path)),
        "--dest",
        str(dest),
        "--ref",
        "HEAD",
        "--src",
        str(REPO),
    ]


@pytest.mark.parametrize("exc", [KeyboardInterrupt, RuntimeError])
def test_any_exception_after_copier_rolls_new_back_and_propagates(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys, exc
):
    """R9 (fix round 2): an interrupt or an unexpected error after git init still removes what `new` made."""
    monkeypatch.setattr(sc, "bootstrap_commands", lambda answers, packs_dir, dest: [])

    def overlay_raises(dest, model):
        raise exc("stand-in")

    monkeypatch.setattr(sc, "write_overlay", overlay_raises)
    dest = tmp_path / "proj"
    with pytest.raises(exc):
        sc.main(_new_argv(tmp_path, dest))
    assert (
        len(copier_spy) == 1 and not dest.exists()
    )  # it got past copier, then was undone
    assert "new rolled back" in capsys.readouterr().err


def test_an_incomplete_rollback_names_what_is_left(tmp_path, monkeypatch, capsys):
    """R9 (fix round 2): a removal that fails must not be reported as a clean rollback."""
    step = "mkdir locked && touch locked/kept && chmod 555 locked && false"
    monkeypatch.setattr(
        sc,
        "bootstrap_commands",
        lambda answers, packs_dir, dest: [(dest, ["sh", "-c", step])],
    )
    dest = tmp_path / "proj"
    try:
        assert sc.main(_new_argv(tmp_path, dest)) == 2
        err = capsys.readouterr().err
        assert "new rollback incomplete" in err and str(dest / "locked/kept") in err
        assert "is as it was before this run" not in err
        assert (dest / "locked/kept").exists()  # the message tells the truth
    finally:
        (dest / "locked").chmod(0o755)


def test_the_record_number_is_one_rule_with_migrate_py(tmp_path):
    mig = load_module(REPO / "scripts/migrate.py", "migrate_number_parity")
    for names in ([], ["0001-a.md", "0012-b.md"], ["001-a.md"], ["_template.md"]):
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        folder.mkdir()
        for n in names:
            (folder / n).write_text("# x\n")
        assert sc.next_record_number(folder) == mig.next_record_number(folder), names


def test_update_keeps_the_last_migration_list_as_previous(
    tmp_path, monkeypatch, copier_spy, capsys
):
    """R10: a v0.2.0 project keeps its leftovers list for the v0.2.1 migration record; it is not reprinted."""
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    proj = _committed(_project(tmp_path, "v0.2.0", src=str(tmp_path / "clone")))
    state = sc.git_dir(proj) / "scaffold"
    state.mkdir()
    (state / "legacy-targets").write_text("Makefile:3: v0.1.x target 'guard'\n")
    assert sc.update(proj, None, False) == 0
    assert (
        state / "legacy-targets.previous"
    ).read_text() == "Makefile:3: v0.1.x target 'guard'\n"
    assert not (state / "legacy-targets").exists()
    assert "v0.1.x target 'guard'" not in capsys.readouterr().out


def test_the_record_rules_are_one_rule_with_migrate_py(tmp_path, monkeypatch):
    """Fix round 1: the copies migrate.py keeps of scaffold.py's record rules (plan-mandated) stay equal."""
    mig = load_module(REPO / "scripts/migrate.py", "migrate_record_parity")
    assert sc.RECORD_NUMBER.pattern == mig.RECORD_NUMBER.pattern
    baseline = tmp_path / "guard.baseline"
    baseline.write_text(
        "# guard baseline\na.py\tsuppression\tnoqa\t2\n\nb.py\tsuppression\ttype: ignore\t3\n"
    )
    assert sc.baseline_entries(baseline) == mig._baseline_entries(baseline) == 5
    missing = tmp_path / "missing"
    assert sc.baseline_entries(missing) == mig._baseline_entries(missing) == 0
    record = mig.migration_record(
        "0001", "v0.2.1", "trunk", 0, True, [], "2026-10-01"
    ).splitlines()
    decisions = sc.open_decisions({"base_branch": "trunk"})
    assert decisions  # presence sibling
    for d in decisions:
        assert f"- {d}" in record, d

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 31, 23, 30, tzinfo=UTC).astimezone(tz)

    monkeypatch.setattr(sc, "datetime", Frozen)
    monkeypatch.setattr(mig, "datetime", Frozen)
    assert sc.today() == mig.today()
    assert sc.today() == Frozen.now().astimezone().date().isoformat()


def test_update_base_branch_at_the_plugin_version_is_not_nothing_to_do(
    tmp_path, capsys, monkeypatch, copier_spy
):
    """Review Focus 4 at the same version: the rename runs at the project's own `_commit`, not an early exit."""
    src = str(tmp_path / "clone")
    proj = _committed(_project(tmp_path, f"v{PLUGIN_V}", src=src, base_branch="master"))
    assert (
        sc.main(["update", "--dest", str(proj), "--dry-run", "--base-branch", "main"])
        == 0
    )
    out = capsys.readouterr().out
    assert copier_spy.pop() == sc.update_argv(f"v{PLUGIN_V}", {"base_branch": "main"})
    assert "nothing to update" not in out
    assert (
        sc.main(["update", "--dest", str(proj), "--dry-run", "--base-branch", "master"])
        == 0
    )
    out = (
        capsys.readouterr().out
    )  # sibling: an equal answer keeps the early exit and says so
    assert (
        "nothing to update. The base branch is already master." in out
        and copier_spy == []
    )
    assert (
        sc.main(
            ["update", "--dest", str(proj), "--dry-run", "--base-branch", "bad name"]
        )
        == 2
    )
    # M3: the rename path probes the tag too; an unreachable remote source exits 2 before copier (README exit 2)
    (tmp_path / "remote").mkdir()
    remote = _project(tmp_path / "remote", f"v{PLUGIN_V}", base_branch="master")
    calls = _fake_ls_remote(monkeypatch, 2)
    assert (
        sc.main(["update", "--dest", str(remote), "--dry-run", "--base-branch", "main"])
        == 2
    )
    assert calls and copier_spy == []


def test_update_at_the_plugin_version_records_a_renamed_base_branch(
    tmp_path, monkeypatch
):
    """Review Focus 4, real copier: master -> main right after an update to this version changes the answer and
    exactly the files that render it."""
    from e2e.support import commit_working_tree, sh

    monkeypatch.setattr(sc, "timestamp", lambda: "20261001-1200")
    clone = tmp_path / "project-scaffold"
    sh(["git", "clone", "-q", str(REPO), str(clone)], tmp_path)
    commit_working_tree(clone)
    sh(
        ["git", "tag", "-f", f"v{PLUGIN_V}"], clone
    )  # throwaway clone: the project is at the plugin version
    proj = tmp_path / "proj"
    data = {**ADOPT_NO_BASE, "base_branch": "master"}
    run_copy(
        str(clone),
        str(proj),
        data=data,
        vcs_ref=f"v{PLUGIN_V}",
        defaults=True,
        unsafe=True,
        quiet=True,
    )
    af = proj / ".copier-answers.scaffold.yml"
    assert yaml.safe_load(af.read_text())["_commit"] == f"v{PLUGIN_V}"
    _committed(proj)
    depends = [
        "scripts/scaffold/review-diff.sh",
        ".github/workflows/scaffold-ci.yml",
        "scaffold.mk",
        "docs/scaffold/about.md",
    ]
    assert all(
        "master" in (proj / rel).read_text() for rel in depends
    )  # presence sibling
    assert sc.update(proj, None, False, base_branch="main") == 0
    assert yaml.safe_load(af.read_text())["base_branch"] == "main"
    for rel in depends:
        text = (proj / rel).read_text()
        assert "main" in text and "master" not in text, rel
    # no other managed file changes, and no new file
    changed = set(_git_out(proj, "diff", "--name-only", "HEAD").splitlines())
    assert changed == {".copier-answers.scaffold.yml", *depends}
    assert _git_out(proj, "ls-files", "--others", "--exclude-standard") == ""


# --- v0.3.0: detect the dbt answers, with the team's pins first (Task 8) -----------------------------------


def _dbt_repo(tmp_path, *, lock="", precommit="", profiles=""):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "dbt_project.yml").write_text("name: jaffle\nprofile: jaffle\n")
    for name, text in (
        ("uv.lock", lock),
        (".pre-commit-config.yaml", precommit),
        ("profiles.yml", profiles),
    ):
        if text:
            (tmp_path / name).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    return tmp_path


LOCK = "".join(
    f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n'
    for n, v in [
        ("dbt-core", "1.10.13"),
        ("dbt-bigquery", "1.10.2"),
        ("dbt-bouncer", "1.25.0"),
        ("shandy-sqlfmt", "0.28.2"),
    ]
)
SQLFMT_HOOK = "repos:\n  - repo: https://github.com/tconbeer/sqlfmt\n    rev: v0.21.3\n    hooks:\n      - id: sqlfmt\n"


def test_detect_dbt_uses_the_team_pins_and_names_their_sources(tmp_path):
    d = sc.detect_dbt(_dbt_repo(tmp_path, lock=LOCK, precommit=SQLFMT_HOOK))
    assert (d["dbt_adapter"], d["dbt_version"], d["dbt_adapter_version"]) == (
        "bigquery",
        "1.10.13",
        "1.10.2",
    )
    assert (d["sql_formatter"], d["sql_formatter_version"]) == (
        "sqlfmt",
        "0.21.3",
    )  # the hook rev wins (A12)
    assert d["dbt_bouncer_version"] == "1.25.0"
    assert d["sources"]["sql_formatter_version"] == "team .pre-commit-config.yaml"
    assert d["sources"]["dbt_version"] == "team uv.lock"
    assert d["notes"] == []  # presence sibling of the L2 notes tests


BOUNCER_HOOK = (
    "repos:\n  - repo: https://github.com/godatadriven/dbt-bouncer\n    rev: v1.25.0\n"
    "    hooks:\n      - id: dbt-bouncer\n"
)


def test_detect_dbt_reads_the_bouncer_pin_of_the_team_hook(tmp_path):
    """R2 (A12): a team that pins dbt-bouncer only through its pre-commit hook is detected, and refused below 4.0.0."""
    repo = _dbt_repo(tmp_path, precommit=BOUNCER_HOOK)
    d = sc.detect_dbt(repo)
    assert d["dbt_bouncer_version"] == "1.25.0"
    assert d["sources"]["dbt_bouncer_version"] == "team .pre-commit-config.yaml"
    err = sc.dbt_refusal(
        repo,
        {
            **BASE_ANSWERS,
            **DBT_ANSWERS,
            "dbt_bouncer_version": d["dbt_bouncer_version"],
        },
    )
    assert err.startswith("dbt-bouncer 1.25.0 has no baseline support")


def test_detect_dbt_falls_back_to_the_scaffold_pins(tmp_path):
    d = sc.detect_dbt(
        _dbt_repo(
            tmp_path, profiles="jaffle:\n  outputs:\n    dev:\n      type: snowflake\n"
        )
    )
    assert (
        d["dbt_adapter"] == "snowflake" and d["dbt_version"] is None
    )  # the skill asks (spec §3.1 rule 3)
    assert (d["sql_formatter"], d["sql_formatter_version"]) == (
        "sqlfluff",
        sc.PINS["sqlfluff_pin"]["default"],
    )
    assert d["sources"]["dbt_bouncer_version"] == "scaffold pin"


def test_detect_dbt_ignores_a_prerelease_pin(tmp_path):
    lock = '[[package]]\nname = "dbt-core"\nversion = "2.0.0rc3"\n'
    assert sc.detect_dbt(_dbt_repo(tmp_path, lock=lock))["dbt_version"] is None


def test_detect_dbt_finds_subfolder_projects_and_mesh(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    for p, name in (("projects/core", "core"), ("projects/mkt", "mkt")):
        (tmp_path / p).mkdir(parents=True)
        (tmp_path / p / "dbt_project.yml").write_text(
            f"name: {name}\nprofile: {name}\n"
        )
    (tmp_path / "projects/mkt/dependencies.yml").write_text(
        "projects:\n  - name: core\n"
    )
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    d = sc.detect_dbt(tmp_path)
    assert d["dbt_projects"] == ["projects/core", "projects/mkt"] and d["mesh"] is True


def test_detect_dbt_is_none_without_a_dbt_project(tmp_path):
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    assert sc.detect_dbt(tmp_path) is None


def test_dbt_projects_in_is_empty_outside_a_git_repo(tmp_path):  # S29
    (tmp_path / "dbt_project.yml").write_text("name: jaffle\n")
    assert sc.dbt_projects_in(tmp_path) == []


def test_detect_dbt_never_counts_the_scaffold_hooks_as_the_teams(tmp_path):
    scaffold_block = (
        "repos:\n  # >>> scaffold:dbt >>>\n  - repo: https://github.com/tconbeer/sqlfmt\n    rev: v0.21.3\n"
        "    hooks:\n      - id: sqlfmt\n  # <<< scaffold:dbt <<<\n"
    )
    d = sc.detect_dbt(_dbt_repo(tmp_path, precommit=scaffold_block))
    assert (d["sql_formatter"], d["sources"]["sql_formatter_version"]) == (
        "sqlfluff",
        "scaffold pin",
    )
    assert sc.team_pin(tmp_path, "shandy-sqlfmt", ("sqlfmt",)) is None


# --- v0.3.0 Task 8 fix round 1: several pinned adapters (L1) and notes on skipped pins (L2) ----------------

TWO_ADAPTERS = "".join(
    f'[[package]]\nname = "{n}"\nversion = "{v}"\n\n'
    for n, v in [("dbt-duckdb", "1.9.1"), ("dbt-snowflake", "1.9.2")]
)


def test_detect_dbt_lets_profiles_pick_among_several_pinned_adapters(tmp_path):  # L1
    d = sc.detect_dbt(
        _dbt_repo(
            tmp_path,
            lock=TWO_ADAPTERS,
            profiles="jaffle:\n  outputs:\n    dev:\n      type: snowflake\n",
        )
    )
    assert (d["dbt_adapter"], d["dbt_adapter_version"]) == ("snowflake", "1.9.2")
    assert d["sources"]["dbt_adapter_version"] == "team uv.lock"
    assert d["notes"] == []


def test_detect_dbt_asks_when_several_adapters_are_pinned_and_nothing_decides(
    tmp_path,
):  # L1, L2
    d = sc.detect_dbt(_dbt_repo(tmp_path, lock=TWO_ADAPTERS))
    assert (d["dbt_adapter"], d["dbt_adapter_version"]) == (None, None)
    assert d["notes"] == [
        "several adapters pinned (duckdb, snowflake) and profiles.yml does not decide"
    ]


def test_detect_dbt_notes_a_skipped_team_pin(tmp_path):  # L2
    lock = '[[package]]\nname = "dbt-core"\nversion = "1.10.13.post1"\n'
    d = sc.detect_dbt(_dbt_repo(tmp_path, lock=lock))
    assert d["dbt_version"] is None
    assert d["notes"] == [
        "uv.lock pins dbt-core 1.10.13.post1, not an exact X.Y.Z; skipped"
    ]


@pytest.mark.parametrize(
    ("hook", "dist", "key"),
    [
        ("dbt-bouncer", "dbt-bouncer", "dbt_bouncer_version"),
        ("sqlfluff-lint", "sqlfluff", "sql_formatter_version"),
    ],
)
def test_detect_dbt_skips_a_local_hook_without_a_note(tmp_path, hook, dist, key):
    """Review Focus 5 (plan F7): a `repo: local` hook has no rev, so it names no version and no note."""
    precommit = f"repos:\n  - repo: local\n    hooks:\n      - id: {hook}\n        name: x\n        entry: x\n        language: system\n"
    lock = f'[[package]]\nname = "{dist}"\nversion = "4.1.0"\n'
    d = sc.detect_dbt(_dbt_repo(tmp_path, lock=lock, precommit=precommit))
    assert d[key] == "4.1.0" and d["sources"][key] == "team uv.lock"
    assert d["notes"] == []


# --- v0.3.0 final fix batch: the parked Task 8 Minors (M1, M3, M4, M6) ----------------------------------------


def _with_files(repo, files: dict[str, str]):
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    return repo


def test_detect_dbt_finds_a_sqlfmt_team_that_pins_only_in_requirements(tmp_path):
    """Task 8 review M1: A12 counts requirements*.txt as a team pin, so it decides the formatter too."""
    repo = _with_files(
        _dbt_repo(tmp_path),
        {"requirements-dev.txt": "shandy-sqlfmt[jinjafmt]==0.21.0\n"},
    )
    d = sc.detect_dbt(repo)
    assert (d["sql_formatter"], d["sql_formatter_version"]) == ("sqlfmt", "0.21.0")
    assert d["sources"]["sql_formatter_version"] == "team requirements-dev.txt"


def test_detect_dbt_reads_the_profile_that_dbt_project_names(tmp_path):
    """Task 8 review M3: a profiles.yml with several profiles; the project's `profile:` picks the adapter."""
    profiles = (
        "sandbox:\n  outputs:\n    dev:\n      type: duckdb\n"
        "jaffle:\n  outputs:\n    dev:\n      type: snowflake\n"
    )
    assert (
        sc.detect_dbt(_dbt_repo(tmp_path, profiles=profiles))["dbt_adapter"]
        == "snowflake"
    )


def test_detect_dbt_takes_the_first_profile_when_the_project_names_none_of_them(
    tmp_path,
):
    profiles = "sandbox:\n  outputs:\n    dev:\n      type: duckdb\n"
    assert (
        sc.detect_dbt(_dbt_repo(tmp_path, profiles=profiles))["dbt_adapter"] == "duckdb"
    )


POETRY_LOCK = '[[package]]\nname = "dbt-core"\nversion = "1.9.4"\n\n[[package]]\nname = "dbt-postgres"\nversion = "1.9.0"\n'


@pytest.mark.parametrize(
    ("files", "key", "value", "source"),
    [
        ({"poetry.lock": POETRY_LOCK}, "dbt_version", "1.9.4", "team poetry.lock"),
        (
            {"poetry.lock": POETRY_LOCK},
            "dbt_adapter_version",
            "1.9.0",
            "team poetry.lock",
        ),
        (
            {"requirements-dev.txt": "dbt-bouncer[extra] == 4.1.0  # the team's pin\n"},
            "dbt_bouncer_version",
            "4.1.0",
            "team requirements-dev.txt",
        ),
        (
            {
                ".pre-commit-config.yaml": "repos:\n  - repo: https://github.com/sqlfluff/sqlfluff\n"
                "    rev: 3.3.1\n    hooks:\n      - id: sqlfluff-lint\n"
            },
            "sql_formatter_version",
            "3.3.1",
            "team .pre-commit-config.yaml",
        ),
    ],
)
def test_detect_dbt_reads_each_team_pin_source(tmp_path, files, key, value, source):
    """Task 8 review M4: poetry.lock, a requirements line with extras and a comment, a hook rev without v."""
    d = sc.detect_dbt(_with_files(_dbt_repo(tmp_path), files))
    assert (d[key], d["sources"][key]) == (value, source)


@pytest.mark.parametrize(
    ("required", "expected"),
    [
        ('"1.10.13"', "1.10.13"),
        ('"==1.10.13"', "1.10.13"),
        ('["1.10.13"]', "1.10.13"),
        ('[">=1.10.0", "<1.11.0"]', None),
        ('">=1.10.0"', None),
    ],
)
def test_detect_dbt_reads_one_exact_require_dbt_version(tmp_path, required, expected):
    """Task 8 review M4: only one exact version counts; a range leaves the question to the skill."""
    repo = _dbt_repo(tmp_path)
    _with_files(
        repo,
        {
            "dbt_project.yml": f"name: jaffle\nprofile: jaffle\nrequire-dbt-version: {required}\n"
        },
    )
    d = sc.detect_dbt(repo)
    assert d["dbt_version"] == expected
    if expected:
        assert d["sources"]["dbt_version"] == "team dbt_project.yml require-dbt-version"


def test_detect_dbt_asks_when_two_projects_require_different_versions(tmp_path):
    repo = _dbt_repo(tmp_path)
    _with_files(
        repo,
        {
            "dbt_project.yml": 'name: jaffle\nprofile: jaffle\nrequire-dbt-version: "1.10.13"\n',
            "sub/dbt_project.yml": 'name: sub\nprofile: sub\nrequire-dbt-version: "1.10.12"\n',
        },
    )
    assert sc.detect_dbt(repo)["dbt_version"] is None


@pytest.mark.parametrize(
    ("files", "packages"),
    [
        (
            {
                "packages.yml": "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.4.1\n"
            },
            True,
        ),
        (
            {
                "dependencies.yml": "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.4.1\n"
            },
            True,
        ),
        ({}, False),
    ],
)
def test_detect_dbt_reports_declared_packages(tmp_path, files, packages):
    assert (
        sc.detect_dbt(_with_files(_dbt_repo(tmp_path), files))["packages"] is packages
    )


def test_detect_dbt_reads_the_pre_commit_config_once(tmp_path, monkeypatch):
    """Task 8 review M6: one parse of the team's hooks per detect, not one per tool."""
    repo = _dbt_repo(tmp_path, lock=LOCK, precommit=SQLFMT_HOOK)
    calls, real = [], sc.team_precommit
    monkeypatch.setattr(
        sc, "team_precommit", lambda dest: calls.append(dest) or real(dest)
    )
    assert sc.detect_dbt(repo)["sql_formatter_version"] == "0.21.3"
    assert len(calls) == 1


# --- v0.3.0 Task 9: adopt with the dbt pack (refusals, framework files, bouncer baselines, record) ----------


def test_adopt_refuses_a_bouncer_without_baseline_support(tmp_path):
    repo = _dbt_repo(tmp_path)
    answers = {
        **BASE_ANSWERS,
        **DBT_ANSWERS,
        "dbt_bouncer_version": "0.1.0",
    }  # below any release with baselines
    # S35: the same text serves add-pack, so it ends "then run the command again", not "then adopt again"
    assert sc.dbt_refusal(repo, answers) == (
        f"dbt-bouncer 0.1.0 has no baseline support; the dbt pack needs {sc.BOUNCER_BASELINE_MIN} or later."
        " Upgrade the team's pin, then run the command again"
    )


def test_adopt_refuses_v2_oss_with_mesh(tmp_path):
    repo = _dbt_repo(tmp_path)
    (repo / "dependencies.yml").write_text("projects:\n  - name: core\n")
    answers = {
        **BASE_ANSWERS,
        **DBT_ANSWERS,
        "engine": "v2-oss",
        "dbt_version": "2.0.5",
        "dbt_adapter_version": "",
    }
    assert "v2-oss cannot resolve cross-project refs" in sc.dbt_refusal(repo, answers)


def test_adopt_refuses_an_existing_bouncer_baseline(tmp_path):
    repo = _dbt_repo(tmp_path)
    (repo / ".dbt-bouncer-baseline.json").write_text("{}")
    assert ".dbt-bouncer-baseline.json already exists" in sc.dbt_refusal(
        repo, {**BASE_ANSWERS, **DBT_ANSWERS}
    )


def test_dbt_refusal_accepts_a_plain_dbt_repo(tmp_path):  # presence sibling
    assert sc.dbt_refusal(_dbt_repo(tmp_path), {**BASE_ANSWERS, **DBT_ANSWERS}) is None


def test_adopt_refuses_a_dbt_project_without_dbt_project_yml(tmp_path):
    repo = _dbt_repo(tmp_path)
    answers = {**BASE_ANSWERS, **DBT_ANSWERS, "dbt_projects": [".", "transform"]}
    assert "transform/dbt_project.yml does not exist" in sc.dbt_refusal(repo, answers)


def test_adopt_refusal_runs_the_dbt_refusal_for_the_dbt_pack(tmp_path):
    repo = _team_repo(
        tmp_path,
        {"dbt_project.yml": "name: jaffle\n", ".dbt-bouncer-baseline.json": "{}"},
    )
    assert ".dbt-bouncer-baseline.json already exists" in sc.adopt_refusal(
        repo, {**ADOPT, **DBT_ANSWERS}
    )
    assert (
        sc.adopt_refusal(repo, ADOPT) is None
    )  # sibling: a core-only adopt never asks for it


UV_NO_SOLUTION = (
    "  × No solution found when resolving tool dependencies:\n"
    "  ╰─▶ Because dbt-databricks==1.12.0 depends on dbt-core>=1.11.2,<1.11.9 and\n"
    "      you require dbt-core==1.12.5, we can conclude that your requirements and\n"
    "      dbt-databricks==1.12.0 are incompatible.\n"
)


class PinRunner:
    """R1: a stand-in for uvx. `fail` maps a package spec in the argv to (exit code, output)."""

    def __init__(self, fail: dict[str, tuple[int, str]] | None = None):
        self.calls: list[list[str]] = []
        self.fail = fail or {}

    def __call__(self, argv, cwd):
        self.calls.append(list(argv))
        for spec, (code, out) in self.fail.items():
            if spec in argv:
                return subprocess.CompletedProcess(argv, code, out, "")
        return subprocess.CompletedProcess(argv, 0, "ok\n", "")


DATABRICKS_1_12_0 = {"dbt_adapter": "databricks", "dbt_adapter_version": "1.12.0"}


def test_dbt_pin_refusal_names_the_resolver_text_and_the_fix():
    run = PinRunner(fail={"dbt-databricks==1.12.0": (1, UV_NO_SOLUTION)})
    err = sc.dbt_pin_refusal({**DBT_ANSWERS, **DATABRICKS_1_12_0}, run=run)
    assert err.startswith(
        "the dbt pins do not install: uvx --python 3.12 --from dbt-core==1.12.5 --with dbt-databricks==1.12.0 dbt --version"
        " failed (exit 1):"
    )
    assert "depends on dbt-core>=1.11.2,<1.11.9" in err
    # S35: the same text serves adopt and add-pack
    assert err.endswith(
        "Pick versions that install together, then run the command again"
    )


def test_dbt_pin_refusal_resolves_dbt_bouncer_and_the_formatter():  # presence sibling
    run = PinRunner()
    assert sc.dbt_pin_refusal(DBT_ANSWERS, run=run) is None
    assert run.calls == [
        [
            "uvx",
            "--python",
            "3.12",
            "--from",
            "dbt-core==1.12.5",
            "--with",
            "dbt-duckdb==1.11.0",
            "--with",  # R-AC: the duckdb adapter pins DuckDB
            f"duckdb=={sc.PINS['duckdb_pin']['default']}",
            "dbt",
            "--version",
        ],
        [
            "uvx",
            "--python",
            "3.12",
            "--from",
            "dbt-bouncer==4.0.0",
            "dbt-bouncer",
            "--version",
        ],
        [
            "uvx",
            "--python",
            "3.12",
            "--from",
            "sqlfluff==4.3.0",
            "sqlfluff",
            "--version",
        ],
    ]


def test_dbt_pin_refusal_resolves_dbt_oss_and_sqlfmt_alone():
    run = PinRunner(fail={"shandy-sqlfmt[jinjafmt]==9.9.9": (1, "no version 9.9.9")})
    answers = {
        **DBT_ANSWERS,
        "engine": "v2-oss",
        "dbt_version": "2.0.5",
        "dbt_adapter_version": "",
        "sql_formatter": "sqlfmt",
        "sql_formatter_version": "9.9.9",
    }
    err = sc.dbt_pin_refusal(answers, run=run)
    assert run.calls[0] == [
        "uvx",
        "--python",
        "3.12",
        "--from",
        "dbt-oss==2.0.5",
        "dbt",
        "--version",
    ]
    assert "shandy-sqlfmt[jinjafmt]==9.9.9 sqlfmt --version failed (exit 1)" in err
    assert "no version 9.9.9" in err


def test_dbt_pin_refusal_resolves_dbt_loom_for_a_mesh():
    """Plan F6: the gates run dbt-loom for a mesh project, so the pre-check installs it with the same pins."""
    run = PinRunner()
    assert sc.dbt_pin_refusal(DBT_ANSWERS, run=run, mesh=True) is None
    loom = f"dbt-loom=={sc.PINS['dbt_loom_pin']['default']}"
    assert run.calls[0] == [
        "uvx",
        "--python",
        "3.12",
        "--from",
        "dbt-core==1.12.5",
        "--with",
        "dbt-duckdb==1.11.0",
        "--with",
        loom,
        "--with",  # R-AC: the duckdb adapter pins DuckDB
        f"duckdb=={sc.PINS['duckdb_pin']['default']}",
        "dbt",
        "--version",
    ]
    run = PinRunner()
    sc.dbt_pin_refusal(DBT_ANSWERS, run=run)
    assert not any(
        "dbt-loom" in " ".join(c) for c in run.calls
    )  # presence sibling: no mesh, no dbt-loom


def test_dbt_mesh_reads_the_projects_of_dependencies_yml(tmp_path):
    repo = _dbt_repo(tmp_path)
    assert sc.dbt_mesh(repo, ["."]) is False
    (repo / "dependencies.yml").write_text("projects:\n  - name: core\n")
    assert sc.dbt_mesh(repo, ["."]) is True


def test_adopt_resolves_dbt_loom_for_a_mesh_repo(
    tmp_path, offline_preview, copier_spy, monkeypatch
):
    run = PinRunner()
    monkeypatch.setattr(sc, "PIN_RUN", run)
    repo = _team_repo(
        tmp_path, {**DBT_FILES, "dependencies.yml": "projects:\n  - name: core\n"}
    )
    assert sc.adopt(DBT_ADOPT, repo, "HEAD", str(REPO), dry_run=True) == 0
    assert any(
        "--with" in c and any(a.startswith("dbt-loom==") for a in c) for c in run.calls
    )


def test_adopt_refuses_pins_that_do_not_install_before_any_change(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    """R1 (spec §3.1 trial resolve): the dry-run says so, and the real run creates no branch."""
    run = PinRunner(fail={"dbt-databricks==1.12.0": (1, UV_NO_SOLUTION)})
    monkeypatch.setattr(sc, "PIN_RUN", run)
    repo = _team_repo(tmp_path, DBT_FILES)
    answers = {**DBT_ADOPT, **DATABRICKS_1_12_0}
    for dry_run in (True, False):
        assert sc.adopt(answers, repo, "HEAD", str(REPO), dry_run=dry_run) == 2
        err = capsys.readouterr().err
        assert "adopt refused before any change — the dbt pins do not install" in err
    assert copier_spy == [] and _git_out(repo, "status", "--porcelain") == ""
    assert _git_out(repo, "branch", "--format=%(refname:short)") == "main"


def test_add_pack_refuses_pins_that_do_not_install_before_any_change(
    tmp_path, monkeypatch, capsys
):
    run = PinRunner(fail={"dbt-databricks==1.12.0": (1, UV_NO_SOLUTION)})
    monkeypatch.setattr(sc, "PIN_RUN", run)
    p = _adopted_core_repo(tmp_path)
    answers = {**PACK_ANSWERS, **DATABRICKS_1_12_0}
    for dry_run in (True, False):
        assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=dry_run) == 2
        assert "the dbt pins do not install" in capsys.readouterr().err
    assert _git_out(p, "status", "--porcelain") == ""
    assert _git_out(p, "branch", "--show-current") == "main"


def test_v1_with_mesh_is_not_refused(tmp_path):  # sibling of the v2-oss mesh refusal
    repo = _dbt_repo(tmp_path)
    (repo / "dependencies.yml").write_text("projects:\n  - name: core\n")
    assert sc.dbt_refusal(repo, {**BASE_ANSWERS, **DBT_ANSWERS}) is None


BILLED_MESH = (
    "the billed tier does not support dbt mesh (cross-project refs) in this release:"
    " answer dbt_billed_tier false, and the free gates still run"
)


@pytest.mark.parametrize("adding", [True, False])
def test_the_billed_tier_refuses_a_mesh(tmp_path, adding):
    """R11: at adopt and add-pack (adding) and in the change mode."""
    repo = _dbt_repo(tmp_path)
    answers = {**BASE_ANSWERS, **BILLED_ANSWERS}
    assert sc.dbt_refusal(repo, answers, adding=adding) is None  # presence sibling
    (repo / "dependencies.yml").write_text("projects:\n  - name: core\n")
    assert sc.dbt_refusal(repo, answers, adding=adding) == BILLED_MESH
    off = {**answers, "dbt_billed_tier": False}
    assert sc.dbt_refusal(repo, off, adding=adding) is None  # the free gates run a mesh


def test_the_change_mode_keeps_the_bouncer_baselines(tmp_path):
    repo = _dbt_repo(tmp_path)
    (repo / ".dbt-bouncer-baseline.json").write_text("{}")
    answers = {**BASE_ANSWERS, **BILLED_ANSWERS}
    assert sc.dbt_refusal(repo, answers, adding=False) is None
    assert "already exists" in sc.dbt_refusal(repo, answers)  # sibling: adding


def test_the_adoption_record_names_each_tool_version_and_its_source():
    dbt = {
        "dbt_projects": ["."],
        "sources": {
            "dbt_version": "team uv.lock",
            "dbt_bouncer_version": "scaffold pin",
        },
        "baselines": {".": 4},
    }
    text = sc.adoption_record(
        {**BASE_ANSWERS, **DBT_ANSWERS, "base_branch": "main"},
        "0001",
        0,
        "2026-10-02",
        new=False,
        dbt=dbt,
    )
    assert "- dbt: 1.12.5 (team uv.lock)" in text
    assert "- dbt-bouncer: 4.0.0 (scaffold pin)" in text
    assert (
        "- Bouncer baseline `.dbt-bouncer-baseline.json`: 4 baselined failures" in text
    )
    assert "- sqlfluff: 4.3.0 (answer)" in text  # no detected source: the user's answer


def test_the_adoption_record_says_when_the_bouncer_baselines_were_not_taken():
    dbt = {"dbt_projects": ["."], "sources": {}, "baselines": None}
    text = sc.adoption_record(
        {**BASE_ANSWERS, **DBT_ANSWERS, "base_branch": "main"},
        "0001",
        0,
        "2026-10-02",
        new=False,
        dbt=dbt,
    )
    assert (
        "- Bouncer baselines: not taken: run make scaffold-dbt-bouncer-baseline" in text
    )


def test_the_bouncer_minimum_is_at_most_the_scaffold_pin():
    assert sc._version(sc.BOUNCER_BASELINE_MIN) == (4, 0, 0)  # decision 0005 P3
    assert sc._version(sc.PINS["dbt_bouncer_pin"]["default"]) >= sc._version(
        sc.BOUNCER_BASELINE_MIN
    )


@pytest.mark.parametrize("value", ["3.8.0", "0.1.0", "3.99.99"])
def test_validate_refuses_a_bouncer_below_the_minimum(value):
    errors = sc.validate({**BASE_ANSWERS, **DBT_ANSWERS, "dbt_bouncer_version": value})
    assert f"dbt-bouncer {value} has no baseline support" in " ".join(errors)


@pytest.mark.parametrize(
    ("value", "ok"),
    [
        ("4.0.0", True),
        ("4.10.0", True),
        ("10.0.0", True),
        ("3.8.0", False),
        ("3.10.0", False),
        ("0.1.0", False),
    ],
)
def test_bouncer_minimum_validation_matches_copier(tmp_path, value, ok):
    """Ruben 2026-10-02: copier refuses a pin below 4.0.0 too, so a plain `copier update -d` cannot bypass it."""
    _dbt_parity(tmp_path, "dbt_bouncer_version", {"dbt_bouncer_version": value}, ok)


def _dbt_gates_constants() -> dict:
    """dbt_gates.py's literal constants, read without importing it (its import puts the template folder on sys.path)."""
    import ast

    src = (
        REPO
        / "template/project/scripts/scaffold/{% if 'dbt' in packs %}dbt_gates.py{% endif %}"
    )
    return {
        t.id: ast.literal_eval(node.value)
        for node in ast.parse(src.read_text()).body
        if isinstance(node, ast.Assign)
        for t in node.targets
        if isinstance(t, ast.Name)
        and t.id in ("SQLFLUFF_DIALECT", "BASELINE_FILE", "BOUNCER_CONFIG")
    }


def test_the_dbt_file_names_and_dialects_are_one_rule_with_dbt_gates():  # S32
    gates = _dbt_gates_constants()
    assert sc.SQLFLUFF_DIALECT == gates["SQLFLUFF_DIALECT"]
    assert (
        set(sc.SQLFLUFF_DIALECT) == sc.DBT_ADAPTERS
        and sc.SQLFLUFF_DIALECT["fabric"] == "tsql"
    )  # 0005 P5
    assert sc.BOUNCER_BASELINE == gates["BASELINE_FILE"] == ".dbt-bouncer-baseline.json"
    assert sc.BOUNCER_CONFIG == gates["BOUNCER_CONFIG"] == "dbt-bouncer.yml"


def _two_projects(tmp_path, *, team_files: dict[str, str] | None = None):
    repo = _dbt_repo(tmp_path)
    (repo / "transform").mkdir()
    (repo / "transform/dbt_project.yml").write_text("name: t\nprofile: t\n")
    for rel, text in (team_files or {}).items():
        (repo / rel).write_text(text)
    return repo, {**BASE_ANSWERS, **DBT_ANSWERS, "dbt_projects": [".", "transform"]}


def test_write_dbt_framework_writes_only_the_missing_files(tmp_path, monkeypatch):
    repo, answers = _two_projects(
        tmp_path, team_files={"transform/dbt-bouncer.yml": "team: yes\n"}
    )
    answers["dbt_adapter"] = "fabric"

    def baselines(dest):
        for p in (".", "transform"):
            (dest / p / ".dbt-bouncer-baseline.json").write_text('{"failures": []}')

    monkeypatch.setattr(sc, "take_bouncer_baselines", baselines)
    written = sc.write_dbt_framework(repo, answers)
    assert written == [
        "dbt-bouncer.yml",
        ".sqlfluff",
        "transform/.sqlfluff",
        ".dbt-bouncer-baseline.json",
        "transform/.dbt-bouncer-baseline.json",
    ]
    assert (
        repo / "transform/dbt-bouncer.yml"
    ).read_text() == "team: yes\n"  # the team's file stays the team's
    bouncer = (repo / "dbt-bouncer.yml").read_text()
    assert yaml.safe_load(bouncer) == {
        "dbt_artifacts_dir": "target",
        "manifest_checks": [{"name": "check_model_description_populated"}],
    }
    sqlfluff = (repo / ".sqlfluff").read_text()
    assert "dialect = tsql\n" in sqlfluff  # 0005 P5: fabric speaks T-SQL
    # S33: only the dialect is filled in; the Jinja stub stays literal
    assert (
        "env_var_stub = {% macro env_var(k, d='') %}{{ d or 'env' }}{% endmacro %}\n"
        in sqlfluff
    )
    assert sqlfluff.startswith(
        "# Written once by project-scaffold adopt (framework file)."
    )


def test_write_dbt_framework_writes_no_sqlfluff_for_a_sqlfmt_team(
    tmp_path, monkeypatch
):
    repo, answers = _two_projects(tmp_path)
    answers.update(sql_formatter="sqlfmt", sql_formatter_version="0.28.2")
    monkeypatch.setattr(sc, "take_bouncer_baselines", lambda dest: None)
    assert sc.write_dbt_framework(repo, answers) == [
        "dbt-bouncer.yml",
        "transform/dbt-bouncer.yml",
    ]
    assert not (repo / ".sqlfluff").exists()


def test_sqlfluff_seed_names_macros_only_when_the_folder_exists(tmp_path):
    """Hardening 42 (a): sqlfluff 4.3.0 crashes (exit 1, a traceback) on load_macros_from_path when the folder is
    missing, so the seed names macros/ only when the project has it. The seed writes no macros/ folder itself."""
    stub = "env_var_stub = {% macro env_var(k, d='') %}{{ d or 'env' }}{% endmacro %}\n"
    without = sc.sqlfluff_seed("duckdb", has_macros=False)
    assert "load_macros_from_path" not in without
    # no section that held only that line
    assert "[sqlfluff:templater:jinja]\n" not in without
    assert stub in without and "dialect = duckdb\n" in without
    with_macros = sc.sqlfluff_seed("duckdb", has_macros=True)
    assert "[sqlfluff:templater:jinja]\nload_macros_from_path = macros\n" in with_macros
    assert stub in with_macros
    # the caller asks each project folder: the root has macros/, transform/ has none
    repo, answers = _two_projects(tmp_path)
    (repo / "macros").mkdir()
    seeds = sc._dbt_seeds(repo, answers)
    assert "load_macros_from_path = macros\n" in seeds[".sqlfluff"]
    assert "load_macros_from_path" not in seeds["transform/.sqlfluff"]
    assert not (repo / "transform/macros").exists()


DBT_FILES = {
    "README.md": "# team\n",
    "dbt_project.yml": "name: jaffle\nprofile: jaffle\n",
}
DBT_ADOPT = {**ADOPT, **DBT_ANSWERS}


def test_adopt_dry_run_lists_the_dbt_framework_files(
    tmp_path, offline_preview, copier_spy, capsys
):
    repo = _team_repo(
        tmp_path, {**DBT_FILES, ".sqlfluff": "[sqlfluff]\ndialect = duckdb\n"}
    )
    assert sc.adopt(DBT_ADOPT, repo, "HEAD", str(REPO), dry_run=True) == 0
    out = capsys.readouterr().out
    assert re.search(r"owned\s+add\s+scripts/scaffold/dbt_gates.py", out)
    for line in (
        "framework create  dbt-bouncer.yml",
        "framework create  .dbt-bouncer-baseline.json",
        "framework edit    .scaffold/guard.baseline (rebaselined for pack dbt)",
    ):
        assert line in out, line
    assert "framework create  .sqlfluff" not in out  # the team has one
    assert copier_spy == [] and not (repo / "dbt-bouncer.yml").exists()
    assert "scaffold-warehouse-egress" not in out  # sibling: no billed tier


def test_adopt_dry_run_lists_the_egress_record_after_the_adoption_record(
    tmp_path, offline_preview, copier_spy, capsys
):
    repo = _team_repo(tmp_path, DBT_FILES)
    answers = {**ADOPT, **BILLED_ANSWERS}
    assert sc.adopt(answers, repo, "HEAD", str(REPO), dry_run=True) == 0
    out = capsys.readouterr().out
    adoption = re.search(
        r"framework create  docs/decisions/(\d{4})-adopt-project-scaffold\.md", out
    )
    egress = re.search(
        r"framework create  docs/decisions/(\d{4})-scaffold-warehouse-egress\.md", out
    )
    assert adoption and egress and adoption.start() < egress.start()
    assert int(egress[1]) == int(adoption[1]) + 1  # numbered as write_framework writes
    assert re.search(
        r"owned\s+add\s+\.github/workflows/scaffold-dbt-warehouse\.yml", out
    )
    assert copier_spy == []


def test_adopt_refuses_a_scaffold_dbt_folder_git_would_not_ignore(
    tmp_path, offline_preview, copier_spy, capsys
):
    """S30: the gates write profiles there; checked against the .gitignore the render will leave, not the team's."""
    repo = _team_repo(tmp_path, {**DBT_FILES, ".scaffold/.gitignore": "!dbt/\n"})
    assert sc.adopt(DBT_ADOPT, repo, "HEAD", str(REPO), dry_run=True) == 2
    assert "git would not ignore .scaffold/dbt/" in capsys.readouterr().err
    assert copier_spy == [] and _git_out(repo, "status", "--porcelain") == ""


def _baseline_of(n: int):
    def write(dest):
        (dest / ".dbt-bouncer-baseline.json").write_text(
            json.dumps({"failures": [{"x": i} for i in range(n)]})
        )

    return write


def _adopt_with_dbt(tmp_path, monkeypatch, *, files=None, answers=None, baselines=None):
    calls: list[str] = []
    baselines = baselines or _baseline_of(0)
    monkeypatch.setattr(
        sc, "write_guard_baseline", lambda dest: calls.append("guard baseline") or 0
    )

    def rebaseline(dest, pack):
        calls.append(f"rebaseline {pack}")

    def take(dest):
        calls.append("bouncer baselines")
        baselines(dest)

    monkeypatch.setattr(sc, "rebaseline_guard", rebaseline)
    monkeypatch.setattr(sc, "take_bouncer_baselines", take)
    monkeypatch.setattr(sc, "today", lambda: "2026-10-02")
    repo = _team_repo(tmp_path, files or DBT_FILES)
    rc = sc.adopt({**DBT_ADOPT, **(answers or {})}, repo, "HEAD", str(REPO))
    return repo, rc, calls


def test_adopt_with_dbt_writes_the_framework_files_and_the_record(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, calls = _adopt_with_dbt(tmp_path, monkeypatch, baselines=_baseline_of(2))
    # N6: the guard baseline first, then A18's rebaseline, then the bouncer baselines
    assert rc == 0 and calls == [
        "guard baseline",
        "rebaseline dbt",
        "bouncer baselines",
    ]
    assert (
        sc.validate(copier_data[0]) == []
    )  # the answers adopt hands to copier pass validate()
    out = capsys.readouterr().out
    assert (
        "framework wrote   dbt-bouncer.yml" in out
        and "framework wrote   .dbt-bouncer-baseline.json" in out
    )
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    for fact in (
        "Packs: dbt.",
        f"- dbt-bouncer: 4.0.0 ({'scaffold pin' if sc.PINS['dbt_bouncer_pin']['default'] == '4.0.0' else 'answer'})",
        "- dbt: 1.12.5 (answer)",  # the repo pins no dbt-core: the user answered it
        "- Bouncer baseline `.dbt-bouncer-baseline.json`: 2 baselined failures",
    ):
        assert fact in record, fact


def test_adopt_with_the_billed_tier_writes_the_egress_record(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, _ = _adopt_with_dbt(tmp_path, monkeypatch, answers=BILLED_ANSWERS)
    assert rc == 0
    egress = repo / "docs/decisions/0002-scaffold-warehouse-egress.md"
    assert f"framework wrote   {egress.relative_to(repo)}" in capsys.readouterr().out
    assert "# 0002 — The billed tier queries the warehouse" in egress.read_text()
    adoption = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "- Billed tier: on (BigQuery, on-demand, maximum_bytes_billed" in adoption
    assert "`scaffold-dbt-warehouse` becomes a required status check" in adoption
    assert (
        sc.FABRIC_REQUIRED_CHECK not in adoption
    )  # final review I2: the BigQuery text stays as it was


def test_adopt_names_a_team_pin_as_the_source_and_a_changed_answer_as_answer(
    tmp_path, offline_preview, copier_data, monkeypatch
):
    lock = '[[package]]\nname = "dbt-core"\nversion = "1.12.5"\n\n[[package]]\nname = "dbt-duckdb"\nversion = "1.10.0"\n'
    repo, rc, _ = _adopt_with_dbt(
        tmp_path, monkeypatch, files={**DBT_FILES, "uv.lock": lock}
    )
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert rc == 0
    assert "- dbt: 1.12.5 (team uv.lock)" in record
    assert (
        "- dbt-duckdb: 1.11.0 (answer)" in record
    )  # the user changed the team's 1.10.0


def test_a_failed_bouncer_baseline_still_writes_the_record_and_exits_3(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    def fails(dest):
        raise subprocess.CalledProcessError(
            2,
            ["make", "scaffold-dbt-bouncer-baseline"],
            output="scaffold-dbt-bouncer-baseline: .: dbt parse failed\n",
            stderr="make: *** [scaffold-dbt-bouncer-baseline] Error 1\n",
        )

    repo, rc, _ = _adopt_with_dbt(tmp_path, monkeypatch, baselines=fails)
    assert rc == sc.COPIER_FAILED
    err = capsys.readouterr().err
    assert (
        "dbt parse failed" in err and "Error 1" in err
    )  # the make output, stdout and stderr
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert (
        "- Bouncer baselines: not taken: run make scaffold-dbt-bouncer-baseline"
        in record
    )
    assert (repo / "dbt-bouncer.yml").is_file()  # written before the make ran


def test_the_detected_dbt_answers_pass_validate(tmp_path):
    """Controller note (Task 5 review): validate() refuses an absent version; detect_dbt gives the bouncer and the
    formatter versions itself, and the skill asks for a None dbt_version, so the answers adopt writes pass."""
    d = sc.detect_dbt(
        _dbt_repo(
            tmp_path, profiles="jaffle:\n  outputs:\n    dev:\n      type: duckdb\n"
        )
    )
    answers = {
        **BASE_ANSWERS,
        "packs": ["dbt"],
        "engine": "v1",
        "orchestration": "self-hosted",
    }
    answers.update(
        {
            k: d[k]
            for k in (
                "dbt_projects",
                "dbt_adapter",
                "dbt_bouncer_version",
                "sql_formatter",
                "sql_formatter_version",
            )
        }
    )
    answers.update(
        dbt_version="1.12.5", dbt_adapter_version="1.11.0"
    )  # the two the skill asks for here
    assert sc.validate(answers) == []


# --- v0.3.0 Task 10: update --add-pack adds the dbt pack to an adopted repo -----------------------------------

G = ["git", "-c", "user.email=t@t", "-c", "user.name=t", "-c", "commit.gpgsign=false"]
PACK_ANSWERS = {k: v for k, v in DBT_ANSWERS.items() if k != "packs"}


def _adopted_core_repo(tmp_path):
    p = render(tmp_path / "p", sync=True, packs=[])
    (p / "dbt_project.yml").write_text("name: jaffle\nprofile: jaffle\n")
    (p / "models").mkdir()
    (p / "models/m.sql").write_text("select 1 -- noqa\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "adopted"], cwd=p, check=True)
    return p


def test_add_pack_refuses_a_pack_that_is_already_there(
    tmp_path, offline_preview, capsys
):
    p = _adopted_core_repo(tmp_path)
    answers = yaml.safe_load((p / ".copier-answers.scaffold.yml").read_text())
    answers["packs"] = ["dbt"]
    (p / ".copier-answers.scaffold.yml").write_text(yaml.safe_dump(answers))
    subprocess.run([*G, "commit", "-qam", "dbt already"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", {}, "HEAD", dry_run=True) == 2
    assert "already has the dbt pack" in capsys.readouterr().err


def test_add_pack_dry_run_lists_the_new_owned_paths_and_writes_nothing(
    tmp_path, offline_preview, capsys
):
    p = _adopted_core_repo(tmp_path)
    before = sorted(rendered_files(p))
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 0
    out = capsys.readouterr().out
    # S38: adopt_plan's line format, so the assertions are regexes
    assert re.search(r"owned\s+add\s+scripts/scaffold/dbt_gates\.py", out)
    assert re.search(r"owned\s+add\s+\.github/workflows/scaffold-dbt-deps\.yml", out)
    assert not re.search(
        r"owned\s+add\s+scaffold\.mk", out
    )  # in both renders: an update, not a new path
    assert re.search(r"framework\s+create\s+\.dbt-bouncer-baseline\.json", out)
    assert re.search(
        r"framework\s+create\s+docs/decisions/\d{4}-scaffold-add-pack-dbt\.md", out
    )
    assert re.search(r"block\s+insert\s+\.gitignore \[scaffold:dbt\]", out)
    assert (
        '--data packs=["dbt"]' in out and '--data dbt_projects=["."]' in out
    )  # S40: lists as JSON
    assert sorted(rendered_files(p)) == before
    assert (
        _git_out(p, "branch", "--show-current") == "main"
        and _git_out(p, "status", "--porcelain") == ""
    )


def test_add_pack_refuses_a_collision_with_a_new_owned_path(
    tmp_path, offline_preview, capsys
):
    p = _adopted_core_repo(tmp_path)
    (p / ".github/workflows/scaffold-dbt-deps.yml").write_text("name: team\n")
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "team file"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 2
    assert ".github/workflows/scaffold-dbt-deps.yml" in capsys.readouterr().err


def test_add_pack_refuses_a_repo_that_is_not_adopted(tmp_path, capsys):
    repo = _team_repo(tmp_path, DBT_FILES)
    assert sc.add_pack(repo, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 2
    assert "not adopted" in capsys.readouterr().err


def test_add_pack_refuses_a_dirty_tree(tmp_path, capsys):
    p = _adopted_core_repo(tmp_path)
    (p / "models/m.sql").write_text("select 2\n")
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 2
    assert "not clean" in capsys.readouterr().err


def test_add_pack_refuses_a_project_newer_than_the_plugin(tmp_path, capsys):
    p = _adopted_core_repo(tmp_path)
    answers = yaml.safe_load((p / ".copier-answers.scaffold.yml").read_text())
    answers["_commit"] = "v99.0.0"
    (p / ".copier-answers.scaffold.yml").write_text(yaml.safe_dump(answers))
    subprocess.run([*G, "commit", "-qam", "newer"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 2
    assert "update the plugin first" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        (
            {"dbt_bouncer_version": "3.8.0"},
            "dbt-bouncer 3.8.0 has no baseline support",
        ),  # validate()
        (
            {"dbt_projects": [".", "transform"]},
            "transform/dbt_project.yml does not exist",
        ),  # dbt_refusal
    ],
)
def test_add_pack_refuses_bad_pack_answers(tmp_path, capsys, change, fragment):
    p = _adopted_core_repo(tmp_path)
    assert sc.add_pack(p, "dbt", {**PACK_ANSWERS, **change}, "HEAD", dry_run=True) == 2
    assert fragment in capsys.readouterr().err


def _add_pack_run(tmp_path, monkeypatch, *, copier_rc=0):
    """add_pack without --dry-run: copier stubbed (the e2e test of Task 11 runs the real one), the guard rebaseline
    and the bouncer baselines recorded."""
    p = _adopted_core_repo(tmp_path)
    real, calls = subprocess.run, []

    def spy(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            calls.append([str(c) for c in cmd])
            (Path(kw["cwd"]) / "copier-wrote.txt").write_text(
                "x\n"
            )  # an untracked file the rollback must remove
            return subprocess.CompletedProcess(cmd, copier_rc)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", spy)
    monkeypatch.setattr(
        sc, "rebaseline_guard", lambda dest, pack: calls.append(f"rebaseline {pack}")
    )
    monkeypatch.setattr(
        sc,
        "take_bouncer_baselines",
        lambda dest: (calls.append("bouncer"), _baseline_of(3)(dest)),
    )
    monkeypatch.setattr(sc, "today", lambda: "2026-10-02")
    return p, calls


def test_add_pack_updates_on_a_branch_then_rebaselines_and_records(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, calls = _add_pack_run(tmp_path, monkeypatch)
    (p / ".scaffold").mkdir(exist_ok=True)
    (p / ".scaffold/guard.baseline").write_text("")
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "baseline"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 0
    copier, *steps = calls
    assert copier[:3] == ["uvx", sc.COPIER, "update"] and 'packs=["dbt"]' in copier
    assert steps == ["rebaseline dbt", "bouncer"]  # A18 before the framework files
    assert _git_out(p, "branch", "--show-current") == "scaffold-update-20260930-1200"
    [record] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    text = record.read_text()
    for fact in (
        "Add the dbt pack",
        "Packs: dbt.",
        "- dbt-bouncer: 4.0.0",
        "rebaselined for pack dbt",
        "- Bouncer baseline `.dbt-bouncer-baseline.json`: 3 baselined failures",
    ):
        assert fact in text, fact
    assert (p / "dbt-bouncer.yml").is_file() and (p / ".sqlfluff").is_file()
    assert (
        f"framework wrote   {record.relative_to(p).as_posix()}"
        in capsys.readouterr().out
    )


def test_add_pack_takes_a_free_branch_after_an_abandoned_run(
    tmp_path, offline_preview, monkeypatch
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    subprocess.run([*G, "branch", "scaffold-update-20260930-1200"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 0
    assert _git_out(p, "branch", "--show-current") == "scaffold-update-20260930-1200-2"


def test_add_pack_rolls_back_a_failed_copier_update(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, calls = _add_pack_run(tmp_path, monkeypatch, copier_rc=1)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 2
    assert "rolled back" in capsys.readouterr().err
    assert (
        _git_out(p, "branch", "--show-current") == "main"
        and _git_out(p, "status", "--porcelain") == ""
    )
    assert "scaffold-update-20260930-1200" not in _git_out(p, "branch")
    assert calls[1:] == []  # no step after copier ran


def test_update_cli_routes_add_pack(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setattr(sc, "add_pack", lambda *a, **kw: seen.append((a, kw)) or 0)
    af = tmp_path / "dbt.json"
    af.write_text(json.dumps(PACK_ANSWERS))
    argv = [
        "update",
        "--dest",
        str(tmp_path),
        "--ref",
        "HEAD",
        "--add-pack",
        "dbt",
        "--answers",
        str(af),
    ]
    assert sc.main([*argv, "--dry-run"]) == 0
    assert seen == [
        ((tmp_path.resolve(), "dbt", PACK_ANSWERS, "HEAD"), {"dry_run": True})
    ]
    with pytest.raises(SystemExit):
        sc.main(
            ["update", "--dest", str(tmp_path), "--add-pack", "dbt"]
        )  # the pack answers are required


@pytest.mark.matrix
@pytest.mark.parametrize("baselines", [{".": 2, "transform": 0}, None])
def test_the_dbt_records_are_prettier_stable(tmp_path, baselines):
    """The adoption and add-pack records are not owned: a team's prettier hook sees them in the commit (v0.2.2)."""
    answers = {
        **BASE_ANSWERS,
        **DBT_ANSWERS,
        "base_branch": "main",
        "dbt_projects": [".", "transform"],
    }
    dbt = {
        "dbt_projects": [".", "transform"],
        "sources": {"dbt_version": "team uv.lock"},
        "baselines": baselines,
    }
    (tmp_path / "0001-adopt.md").write_text(
        sc.adoption_record(answers, "0001", 2, "2026-10-02", new=False, dbt=dbt)
    )
    (tmp_path / "0002-add.md").write_text(
        sc.add_pack_record(answers, "dbt", "0002", 2, "2026-10-02", dbt)
    )
    subprocess.run(
        [*PRETTIER, "0001-adopt.md", "0002-add.md"], cwd=tmp_path, check=True
    )


# --- v0.3.0 Tasks 9+10 fix round 1 ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("extra", "named"),
    [({"packs": ["dbt"]}, "packs"), ({"dbt_adaptor": "duckdb"}, "dbt_adaptor")],
)
def test_add_pack_refuses_a_key_that_is_not_a_question_of_the_pack(
    tmp_path, offline_preview, capsys, extra, named
):
    """N1 (I1): a `packs` key would override the merged list in the copier data and drop the python pack."""
    p = _adopted_core_repo(tmp_path)
    assert sc.add_pack(p, "dbt", {**PACK_ANSWERS, **extra}, "HEAD", dry_run=True) == 2
    err = capsys.readouterr().err
    assert named in err and "not a question of the dbt pack" in err
    assert _git_out(p, "status", "--porcelain") == ""


@pytest.mark.parametrize(
    ("team_files", "seeded"),
    [
        (
            {
                "transform/setup.cfg": "[metadata]\nname = x\n\n[sqlfluff]\ndialect = duckdb\n"
            },
            ["."],
        ),
        (
            {".sqlfluff": "[sqlfluff]\ntemplater = dbt\n"},
            [],
        ),  # a root config over the subfolder project
        ({"tox.ini": "[sqlfluff:rules]\ncapitalisation_policy = lower\n"}, []),
        ({"pyproject.toml": "[tool.sqlfluff.core]\ndialect = duckdb\n"}, []),
        ({"transform/pep8.ini": "[sqlfluff]\n"}, ["."]),
        (
            {"setup.cfg": "[flake8]\nmax-line-length = 120\n"},
            [".", "transform"],
        ),  # no [sqlfluff section
        ({}, [".", "transform"]),  # sibling: no config anywhere
    ],
)
def test_the_seed_sqlfluff_is_written_only_where_no_sqlfluff_config_applies(
    tmp_path, monkeypatch, team_files, seeded
):
    """N2 (I2): sqlfluff reads setup.cfg, tox.ini, pep8.ini, .sqlfluff and pyproject.toml, and nests the configs of
    the parent folders, so a seed in a project folder would override the team's own config."""
    repo, answers = _two_projects(tmp_path, team_files=team_files)
    want = [sc._in(p, ".sqlfluff") for p in seeded]
    assert [
        ln.split()[-1]
        for ln in sc.dbt_framework_plan(repo, answers)
        if ln.endswith(".sqlfluff")
    ] == want
    monkeypatch.setattr(sc, "take_bouncer_baselines", lambda dest: None)
    assert [
        r for r in sc.write_dbt_framework(repo, answers) if r.endswith(".sqlfluff")
    ] == want


@pytest.mark.parametrize(
    "key", ["dbt_projects", "dbt_adapter", "engine", "sql_formatter"]
)
def test_validate_refuses_dbt_answers_without_a_key_the_code_reads(key):
    """N3 (M1): copier always supplies these; a hand-written answers file must too (no KeyError after copier)."""
    answers = {k: v for k, v in {**BASE_ANSWERS, **DBT_ANSWERS}.items() if k != key}
    assert f"{key} is required with the dbt pack" in sc.validate(answers)


@pytest.mark.parametrize("text", ["not json", '{"no_failures": []}', "[]"])
def test_a_malformed_bouncer_baseline_exits_3_naming_the_file(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys, text
):
    """N4 (M2): reported, not a traceback."""

    def malformed(dest):
        (dest / ".dbt-bouncer-baseline.json").write_text(text)

    _, rc, _ = _adopt_with_dbt(tmp_path, monkeypatch, baselines=malformed)
    assert rc == sc.COPIER_FAILED
    assert (
        ".dbt-bouncer-baseline.json is not a dbt-bouncer baseline"
        in capsys.readouterr().err
    )


def _fails(*cmd):
    def raise_(*a, **kw):
        raise subprocess.CalledProcessError(2, list(cmd), output="", stderr="boom\n")

    return raise_


REBASELINE_CMD = "uv run --script scripts/scaffold/guard.py --rebaseline-pack dbt"


def _record_of(p) -> str:
    [record] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    return record.read_text()


def test_add_pack_exit_3_prints_the_remaining_commands_in_order(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """N5 (M3): a failed rebaseline leaves both steps; the record names them, and the seeds are still written."""
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    monkeypatch.setattr(sc, "rebaseline_guard", _fails("uv", "run"))
    assert (
        sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == sc.COPIER_FAILED
    )
    out = capsys.readouterr()
    text = out.out + out.err
    assert text.index(REBASELINE_CMD) < text.index("make scaffold-dbt-bouncer-baseline")
    assert (
        "resolve the conflicts first" not in text
    )  # sibling of the conflicts case below
    record = _record_of(p)
    assert f"not rebaselined for pack dbt: run `{REBASELINE_CMD}`" in record
    assert (
        "- Bouncer baselines: not taken: run make scaffold-dbt-bouncer-baseline"
        in record
    )
    assert (p / "dbt-bouncer.yml").is_file()  # the bouncer baseline needs it later


def test_add_pack_exit_3_with_conflicts_says_resolve_them_first(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sc,
        "conflict_scan",
        lambda dest: ["scaffold.mk:3: conflict marker left by a template update"],
    )
    monkeypatch.setattr(sc, "take_bouncer_baselines", _fails("make"))
    assert (
        sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == sc.COPIER_FAILED
    )
    err = capsys.readouterr().err
    assert (
        "resolve the conflicts first" in err
        and "make scaffold-dbt-bouncer-baseline" in err
    )
    assert REBASELINE_CMD not in err  # the rebaseline was taken
    assert (
        "- Bouncer baselines: not taken: run make scaffold-dbt-bouncer-baseline"
        in _record_of(p)
    )


def test_add_pack_with_conflicts_left_runs_step_5_and_exits_1(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """N6 (M4)."""
    p, calls = _add_pack_run(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sc,
        "conflict_scan",
        lambda dest: ["scaffold.mk:3: conflict marker left by a template update"],
    )
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 1
    assert calls[1:] == ["rebaseline dbt", "bouncer"]
    assert "scaffold.mk:3" in capsys.readouterr().out
    assert "3 baselined failures" in _record_of(p)


def test_add_pack_refuses_a_scaffold_dbt_folder_git_would_not_ignore(
    tmp_path, offline_preview, capsys
):
    p = _adopted_core_repo(tmp_path)
    (p / ".scaffold").mkdir(exist_ok=True)
    (p / ".scaffold/.gitignore").write_text("!dbt/\n")
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "un-ignore"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 2
    assert "git would not ignore .scaffold/dbt/" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("change", "fragment"),
    [
        ({"base_branch": None}, "has no base_branch"),
        ({"decisions_dir": None}, "has no decisions_dir"),
        (
            {"base_branch": 1.1},
            "not a branch name",
        ),  # N7 (M5): an unquoted 1.10 in YAML
    ],
)
def test_add_pack_refuses_a_recorded_answers_file_it_cannot_trust(
    tmp_path, capsys, change, fragment
):
    p = _adopted_core_repo(tmp_path)
    answers = yaml.safe_load((p / ".copier-answers.scaffold.yml").read_text())
    for key, value in change.items():
        if value is None:
            answers.pop(key)
        else:
            answers[key] = value
    (p / ".copier-answers.scaffold.yml").write_text(yaml.safe_dump(answers))
    subprocess.run([*G, "commit", "-qam", "edited"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 2
    assert fragment in capsys.readouterr().err


def test_add_pack_refuses_a_pack_that_cannot_be_added(tmp_path, capsys):
    p = _adopted_core_repo(tmp_path)
    assert sc.add_pack(p, "python", {}, "HEAD", dry_run=True) == 2
    assert "only the dbt pack can be added" in capsys.readouterr().err


def test_add_pack_reports_a_malformed_bouncer_baseline(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sc,
        "take_bouncer_baselines",
        lambda dest: (dest / ".dbt-bouncer-baseline.json").write_text("not json"),
    )
    assert (
        sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == sc.COPIER_FAILED
    )
    out = capsys.readouterr()
    assert ".dbt-bouncer-baseline.json is not a dbt-bouncer baseline" in out.err
    # fix re-review 9-10 Minor 1: the files on disk are listed, and the record names the step not taken
    assert "framework wrote   dbt-bouncer.yml" in out.out
    assert "framework wrote   .dbt-bouncer-baseline.json" in out.out
    assert (
        "- Bouncer baselines: not taken: run make scaffold-dbt-bouncer-baseline"
        in _record_of(p)
    )


def test_add_pack_exit_3_shows_every_failed_step(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """Fix re-review 9-10 Minor 2: a later failure does not hide behind the first one."""
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    monkeypatch.setattr(sc, "rebaseline_guard", _fails("uv", "run"))

    def no_record(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(sc, "add_pack_record", no_record)
    assert (
        sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == sc.COPIER_FAILED
    )
    err = capsys.readouterr().err
    assert (
        "disk full" in err and "boom" in err
    )  # the record error and the rebaseline error


CORE = r"^(?:scaffold\.mk$|scripts/scaffold/)"
WITH_DBT = (
    r"^(?:scaffold\.mk$|\.github/workflows/scaffold-dbt-deps\.yml$|scripts/scaffold/)"
)


def _exclude_of(*middle: str) -> str:
    """The exact exclude regex of an agent-layer render with these workflow alternatives."""
    return "|".join(
        [
            r"^(?:\.copier-answers\.scaffold\.yml$",
            r"scaffold\.mk$",
            r"\.github/workflows/scaffold-ci\.yml$",
            *(rf"\.github/workflows/scaffold-{m}\.yml$" for m in middle),
            r"\.claude/agents/scaffold-reviewer\.md$",
            r"\.claude/skills/isolated-review/",
            r"docs/scaffold/constitution\.md$",
            r"docs/scaffold/testing\.md$",
            r"docs/scaffold/about\.md$",
            r"scripts/scaffold/)",
        ]
    )


@pytest.mark.parametrize(
    ("answers", "workflows"),
    [
        (DBT_ANSWERS, ["dbt-deps"]),  # the plain dbt render: unchanged by v0.4.0
        (BILLED_ANSWERS, ["dbt-deps", "dbt-warehouse", "dbt-sweep"]),  # R1
    ],
    ids=["dbt", "billed"],
)
def test_owned_exclude_regex_of_a_dbt_render_is_exact(tmp_path, answers, workflows):
    files = rendered_files(render(tmp_path / "p", sync=True, **answers))
    assert sc.owned_exclude_regex(files) == _exclude_of(*workflows)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (f"exclude: '{CORE}'\nrepos: []\n", f"exclude: '{WITH_DBT}'\nrepos: []\n"),
        # Review Focus 3: the team's own pattern stays, only the scaffold part changes
        (
            f"exclude: '(?:^legacy/)|{CORE}'\nrepos: []\n",
            f"exclude: '(?:^legacy/)|{WITH_DBT}'\nrepos: []\n",
        ),
        (
            f"exclude: '{CORE}'\r\nrepos: []\r\n",
            f"exclude: '{WITH_DBT}'\r\nrepos: []\r\n",
        ),  # CRLF stays
    ],
)
def test_refresh_precommit_exclude_replaces_only_the_scaffold_pattern(before, after):
    assert sc.refresh_precommit_exclude(before, CORE, WITH_DBT) == (after, "refreshed")


@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        ("repos: []\n", "not found"),  # the team declined the exclude at adopt
        (
            "exclude: '^legacy/'\nrepos: []\n",
            "not found",
        ),  # the team replaced the scaffold pattern
        (f"exclude: '{WITH_DBT}'\nrepos: []\n", "unchanged"),  # a second run
        (
            f"exclude: '{CORE}'\nexclude: '^x/'\nrepos: []\n",
            "not found",
        ),  # two keys: YAML keeps the last
    ],
)
def test_refresh_precommit_exclude_leaves_other_files_alone(text, outcome):
    assert sc.refresh_precommit_exclude(text, CORE, WITH_DBT) == (text, outcome)


def test_refresh_precommit_exclude_is_a_no_op_when_the_pack_adds_no_owned_path():
    text = f"exclude: '{CORE}'\nrepos: []\n"
    assert sc.refresh_precommit_exclude(text, CORE, CORE) == (text, "unchanged")


def _with_adopt_day_exclude(p):
    """The exclude that adopt wrote for the core-only render of _adopted_core_repo, above its scaffold:core block.
    The fixture regex equals add_pack's `before` regex (checked at plan time, 2026-10-03)."""
    regex = sc.owned_exclude_regex(rendered_files(p))
    path = p / ".pre-commit-config.yaml"
    path.write_text(f"exclude: '{regex}'\n" + path.read_text())
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "exclude"], cwd=p, check=True)
    return regex


def test_add_pack_dry_run_names_the_exclude_refresh(tmp_path, offline_preview, capsys):
    p = _adopted_core_repo(tmp_path)
    _with_adopt_day_exclude(p)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 0
    assert re.search(
        r"edit\s+\.pre-commit-config\.yaml: the scaffold exclude gains the dbt pack's owned paths",
        capsys.readouterr().out,
    )
    # a dry run writes nothing
    assert "scaffold-dbt-deps" not in (p / ".pre-commit-config.yaml").read_text()


def test_add_pack_refreshes_the_adopt_day_exclude_and_records_it(
    tmp_path, offline_preview, monkeypatch
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    _with_adopt_day_exclude(p)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 0
    exclude = yaml.safe_load((p / ".pre-commit-config.yaml").read_text())["exclude"]
    assert re.search(exclude, ".github/workflows/scaffold-dbt-deps.yml")
    assert re.search(exclude, "scripts/scaffold/dbt_gates.py")
    [record] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    assert (
        "- Pre-commit exclude: refreshed with the owned paths of the dbt pack."
        in record.read_text()
    )


def test_add_pack_records_an_exclude_it_did_not_find(
    tmp_path, offline_preview, monkeypatch
):
    # no top-level exclude: adopt did not add one (review Minor 3: never "declined at adopt" here)
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 0
    [record] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    text = record.read_text()
    assert (
        "- Pre-commit exclude: not refreshed: the file has no top-level exclude (adopt did not add one, or the"
        " project was made with new)." in text
    )
    assert "declined at adopt" not in text


@pytest.mark.parametrize(
    ("outcome", "new_owned", "has", "lacks"),
    [
        (
            "not found",
            [".github/workflows/scaffold-dbt-deps.yml"],
            "Add `.github/workflows/scaffold-dbt-deps.yml`",
            "adds no owned path",
        ),
        (
            "not found",
            [],
            "This run adds no owned path, so nothing is needed by hand",
            "``",
        ),
        ("refreshed", [], "refreshed with the owned paths of the dbt pack", "``"),
        ("unchanged", [], "unchanged", "``"),
    ],
)
def test_exclude_outcome_line_names_no_empty_path(outcome, new_owned, has, lacks):
    # the v0.4.2 release check: billed tier off printed "Add `` to it by hand"
    line = sc.exclude_outcome_line(outcome, new_owned, "the dbt pack")
    assert has in line
    assert lacks not in line


# --- v0.6.0 Hardening 4: a plain update refreshes the adopt-day exclude ----------------------------------------

UPDATE_OLD = [
    ".copier-answers.scaffold.yml",
    "README.md",
    "scaffold.mk",
    ".github/workflows/scaffold-ci.yml",
    "scripts/scaffold/guard.py",
]
NEW_OWNED = (
    ".github/workflows/scaffold-dbt-deps.yml"  # an owned path that the new version adds
)


def _update_renders(
    monkeypatch, new_files: list[str], old_files: list[str] = UPDATE_OLD
) -> list[tuple[str, dict]]:
    """The two preview renders of a plain update, offline: the project's own `_commit` renders `old_files`."""
    calls = []

    def fake(data_file, out, ref, src):
        calls.append((ref, json.loads(data_file.read_text())))
        for rel in old_files if ref == _older(PLUGIN_V) else new_files:
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            (out / rel).write_text("x\n")
        return out

    monkeypatch.setattr(sc, "render_preview", fake)
    return calls


def _update_project(tmp_path, precommit: str):
    proj = _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    (proj / ".pre-commit-config.yaml").write_text(precommit)
    return _committed(proj)


OLD_RX = sc.owned_exclude_regex(UPDATE_OLD)
NEW_RX = sc.owned_exclude_regex([*UPDATE_OLD, NEW_OWNED])
REFRESHED_PLAN = f"edit   .pre-commit-config.yaml: the scaffold exclude gains the owned paths of template v{PLUGIN_V}"


def test_update_refreshes_the_adopt_day_exclude(
    tmp_path, monkeypatch, copier_spy, capsys
):
    """Hardening 4: the scaffold part of the line becomes the new render's. The team's alternative stays."""
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    calls = _update_renders(monkeypatch, [*UPDATE_OLD, NEW_OWNED])
    proj = _update_project(tmp_path, f"exclude: '(?:^legacy/)|{OLD_RX}'\nrepos: []\n")
    assert sc.main(["update", "--dest", str(proj)]) == 0
    assert (proj / ".pre-commit-config.yaml").read_text() == (
        f"exclude: '(?:^legacy/)|{NEW_RX}'\nrepos: []\n"
    )
    out = capsys.readouterr().out
    assert REFRESHED_PLAN in out
    assert (
        f"pre-commit exclude: refreshed with the owned paths of template v{PLUGIN_V}\n"
        in out
    )
    # S17: the file lists of the old and the new render, with the recorded answers (no copier `_` key)
    assert [ref for ref, _ in calls] == [_older(PLUGIN_V), f"v{PLUGIN_V}"]
    assert calls[0][1] == {"decisions_dir": "docs/decisions", "base_branch": "main"}
    assert copier_spy == [sc.update_argv(f"v{PLUGIN_V}", {})]


STALE = [
    *UPDATE_OLD,
    NEW_OWNED,
]  # a render whose owned path the team's line already lacks (the v0.3.0 case)


@pytest.mark.parametrize(
    ("precommit", "new_files", "old_files", "lines"),
    [
        (
            f"exclude: '{OLD_RX}'\nrepos: []\n",
            STALE,
            UPDATE_OLD,
            [
                REFRESHED_PLAN,
                f"pre-commit exclude: refreshed with the owned paths of template v{PLUGIN_V}",
            ],
        ),
        # no line (declined, or a `new` project): review Minor 5, no render and no line (the next test)
        ("repos: []\n", STALE, UPDATE_OLD, []),
        (  # edited by the team: the adopt-day pattern is gone; the line names what the team's line misses
            "exclude: '^scripts/'\nrepos: []\n",
            STALE,
            UPDATE_OLD,
            [
                (
                    "pre-commit exclude: not refreshed: the top-level exclude does not hold the adopt-day pattern"
                    " (declined at adopt, or changed by the team). Add `.copier-answers.scaffold.yml`,"
                    f" `.github/workflows/scaffold-ci.yml`, `{NEW_OWNED}`, `scaffold.mk` to it by hand"
                )
            ],
        ),
        (
            f"exclude: '{OLD_RX}'\nrepos: []\n",
            UPDATE_OLD,
            UPDATE_OLD,
            ["pre-commit exclude: unchanged"],
        ),  # no new owned path
        (  # review Minor 1: both regexes are equal, but the team's line was already stale
            f"exclude: '{OLD_RX}'\nrepos: []\n",
            STALE,
            STALE,
            [
                f"pre-commit exclude: unchanged. The line does not cover `{NEW_OWNED}`. If the team's hooks rewrite these files, add"
            ],
        ),
    ],
)
def test_update_dry_run_names_the_exclude_outcome(
    tmp_path, monkeypatch, copier_spy, capsys, precommit, new_files, old_files, lines
):
    """Hardening 4 and 6: the dry run prints the lines of the real run, which renders both versions."""
    _update_renders(monkeypatch, new_files, old_files)
    proj = _update_project(tmp_path, precommit)
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert (proj / ".pre-commit-config.yaml").read_text() == precommit
    excludes = [ln for ln in out.splitlines() if "exclude" in ln]
    assert len(excludes) == len(lines), excludes
    assert all(got.startswith(want) for got, want in zip(excludes, lines, strict=True))


@pytest.mark.parametrize("dry_run", [True, False])
def test_update_leaves_a_declined_exclude_alone(
    tmp_path, monkeypatch, copier_spy, capsys, dry_run
):
    """Review Minor 5 of v0.6.0 group B: without a top-level exclude, the refresh can never edit the file, so the
    update skips both preview renders (20 to 40 s) and prints no exclude line. Copier's sync writes only blocks, so
    the file has no top-level exclude after copier either."""
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    calls = _update_renders(monkeypatch, [*UPDATE_OLD, NEW_OWNED])
    proj = _update_project(tmp_path, "repos: []\n")
    argv = ["update", "--dest", str(proj), *(["--dry-run"] if dry_run else [])]
    assert sc.main(argv) == 0
    assert (proj / ".pre-commit-config.yaml").read_text() == "repos: []\n"
    out = capsys.readouterr().out
    assert len(copier_spy) == 1  # presence sibling: the update ran
    assert calls == []
    assert "exclude" not in out


def test_update_refuses_before_any_change_when_the_exclude_render_fails(
    tmp_path, monkeypatch, copier_spy, capsys
):
    def offline(data_file, out, ref, src):
        raise subprocess.CalledProcessError(1, ["uvx"])

    monkeypatch.setattr(sc, "render_preview", offline)
    proj = _update_project(tmp_path, f"exclude: '{OLD_RX}'\nrepos: []\n")
    assert sc.main(["update", "--dest", str(proj)]) == 2
    assert "nothing was changed" in capsys.readouterr().err
    assert copier_spy == [] and _git_out(proj, "branch", "--show-current") == "main"


# --- v0.9.3: the update summary and the preview in a temporary clone (Hardening 51 and 62 (a)) ---

ANSWERS = ".copier-answers.scaffold.yml"
CONFLICT = "<<<<<<< before updating\na = 1\n=======\na = 2\n>>>>>>> after updating\n"


def _write(root: Path, files: dict) -> None:
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            (root / rel).unlink()
        else:
            (root / rel).write_bytes(text if isinstance(text, bytes) else text.encode())


def _summary(
    tmp_path, before, after, ignore="", commit="v0.9.1", now="v0.9.2"
) -> list[str]:
    """The summary of an update that leaves the files of `after` (None: deleted) in a project with those of `before`."""
    proj = _project(tmp_path, commit)
    _write(proj, {".gitignore": ignore, **before})
    _committed(proj)
    _write(proj, after)
    return sc.update_summary(proj, _git_out(proj, "rev-parse", "HEAD"), ANSWERS, now)


def _lists(out: list[str]) -> tuple[list[str], list[str]]:
    """The file lines of the scaffold and those of the team."""
    i = next(n for n, ln in enumerate(out) if ln.startswith("files of the scaffold: "))
    j = next(n for n, ln in enumerate(out) if ln.startswith("files of your team, or "))
    rest = [n for n in range(j + 1, len(out)) if not out[n].startswith("  ")]
    return out[i + 1 : j], out[j + 1 : rest[0] if rest else None]


def test_update_summary_splits_scaffold_files_from_team_files(tmp_path):
    before = {
        "scaffold.mk": "a\nb\n",
        "CLAUDE.md": "x\n",
        "scripts/scaffold/old.py": "1\n",
        "team.py": "t\n",
        "logo.bin": b"\x00\x01",
    }
    after = {
        "scaffold.mk": "a\nc\nd\n",
        "CLAUDE.md": "x\ny\n",
        "scripts/scaffold/old.py": None,
        "scripts/scaffold/new é.py": "1\n2\n",
        "logo.bin": b"\x00\x02",
    }
    assert _lists(_summary(tmp_path, before, after)) == (
        [
            "  M scaffold.mk (+2 -1)",
            "  A scripts/scaffold/new é.py (+2 -0)",
            "  D scripts/scaffold/old.py (+0 -1)",
        ],
        ["  M CLAUDE.md (+1 -0)", "  M logo.bin (+0 -0)"],
    )


def test_update_summary_counts_a_v01_move_as_scaffold_files(tmp_path):
    scaffold = [
        ".claude/skills/review/SKILL.md",
        "docs/constitution.md",
        "scripts/sync_gitignore.py",
    ]
    team = ["docs/rules.project.md", "project.mk"]
    out = _summary(
        tmp_path,
        dict.fromkeys(scaffold + team, "x\n"),
        dict.fromkeys(scaffold + team, None),
    )
    assert _lists(out) == (
        [f"  D {p} (+0 -1)" for p in scaffold],
        [f"  D {p} (+0 -1)" for p in team],
    )


def test_update_summary_lists_links_and_skips_known_files(tmp_path):
    proj = _project(tmp_path, "v0.9.1")
    (proj / "a.txt").write_text("1\n")
    _committed(proj)
    (proj / "mine.txt").write_text("1\n")
    known = sc.untracked(proj)
    (proj / "a.txt").unlink()
    (proj / "a.txt").symlink_to("gone")
    (proj / "dir").symlink_to(tmp_path)
    rows = sc.changed_files(proj, _git_out(proj, "rev-parse", "HEAD"), known)
    assert [r[:2] for r in rows] == [("M", "a.txt"), ("A", "dir")]


def test_update_summary_names_moved_pins_only(tmp_path):
    text = (
        '[project]\ndependencies = ["httpx>=1"]\n'
        '[dependency-groups]\ndev = ["ruff==0.16.9", "pytest"]\n'
    )
    out = _summary(
        tmp_path,
        {"pyproject.toml": text},
        {"pyproject.toml": text.replace("0.16.9", "0.17.6")},
    )
    i = out.index("versions in pyproject.toml:")
    assert out[i + 1 :] == ["  ruff ==0.16.9 -> ==0.17.6"]


def test_update_summary_names_permission_changes(tmp_path):
    def settings(allow):
        return json.dumps({"permissions": {"allow": [allow], "deny": ["Read(x)"]}})

    out = _summary(
        tmp_path,
        {sc.SETTINGS: settings("Bash(a)")},
        {sc.SETTINGS: settings("Bash(b)")},
    )
    i = out.index("permissions in .claude/settings.json:")
    assert out[i + 1 :] == ["  + allow: Bash(b)", "  - allow: Bash(a)"]


def test_update_summary_with_an_ignored_settings_file(tmp_path):
    settings = {sc.SETTINGS: '{"permissions": {"allow": ["Bash(b)"]}}'}
    out = _summary(tmp_path, {}, settings, ignore=".claude/settings.json\n")
    assert "permissions: not listed, because git ignores .claude/settings.json" in out
    assert not any("Bash(b)" in ln for ln in out)


def test_update_summary_reads_conflicted_files(tmp_path):
    files = {"pyproject.toml": "[project]\n", sc.SETTINGS: "{}"}
    out = _summary(tmp_path, files, dict.fromkeys([*files, ANSWERS], CONFLICT))
    assert "template v0.9.1 -> v0.9.2" in out
    assert "  not read: pyproject.toml" in out
    assert "  not read: .claude/settings.json" in out


@pytest.mark.parametrize(
    "odd",
    [
        '{"permissions": null}',
        "[1]",
        '{"permissions": {"allow": [{"a": 1}]}}',
        b'{"permissions": {"allow": ["\xe9"]}}',
    ],
)
def test_update_summary_survives_odd_settings(tmp_path, odd):
    out = _summary(tmp_path, {}, {"scaffold.mk": "x\n", sc.SETTINGS: odd})
    assert "  not read: .claude/settings.json" in out
    assert "  A scaffold.mk (+1 -0)" in out


def test_update_summary_lists_the_readme_sections_between_the_versions(tmp_path):
    proj = _project(tmp_path, "v0.7.1")
    text = (proj / ANSWERS).read_text()
    _committed(proj)
    (proj / ANSWERS).write_text(text.replace("v0.7.1", "v0.9.1"))
    out = sc.update_summary(proj, _git_out(proj, "rev-parse", "HEAD"), ANSWERS, "x")
    assert "template v0.7.1 -> v0.9.1" in out
    titles = [ln.strip() for ln in out if ln.startswith("  Updating to ")]
    assert "Updating to v0.9.0: slim paths" in titles
    assert "Updating to v0.9.0: the mutation helper" in titles
    assert titles[0] == "Updating to v0.9.1" and titles[-1] == "Updating to v0.7.2"


@pytest.mark.parametrize(
    ("commit", "old"),
    [
        ("v0.1.2", ["v0.1.x", "v0.2.0", "v0.2.1", "v0.4.x", "v0.5.0"]),
        ("v0.2.1", ["v0.2.1", "v0.4.x", "v0.5.0"]),
        ("v0.4.1", ["v0.4.x", "v0.5.0"]),
        ("v0.5.1", []),
    ],
)
def test_update_summary_lists_the_readme_sections_for_the_old_version(
    tmp_path, commit, old
):
    """The migration steps of an old project are in sections named after the version that it comes from."""
    out = _summary(tmp_path, {}, {ANSWERS: "_commit: v0.9.1\n"}, commit=commit)
    titles = [ln.strip() for ln in out if ln.startswith("  Updating a")]
    assert sorted(ln.split()[2] for ln in titles) == old
    assert any("Updating to v0.9.1" in ln for ln in out)  # presence sibling


def test_update_summary_names_a_pin_that_two_groups_share(tmp_path):
    text = '[dependency-groups]\ndev = ["ruff==0.16.9"]\nlint = ["ruff"]\n'
    after = {"pyproject.toml": text.replace("0.16.9", "0.17.6")}
    out = _summary(tmp_path, {"pyproject.toml": text}, after)
    assert "  ruff ==0.16.9 -> ==0.17.6" in out


def test_update_summary_in_a_subfolder_of_a_repository(tmp_path):
    """Adopt refuses this layout, but update accepts it."""
    proj = _project(tmp_path, "v0.9.1")
    _write(proj, {"CLAUDE.md": "x\n", sc.SETTINGS: '{"permissions": {"allow": ["a"]}}'})
    _committed(tmp_path)
    _write(proj, {"CLAUDE.md": "x\ny\n"})
    out = sc.update_summary(proj, _git_out(proj, "rev-parse", "HEAD"), ANSWERS, "x")
    assert "template v0.9.1 -> v0.9.1" in out
    assert _lists(out) == ([], ["  M CLAUDE.md (+1 -0)"])


@pytest.mark.parametrize(
    ("stored", "lines"),
    [
        ("4.0.0", 1),
        (sc.PINS["dbt_bouncer_pin"]["default"], 0),
        ("99.0.0", 0),
        ("4.0.0rc1", 0),
    ],
)
def test_old_tool_lines(stored, lines):
    """Hardening 62 (a): a project keeps the tool versions of its adoption, and nothing said so."""
    answers = {
        "packs": ["dbt"],
        "dbt_bouncer_version": stored,
        "sql_formatter": "none",
    }
    got = sc.old_tool_lines(answers)
    assert len(got) == lines
    pin = sc.PINS["dbt_bouncer_pin"]["default"]
    assert all(
        ln.endswith(f"-d dbt_bouncer_version={pin}") and ":current:" in ln for ln in got
    )
    assert sc.old_tool_lines({**answers, "packs": []}) == []


def test_old_tool_lines_names_the_formatter_of_the_project():
    answers = {"packs": ["dbt"], "sql_formatter": "sqlfmt"}
    (line,) = sc.old_tool_lines({**answers, "sql_formatter_version": "0.1.0"})
    assert line.startswith("  sqlfmt 0.1.0, the scaffold pins ")


def _older_project(tmp_path, **kw):
    src = str(tmp_path / "clone")
    return _committed(_project(tmp_path, _older(PLUGIN_V), src=src, **kw))


def _leave_a_conflict(folder: Path, env: dict) -> None:
    _write(folder, {"docs/scaffold/about.md": CONFLICT})


def test_update_prints_the_summary_before_the_conflicts(tmp_path, copier_spy, capsys):
    proj = _older_project(tmp_path)
    copier_spy.on_call = _leave_a_conflict
    assert sc.main(["update", "--dest", str(proj)]) == 1
    out = capsys.readouterr().out
    assert "  A docs/scaffold/about.md (+5 -0)" in out
    assert out.index("files of the scaffold: 1") < out.index("left conflicts")


def test_a_failed_summary_keeps_the_conflicts_and_the_exit_code(
    tmp_path, monkeypatch, copier_spy, capsys
):
    """The update is done when the summary runs: its failure never hides what the user has to resolve."""

    def broken(*args):
        raise TypeError("odd")

    monkeypatch.setattr(sc, "update_summary", broken)
    proj = _older_project(tmp_path)
    copier_spy.on_call = _leave_a_conflict
    assert sc.main(["update", "--dest", str(proj)]) == 1
    said = capsys.readouterr()
    assert "docs/scaffold/about.md:1: conflict marker" in said.out
    assert "the summary failed (TypeError: odd)" in said.err


def _state(proj: Path) -> tuple:
    files = {
        p.relative_to(proj).as_posix(): p.read_bytes()
        for p in proj.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(proj).parts
    }
    if not (proj / ".git").exists():
        return (files,)
    refs = _git_out(proj, "for-each-ref", "--format=%(refname) %(objectname)")
    head = (proj / ".git/HEAD").read_text()
    return files, _git_out(proj, "status", "--porcelain"), refs, head


@pytest.fixture
def dry_run(tmp_path, monkeypatch):
    """`update --dry-run`. After each run, the project is as before and no temporary folder is left."""
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(sc.tempfile, "tempdir", str(temp))

    def run(proj, *extra) -> int:
        before = _state(proj)
        try:
            return sc.main(["update", "--dest", str(proj), "--dry-run", *extra])
        finally:
            assert _state(proj) == before
            assert list(temp.iterdir()) == []

    return run


def test_dry_run_updates_a_clone_and_not_the_project(
    tmp_path, dry_run, copier_spy, capsys
):
    proj, folders = _older_project(tmp_path), []

    def note(folder, env):
        folders.append(folder)
        _write(folder, {"scaffold.mk": "x\n"})

    copier_spy.on_call = note
    assert dry_run(proj) == 0
    assert copier_spy == [sc.update_argv(f"v{PLUGIN_V}", {})]
    assert len(folders) == 1 and folders[0] != proj and folders[0].name == proj.name
    out = capsys.readouterr().out
    assert "Your project does not change" in out and "  A scaffold.mk (+1 -0)" in out
    assert "scaffold-update-" not in out and "copier@" not in out


def test_dry_run_environment(tmp_path, monkeypatch, dry_run, copier_spy):
    """UV_PROJECT sends the `uv add` of a migration to another project, and GIT_DIR git to the real repository."""
    proj, seen = _older_project(tmp_path), {}
    outside = {
        "UV_PROJECT": "other",
        "UV_WORKING_DIR": "other",
        "UV_PROJECT_ENVIRONMENT": "env",
        "GIT_DIR": str(proj / ".git"),
    }
    copier_spy.on_call = lambda folder, env: seen.update(env)
    with monkeypatch.context() as m:
        for name, value in outside.items():
            m.setenv(name, value)
        assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
        assert {k: sc.os.environ.get(k) for k in outside} == outside
        assert "UV_NO_SYNC" not in sc.os.environ
    assert seen["UV_NO_SYNC"] == "1" and not set(outside) & set(seen)
    assert _git_out(proj, "branch", "--format=%(refname:short)") == "main"


def test_dry_run_clone_config(tmp_path, monkeypatch, dry_run, copier_spy):
    """The team's hooks, its signing key and its identity of the repository stay out of the clone."""
    proj, seen = _older_project(tmp_path), {}
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "post-checkout").write_text(f"#!/bin/sh\ntouch '{tmp_path}/hook-ran'\n")
    (hooks / "post-checkout").chmod(0o755)
    config = tmp_path / "gitconfig"
    config.write_text(f"[core]\n\thooksPath = {hooks}\n[commit]\n\tgpgsign = true\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))

    def note(folder, env):
        for key in ("core.hooksPath", "commit.gpgsign", "user.email"):
            seen[key] = _git_out(folder, "config", key)

    copier_spy.on_call = note
    assert dry_run(proj) == 0
    assert seen == {
        "core.hooksPath": "/dev/null",
        "commit.gpgsign": "false",
        "user.email": "preview@localhost",
    }
    assert not (tmp_path / "hook-ran").exists()
    _git("switch", "-q", "-c", "other", cwd=proj)  # presence sibling: the hook works
    assert (tmp_path / "hook-ran").exists()


def test_dry_run_keeps_the_local_ignore_rules(tmp_path, dry_run, copier_spy, capsys):
    proj = _older_project(tmp_path)
    (proj / ".git/info").mkdir(exist_ok=True)
    (proj / ".git/info/exclude").write_text(".claude/\n")
    settings = '{"permissions": {"allow": ["Bash(b)"]}}'
    copier_spy.on_call = lambda folder, env: _write(folder, {sc.SETTINGS: settings})
    assert dry_run(proj) == 0
    out = capsys.readouterr().out
    assert "permissions: not listed, because git ignores" in out
    assert "Bash(b)" not in out


def test_dry_run_with_uncommitted_changes(tmp_path, dry_run, copier_spy, capsys):
    proj = _older_project(tmp_path)
    (proj / "wip.txt").write_text("x\n")
    assert dry_run(proj) == 0
    out = capsys.readouterr().out
    assert "leaves out the changes that are not committed" in out
    assert "wip.txt" not in out and len(copier_spy) == 1
    with (proj / ANSWERS).open("a") as f:
        f.write("# edited\n")
    assert dry_run(proj) == 2
    assert "commit the file first" in capsys.readouterr().err
    assert len(copier_spy) == 1


def test_dry_run_refuses_what_the_update_refuses(tmp_path, dry_run, copier_spy, capsys):
    proj = _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    assert dry_run(proj) == 2
    assert "is not a git repository" in capsys.readouterr().err
    _committed(proj)
    _git("switch", "-q", "--detach", cwd=proj)
    assert dry_run(proj) == 2
    assert "HEAD is detached" in capsys.readouterr().err
    assert copier_spy == []


def test_dry_run_with_conflicts_exits_0(tmp_path, dry_run, copier_spy, capsys):
    copier_spy.on_call = _leave_a_conflict
    assert dry_run(_older_project(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "the update leaves conflicts in these places:" in out
    assert "docs/scaffold/about.md:1: conflict marker" in out


def test_dry_run_reports_a_failed_copier_run(tmp_path, dry_run, copier_spy, capsys):
    copier_spy.on_call = lambda folder, env: subprocess.CompletedProcess(
        [], 1, None, "boom"
    )
    assert dry_run(_older_project(tmp_path)) == 2
    err = capsys.readouterr().err
    assert "boom" in err and "nothing was changed" in err
    assert "git switch -" not in err and "None" not in err


def test_dry_run_keeps_the_lines_of_the_scaffold_scripts(
    tmp_path, dry_run, copier_spy, capsys
):
    said = "Updating to template version 1\nbump_tools: uv add --dev x\n"
    copier_spy.on_call = lambda folder, env: subprocess.CompletedProcess([], 0, said)
    assert dry_run(_older_project(tmp_path)) == 0
    out = capsys.readouterr().out
    assert "bump_tools: uv add --dev x" in out and "template version 1" not in out


def test_dry_run_fails_when_the_summary_fails(
    tmp_path, monkeypatch, dry_run, copier_spy, capsys
):
    """A preview without its summary says nothing, so it is no success."""
    monkeypatch.setattr(sc, "changed_files", lambda *args: 1 / 0)
    assert dry_run(_older_project(tmp_path)) == 2
    assert "the summary failed (ZeroDivisionError" in capsys.readouterr().err


def test_dry_run_names_a_failed_clone(
    tmp_path, monkeypatch, dry_run, copier_spy, capsys
):
    monkeypatch.setattr(sc, "CLONE_CONFIG", ("not a key",))
    assert dry_run(_older_project(tmp_path)) == 2
    assert "the preview could not clone" in capsys.readouterr().err
    assert copier_spy == []


def test_dry_run_refuses_a_subfolder_of_a_repository(
    tmp_path, dry_run, copier_spy, capsys
):
    (tmp_path / "repo").mkdir()
    proj = _project(tmp_path / "repo", _older(PLUGIN_V), src=str(tmp_path / "clone"))
    _committed(tmp_path / "repo")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 2
    assert "the top folder of the repository" in capsys.readouterr().err
    assert copier_spy == []


def test_dry_run_stopped_by_sigterm(tmp_path, dry_run, copier_spy):
    """The time limit of an agent's shell sends SIGTERM, which ends Python without any cleanup."""
    before = signal.getsignal(signal.SIGTERM)
    copier_spy.on_call = lambda folder, env: signal.raise_signal(signal.SIGTERM)
    # a test process without the handler would die here: the first line of defence is a harmless one
    signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        with pytest.raises(SystemExit) as stopped:
            dry_run(_older_project(tmp_path))
    finally:
        signal.signal(signal.SIGTERM, before)
    assert stopped.value.code == 143


def test_dry_run_takes_the_base_branch_of_the_project(tmp_path, dry_run, copier_spy):
    """origin/HEAD of a clone names the branch that is checked out in the project, so the clone cannot say it."""
    proj = _older_project(tmp_path, base_branch=None)
    _origin_head(proj, "develop")
    assert dry_run(proj) == 0
    assert copier_spy == [sc.update_argv(f"v{PLUGIN_V}", {"base_branch": "develop"})]


DEPS = ".github/workflows/scaffold-dbt-deps.yml"


@pytest.mark.parametrize(
    ("outcome", "before", "has", "lacks"),
    [
        (  # the v0.3.0 add-pack team: our part is current, but the line lacks the deps workflow
            "unchanged",
            "exclude: '^(?:scaffold\\.mk$)'\nrepos: []\n",
            f"unchanged. The line does not cover `{DEPS}`. If the team's hooks rewrite these files, add",
            "nothing is needed",
        ),
        ("unchanged", "exclude: '.*'\nrepos: []\n", "unchanged", "does not cover"),
        (
            "not found",
            "exclude: '^vendor/|\\.github/'\nrepos: []\n",
            "Add `scaffold.mk` to it by hand",
            DEPS,
        ),
        (
            "not found",
            "exclude: '.*'\nrepos: []\n",
            "The line already covers every owned path, so nothing is needed by hand",
            "``",
        ),
        (
            "not found",
            "repos: []\n",
            "the file has no top-level exclude (adopt did not add one, or the project was made with new)",
            "declined at adopt",
        ),
    ],
)
def test_exclude_outcome_line_reads_the_team_line(outcome, before, has, lacks):
    """Review Minors 1 and 3: the by-hand paths come from the team's real line, and a file without a top-level
    exclude never reads "declined at adopt"."""
    line = sc.exclude_outcome_line(
        outcome,
        [DEPS],
        "the dbt pack",
        before=before,
        after=before,
        owned=["scaffold.mk", DEPS],
    )
    assert has in line
    assert lacks not in line


# --- v0.4.0 Task 5: the change mode (update --answers), the egress record and the adoption record ---------------


def _dbt_repo_with_pack(tmp_path, monkeypatch):
    """A repository with the dbt pack, rendered like _adopted_core_repo, and copier stubbed for the change mode."""
    p = render(tmp_path / "p", sync=True, **DBT_ANSWERS)
    (p / "dbt_project.yml").write_text("name: jaffle\nprofile: jaffle\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "adopted with dbt"], cwd=p, check=True)
    real = subprocess.run

    def spy(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            return subprocess.CompletedProcess(cmd, 0)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", spy)
    monkeypatch.setattr(sc, "today", lambda: "2026-10-05")
    return p


BILLED_CHANGE = {
    k: BILLED_ANSWERS[k]
    for k in (
        "dbt_billed_tier",
        "dbt_ci_database",
        "dbt_prod_targets",
        "bigquery_location",
        "bigquery_billing",
        "bigquery_maximum_bytes_billed",
    )
}
BIGQUERY = {"dbt_adapter": "bigquery", "dbt_adapter_version": "1.12.1"}


def test_update_answers_refuses_a_repo_without_the_pack(
    tmp_path, offline_preview, capsys
):
    p = _adopted_core_repo(tmp_path)
    assert sc.add_pack(p, "dbt", BILLED_CHANGE, "HEAD", dry_run=True, change=True) == 2
    assert "has no dbt pack: add it with --add-pack dbt" in capsys.readouterr().err


def test_update_answers_dry_run_lists_the_new_workflows_and_the_record(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers = {**BILLED_CHANGE, **BIGQUERY}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=True, change=True) == 0
    out = capsys.readouterr().out
    assert re.search(
        r"owned\s+add\s+\.github/workflows/scaffold-dbt-warehouse\.yml", out
    )
    assert re.search(
        r"framework create\s+docs/decisions/\d{4}-scaffold-warehouse-egress\.md", out
    )
    # no one-time pack steps
    assert "scaffold-add-pack" not in out and ".dbt-bouncer-baseline.json" not in out


TIER_FILES = [
    ".github/workflows/scaffold-dbt-sweep.yml",
    ".github/workflows/scaffold-dbt-warehouse.yml",
    "scripts/scaffold/dbt_warehouse.py",
]


def test_update_answers_dry_run_for_tier_off_lists_the_files_it_removes(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """Hardening 30: the v0.5.0 release check showed a tier-off dry run that listed no file, while the real run
    removed three owned files. The plan now names each owned file that the new render drops."""
    p = render(tmp_path / "p", sync=True, **BILLED_ANSWERS)
    (p / "dbt_project.yml").write_text("name: jaffle\nprofile: jaffle\n")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=p, check=True)
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "adopted, billed"], cwd=p, check=True)
    off = {"dbt_billed_tier": False}
    assert sc.add_pack(p, "dbt", off, "HEAD", dry_run=True, change=True) == 0
    out = capsys.readouterr().out
    removed = [ln for ln in out.splitlines() if ln.startswith("owned  remove")]
    assert removed == [f"owned  remove         {r}" for r in TIER_FILES]
    assert not re.search(r"^owned\s+add", out, re.MULTILINE)
    # a file that the repository no longer holds is not listed: copier has nothing to remove
    subprocess.run(["git", "rm", "-q", TIER_FILES[0]], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "no sweep"], cwd=p, check=True)
    assert sc.add_pack(p, "dbt", off, "HEAD", dry_run=True, change=True) == 0
    removed = [
        ln
        for ln in capsys.readouterr().out.splitlines()
        if ln.startswith("owned  remove")
    ]
    assert removed == [f"owned  remove         {r}" for r in TIER_FILES[1:]]


def test_update_answers_writes_the_egress_record_once(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers = {**BILLED_CHANGE, **BIGQUERY}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False, change=True) == 0
    [record] = (p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    text = record.read_text()
    for fact in (
        "**Status:** proposed",
        "GitHub-hosted runners query",
        "analytics_pr_<number>",
        "acme-ci",
        "The base branch is not always what is deployed",
        "maximum_bytes_billed",
    ):
        assert fact in text, fact
    out = capsys.readouterr().out
    assert f"framework wrote   {record.relative_to(p).as_posix()}" in out
    assert _git_out(p, "branch", "--show-current") == "scaffold-update-20260930-1200"


def test_update_answers_writes_no_record_when_the_tier_was_on_already(
    tmp_path, offline_preview, monkeypatch
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers_file = p / ".copier-answers.scaffold.yml"
    recorded = yaml.safe_load(answers_file.read_text())
    answers_file.write_text(yaml.safe_dump({**recorded, **BIGQUERY, **BILLED_CHANGE}))
    subprocess.run([*G, "commit", "-qam", "billed on"], cwd=p, check=True)
    change = {"bigquery_maximum_bytes_billed": 20_000_000_000}
    assert sc.add_pack(p, "dbt", change, "HEAD", dry_run=False, change=True) == 0
    assert list((p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")) == []


def test_update_answers_billed_off_without_an_exclude_needs_nothing_by_hand(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers_file = p / ".copier-answers.scaffold.yml"
    recorded = yaml.safe_load(answers_file.read_text())
    answers_file.write_text(yaml.safe_dump({**recorded, **BIGQUERY, **BILLED_CHANGE}))
    subprocess.run([*G, "commit", "-qam", "billed on"], cwd=p, check=True)
    change = {"dbt_billed_tier": False}
    assert sc.add_pack(p, "dbt", change, "HEAD", dry_run=False, change=True) == 0
    out = capsys.readouterr().out
    assert "pre-commit exclude: " in out  # presence sibling: the line is printed
    assert "Add `` " not in out


def test_update_answers_rolls_back_a_failed_copier_update(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    real = subprocess.run

    def fails(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            return subprocess.CompletedProcess(cmd, 1)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", fails)
    answers = {**BILLED_CHANGE, **BIGQUERY}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False, change=True) == 2
    assert "The update was rolled back" in capsys.readouterr().err
    assert _git_out(p, "branch", "--show-current") == "main"


def test_add_pack_with_the_billed_tier_writes_the_egress_record_after_its_record(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    answers = {**PACK_ANSWERS, **BIGQUERY, **BILLED_CHANGE}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=True) == 0
    plan = capsys.readouterr().out
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False) == 0
    out = capsys.readouterr().out
    [added] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    [egress] = (p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    assert int(egress.name[:4]) == int(added.name[:4]) + 1
    for path in (added, egress):  # the preview names the numbers the run writes
        rel = path.relative_to(p).as_posix()
        assert f"framework create  {rel}" in plan and f"framework wrote   {rel}" in out
    assert "- Billed tier: on (BigQuery, on-demand" in added.read_text()


def test_main_routes_answers_without_add_pack_to_the_change_mode(monkeypatch, tmp_path):
    calls = []
    monkeypatch.setattr(sc, "add_pack", lambda *a, **k: calls.append((a, k)) or 0)
    monkeypatch.setattr(sc, "platform_refusal", lambda: None)
    f = tmp_path / "a.json"
    f.write_text(json.dumps(BILLED_CHANGE))
    assert sc.main(["update", "--dest", str(tmp_path), "--answers", str(f)]) == 0
    [(args, kwargs)] = calls
    assert args[1] == "dbt" and kwargs["change"] is True


def test_the_adoption_record_names_the_billed_tier_and_its_open_decision():
    answers = {**BASE_ANSWERS, **BILLED_ANSWERS, "base_branch": "main"}
    assert any("scaffold-dbt-warehouse" in d for d in sc.open_decisions(answers))
    lines = sc.dbt_record_lines(
        answers, {"dbt_projects": ["."], "sources": {}, "baselines": None}
    )
    assert any(
        "Billed tier: on (BigQuery, on-demand, maximum_bytes_billed 10000000000)" in ln
        for ln in lines
    )
    assert lines[-1].startswith("- Bouncer baselines: not taken")  # both return paths
    off = {**answers, "dbt_billed_tier": False}
    assert not any("scaffold-dbt-warehouse" in d for d in sc.open_decisions(off))
    assert not any("Billed tier" in ln for ln in sc.dbt_record_lines(off, {}))


@pytest.mark.parametrize(
    ("change", "line"),
    [
        (
            {"bigquery_billing": "editions"},
            "- Billed tier: on (BigQuery, editions: the cost rule is enforced by review).",
        ),
        (
            {"dbt_adapter": "duckdb", "dbt_adapter_version": "1.10.0"},
            "- Billed tier: on (duckdb, tests only).",
        ),
    ],
)
def test_the_record_line_names_the_cost_rule(change, line):
    answers = {**BASE_ANSWERS, **BILLED_ANSWERS, **change}
    assert line in sc.dbt_record_lines(answers, {"baselines": {".": 0}})


def test_the_editions_egress_record_names_the_team_action():
    """R12: no byte cap applies, so the record names what the team does instead."""
    editions = {**BILLED_ANSWERS, "bigquery_billing": "editions", "base_branch": "main"}
    text = sc.warehouse_record(editions, "0007", "2026-10-05")
    assert "Team action: run CI in a small reservation" in text
    assert "caps each CI query" not in text
    on_demand = sc.warehouse_record(
        {**BILLED_ANSWERS, "base_branch": "main"}, "0007", "2026-10-05"
    )
    assert "`maximum_bytes_billed` 10000000000 caps each CI query." in on_demand
    assert "Team action" not in on_demand  # sibling


# --- Task 5 fix round 1: R18 (the cap default), R19 (the change-mode keys), the review's test gaps -------------


def test_update_answers_without_the_cap_and_billing_uses_the_default_cap(
    tmp_path, offline_preview, monkeypatch
):
    """R18: copier gives the cap its default, so the records read it with that default, not as a required key."""
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers = {
        k: v
        for k, v in {**BILLED_CHANGE, **BIGQUERY}.items()
        if k not in ("bigquery_maximum_bytes_billed", "bigquery_billing")
    }
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False, change=True) == 0
    [record] = (p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    assert (
        "`maximum_bytes_billed` 10000000000 caps each CI query." in record.read_text()
    )
    full = {**BASE_ANSWERS, **DBT_ANSWERS, **answers}
    assert (
        "- Billed tier: on (BigQuery, on-demand, maximum_bytes_billed 10000000000)."
        in (sc.dbt_record_lines(full, {"baselines": {".": 0}}))
    )


def test_update_answers_refuses_an_answer_outside_the_billed_tier(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """R19: a new dbt project needs the one-time pack steps, which the change mode skips."""
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers = {**BILLED_CHANGE, **BIGQUERY, "dbt_projects": [".", "transform"]}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False, change=True) == 2
    assert (
        "dbt_projects: the --answers change mode takes only the billed-tier and"
        " platform answers in this release (and dbt_adapter, dbt_adapter_version, dbt_version,"
        " dbt_lint_hook)" in capsys.readouterr().err
    )
    assert _git_out(p, "branch", "--show-current") == "main"
    assert _git_out(p, "status", "--porcelain") == ""


def test_update_answers_names_the_update_in_its_refusals(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    (p / ".github/workflows/scaffold-dbt-warehouse.yml").write_text("name: team\n")
    subprocess.run(["git", "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "team workflow"], cwd=p, check=True)
    answers = {**BILLED_CHANGE, **BIGQUERY}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=True, change=True) == 2
    err = capsys.readouterr().err
    assert "update refused before any change" in err and "add-pack refused" not in err


def test_update_answers_refuses_a_base_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "add_pack", lambda *a, **k: pytest.fail("add_pack ran"))
    monkeypatch.setattr(sc, "platform_refusal", lambda: None)
    f = tmp_path / "a.json"
    f.write_text(json.dumps(BILLED_CHANGE))
    argv = ["update", "--dest", str(tmp_path), "--answers", str(f)]
    with pytest.raises(SystemExit):
        sc.main([*argv, "--base-branch", "main"])


def test_update_answers_with_a_false_string_tier_writes_no_record(
    tmp_path, offline_preview, monkeypatch
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers = {**BILLED_CHANGE, **BIGQUERY, "dbt_billed_tier": "false"}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False, change=True) == 0
    assert list((p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")) == []


def test_update_answers_previews_the_egress_number_it_writes(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers = {**BILLED_CHANGE, **BIGQUERY}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=True, change=True) == 0
    plan = capsys.readouterr().out
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False, change=True) == 0
    [record] = (p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    assert f"framework create  {record.relative_to(p).as_posix()}" in plan


# --- v0.4.2: dbt platform orchestration in the change mode and the refusals --------------------------------------

PLATFORM_CHANGE = {
    "orchestration": "platform",
    "dbt_platform_plan": "starter",
    "dbt_platform_host": "ab123.us1.dbt.com",
    "dbt_jobs_sync": "workflow",
}


def test_dbt_refusal_refuses_platform_with_mesh(tmp_path):
    """D4: the free gates need a platform token in GitHub to resolve the upstream projects."""
    for name, deps in (("core", None), ("mkt", {"projects": [{"name": "core"}]})):
        (tmp_path / name).mkdir()
        (tmp_path / name / "dbt_project.yml").write_text(f"name: {name}\n")
        if deps:
            (tmp_path / name / "dependencies.yml").write_text(yaml.safe_dump(deps))
    answers = {
        **PLATFORM_ANSWERS,
        "dbt_projects": ["core", "mkt"],
        "dbt_platform_plan": "enterprise",
    }
    assert sc.dbt_refusal(tmp_path, answers, adding=False) == sc.PLATFORM_MESH
    self_hosted = {**answers, "orchestration": "self-hosted"}
    assert sc.dbt_refusal(tmp_path, self_hosted, adding=False) is None  # sibling


def test_update_answers_turns_the_platform_on(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    assert (
        sc.add_pack(p, "dbt", PLATFORM_CHANGE, "HEAD", dry_run=True, change=True) == 0
    )
    captured = capsys.readouterr()
    assert "change mode takes only" not in captured.err
    assert re.search(
        r"owned\s+add\s+\.github/workflows/scaffold-dbt-jobs\.yml", captured.out
    )
    assert re.search(r"owned\s+add\s+scripts/scaffold/dbt_jobs\.py", captured.out)


def test_update_answers_refuses_billed_off_and_platform_on_in_one_run(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """D12: copier deletes the sweep with the billed tier, so its pull request datasets need a sweep first."""
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers_file = p / ".copier-answers.scaffold.yml"
    recorded = yaml.safe_load(answers_file.read_text())
    answers_file.write_text(yaml.safe_dump({**recorded, **BIGQUERY, **BILLED_CHANGE}))
    subprocess.run([*G, "commit", "-qam", "billed on"], cwd=p, check=True)
    change = {**PLATFORM_CHANGE, "dbt_billed_tier": False}
    assert sc.add_pack(p, "dbt", change, "HEAD", dry_run=False, change=True) == 2
    assert sc.BILLED_TO_PLATFORM in capsys.readouterr().err
    assert _git_out(p, "branch", "--show-current") == "main"
    # sibling: turning the billed tier off alone is not this refusal
    off = {"dbt_billed_tier": False}
    assert sc.add_pack(p, "dbt", off, "HEAD", dry_run=True, change=True) == 0


def test_update_answers_gives_billed_to_platform_before_platform_billed(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """D12 comes first: a run that leaves the billed tier on gets the two-run order."""
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers_file = p / ".copier-answers.scaffold.yml"
    recorded = yaml.safe_load(answers_file.read_text())
    answers_file.write_text(yaml.safe_dump({**recorded, **BIGQUERY, **BILLED_CHANGE}))
    subprocess.run([*G, "commit", "-qam", "billed on"], cwd=p, check=True)
    assert "dbt_billed_tier" not in PLATFORM_CHANGE
    assert (
        sc.add_pack(p, "dbt", PLATFORM_CHANGE, "HEAD", dry_run=True, change=True) == 2
    )
    err = capsys.readouterr().err
    assert sc.BILLED_TO_PLATFORM in err
    assert sc.PLATFORM_BILLED not in err


def test_the_egress_record_names_the_ci_identity_and_its_open_decision():
    """R21: the team confirms the CI identity and the required check in this record."""
    answers = {**BILLED_ANSWERS, "base_branch": "main"}
    text = sc.warehouse_record(answers, "0007", "2026-10-05")
    for fact in (
        "the workload identity pool's `principalSet` for this repository",
        "`SCAFFOLD_WIF_PROVIDER`",
        "BigQuery User on `acme-ci`",
        "BigQuery Data Viewer on each production dataset (`acme-prod.analytics`)",
        "## Open team decisions",
        "- Whether `scaffold-dbt-warehouse` becomes a required status check on `main`. Open.",
        # C1: the OWNER entry lets the sweep drop what the build made
        (
            "The build makes this principalSet an OWNER of each pull request dataset,"
            " so the nightly sweep, which runs as another member of the set, can drop it."
            " This needs no other grant."
        ),
    ):
        assert fact in text, fact
    assert "unverified" not in text  # the v2-oss line is gone
    assert (
        sc.FABRIC_REQUIRED_CHECK not in text
    )  # final review I2: the BigQuery text stays as it was
    duckdb = {**answers, "dbt_adapter": "duckdb", "dbt_adapter_version": "1.10.0"}
    neutral = sc.warehouse_record(duckdb, "0007", "2026-10-05")
    assert "principalSet" not in neutral and "- CI identity: none." in neutral


# --- v0.4.2 Task 3: the platform egress record and the orchestration line of the adoption record ----------------


def test_adopt_with_the_platform_writes_the_egress_record(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, _ = _adopt_with_dbt(tmp_path, monkeypatch, answers=PLATFORM_ANSWERS)
    assert rc == 0
    egress = repo / "docs/decisions/0002-scaffold-platform-egress.md"
    assert f"framework wrote   {egress.relative_to(repo)}" in capsys.readouterr().out
    text = egress.read_text()
    assert "# 0002 — GitHub holds dbt platform tokens" in text
    adoption = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert (
        "- Orchestration: dbt platform, Starter plan, `ab123.us1.dbt.com`." in adoption
    )
    assert (
        "`scaffold-dbt-jobs` (the plan job) becomes a required status check" in adoption
    )
    assert not list(repo.glob("docs/decisions/*-scaffold-warehouse-egress.md"))


def test_adopt_dry_run_lists_the_platform_record_after_the_adoption_record(
    tmp_path, offline_preview, copier_spy, capsys
):
    repo = _team_repo(tmp_path, DBT_FILES)
    assert (
        sc.adopt({**ADOPT, **PLATFORM_ANSWERS}, repo, "HEAD", str(REPO), dry_run=True)
        == 0
    )
    out = capsys.readouterr().out
    adoption = re.search(
        r"framework create  docs/decisions/(\d{4})-adopt-project-scaffold\.md", out
    )
    egress = re.search(
        r"framework create  docs/decisions/(\d{4})-scaffold-platform-egress\.md", out
    )
    assert adoption and egress and int(egress[1]) == int(adoption[1]) + 1


@pytest.mark.parametrize(
    ("change", "facts", "absent"),
    [
        (
            {},
            [
                "repository secret `DBT_API_KEY_READONLY`",
                "a personal access token of a user with a Read-only license",
                "the secret `DBT_API_KEY` of the environment `scaffold-dbt-jobs`",
                "a personal access token of a user with a Developer license",
                "stop working when that person leaves",
                "Restrict the environment `scaffold-dbt-jobs` to the branch `main`",
                "https://ab123.us1.dbt.com",
                "except the values of `DBT_ENV_SECRET_` variables, which dbt masks",
                "before you add its secret",
                "GitHub creates a missing environment at the first run that names it, with no branch rule",
                "One jobs source for each dbt environment",
            ],
            ["service token"],
        ),
        (
            {"dbt_platform_plan": "enterprise", "dbt_jobs_sync": "manual"},
            [
                "a service token with the Job Viewer permission set",
                "a service token with the Job Admin permission set",
                "make scaffold-dbt-jobs-sync",
                "except the values of `DBT_ENV_SECRET_` variables, which dbt masks",
                "One jobs source for each dbt environment",
            ],
            ["personal access token", "Restrict the environment"],
        ),
    ],
)
def test_the_platform_record_names_the_tokens_of_the_plan(change, facts, absent):
    answers = {**BASE_ANSWERS, **PLATFORM_ANSWERS, "base_branch": "main", **change}
    text = sc.platform_record(answers, "0007", "2026-10-07")
    for fact in facts:
        assert fact in text, fact
    for fact in absent:  # absence sibling: each plan names only its own token kinds
        assert fact not in text, fact
    assert "**Status:** proposed" in text and "## Open team decisions" in text


def test_update_answers_writes_the_platform_record_once(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    assert (
        sc.add_pack(p, "dbt", PLATFORM_CHANGE, "HEAD", dry_run=True, change=True) == 0
    )
    plan = capsys.readouterr().out
    assert (
        sc.add_pack(p, "dbt", PLATFORM_CHANGE, "HEAD", dry_run=False, change=True) == 0
    )
    [record] = (p / "docs/decisions").glob("*-scaffold-platform-egress.md")
    rel = record.relative_to(p).as_posix()
    assert f"framework create  {rel}" in plan  # the preview names the number it writes
    assert f"framework wrote   {rel}" in capsys.readouterr().out


def test_add_pack_with_the_platform_writes_the_record_after_the_add_pack_record(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    answers = {**PACK_ANSWERS, **PLATFORM_CHANGE}
    assert sc.add_pack(p, "dbt", answers, "HEAD", dry_run=False) == 0
    [added] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    [egress] = (p / "docs/decisions").glob("*-scaffold-platform-egress.md")
    assert int(egress.name[:4]) == int(added.name[:4]) + 1
    assert "- Orchestration: dbt platform" in added.read_text()


def test_a_self_hosted_record_names_no_orchestration():
    lines = sc.dbt_record_lines(
        {**BASE_ANSWERS, **DBT_ANSWERS}, {"baselines": {".": 0}}
    )
    assert lines and not any("Orchestration" in ln for ln in lines)


# --- v0.5.0 Task 6: the Fabric records, their write sites and previews, and the adapter switch ------------------

FABRIC_CHANGE = {
    k: FABRIC_BILLED_ANSWERS[k]
    for k in (
        "dbt_adapter",
        "dbt_adapter_version",
        "dbt_billed_tier",
        "dbt_ci_database",
        "dbt_prod_targets",
        "fabric_sql_host",
        "fabric_query_timeout",
    )
}
FABRIC_RECORD_ANSWERS = {**FABRIC_BILLED_ANSWERS, "base_branch": "main"}
# design §2 anti-goal: a Fabric record holds no BigQuery text
NOT_ON_FABRIC = ("bigquery", "dataset", "workload identity federation", "google")


def _no_bigquery_text(text: str) -> None:
    for word in NOT_ON_FABRIC:
        assert word not in text.lower(), word


def _plain(text: str) -> None:
    """Simple English: no semicolon and no em-dash in the prose (the title's `# NNNN — ` and the Supersedes null
    marker are the house form)."""
    prose = re.sub(r"^# \d+ — ", "", text, count=1).replace("**Supersedes:** —", "")
    assert ";" not in prose and "—" not in prose


def test_the_fabric_egress_record_names_the_ci_app_the_deny_and_the_shared_capacity():
    text = sc.warehouse_record(FABRIC_RECORD_ANSWERS, "0007", "2026-11-16")
    for fact in (
        "**Adapter:** fabric",
        "a federated credential on an Entra app",
        "`SCAFFOLD_FABRIC_CLIENT_ID`",
        "the Contributor role on the workspace",
        f"a DENY of {', '.join(sc.DENY_SET)} on each production warehouse (`acme_prod_wh`)",
        "`fabric_query_timeout` 1200",
        # v0.5.1 review M6 (Hardening 26): the timeout binds dbt's statements, not the script's own reads
        (
            "- Cost: Fabric stops each dbt statement of the CI profile after `fabric_query_timeout` 1200 seconds."
            " The capacity caps cost."
        ),
        # v0.5.1 review M2: the lakehouse DENY, in the words of the guide
        f"- {sc.LAKEHOUSE_DENY}",
        (
            "two federated credentials for this repository: one for pull requests, and one for the default"
            " branch of the repository, where GitHub runs the nightly sweep."
        ),
        "dropped when the pull request closes and by a nightly sweep.",
        "CI and production share one Fabric capacity, so CI load can slow production.",
        "Review item:",
        "- Pull request schemas: `analytics_pr_<number>` in the CI warehouse `acme_ci_wh`",
        "Keep failing rows in the pull request schemas with `store_failures`",
        "- Whether `scaffold-dbt-warehouse` becomes a required status check on `main`. Open.",
        # final review I2: the required check waits for the accepted risk record
        (
            "Open. Make it required only after the team accepts the Fabric CI risk record. While that record is"
            " `proposed`, the check fails on every pull request."
        ),
        # final review I3: the DENY on every warehouse except CI, and the build checks only production
        "Give it the same DENY on every other warehouse in the workspace, except `acme_ci_wh`.",
        (
            "Each build checks the DENY on the production warehouses before it builds. It does not check the"
            " other warehouses."
        ),
    ):
        assert fact in text, fact
    _no_bigquery_text(text)
    assert "daily sweep" not in text and "a federated credential for" not in text
    assert (
        "DuckDB runs on the runner itself" not in text
    )  # P5: R-N would read it as duckdb
    assert "maximum_bytes_billed" not in text and "principalSet" not in text


def test_the_risk_record_is_proposed_and_names_the_exposure_and_both_ways_out():
    assert sc.RISK_RECORD == "scaffold-fabric-ci-risk"
    # R-Z (Ruben 2026-11-16, amends D8): one text, no switch for a softer one
    assert not hasattr(sc, "FABRIC_BYPASS")
    text = sc.risk_record(FABRIC_RECORD_ANSWERS, "0008", "2026-11-16")
    assert re.search(r"^\*\*Status:\*\* (\w+)", text, re.MULTILINE)[1] == "proposed"
    assert text.startswith("# 0008 — ")  # the house format of the scaffold's records
    for fact in (
        f"a DENY of {', '.join(sc.DENY_SET)} on each production warehouse (`acme_prod_wh`)",
        # R-Z: the exposure, then the evidence (probe results F9, findings R4), one short sentence each
        (
            "Treat unreviewed pull request code as able to get past the DENY and then write to or drop"
            " production. The DENY stops mistakes, not this."
        ),
        "- In testing, the CI app removed a schema-level DENY by taking ownership of the schema.",
        "- Under the database-wide DENY, the app keeps CONTROL, TAKE OWNERSHIP and EXECUTE.",
        "- The ways around the database-wide DENY were not tested.",
        "A workspace Contributor can likely change or delete Fabric items",
        "No T-SQL DENY binds that.",
        "GitHub Enterprise",
        # the reviewer gate matches the guide's Hardening section: the pull request credential goes
        (
            "When the billed jobs move into the environment, delete the federated credential with the subject"
            " that ends in `:pull_request`."
        ),
        "A CI identity with no production role.",
        "Fabric cannot query across workspaces.",
        "## Ways to close the gap",
        "`accepted`",
        # the gate blocks a rejected record too: only `accepted` lets the build run
        (
            "With `rejected`, the build stays blocked. Turn the billed tier off, or close the gap and then set"
            " the status to `accepted`."
        ),
        # final review I3: the other warehouses of the workspace
        "The team applies the same DENY on every other warehouse in the workspace, except the CI warehouse.",
        # v0.5.1 review M2: the lakehouse DENY, in the words of the guide
        f"\n\n{sc.LAKEHOUSE_DENY}\n\n",
        (
            "Other warehouses in the workspace have no DENY unless the team adds one, and the build does not"
            " check them."
        ),
        # final review I2: a required check blocks the pull request that accepts the record
        (
            "- Make `scaffold-dbt-warehouse` a required status check only after the team accepts this record."
            " While a risk record is `proposed`, the check fails on every pull request, also on the pull request"
            " that accepts it. If the check is already required, an admin merges that pull request, or the team"
            " lifts the rule for it."
        ),
    ):
        assert fact in text, fact
    assert text.count("Cost:") == 2  # each way out names its cost
    # R-Z: the record never reads as an all-clear
    assert "No bypass" not in text and "safe" not in text.lower()
    _no_bigquery_text(text)
    _plain(text)


def test_adopt_writes_the_risk_record_after_the_egress_record(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, _ = _adopt_with_dbt(tmp_path, monkeypatch, answers=FABRIC_BILLED_ANSWERS)
    assert rc == 0
    out = capsys.readouterr().out
    egress = "docs/decisions/0002-scaffold-warehouse-egress.md"
    risk = "docs/decisions/0003-scaffold-fabric-ci-risk.md"
    assert out.index(f"framework wrote   {egress}") < out.index(
        f"framework wrote   {risk}"
    )
    assert "**Adapter:** fabric" in (repo / egress).read_text()
    assert "**Status:** proposed" in (repo / risk).read_text()
    adoption = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert (
        "- Billed tier: on (Fabric, CI warehouse `acme_ci_wh`, workload identity)."
        in adoption
    )
    assert "Whether the team accepts the Fabric CI risk" in adoption
    assert sc.FABRIC_REQUIRED_CHECK in adoption  # final review I2


def test_change_mode_and_add_pack_write_the_risk_record_when_the_tier_turns_on(
    tmp_path, offline_preview, monkeypatch, capsys
):
    for name in ("change", "add", "bigquery"):
        (tmp_path / name).mkdir()
    p = _dbt_repo_with_pack(tmp_path / "change", monkeypatch)
    assert sc.add_pack(p, "dbt", FABRIC_CHANGE, "HEAD", dry_run=False, change=True) == 0
    out = capsys.readouterr().out
    [egress] = (p / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    [risk] = (p / "docs/decisions").glob("*-scaffold-fabric-ci-risk.md")
    assert int(risk.name[:4]) == int(egress.name[:4]) + 1
    assert out.index(
        f"framework wrote   {egress.relative_to(p).as_posix()}"
    ) < out.index(f"framework wrote   {risk.relative_to(p).as_posix()}")
    q, _ = _add_pack_run(tmp_path / "add", monkeypatch)
    assert (
        sc.add_pack(q, "dbt", {**PACK_ANSWERS, **FABRIC_CHANGE}, "HEAD", dry_run=False)
        == 0
    )
    [added] = (q / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    [egress] = (q / "docs/decisions").glob("*-scaffold-warehouse-egress.md")
    [risk] = (q / "docs/decisions").glob("*-scaffold-fabric-ci-risk.md")
    assert [int(f.name[:4]) for f in (added, egress, risk)] == [
        int(added.name[:4]) + i for i in range(3)
    ]
    assert (
        "## Decision for the team" in risk.read_text()
    )  # no other record of add-pack holds the decision
    # sibling: a BigQuery turn-on writes no risk record
    r = _dbt_repo_with_pack(tmp_path / "bigquery", monkeypatch)
    answers = {**BILLED_CHANGE, **BIGQUERY}
    assert sc.add_pack(r, "dbt", answers, "HEAD", dry_run=False, change=True) == 0
    assert list((r / "docs/decisions").glob("*-scaffold-fabric-ci-risk.md")) == []


def test_the_previews_count_the_risk_record(
    tmp_path, offline_preview, copier_spy, monkeypatch, capsys
):
    for name in ("adopt", "change", "add"):
        (tmp_path / name).mkdir()
    repo = _team_repo(tmp_path / "adopt", DBT_FILES)
    answers = {**ADOPT, **FABRIC_BILLED_ANSWERS}
    assert sc.adopt(answers, repo, "HEAD", str(REPO), dry_run=True) == 0
    out = capsys.readouterr().out
    numbers = [
        int(
            re.search(rf"framework create  docs/decisions/(\d{{4}})-{name}\.md", out)[1]
        )
        for name in (
            "adopt-project-scaffold",
            "scaffold-warehouse-egress",
            sc.RISK_RECORD,
        )
    ]
    assert numbers == [numbers[0], numbers[0] + 1, numbers[0] + 2]
    assert copier_spy == []
    # the change mode and add-pack preview the numbers they write
    p = _dbt_repo_with_pack(tmp_path / "change", monkeypatch)
    q, _ = _add_pack_run(tmp_path / "add", monkeypatch)
    for dest, change, data in (
        (p, True, FABRIC_CHANGE),
        (q, False, {**PACK_ANSWERS, **FABRIC_CHANGE}),
    ):
        assert sc.add_pack(dest, "dbt", data, "HEAD", dry_run=True, change=change) == 0
        plan = capsys.readouterr().out
        assert sc.add_pack(dest, "dbt", data, "HEAD", dry_run=False, change=change) == 0
        [risk] = (dest / "docs/decisions").glob("*-scaffold-fabric-ci-risk.md")
        assert f"framework create  {risk.relative_to(dest).as_posix()}" in plan


def test_the_fabric_adoption_line_and_the_open_decision():
    answers = {**BASE_ANSWERS, **FABRIC_RECORD_ANSWERS, "decisions_dir": "adr"}
    lines = sc.dbt_record_lines(answers, {"baselines": {".": 0}})
    assert (
        "- Billed tier: on (Fabric, CI warehouse `acme_ci_wh`, workload identity)."
        in lines
    )
    decisions = sc.open_decisions(answers)
    assert (
        "Whether the team accepts the Fabric CI risk (adr/NNNN-scaffold-fabric-ci-risk.md)."
        " Open: the billed build waits for it."
    ) in decisions
    _no_bigquery_text("\n".join([*lines, *decisions]))
    bigquery = {**BASE_ANSWERS, **BILLED_ANSWERS, "base_branch": "main"}
    assert not any("Fabric" in d for d in sc.open_decisions(bigquery))  # sibling


def test_change_mode_refuses_an_adapter_switch_with_the_tier_on(
    tmp_path, offline_preview, monkeypatch, capsys
):
    assert sc.ADAPTER_SWITCH == (
        "this run changes dbt_adapter while the billed tier is on: run make scaffold-dbt-cleanup for each open"
        " pull request, turn the billed tier off with dbt_billed_tier false, change dbt_adapter, then turn the"
        " tier on in a second run"
    )
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    answers_file = p / ".copier-answers.scaffold.yml"
    recorded = yaml.safe_load(answers_file.read_text())
    answers_file.write_text(yaml.safe_dump({**recorded, **BIGQUERY, **BILLED_CHANGE}))
    subprocess.run([*G, "commit", "-qam", "billed on"], cwd=p, check=True)
    switch = {"dbt_adapter": "fabric"}
    assert sc.add_pack(p, "dbt", switch, "HEAD", dry_run=False, change=True) == 2
    assert sc.ADAPTER_SWITCH in capsys.readouterr().err
    assert _git_out(p, "branch", "--show-current") == "main"
    assert _git_out(p, "status", "--porcelain") == ""
    # siblings: the same adapter, and the switch in the run that turns the tier off, are not this refusal
    for change in (
        {"dbt_adapter": "bigquery"},
        {
            "dbt_billed_tier": False,
            "dbt_adapter": "fabric",
            "dbt_adapter_version": "1.12.0",
        },
    ):
        assert sc.add_pack(p, "dbt", change, "HEAD", dry_run=True, change=True) == 0
        assert sc.ADAPTER_SWITCH not in capsys.readouterr().err, change


@pytest.mark.parametrize(
    "answers",
    [
        BILLED_ANSWERS,
        FABRIC_BILLED_ANSWERS,
        {**BILLED_ANSWERS, "dbt_adapter": "duckdb", "dbt_adapter_version": "1.10.0"},
    ],
)
def test_new_egress_records_carry_the_adapter_line(answers):
    """P5: the warehouse script's guard reads this line (ADAPTER_LINE) to tell the adapter of the newest record."""
    adapter = answers["dbt_adapter"]
    text = sc.warehouse_record({**answers, "base_branch": "main"}, "0007", "2026-11-16")
    lines = text.splitlines()
    status = next(i for i, ln in enumerate(lines) if ln.startswith("**Status:**"))
    assert lines[status + 1] == f"**Adapter:** {adapter}"
    assert text.count("**Adapter:**") == 1
    # R-N: only a DuckDB record holds the DuckDB identity line
    assert ("DuckDB runs on the runner itself" in text) == (adapter == "duckdb")


def test_the_second_fabric_turn_on_supersedes_the_earlier_records(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(sc, "today", lambda: "2026-11-16")
    folder = tmp_path / "docs/decisions"
    folder.mkdir(parents=True)
    (folder / "0002-scaffold-warehouse-egress.md").write_text("# 0002\n")
    (folder / "0004-scaffold-warehouse-egress.md").write_text("# 0004\n")
    (folder / "0005-scaffold-fabric-ci-risk.md").write_text("# 0005\n")
    egress = sc.write_warehouse_record(tmp_path, FABRIC_RECORD_ANSWERS)
    risk = sc.write_risk_record(tmp_path, FABRIC_RECORD_ANSWERS)
    assert (egress, risk) == (
        "docs/decisions/0006-scaffold-warehouse-egress.md",
        "docs/decisions/0007-scaffold-fabric-ci-risk.md",
    )
    assert (
        "**Supersedes:** `0004-scaffold-warehouse-egress.md`"
        in (tmp_path / egress).read_text()
    )
    assert (
        "**Supersedes:** `0005-scaffold-fabric-ci-risk.md`"
        in (tmp_path / risk).read_text()
    )
    first = sc.warehouse_record(FABRIC_RECORD_ANSWERS, "0002", "2026-11-16")
    assert "**Supersedes:** —" in first  # sibling: the first record supersedes none


# --- v0.6.0 group A: adopt fits an existing repository (Hardening 34, 35 and 14) ---

PR_PATH = ".github/PULL_REQUEST_TEMPLATE.md"


@pytest.mark.parametrize(
    ("files", "want"),
    [
        ({"docs/pull_request_template.md": "x\n"}, ["docs/pull_request_template.md"]),
        ({"pull_request_template.md": "x\n"}, ["pull_request_template.md"]),
        ({"PULL_REQUEST_TEMPLATE.md": "x\n"}, ["PULL_REQUEST_TEMPLATE.md"]),
        ({"docs/PULL_REQUEST_TEMPLATE.md": "x\n"}, ["docs/PULL_REQUEST_TEMPLATE.md"]),
        (
            {".github/pull_request_template.md": "x\n"},
            [".github/pull_request_template.md"],
        ),
        ({"docs/Pull_Request_Template.md": "x\n"}, ["docs/Pull_Request_Template.md"]),
        ({"docs/pull_request_template.txt": "x\n"}, ["docs/pull_request_template.txt"]),
        ({"PULL_REQUEST_TEMPLATE": "x\n"}, ["PULL_REQUEST_TEMPLATE"]),
        ({".github/pull_request_template.rst": "x\n"}, []),
        (
            {".github/PULL_REQUEST_TEMPLATE/feature.md": "x\n"},
            [".github/PULL_REQUEST_TEMPLATE/"],
        ),
        ({"docs/pull_request_template/a.md": "x\n"}, ["docs/pull_request_template/"]),
        # the managed path itself: the scaffold adds its block there, as before
        ({PR_PATH: "x\n"}, []),
        ({"docs/other.md": "x\n", "src/pull_request_template.md": "x\n"}, []),
    ],
)
def test_team_pr_templates_finds_each_place_github_reads(tmp_path, files, want):
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    assert sc.team_pr_templates(tmp_path) == want


def test_team_pr_templates_lists_every_team_template(tmp_path):
    for rel in ("docs/pull_request_template.md", "pull_request_template.md"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x\n")
    assert sc.team_pr_templates(tmp_path) == [
        "pull_request_template.md",
        "docs/pull_request_template.md",
    ]
    assert sc.team_pr_templates(tmp_path / "missing") == []


def test_a_render_without_the_pr_template_block_keeps_the_answer(tmp_path):
    """The answer is stored, so a later update renders the same: no block source, so sync adds no template."""
    p = render(tmp_path / "p", sync=True, packs=[], pr_template_block=False)
    assert not (p / PR_PATH).exists()
    assert not (p / "scripts/scaffold/blocks/PULL_REQUEST_TEMPLATE.md.blocks").exists()
    assert (p / "scripts/scaffold/blocks/Makefile.blocks").is_file()  # presence sibling
    recorded = yaml.safe_load((p / ".copier-answers.scaffold.yml").read_text())
    assert recorded["pr_template_block"] is False
    about = (p / "docs/scaffold/about.md").read_text()
    assert f"`{PR_PATH}`" not in about
    default = render(tmp_path / "d", sync=True, packs=[])
    assert (
        "Scaffold checklist" in (default / PR_PATH).read_text()
    )  # sibling: default on
    assert (
        yaml.safe_load((default / ".copier-answers.scaffold.yml").read_text())[
            "pr_template_block"
        ]
        is True
    )


def test_adopt_skips_the_pr_template_block_when_the_team_keeps_its_own(
    tmp_path, offline_preview, copier_data, capsys
):
    repo = _team_repo(
        tmp_path,
        {"README.md": "# team\n", "docs/pull_request_template.md": "## Team\n"},
    )
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    assert copier_data[0]["pr_template_block"] is False
    out = capsys.readouterr().out
    assert f"block  create file    {PR_PATH}" not in out
    assert (
        f"block  skip           {PR_PATH} [scaffold:core]: the team template"
        " `docs/pull_request_template.md` stays the one GitHub shows"
    ) in out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert (
        "- Pull request template: the team keeps its own (`docs/pull_request_template.md`)."
        " GitHub shows one template only, so the scaffold adds no"
        f" `{PR_PATH}` and no `scaffold:core` checklist block."
    ) in record


def test_adopt_keeps_the_pr_template_block_without_a_team_template(
    tmp_path, offline_preview, copier_data, capsys
):
    repo = _team_repo(tmp_path, {"README.md": "# team\n", PR_PATH: "## Team\n"})
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    assert (
        "pr_template_block" not in copier_data[0]
    )  # the default (true) renders the block
    assert f"block  insert         {PR_PATH} [scaffold:core]" in capsys.readouterr().out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "Pull request template" not in record


def test_adopt_takes_an_explicit_pr_template_answer(
    tmp_path, offline_preview, copier_data
):
    repo = _team_repo(
        tmp_path,
        {"README.md": "# team\n", "docs/pull_request_template.md": "## Team\n"},
    )
    assert sc.adopt({**ADOPT, "pr_template_block": True}, repo, "HEAD", str(REPO)) == 0
    assert copier_data[0]["pr_template_block"] is True


def test_detect_prints_the_team_pr_templates(tmp_path, capsys):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/pull_request_template.md").write_text("x\n")
    assert sc.main(["detect", "--dest", str(tmp_path)]) == 0
    assert json.loads(capsys.readouterr().out)["pr_templates"] == [
        "docs/pull_request_template.md"
    ]


@pytest.mark.parametrize("key", ["pr_template_block", "dbt_lint_hook"])
def test_validate_refuses_a_detected_answer_that_is_not_a_bool(key):
    answers = {**OK, "packs": ["dbt"], **DBT_ANSWERS} if key == "dbt_lint_hook" else OK
    assert f"{key} must be true or false" in sc.validate({**answers, key: "no"})
    assert sc.validate({**answers, key: False}) == []  # sibling


SQLFLUFF_PC = (
    "repos:\n  - repo: https://github.com/sqlfluff/sqlfluff\n    rev: 3.4.0\n    hooks:\n"
    "      - id: sqlfluff-fix\n      - id: sqlfluff-lint\n"
)


def test_team_sqlfluff_hooks_reads_the_team_hooks_only(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text(
        SQLFLUFF_PC
        + "  # >>> scaffold:dbt >>>\n  - repo: local\n    hooks:\n      - id: sqlfluff-scaffold\n"
        "  # <<< scaffold:dbt <<<\n"
    )
    assert sc.team_sqlfluff_hooks(tmp_path) == ["sqlfluff-fix", "sqlfluff-lint"]
    (tmp_path / ".pre-commit-config.yaml").write_text(TEAM_PC)
    assert sc.team_sqlfluff_hooks(tmp_path) == []  # sibling: black is no sqlfluff hook


def test_a_dbt_render_without_the_lint_hook_keeps_the_answer(tmp_path):
    p = render(tmp_path / "p", sync=True, **DBT_ANSWERS, dbt_lint_hook=False)
    pc = (p / ".pre-commit-config.yaml").read_text()
    assert "scaffold-dbt-lint" not in pc
    assert "# >>> scaffold:dbt >>>" in pc  # the block stays, with a comment only
    assert "the team's own sqlfluff hook" in pc
    recorded = yaml.safe_load((p / ".copier-answers.scaffold.yml").read_text())
    assert recorded["dbt_lint_hook"] is False
    assert "scaffold-dbt-lint:" in (p / "scaffold.mk").read_text()  # the gate stays
    default = render(tmp_path / "d", sync=True, **DBT_ANSWERS)
    assert "id: scaffold-dbt-lint" in (default / ".pre-commit-config.yaml").read_text()


def test_adopt_skips_the_lint_hook_for_a_sqlfluff_team(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, _ = _adopt_with_dbt(
        tmp_path,
        monkeypatch,
        files={**DBT_FILES, ".pre-commit-config.yaml": SQLFLUFF_PC},
    )
    assert rc == 0
    assert copier_data[0]["dbt_lint_hook"] is False
    assert sc.validate(copier_data[0]) == []
    out = capsys.readouterr().out
    assert (
        "hook   skip           scaffold-dbt-lint [scaffold:dbt]: the team hooks"
        " sqlfluff-fix, sqlfluff-lint run sqlfluff already"
    ) in out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert (
        "- Commit hook `scaffold-dbt-lint`: not added. The team's pre-commit config runs sqlfluff"
        " already (`sqlfluff-fix`, `sqlfluff-lint`), so each commit lints its SQL once."
        " The lint gate `make scaffold-dbt-lint` stays."
    ) in record


def test_adopt_keeps_the_lint_hook_without_a_team_sqlfluff_hook(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, _ = _adopt_with_dbt(tmp_path, monkeypatch)
    assert rc == 0
    assert "dbt_lint_hook" not in copier_data[0]
    assert "scaffold-dbt-lint [scaffold:dbt]" not in capsys.readouterr().out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "Commit hook" not in record


WORKFLOW = "on: push\njobs:\n  ci:\n    runs-on: ubuntu-latest\n    steps:\n{steps}"


def _workflow(*runs: str) -> str:
    steps = "".join(
        "      - run: |\n" + "".join(f"          {ln}\n" for ln in r.splitlines())
        for r in runs
    )
    return WORKFLOW.format(steps=steps or "      - uses: actions/checkout@v4\n")


def test_dbt_ci_workflows_lists_the_team_workflows_that_run_dbt(tmp_path):
    wf = tmp_path / ".github/workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        _workflow("dbt deps\ndbt build --target ci", "uv run dbt --no-use-colors test")
    )
    (wf / "cd.yaml").write_text(_workflow("make deploy"))
    (wf / "ops.yml").write_text(
        _workflow("dbt run-operation stage_external_sources", "dbt docs generate")
    )
    (wf / "notes.yml").write_text(_workflow("echo ok") + "# dbt build runs elsewhere\n")
    (wf / "scaffold-ci.yml").write_text(_workflow("dbt build"))
    (wf / "broken.yml").write_text("jobs: [\n")
    (tmp_path / "Makefile").write_text(
        "deploy: build\n\techo deployed\n\nbuild:\n\tuv run dbt run --target prod\n"
    )
    assert sc.dbt_ci_workflows(tmp_path) == {
        ".github/workflows/cd.yaml": ["make deploy (runs dbt run)"],
        ".github/workflows/ci.yml": ["dbt build", "dbt test"],
    }
    assert sc.dbt_ci_workflows(tmp_path / "missing") == {}


def test_dbt_ci_workflows_follows_a_recursive_make(tmp_path):
    wf = tmp_path / ".github/workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(_workflow("make -j2 ci"))
    (tmp_path / "Makefile").write_text("ci:\n\t$(MAKE) test\n\ntest:\n\tdbt test\n")
    assert sc.dbt_ci_workflows(tmp_path) == {
        ".github/workflows/ci.yml": ["make ci (runs dbt test)"]
    }


def test_adopt_lists_the_team_workflows_that_run_dbt(
    tmp_path, offline_preview, copier_data, monkeypatch, capsys
):
    repo, rc, _ = _adopt_with_dbt(
        tmp_path,
        monkeypatch,
        files={**DBT_FILES, ".github/workflows/ci.yml": _workflow("dbt build")},
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert (
        "ci     keep           .github/workflows/ci.yml (dbt build): scaffold-ci runs no dbt build, run"
        " or test, so this workflow stays the team's build and test of the data"
    ) in out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert (
        "- Team workflows that run dbt: `scaffold-ci` runs no `dbt build`, `run` or `test`. It parses,"
        " lints and runs dbt-bouncer. So these workflows stay the team's build and test of the data."
        "\n  - `.github/workflows/ci.yml`: `dbt build`\n"
    ) in record
    assert "decides whether both" not in record  # nothing in scaffold-ci replaces them


def test_a_core_adopt_names_no_dbt_workflow(
    tmp_path, offline_preview, copier_data, capsys
):
    """Pack leakage: without the dbt pack, the plan and the record do not mention dbt."""
    repo = _team_repo(
        tmp_path,
        {"README.md": "# team\n", ".github/workflows/ci.yml": _workflow("dbt build")},
    )
    assert sc.adopt(ADOPT, repo, "HEAD", str(REPO)) == 0
    assert "ci     keep" not in capsys.readouterr().out
    record = (repo / "docs/decisions/0001-adopt-project-scaffold.md").read_text()
    assert "dbt" not in record


def test_detect_prints_the_sqlfluff_hooks_and_the_dbt_workflows(tmp_path, capsys):
    _dbt_repo(tmp_path, precommit=SQLFLUFF_PC)
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(_workflow("dbt build"))
    assert sc.main(["detect", "--dest", str(tmp_path)]) == 0
    dbt = json.loads(capsys.readouterr().out)["dbt"]
    assert dbt["sqlfluff_hooks"] == ["sqlfluff-fix", "sqlfluff-lint"]
    assert dbt["ci_workflows"] == {".github/workflows/ci.yml": ["dbt build"]}


# --- v0.6.0 group A fix round (review 2026-11-17: I1-I3, Minors) ---


def _ci_dbt(answers: dict) -> dict:
    return {
        "dbt_projects": ["."],
        "sources": {},
        "baselines": {".": 0},
        "sqlfluff_hooks": [],
        "ci_workflows": {".github/workflows/ci.yml": ["dbt build"]},
    }


def test_the_billed_tier_names_the_warehouse_build_as_the_overlap():
    """I1: only the billed tier builds models, so only then does the team decide about two builds."""
    answers = {**ADOPT, **BILLED_ANSWERS}
    lines = sc.dbt_record_lines(answers, _ci_dbt(answers))
    text = "\n".join(lines)
    assert (
        "- Team workflows that run dbt: `scaffold-ci` runs no `dbt build`, `run` or `test`. It parses,"
        " lints and runs dbt-bouncer. `scaffold-dbt-warehouse` also builds and tests the changed models of"
        " each pull request, and each build bills. The team decides whether both builds stay."
    ) in text
    plan = sc.detection_plan(answers, _ci_dbt(answers))
    assert (
        "ci     next to        .github/workflows/ci.yml (dbt build): scaffold-dbt-warehouse also builds"
        " each pull request. The team decides whether both builds stay"
    ) in plan
    free = sc.dbt_record_lines({**ADOPT, **DBT_ANSWERS}, _ci_dbt({}))
    assert "scaffold-dbt-warehouse" not in "\n".join(free)  # sibling: no billed tier


def _team_sqlfluff_and_ci(p: Path) -> None:
    with (p / ".pre-commit-config.yaml").open("a") as f:
        f.write(
            "  - repo: https://github.com/sqlfluff/sqlfluff\n    rev: 3.4.0\n    hooks:\n"
            "      - id: sqlfluff-fix\n"
        )
    (p / ".github/workflows/ci.yml").write_text(_workflow("dbt build"))
    (p / ".scaffold").mkdir(exist_ok=True)
    (p / ".scaffold/guard.baseline").write_text("")
    subprocess.run([*G, "add", "-A"], cwd=p, check=True)
    subprocess.run([*G, "commit", "-qm", "team sqlfluff and ci"], cwd=p, check=True)


def test_add_pack_skips_the_lint_hook_for_a_sqlfluff_team(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """I2: add-pack is the other way to the dbt pack. It runs the sqlfluff and CI detections as adopt does."""
    p, calls = _add_pack_run(tmp_path, monkeypatch)
    _team_sqlfluff_and_ci(p)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 0
    out = capsys.readouterr().out
    assert (
        "hook   skip           scaffold-dbt-lint [scaffold:dbt]: the team hook sqlfluff-fix runs sqlfluff"
        " already"
    ) in out
    assert "ci     keep           .github/workflows/ci.yml (dbt build)" in out
    assert "--data dbt_lint_hook=False" in out
    assert (
        "block  skip" not in out
    )  # the pull request template stays an adopt-only detection
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=False) == 0
    assert "dbt_lint_hook=False" in calls[0]
    [record] = (p / "docs/decisions").glob("*-scaffold-add-pack-dbt.md")
    text = record.read_text()
    assert "- Commit hook `scaffold-dbt-lint`: not added." in text
    assert "  - `.github/workflows/ci.yml`: `dbt build`" in text


def test_add_pack_keeps_the_lint_hook_without_a_team_sqlfluff_hook(
    tmp_path, offline_preview, monkeypatch, capsys
):
    p, _ = _add_pack_run(tmp_path, monkeypatch)
    assert sc.add_pack(p, "dbt", PACK_ANSWERS, "HEAD", dry_run=True) == 0
    out = capsys.readouterr().out
    assert "dbt_lint_hook" not in out and "scaffold-dbt-lint [scaffold:dbt]" not in out


def test_update_answers_switches_the_lint_hook_off(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """I3: a project adopted before v0.6.0 switches with the change mode. copier gets the answer, and the
    sync rewrites the scaffold:dbt block from the new source (no hook)."""
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    af = tmp_path / "change.json"
    af.write_text(json.dumps({"dbt_lint_hook": False}))
    argv = ["update", "--dest", str(p), "--ref", "HEAD", "--answers", str(af)]
    assert sc.main([*argv, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "--data dbt_lint_hook=False" in out
    assert (
        "hook   skip           scaffold-dbt-lint [scaffold:dbt]: dbt_lint_hook is false. The lint gate"
        " make scaffold-dbt-lint stays"
    ) in out
    assert "scaffold-add-pack" not in out  # no one-time pack step


def test_update_answers_accept_dbt_version(
    tmp_path, offline_preview, monkeypatch, capsys
):
    """Hardening 45 (c): the dbt version in dbt.yml moves with the change mode, as the adapter version does. The
    pin check still runs on the new version."""
    p = _dbt_repo_with_pack(tmp_path, monkeypatch)
    pins: list[list[str]] = []

    def pin_run(argv, cwd):
        pins.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(sc, "PIN_RUN", pin_run)
    af = tmp_path / "change.json"
    af.write_text(json.dumps({"dbt_version": "1.12.6"}))
    argv = ["update", "--dest", str(p), "--ref", "HEAD", "--answers", str(af)]
    assert sc.main([*argv, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "--data dbt_version=1.12.6" in out
    assert "scaffold-add-pack" not in out  # no one-time pack step
    assert any("dbt-core==1.12.6" in a for a in pins)


def test_the_detected_answers_are_never_asked():
    """Minor 1: `ask: false` keeps an interactive copier copy quiet and still stores the answer."""
    core = load_yaml_docs(REPO / "copier.yml")[0]["pr_template_block"]
    dbt = load_yaml_docs(REPO / "template/packs/dbt/questions.yml")[0]["dbt_lint_hook"]
    assert core.get("ask") is False and dbt.get("ask") is False
    assert (
        "when" not in core and "'dbt' in packs" in dbt["when"]
    )  # stored: no when false


@pytest.mark.parametrize(
    ("templates", "fragment", "absent"),
    [
        (
            [".github/PULL_REQUEST_TEMPLATE/"],
            (
                "the team keeps its own templates (`.github/PULL_REQUEST_TEMPLATE/`), chosen with the"
                " `template` query parameter"
            ),
            "GitHub shows one template only",
        ),
        (
            ["docs/pull_request_template.md"],
            "GitHub shows one template only",
            "query parameter",
        ),
    ],
)
def test_the_record_words_the_folder_form_apart(templates, fragment, absent):
    """Minor 3: GitHub's docs say a folder template is chosen by query parameter, not that one template wins."""
    [line] = sc.pr_template_record_lines({"pr_template_block": False}, templates)
    assert fragment in line and absent not in line


def test_the_record_names_the_other_templates_when_the_block_stays():
    """Minor 4: a file at the managed path gets the block, and the record names the team's other templates."""
    [line] = sc.pr_template_record_lines({}, ["docs/pull_request_template.md"])
    assert line == (
        "- Pull request template: the scaffold block is in `.github/PULL_REQUEST_TEMPLATE.md`. The team also"
        " keeps `docs/pull_request_template.md`. The team checks which template GitHub shows."
    )
    assert sc.pr_template_record_lines({}, []) == []  # sibling


@pytest.mark.parametrize(
    ("run", "want"),
    [
        ("dbt --log-format json build", ["dbt build"]),
        ("dbt \\\n  --no-use-colors \\\n  test", ["dbt test"]),
        ("dbt ls --resource-type test", []),
        # v0.6.0 group A review: a flag without a value never takes the next word as its value
        ("dbt --quiet ls --resource-type test", []),
        ("dbt -q --no-use-colors ls --select test", []),
        ("dbt -t prod --log-level=warn run", ["dbt run"]),
        ("dbt --target test build", ["dbt build"]),
    ],
)
def test_dbt_ci_workflows_reads_flag_values_and_continuations(tmp_path, run, want):
    """Minor 6: a global flag with its own value, and a backslash line continuation."""
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(_workflow(run))
    got = sc.dbt_ci_workflows(tmp_path)
    assert got == ({".github/workflows/ci.yml": want} if want else {})


def test_dbt_ci_workflows_follows_a_braced_make(tmp_path):
    (tmp_path / ".github/workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(_workflow("make ci"))
    (tmp_path / "Makefile").write_text("ci:\n\t${MAKE} test\n\ntest:\n\tdbt test\n")
    assert sc.dbt_ci_workflows(tmp_path) == {
        ".github/workflows/ci.yml": ["make ci (runs dbt test)"]
    }
