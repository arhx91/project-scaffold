import hashlib
import json
import subprocess

import pytest
from copier import run_copy
from helpers import (
    BASE_ANSWERS,
    REPO,
    load_module,
    ownership,
    remote_src_prefixes,
    render,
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


def _project(
    tmp_path,
    commit: str,
    src: str = "gh:arhx91/project-scaffold",
    legacy: bool = False,
):
    proj = tmp_path / "proj"
    proj.mkdir()
    name = ".copier-answers.yml" if legacy else ".copier-answers.scaffold.yml"
    (proj / name).write_text(
        f"# Changes here will be overwritten by Copier\n_commit: {commit}\n_src_path: {src}\ndecisions_dir: docs/decisions\n"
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
    copier_cmd = f"uvx {sc.COPIER} update --trust --defaults -a .copier-answers.scaffold.yml --vcs-ref v{PLUGIN_V}"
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
    err = capsys.readouterr().err
    assert ".copier-answers.yml" in err and ".copier-answers.scaffold.yml" in err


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
    assert json.loads(capsys.readouterr().out) == {"decisions_dir": "adr"}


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


@pytest.fixture
def copier_spy(monkeypatch):
    real, calls = subprocess.run, []

    def spy(cmd, **kw):
        if any("copier@" in str(c) for c in cmd):
            calls.append([str(c) for c in cmd])
            return subprocess.CompletedProcess(cmd, 0)
        return real(cmd, **kw)

    monkeypatch.setattr(sc.subprocess, "run", spy)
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
        ({"Makefile": "# >>> scaffold:core >>>\n"}, False, "never closed"),
    ],
    ids=[
        "invalid-yaml",
        "flow-repos",
        "no-updates",
        "settings-not-object",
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
    data_file = repo.parent / ".team-answers.json"
    assert copier_spy == [sc.copier_argv(data_file, repo, "HEAD", str(REPO))]
    assert not data_file.exists()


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
    tmp_path, capsys
):
    proj = _project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone"))
    (proj / ".copier-answers.scaffold.yml").write_text(
        f"_commit: {_older(PLUGIN_V)}\n_src_path: {tmp_path / 'clone'}\n"
    )
    (proj / "adr").mkdir()
    (proj / "adr/0001-x.md").write_text("# x\n")
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert "--data decisions_dir=adr" in capsys.readouterr().out
    (proj / ".copier-answers.scaffold.yml").write_text(
        f"_commit: {_older(PLUGIN_V)}\n_src_path: {tmp_path / 'clone'}\ndecisions_dir: adr\n"
    )
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    assert (
        "--data" not in capsys.readouterr().out
    )  # sibling: a recorded answer is never overridden


def test_legacy_dry_run_announces_step_0(tmp_path, capsys):
    proj = _project(
        tmp_path, _older(PLUGIN_V), src=str(tmp_path / "project-scaffold"), legacy=True
    )
    assert sc.main(["update", "--dest", str(proj), "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert (
        "git mv .copier-answers.yml .copier-answers.scaffold.yml" in out
        and "-a .copier-answers.scaffold.yml" in out
    )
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
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))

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


def test_update_removes_stale_migration_state_and_prints_legacy_targets(
    tmp_path, monkeypatch, stub_render, capsys
):
    """Carried from the Task 12 review: an aborted earlier run must not feed after() stale hashes or a stale
    clean-up list, and the clean-up list this run's after() writes is shown to the user."""
    monkeypatch.setattr(sc, "timestamp", lambda: "20260930-1200")
    proj = _committed(_project(tmp_path, _older(PLUGIN_V), src=str(tmp_path / "clone")))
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
    af.write_text("_commit: v0.1.3\ndecisions_dir: docs/decisions\n")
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
