"""dbt_gates.py without network: a fake runner stands in for uvx. The real tools run in tests/e2e/test_dbt_gates.py."""

import subprocess

import pytest
import yaml
from helpers import DBT_ANSWERS, PLATFORM_ANSWERS, REPO, load_module, render

SRC = (
    REPO
    / "template/project/scripts/scaffold/{% if 'dbt' in packs %}dbt_gates.py{% endif %}"
)


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    (tmp_path / "scripts/scaffold").mkdir(parents=True)
    for name in ("inputs.py", "guard.py"):
        src = REPO / "template/project/scripts/scaffold" / name
        (tmp_path / "scripts/scaffold" / name).write_text(src.read_text())
    (tmp_path / "scripts/scaffold/dbt_gates.py").write_text(SRC.read_text())
    return tmp_path


def gates(repo):
    return load_module(repo / "scripts/scaffold/dbt_gates.py", "dbt_gates_under_test")


def project(repo, path, name, upstream=(), packages=False):
    d = repo / path
    (d / "models").mkdir(parents=True, exist_ok=True)
    (d / "dbt_project.yml").write_text(yaml.safe_dump({"name": name, "profile": name}))
    if upstream:
        (d / "dependencies.yml").write_text(
            yaml.safe_dump({"projects": [{"name": u} for u in upstream]})
        )
    if packages:
        (d / "packages.yml").write_text(
            "packages:\n  - package: dbt-labs/dbt_utils\n    version: 1.4.1\n"
        )


class Fake:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail or {}

    def __call__(self, argv, cwd, env):
        self.calls.append((argv, cwd, env))
        code, out = next(
            ((c, o) for key, (c, o) in self.fail.items() if key in argv), (0, "")
        )
        return subprocess.CompletedProcess(argv, code, out, "")


def test_project_order_puts_upstream_first(repo):
    project(repo, "projects/mkt", "mkt", upstream=["core"])
    project(repo, "projects/core", "core")
    assert gates(repo).project_order(repo, ["projects/mkt", "projects/core"]) == [
        "projects/core",
        "projects/mkt",
    ]


def test_project_order_refuses_a_cycle(repo):
    project(repo, "a", "a", upstream=["b"])
    project(repo, "b", "b", upstream=["a"])
    g = gates(repo)  # one load: each load defines its own GateError class
    with pytest.raises(g.GateError, match="dbt projects form a cycle: a -> b -> a"):
        g.project_order(repo, ["a", "b"])


def test_write_profiles_has_one_output_per_profile_name(repo):
    project(repo, "a", "alpha")
    project(repo, "b", "beta")
    g = gates(repo)
    cfg = g.Config(
        projects=["a", "b"],
        engine="v1",
        adapter="bigquery",
        dbt_version="1.12.5",
        adapter_version="1.12.1",
        bouncer_version="4.0.0",
        sql_formatter="sqlfluff",
        sql_formatter_version="4.3.0",
        dbt_loom_version="0.9.6",
        duckdb_version="1.5.6",
        base_branch="main",
    )
    profiles = yaml.safe_load(
        (g.write_profiles(repo, cfg) / "profiles.yml").read_text()
    )
    assert sorted(profiles) == ["alpha", "beta"]
    assert profiles["alpha"]["outputs"]["ci"]["type"] == "bigquery"


def test_typecheck_refuses_a_mesh_project_without_its_resolver(repo):
    project(repo, "mkt", "mkt", upstream=["core_platform"])
    errors = gates(repo).typecheck(repo, _cfg(gates(repo), ["mkt"]), run=Fake())
    assert errors == [
        "mkt: depends on project core_platform but has no dbt_loom.config.yml (the mesh resolver)"
    ]


def test_typecheck_names_the_network_when_deps_fails(repo):
    project(repo, ".", "jaffle", packages=True)
    (repo / "package-lock.yml").write_text("packages: []\nsha1_hash: x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    errors = gates(repo).typecheck(
        repo, _cfg(gates(repo), ["."]), run=Fake(fail={"deps": (2, "boom")})
    )
    assert (
        len(errors) == 1 and "dbt deps failed" in errors[0] and "network" in errors[0]
    )


def test_typecheck_names_each_parsed_project_and_its_tools(repo, capsys):
    """v0.3.1: a green typecheck printed nothing, so a CI log could not show what it parsed."""
    project(repo, "core", "core")
    project(repo, "mkt", "mkt", upstream=["core"])
    (repo / "mkt/dbt_loom.config.yml").write_text("manifests: []\n")
    g = gates(repo)
    assert g.typecheck(repo, _cfg(g, ["mkt", "core"]), run=Fake()) == []
    out = capsys.readouterr().out
    assert (
        "scaffold-dbt-typecheck: core: dbt parse passed (dbt-core 1.12.5, dbt-duckdb 1.11.0)"
        in out
    )
    assert (
        "scaffold-dbt-typecheck: mkt: dbt parse passed (dbt-core 1.12.5, dbt-duckdb 1.11.0, dbt-loom 0.9.6)"
        in out
    )


def test_typecheck_names_dbt_oss_alone(repo, capsys):
    project(repo, ".", "jaffle")
    g = gates(repo)
    cfg = _cfg(g, ["."], engine="v2-oss", dbt_version="2.0.5", adapter_version="")
    assert g.typecheck(repo, cfg, run=Fake()) == []
    assert (
        "scaffold-dbt-typecheck: .: dbt parse passed (dbt-oss 2.0.5)"
        in capsys.readouterr().out
    )


# probe-deps3.log and probe-deps4.log (plan F2, F3), cut to the fields the parser reads
V1_EVENTS = [
    '{"info": {"name": "MainReportVersion", "msg": "Running with dbt=1.12.5"}, "data": {}}',
    (
        '{"info": {"name": "DepsStartPackageInstall", "msg": "Installing dbt-labs/dbt_utils"},'
        ' "data": {"package_name": "dbt-labs/dbt_utils"}}'
    ),
    (
        '{"info": {"name": "DepsInstallInfo", "msg": "Installed from version 1.3.0"},'
        ' "data": {"version_name": "version 1.3.0"}}'
    ),
    (
        '{"info": {"name": "DepsUpdateAvailable", "msg": "Updated version available: 1.4.1"},'
        ' "data": {"version_latest": "1.4.1"}}'
    ),
    (
        '{"info": {"name": "DepsStartPackageInstall", "msg": "Installing dbt-labs/dbt_date"},'
        ' "data": {"package_name": "dbt-labs/dbt_date"}}'
    ),
    (
        '{"info": {"name": "DepsInstallInfo", "msg": "Installed from version 0.10.1"},'
        ' "data": {"version_name": "version 0.10.1"}}'
    ),
    (
        '{"info": {"name": "DepsStartPackageInstall", "msg": "Installing dbt-labs/codegen"},'
        ' "data": {"package_name": "dbt-labs/codegen"}}'
    ),
    (
        '{"info": {"name": "DepsInstallInfo", "msg": "Installed from version 0.12.1"},'
        ' "data": {"version_name": "version 0.12.1"}}'
    ),
    (
        '{"info": {"name": "DepsUpdateAvailable", "msg": "Updated version available: 0.14.1"},'
        ' "data": {"version_latest": "0.14.1"}}'
    ),
    (
        '{"info": {"name": "DepsNotifyUpdatesAvailable", "msg": "Updates available for packages"},'
        ' "data": {"packages": ["dbt-labs/dbt_utils", "dbt-labs/codegen"]}}'
    ),
]
V1_LOG = "\n".join(V1_EVENTS)
V2_EVENTS = [
    (
        '{"info": {"name": "DepsStartPackageInstall", "msg": "Installing dbt-labs/dbt_utils"},'
        ' "data": {"package_name": "dbt-labs/dbt_utils"}}'
    ),
    (
        '{"info": {"name": "DepsInstallInfo", "msg": " Installed dbt-labs/dbt_utils: 1.3.0"},'
        ' "data": {"version_name": "1.3.0"}}'
    ),
    '{"info": {"name": "Generic", "msg": "Updated version available for codegen@0.12.1: 0.14.1"}, "data": {}}',
    '{"info": {"name": "Generic", "msg": "Updated version available for dbt_utils@1.3.0: 1.4.1"}, "data": {}}',
]
V2_LOG = "\n".join(V2_EVENTS)


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        (
            V1_LOG,
            [
                ("dbt-labs/dbt_utils", "1.3.0", "1.4.1"),
                ("dbt-labs/codegen", "0.12.1", "0.14.1"),
            ],
        ),
        (V2_LOG, [("codegen", "0.12.1", "0.14.1"), ("dbt_utils", "1.3.0", "1.4.1")]),
        # presence sibling: no update event, no row
        ("not json\n" + V1_LOG.splitlines()[0], []),
    ],
    ids=["v1", "v2-oss", "no-update"],
)
def test_available_updates_reads_both_engines(repo, log, expected):
    assert gates(repo).available_updates(log) == expected


def test_deps_upgrade_reports_exact_pins_and_capped_ranges(repo, tmp_path, capsys):
    """Review Focus 1: the report lists every release that packages.yml blocks; the lock is dbt's own business."""
    project(repo, ".", "jaffle", packages=True)
    g = gates(repo)
    report = tmp_path / "updates.md"
    run = Fake(fail={"--upgrade": (0, V1_LOG)})
    assert g.deps_upgrade(repo, _cfg(g, ["."]), report, run=run) == []
    [(argv, cwd, _)] = run.calls
    assert (
        argv[-6:-2] == ["--log-format", "json", "deps", "--upgrade"]
        and cwd == repo / "."
    )
    text = report.read_text()
    assert text.startswith(g.REPORT_HEAD)
    assert "| `.` | `dbt-labs/dbt_utils` | 1.3.0 | 1.4.1 |" in text
    assert "| `.` | `dbt-labs/codegen` | 0.12.1 | 0.14.1 |" in text
    assert (
        "scaffold-dbt-deps: .: 2 package(s) have a newer release than packages.yml allows"
        in capsys.readouterr().out
    )


def test_deps_upgrade_writes_an_empty_report_when_nothing_is_blocked(
    repo, tmp_path, capsys
):
    project(repo, "a", "a", packages=True)
    project(repo, "b", "b")  # no packages: skipped, and said so
    g = gates(repo)
    report = tmp_path / "updates.md"
    report.write_text("stale\n")
    assert g.deps_upgrade(repo, _cfg(g, ["a", "b"]), report, run=Fake()) == []
    assert report.read_text() == ""
    out = capsys.readouterr().out
    assert (
        "scaffold-dbt-deps: a: 0 package(s) have a newer release than packages.yml allows"
        in out
    )
    assert "scaffold-dbt-deps: b: no packages declared; skipped" in out


def test_deps_upgrade_names_a_failed_project_with_dbt_messages(repo, tmp_path):
    project(repo, ".", "jaffle", packages=True)
    g = gates(repo)
    log = '{"info": {"name": "Generic", "msg": "Could not reach hub.getdbt.com"}, "data": {}}'
    errors = g.deps_upgrade(
        repo, _cfg(g, ["."]), tmp_path / "u.md", run=Fake(fail={"--upgrade": (2, log)})
    )
    assert errors == [
        ".: dbt deps --upgrade failed (exit 2): Could not reach hub.getdbt.com"
    ]


def test_deps_upgrade_empties_the_report_before_a_broken_configuration_raises(
    repo, tmp_path
):
    """The interface: deps-upgrade always writes --report, also when a GateError stops it (final review Minor 2)."""
    project(repo, "a", "a", packages=True)
    (repo / "a/dbt_project.yml").unlink()  # a listed project without dbt_project.yml
    g = gates(repo)
    report = tmp_path / "updates.md"
    report.write_text("stale\n")
    with pytest.raises(g.GateError):
        g.deps_upgrade(repo, _cfg(g, ["a"]), report, run=Fake())
    assert report.read_text() == ""


def test_main_labels_deps_upgrade_lines_as_the_deps_workflow(repo, monkeypatch, capsys):
    project(repo, ".", "jaffle")
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump(
            {
                "projects": ["."],
                "engine": "v1",
                "adapter": "duckdb",
                "dbt_version": "1.12.5",
                "adapter_version": "1.11.0",
                "bouncer_version": "4.0.0",
                "sql_formatter": "sqlfluff",
                "sql_formatter_version": "4.3.0",
                "dbt_loom_version": "0.9.6",
                "duckdb_version": "1.5.6",
                "base_branch": "main",
            }
        )
    )
    (
        repo / "dbt_project.yml"
    ).unlink()  # a broken configuration: main prints one error line
    monkeypatch.chdir(repo)
    assert gates(repo).main(["deps-upgrade", "--report", str(repo / "u.md")]) == 1
    assert capsys.readouterr().out.startswith("scaffold-dbt-deps: ")


def test_typecheck_fails_on_a_lock_that_deps_rewrote(repo):
    project(repo, ".", "jaffle", packages=True)
    lock = repo / "package-lock.yml"
    lock.write_text("packages: []\nsha1_hash: old\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    def rewriting(argv, cwd, env):
        if "deps" in argv:
            lock.write_text("packages: []\nsha1_hash: new\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    errors = gates(repo).typecheck(repo, _cfg(gates(repo), ["."]), run=rewriting)
    assert errors == [
        ".: dbt deps rewrote package-lock.yml: the lock is stale; run dbt deps and commit the lock"
    ]


def test_ensure_deps_accepts_a_rewrite_only_when_asked(repo):
    """v0.4.1 probe 2: the base worktree of the billed tier accepts the lock that the
    head's engine writes."""
    project(repo, ".", "jaffle", packages=True)
    lock = repo / "package-lock.yml"
    lock.write_text("packages: []\nsha1_hash: old\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    def rewriting(argv, cwd, env):
        if "deps" in argv:
            lock.write_text("packages: []\nsha1_hash: new\n")
        return subprocess.CompletedProcess(argv, 0, "", "")

    g = gates(repo)
    cfg = _cfg(g, ["."])
    profiles = g.write_profiles(repo, cfg)
    assert "the lock is stale" in g.ensure_deps(repo, cfg, ".", profiles, rewriting)[0]
    subprocess.run(["git", "checkout", "--", "package-lock.yml"], cwd=repo, check=True)
    assert g.ensure_deps(repo, cfg, ".", profiles, rewriting, accept_rewrite=True) == []


def test_yaml_names_a_date_that_does_not_exist(repo):
    g = gates(repo)
    f = repo / "packages.yml"
    # PyYAML: a ValueError, not a YAMLError
    f.write_text("packages:\n  - package: x/y\n    version: 2001-02-30\n")
    with pytest.raises(g.GateError, match="not valid YAML"):
        g._yaml(f)


def test_audit_skips_a_project_without_packages(repo, capsys):
    project(repo, ".", "jaffle")
    assert gates(repo).audit(repo, _cfg(gates(repo), ["."]), run=Fake()) == []
    assert "no packages declared" in capsys.readouterr().out


def test_audit_says_it_checked_nothing_without_packages(repo, capsys):
    """Hardening 42 (e): a skip line alone reads as a pass; it says that the lock check proved nothing."""
    project(repo, ".", "jaffle")
    assert gates(repo).audit(repo, _cfg(gates(repo), ["."]), run=Fake()) == []
    (line,) = [
        ln
        for ln in capsys.readouterr().out.splitlines()
        if "no packages declared" in ln
    ]
    assert line.endswith("this gate checked nothing")


def test_every_tool_call_turns_telemetry_off(repo):
    project(repo, ".", "jaffle", packages=True)  # packages: deps runs as well as parse
    (repo / "package-lock.yml").write_text("packages: []\nsha1_hash: x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    fake = Fake()
    gates(repo).typecheck(repo, _cfg(gates(repo), ["."]), run=fake)
    assert [a[a.index("dbt") + 1] for a, _, _ in fake.calls] == ["deps", "parse"]
    assert all(
        env["DBT_SEND_ANONYMOUS_USAGE_STATS"] == "false"
        and env["DBT_USE_COLORS"] == "false"
        for _, _, env in fake.calls
    )


def _cfg(g, projects, **kw):
    base = {
        "projects": projects,
        "engine": "v1",
        "adapter": "duckdb",
        "dbt_version": "1.12.5",
        "adapter_version": "1.11.0",
        "bouncer_version": "4.0.0",
        "sql_formatter": "sqlfluff",
        "sql_formatter_version": "4.3.0",
        "dbt_loom_version": "0.9.6",
        "duckdb_version": "1.5.6",
        "base_branch": "main",
    }
    return g.Config(**{**base, **kw})


def _on_feature(repo):
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=t@t",
            "-c",
            "user.name=t",
            "commit",
            "-qm",
            "base",
            "--allow-empty",
        ],
        cwd=repo,
        check=True,
    )
    subprocess.run(["git", "checkout", "-qb", "feature"], cwd=repo, check=True)


def test_lint_runs_the_formatter_on_changed_sql_only(repo, capsys):
    project(repo, ".", "jaffle")
    (repo / "models/old.sql").write_text("select 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    (repo / "models/new.sql").write_text("select 2\n")
    fake = Fake()
    assert (
        gates(repo).lint(
            repo,
            _cfg(
                gates(repo),
                ["."],
                sql_formatter="sqlfmt",
                sql_formatter_version="0.28.2",
            ),
            run=fake,
        )
        == []
    )
    ((argv, _, _),) = fake.calls
    assert argv[-1] == "models/new.sql" and "sqlfmt" in argv and "--check" in argv
    assert "sqlfmt: 1 changed of 2 files" in capsys.readouterr().out


def test_lint_skips_files_in_sqlfluffignore_and_passes_with_none_changed(repo, capsys):
    project(repo, ".", "jaffle")
    (repo / ".sqlfluffignore").write_text("snapshots/\n")
    (repo / "models/a.sql").write_text("select 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    (repo / "snapshots").mkdir()
    (repo / "snapshots/s.sql").write_text("{% snapshot s %}select 1{% endsnapshot %}\n")
    fake = Fake()
    assert gates(repo).lint(repo, _cfg(gates(repo), ["."]), run=fake) == []
    assert fake.calls == []
    assert "sqlfluff: 0 changed of 1 files" in capsys.readouterr().out


def test_bouncer_baseline_refuses_an_existing_file(repo):
    project(repo, ".", "jaffle")
    (repo / ".dbt-bouncer-baseline.json").write_text('{"version": 1, "failures": []}')
    errors = gates(repo).bouncer_baseline(repo, _cfg(gates(repo), ["."]), run=Fake())
    assert errors == [
        ".: .dbt-bouncer-baseline.json exists; adopt writes it once (delete it to take a new one)"
    ]


def test_test_runs_parse_before_bouncer(repo):
    project(repo, ".", "jaffle")
    (repo / "dbt-bouncer.yml").write_text("manifest_checks: []\n")
    (repo / ".dbt-bouncer-baseline.json").write_text('{"version": 1, "failures": []}')
    fake = Fake()
    gates(repo).test(repo, _cfg(gates(repo), ["."]), run=fake)
    tools = [
        "parse" if "parse" in a else "bouncer" if "dbt-bouncer" in a else "?"
        for a, _, _ in fake.calls
    ]
    assert tools[:2] == ["parse", "bouncer"]


def test_test_prints_no_typecheck_line(repo, capsys):
    """v0.3.1 release check: parse printed the typecheck label for every caller."""
    project(repo, ".", "jaffle")
    (repo / "dbt-bouncer.yml").write_text("manifest_checks: []\n")
    (repo / ".dbt-bouncer-baseline.json").write_text('{"version": 1, "failures": []}')
    gates(repo).test(repo, _cfg(gates(repo), ["."]), run=Fake())
    lines = capsys.readouterr().out.splitlines()
    assert "scaffold-dbt-test: .: dbt-bouncer passed" in lines
    assert not [line for line in lines if line.startswith("scaffold-dbt-typecheck:")]


def test_test_ratchet_names_the_bouncer_remedy(repo):
    """S28/S47: the ratchet on a project's bouncer baseline names the dbt pack's remedy, not the guard's."""
    project(repo, "projects/core", "core")
    (repo / "projects/core/dbt-bouncer.yml").write_text("manifest_checks: []\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    commit = [
        "git",
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-qm",
        "work",
        "--allow-empty",
    ]
    subprocess.run(
        commit, cwd=repo, check=True
    )  # HEAD moves past the base: the ratchet compares
    errors = gates(repo).test(repo, _cfg(gates(repo), ["projects/core"]), run=Fake())
    assert errors == [
        "projects/core: ratchet: no baseline: run make scaffold-dbt-bouncer-baseline"
    ]


def test_lint_fails_when_sqlfluffignore_leaves_no_sql(repo, capsys):
    """K1: the zero-input rule applies after the .sqlfluffignore filter."""
    project(repo, ".", "jaffle")
    (repo / ".sqlfluffignore").write_text("models/\n")
    (repo / "models/a.sql").write_text("select 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    fake = Fake()
    errors = gates(repo).lint(repo, _cfg(gates(repo), ["."]), run=fake)
    assert errors == [".: no SQL files to check (after .sqlfluffignore)"]
    assert fake.calls == []


def test_lint_fails_for_the_project_without_sql(repo):
    """K1: in a two-project repo, the project with no SQL is named; the other passes."""
    project(repo, "core", "core")
    project(repo, "mkt", "mkt")
    (repo / "core/models/a.sql").write_text("select 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    errors = gates(repo).lint(repo, _cfg(gates(repo), ["core", "mkt"]), run=Fake())
    assert errors == ["mkt: no SQL files to check (after .sqlfluffignore)"]


def test_v2_oss_mesh_project_names_the_engine_not_the_resolver(repo):
    """K2: dbt-loom runs on v1 only, so a loom config cannot help on v2-oss."""
    project(repo, "mkt", "mkt", upstream=["core_platform"])
    (repo / "mkt/dbt_loom.config.yml").write_text("manifests: []\n")
    fake = Fake()
    errors = gates(repo).typecheck(
        repo, _cfg(gates(repo), ["mkt"], engine="v2-oss"), run=fake
    )
    assert errors == [
        "mkt: engine v2-oss cannot resolve cross-project refs (dbt-loom runs on v1 only): depends on core_platform"
    ]
    assert fake.calls == []


def _dbt_yml(repo, **kw):
    cfg = {
        "projects": ["."],
        "engine": "v1",
        "adapter": "duckdb",
        "dbt_version": "1.12.5",
        "adapter_version": "1.11.0",
        "bouncer_version": "4.0.0",
        "sql_formatter": "sqlfluff",
        "sql_formatter_version": "4.3.0",
        "dbt_loom_version": "0.9.6",
        "duckdb_version": "1.5.6",
        "base_branch": "main",
        "orchestration": "self-hosted",
        "jobs_as_code_version": "1.21.0",
        "platform_host": "",
        "platform_plan": "",
        "jobs_sync": "manual",
        **kw,
    }
    (repo / "scripts/scaffold/dbt.yml").write_text(yaml.safe_dump(cfg))


@pytest.mark.parametrize(
    ("rel", "text", "expected"),
    [
        (
            "scripts/scaffold/dbt.yml",
            "projects: [\n",
            "scripts/scaffold/dbt.yml: not valid YAML",
        ),
        ("dbt_project.yml", "name: [jaffle\n", "dbt_project.yml: not valid YAML"),
        ("dependencies.yml", "projects: {\n", "dependencies.yml: not valid YAML"),
        ("packages.yml", "packages: [\n", "packages.yml: not valid YAML"),
        (
            "dependencies.yml",
            "projects:\n  - nm: core\n",
            "dependencies.yml: every projects: entry needs a name",
        ),
    ],
)
def test_broken_yaml_is_one_error_line_not_a_traceback(
    repo, monkeypatch, capsys, rel, text, expected
):
    """K3: a broken configuration exits 1 with one prefixed line; no tool runs."""
    project(repo, ".", "jaffle")
    _dbt_yml(repo)
    (repo / rel).write_text(text)
    monkeypatch.chdir(repo)
    assert gates(repo).main(["typecheck"]) == 1
    out = capsys.readouterr().out
    assert f"scaffold-dbt-typecheck: {expected}" in out and "Traceback" not in out


def test_a_missing_uvx_is_an_error_line(repo, monkeypatch, capsys):
    """K3: FileNotFoundError from the default runner becomes exit 127 and the gate's error line."""
    project(repo, ".", "jaffle")
    _dbt_yml(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("PATH", str(repo / "no-such-bin"))
    assert gates(repo).main(["typecheck"]) == 1
    out = capsys.readouterr().out
    assert (
        "scaffold-dbt-typecheck: .: dbt parse failed: cannot run uvx" in out
        and "install uv" in out
    )


def _bouncer_run(repo, code, baselined):
    project(repo, ".", "jaffle")
    (repo / "dbt-bouncer.yml").write_text("manifest_checks: []\n")
    if baselined:
        (repo / ".dbt-bouncer-baseline.json").write_text(
            '{"version": 1, "failures": []}'
        )
    fake = Fake(fail={"dbt-bouncer": (code, "bouncer says no")})
    errors = gates(repo).test(repo, _cfg(gates(repo), ["."]), run=fake)
    (bouncer,) = [a for a, _, _ in fake.calls if "dbt-bouncer" in a]
    return errors, bouncer


def test_test_without_a_baseline_names_the_baseline_remedy(repo, capsys):
    """K4: no baseline file: the failure says so and names the remedy; the tool output is printed."""
    errors, bouncer = _bouncer_run(repo, 1, baselined=False)
    assert errors == [
        ".: dbt-bouncer failed (exit 1); no .dbt-bouncer-baseline.json: run make scaffold-dbt-bouncer-baseline"
    ]
    assert "--baseline" not in bouncer
    assert "bouncer says no" in capsys.readouterr().out


def test_test_with_a_baseline_says_beyond_only_for_check_failures(repo):
    """K4: exit 1 is dbt-bouncer's check-failures exit; a baseline file is passed with --baseline."""
    errors, bouncer = _bouncer_run(repo, 1, baselined=True)
    assert errors == [
        ".: dbt-bouncer found failures beyond .dbt-bouncer-baseline.json (exit 1)"
    ]
    assert bouncer[-2:] == ["--baseline", ".dbt-bouncer-baseline.json"]


def test_test_names_any_other_bouncer_exit_plainly(repo):
    """K4: a config error (exit 2) is not a failure beyond the baseline."""
    errors, _ = _bouncer_run(repo, 2, baselined=True)
    assert errors == [".: dbt-bouncer failed (exit 2)"]


def test_the_deps_stamp_key_carries_the_dbt_version(repo):
    """K5: same inputs as the CI cache key: a dbt upgrade runs deps again."""
    project(repo, ".", "jaffle", packages=True)
    (repo / "package-lock.yml").write_text("packages: []\nsha1_hash: x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    g, fake = gates(repo), Fake()
    for version in ("1.12.5", "1.12.5", "1.12.6"):
        g.typecheck(repo, _cfg(g, ["."], dbt_version=version), run=fake)
    assert sum("deps" in a for a, _, _ in fake.calls) == 2


def test_audit_names_a_stale_lock_in_its_own_sentence(repo):
    """K7/S25: the gate's sentence, then the tool tail."""
    project(repo, ".", "jaffle", packages=True)
    lock = repo / "package-lock.yml"
    lock.write_text("packages: []\nsha1_hash: old\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)

    def relocking(argv, cwd, env):
        if "--lock" in argv:
            lock.write_text("packages: []\nsha1_hash: new\n")
        return subprocess.CompletedProcess(
            argv, 0, "Updating lock file in file path", ""
        )

    (error,) = gates(repo).audit(repo, _cfg(gates(repo), ["."]), run=relocking)
    assert error.startswith(
        ".: dbt deps --lock changed package-lock.yml: the lock is stale"
    )
    assert error.endswith("Updating lock file in file path")


def test_lint_files_runs_sqlfluff_with_jinja_and_the_adapter_dialect(repo):
    """K6/K7: jinja templater always; fabric maps to tsql when the project has no .sqlfluff."""
    project(repo, ".", "jaffle")
    fake = Fake()
    cfg = _cfg(gates(repo), ["."], adapter="fabric")
    assert gates(repo).lint_files(repo, cfg, ["models/a.sql"], run=fake) == []
    ((argv, cwd, _),) = fake.calls
    assert argv[argv.index("--templater") + 1] == "jinja"
    # R3 (A20): a team .sqlfluff on the dbt templater keeps its file; the gate drops the TMP family itself
    assert argv[argv.index("--ignore") + 1] == "templating"
    assert argv[argv.index("--dialect") + 1] == "tsql"
    assert argv[-1] == "models/a.sql" and cwd == repo


def test_lint_files_runs_sqlfmt_as_a_check(repo):
    project(repo, ".", "jaffle")
    fake = Fake(fail={"sqlfmt": (1, "models/a.sql failed formatting check.")})
    cfg = _cfg(
        gates(repo), ["."], sql_formatter="sqlfmt", sql_formatter_version="0.28.2"
    )
    errors = gates(repo).lint_files(repo, cfg, ["models/a.sql"], run=fake)
    ((argv, _, _),) = fake.calls
    assert (
        argv[-3:] == ["--check", "--diff", "models/a.sql"] and "--templater" not in argv
    )
    assert errors == [".: sqlfmt found issues in 1 checked files (exit 1)"]


TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "jinja.py", line 194, in _extract_macros_from_path\n'
    "ValueError: Path does not exist: macros\n"
)


def _sqlfluff_lint(repo, code: int, stdout: str, stderr: str) -> list[str]:
    """lint_files on one model, with a runner that answers (code, stdout, stderr)."""
    project(repo, ".", "jaffle")

    def runner(argv, cwd, env):
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    return gates(repo).lint_files(
        repo, _cfg(gates(repo), ["."]), ["models/a.sql"], run=runner
    )


CRASH = ".: sqlfluff crashed (exit {}); the output above names the cause"


def test_lint_files_reports_a_crash_with_exit_1_as_a_crash(repo, capsys):
    """Hardening 42 (c): sqlfluff 4.3.0 exits 1 on a crash too (probe: load_macros_from_path names a missing
    folder), and Python prints the traceback on stderr. Exit 1 alone is no finding."""
    assert _sqlfluff_lint(repo, 1, "", TRACEBACK) == [CRASH.format(1)]
    assert "Path does not exist: macros" in capsys.readouterr().out


def test_lint_files_reports_a_crash_with_another_exit_as_a_crash(repo):
    """Any exit other than 0 and 1 is no lint finding (as dbt-bouncer, K4)."""
    assert _sqlfluff_lint(repo, 2, "", "Error: no such option") == [CRASH.format(2)]


def test_lint_files_still_reports_findings(repo, capsys):
    findings = (
        "== [models/a.sql] FAIL\nL:   1 | P:   9 | LT01 | Expected only single space.\n"
    )
    assert _sqlfluff_lint(repo, 1, findings, "") == [
        ".: sqlfluff found issues in 1 checked files (exit 1)"
    ]
    assert "LT01" in capsys.readouterr().out


def test_lint_files_gives_each_file_to_its_deepest_project(repo):
    """K7: a nested project's files go to it, with its own .sqlfluffignore relative to its folder."""
    project(repo, ".", "root")
    project(repo, "sub", "sub")
    (repo / "sub/.sqlfluffignore").write_text("models/skip.sql\n")
    fake = Fake()
    files = ["models/a.sql", "sub/models/b.sql", "sub/models/skip.sql"]
    assert (
        gates(repo).lint_files(repo, _cfg(gates(repo), [".", "sub"]), files, run=fake)
        == []
    )
    assert [a[-1] for a, _, _ in fake.calls] == ["models/a.sql", "sub/models/b.sql"]


def test_dbt_argv_v2_oss_uses_dbt_oss_alone(repo):
    g = gates(repo)
    assert g.dbt_argv(
        _cfg(g, ["."], engine="v2-oss", dbt_version="2.0.5"), mesh=True
    ) == [
        "uvx",
        "--python",
        "3.12",
        "--from",
        "dbt-oss==2.0.5",
        "dbt",
    ]


def test_main_exit_codes(repo, monkeypatch, capsys):
    """K7: 0 green, 1 on an error line, 2 on a usage error."""
    project(repo, ".", "jaffle")
    _dbt_yml(repo)
    monkeypatch.chdir(repo)
    g = gates(repo)
    assert g.main(["audit"]) == 0  # no packages: nothing to run
    assert "scaffold-dbt-audit: .: no packages declared" in capsys.readouterr().out
    _dbt_yml(repo, adapter="oracle")
    assert g.main(["audit"]) == 1
    assert capsys.readouterr().out.startswith(
        "scaffold-dbt-audit: adapter 'oracle' has no placeholder profile"
    )
    with pytest.raises(SystemExit) as usage:
        g.main(["no-such-gate"])
    assert usage.value.code == 2


SCAFFOLD = load_module(REPO / "scripts/scaffold.py", "scaffold_for_dbt_gates_parity")


def test_every_dbt_tool_pins_the_python(repo):
    g = gates(repo)
    cfg = _cfg(g, ["."])
    tools = (
        g.dbt_argv(cfg, False),
        g.dbt_argv(cfg, True),
        g.bouncer_argv(cfg),
        g.formatter_tool(cfg),
        g.jobs_as_code_argv("1.21.0"),
    )
    for argv in tools:
        assert argv[:3] == ["uvx", "--python", "3.12"], argv
    assert g.TOOL_PYTHON == SCAFFOLD.DBT_TOOL_PYTHON == "3.12"


def test_dbt_argv_pins_duckdb_on_the_duckdb_adapter(repo):
    """R-AC: the v1 dbt env of a DuckDB project pins DuckDB, so a new DuckDB release cannot change the file format."""
    g = gates(repo)
    pin = SCAFFOLD.PINS["duckdb_pin"]["default"]
    argv = g.dbt_argv(_cfg(g, ["."], duckdb_version=pin), mesh=False)
    assert argv[-3:] == ["--with", f"duckdb=={pin}", "dbt"]
    other = _cfg(g, ["."], adapter="bigquery", adapter_version="1.12.1")
    assert not any(a.startswith("duckdb==") for a in g.dbt_argv(other, mesh=False))


@pytest.mark.parametrize("orchestration", ["self-hosted", "platform"])
@pytest.mark.parametrize("mesh", [False, True])
@pytest.mark.parametrize(
    "change",
    [
        {},
        {"engine": "v2-oss", "dbt_version": "2.0.5", "dbt_adapter_version": ""},
        {"sql_formatter": "sqlfmt", "sql_formatter_version": "0.28.2"},
    ],
)
def test_the_adopt_pin_check_runs_the_tools_the_gates_run(
    repo, change, mesh, orchestration
):
    """R1: scaffold.py resolves the pins with the argv shape of the gates, plus --version (one rule, parity test)."""
    answers = {
        "dbt_projects": ["."],
        "engine": "v1",
        "dbt_adapter": "duckdb",
        "dbt_version": "1.12.5",
        "dbt_adapter_version": "1.11.0",
        "dbt_bouncer_version": "4.0.0",
        "sql_formatter": "sqlfluff",
        "sql_formatter_version": "4.3.0",
        "orchestration": orchestration,
        **change,
    }
    g = gates(repo)
    cfg = _cfg(
        g,
        ["."],
        engine=answers["engine"],
        dbt_version=answers["dbt_version"],
        adapter_version=answers["dbt_adapter_version"],
        sql_formatter=answers["sql_formatter"],
        sql_formatter_version=answers["sql_formatter_version"],
        dbt_loom_version=SCAFFOLD.PINS["dbt_loom_pin"]["default"],
        duckdb_version=SCAFFOLD.PINS["duckdb_pin"]["default"],
    )
    tools = [g.dbt_argv(cfg, mesh=mesh), g.bouncer_argv(cfg), g.formatter_tool(cfg)]
    if orchestration == "platform":  # D6: the adopt check installs dbt-jobs-as-code too
        tools.append(
            g.jobs_as_code_argv(SCAFFOLD.PINS["dbt_jobs_as_code_pin"]["default"])
        )
    assert SCAFFOLD.dbt_pin_argvs(answers, mesh=mesh) == [
        [*t, "--version"] for t in tools
    ]
    assert (
        g.formatter_argv(cfg)[: len(tools[2])] == tools[2]
    )  # the gate runs the same tool


@pytest.mark.parametrize(
    ("files", "proj", "team_config"),
    [
        ({}, ".", None),
        (
            {".sqlfluff": "[sqlfluff]\n"},
            "sub",
            ".sqlfluff",
        ),  # a root config over a subfolder project
        (
            {"sub/pyproject.toml": "[tool.sqlfluff.core]\ndialect = ansi\n"},
            "sub",
            "sub/pyproject.toml",
        ),
        (
            {"setup.cfg": "[metadata]\nname = x\n"},
            ".",
            None,
        ),  # no [sqlfluff section: not a sqlfluff config
        ({"sub/tox.ini": "[sqlfluff]\ndialect = ansi\n"}, "sub", "sub/tox.ini"),
        ({"pep8.ini": "[sqlfluff:rules]\n"}, "sub", "pep8.ini"),
    ],
)
def test_the_dialect_rule_is_the_seed_rule(repo, files, proj, team_config):
    """R5: lint adds --dialect only where adopt seeds a .sqlfluff: no team sqlfluff config in the project folder or
    a parent up to the repo root. One rule in dbt_gates.py and scaffold.py (parity test)."""
    project(repo, proj, "p")
    for rel, text in files.items():
        (repo / rel).write_text(text)
    g = gates(repo)
    assert (
        g.sqlfluff_config(repo, proj)
        == SCAFFOLD.sqlfluff_config(repo, proj)
        == team_config
    )
    fake = Fake()
    g.lint_files(
        repo,
        _cfg(g, [proj]),
        [f"{'' if proj == '.' else proj + '/'}models/a.sql"],
        run=fake,
    )
    ((argv, _, _),) = fake.calls
    assert ("--dialect" in argv) is (team_config is None)


def test_the_sqlfluff_config_files_are_one_rule_with_scaffold(repo):
    def patterns(table):
        return {name: rx.pattern if rx else None for name, rx in table.items()}

    g = gates(repo)
    assert patterns(g.SQLFLUFF_CONFIGS) == patterns(SCAFFOLD.SQLFLUFF_CONFIGS)
    assert set(g.SQLFLUFF_CONFIGS) == {
        ".sqlfluff",
        "setup.cfg",
        "tox.ini",
        "pep8.ini",
        "pyproject.toml",
    }


@pytest.mark.parametrize("branch", ["on", "yes", "1.10"])
def test_dbt_yml_keeps_a_yaml_keyword_base_branch_a_string(tmp_path, branch):
    """R4 (final review M1): YAML 1.1 reads an unquoted on or yes as a boolean; the gates must see the name."""
    out = render(tmp_path / "p", **{**DBT_ANSWERS, "base_branch": branch})
    data = yaml.safe_load((out / "scripts/scaffold/dbt.yml").read_text())
    assert data["base_branch"] == branch


@pytest.mark.parametrize("gate", ["typecheck", "audit"])
@pytest.mark.parametrize(
    ("tracked", "expected"),
    [
        (False, ".: package-lock.yml is not tracked by git: git add and commit it"),
        (True, ".: package-lock.yml has uncommitted changes: commit the lock first"),
    ],
)
def test_a_lock_outside_git_names_its_state(repo, gate, tracked, expected):
    """R9 (final review M6): an untracked lock and an edited lock get the sentence for their own state."""
    project(repo, ".", "jaffle", packages=True)
    lock = repo / "package-lock.yml"
    lock.write_text("packages: []\nsha1_hash: x\n")
    if tracked:
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        lock.write_text("packages: []\nsha1_hash: edited\n")
    fake = Fake()
    assert getattr(gates(repo), gate)(repo, _cfg(gates(repo), ["."]), run=fake) == [
        expected
    ]
    assert fake.calls == []  # no dbt deps on a lock git does not hold


def test_a_failed_deps_keeps_the_same_tail_as_every_other_error(repo):
    """R9: ensure_deps trims the tool output to the last PARSE_TAIL lines, like parse and audit."""
    project(repo, ".", "jaffle", packages=True)
    (repo / "package-lock.yml").write_text("packages: []\nsha1_hash: x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    g = gates(repo)
    out = "\n".join(f"deps line {i}" for i in range(40))
    (error,) = g.typecheck(repo, _cfg(g, ["."]), run=Fake(fail={"deps": (2, out)}))
    tail = "\n".join(f"deps line {i}" for i in range(40 - g.PARSE_TAIL, 40))
    assert error.endswith(f"(hub.getdbt.com): {tail}")
    assert f"deps line {39 - g.PARSE_TAIL}\n" not in error


def test_lint_with_sqlfmt_fails_at_zero_sql_without_the_ignore_note(repo):
    """K1, sqlfmt variant (Task 8 review Part B): sqlfmt reads no .sqlfluffignore, so the message names none."""
    project(repo, ".", "jaffle")
    (repo / "README.md").write_text("no sql here\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    g, fake = gates(repo), Fake()
    cfg = _cfg(g, ["."], sql_formatter="sqlfmt", sql_formatter_version="0.28.2")
    assert g.lint(repo, cfg, run=fake) == [".: no SQL files to check"]
    assert fake.calls == []


def test_a_yaml_file_that_is_not_utf8_is_one_error_line(repo, monkeypatch, capsys):
    """K3 (Task 8 review Part B): a binary or Latin-1 file is a GateError, never a traceback."""
    project(repo, ".", "jaffle")
    _dbt_yml(repo)
    (repo / "dependencies.yml").write_bytes(b"projects:\n  - name: caf\xe9\n")
    monkeypatch.chdir(repo)
    assert gates(repo).main(["typecheck"]) == 1
    out = capsys.readouterr().out
    assert (
        "scaffold-dbt-typecheck: dependencies.yml: not valid UTF-8" in out
        and "Traceback" not in out
    )


def test_jobs_as_code_argv_pins_the_tool_and_the_python(repo):
    assert gates(repo).jobs_as_code_argv("1.21.0") == [
        "uvx",
        "--python",
        "3.12",
        "--from",
        "dbt-jobs-as-code==1.21.0",
        "dbt-jobs-as-code",
    ]


def test_load_jconfig_reads_the_platform_keys_and_names_a_missing_one(repo):
    g = gates(repo)
    keys = {
        "orchestration": "platform",
        "jobs_as_code_version": "1.21.0",
        "platform_host": "ab123.us1.dbt.com",
        "platform_plan": "starter",
        "jobs_sync": "manual",
    }
    (repo / "scripts/scaffold/dbt.yml").write_text(yaml.safe_dump(keys))
    assert g.load_jconfig(repo) == g.JConfig(**keys)
    (repo / "scripts/scaffold/dbt.yml").write_text(
        yaml.safe_dump({k: v for k, v in keys.items() if k != "platform_host"})
    )
    with pytest.raises(
        g.GateError, match="lacks platform_host: run the scaffold update"
    ):
        g.load_jconfig(repo)


# the rendered dbt.yml carries the pin from template/pins.yml, so the expectation reads it there too
JOBS_AS_CODE_PIN = SCAFFOLD.PINS["dbt_jobs_as_code_pin"]["default"]


@pytest.mark.parametrize(
    ("answers", "want"),
    [
        (
            PLATFORM_ANSWERS,
            {
                "orchestration": "platform",
                "jobs_as_code_version": JOBS_AS_CODE_PIN,
                "platform_host": "ab123.us1.dbt.com",
                "platform_plan": "starter",
                "jobs_sync": "workflow",
            },
        ),
        (
            DBT_ANSWERS,  # presence sibling: the keys exist with the platform off
            {
                "orchestration": "self-hosted",
                "jobs_as_code_version": JOBS_AS_CODE_PIN,
                "platform_host": "",
                "platform_plan": "",
                "jobs_sync": "manual",
            },
        ),
    ],
)
def test_the_rendered_dbt_yml_has_the_platform_keys(tmp_path, answers, want):
    p = render(tmp_path / "p", **answers)
    data = yaml.safe_load((p / "scripts/scaffold/dbt.yml").read_text())
    assert {k: data[k] for k in want} == want


def test_a_hidden_platform_host_with_a_quote_renders_valid_yaml(tmp_path):
    """M1: the platform keys render through tojson, so a hidden answer with a " keeps dbt.yml valid YAML."""
    p = render(tmp_path / "p", **{**DBT_ANSWERS, "dbt_platform_host": 'a"b'})
    data = yaml.safe_load((p / "scripts/scaffold/dbt.yml").read_text())
    assert data["orchestration"] == "self-hosted"
    assert data["platform_host"] == 'a"b'


JOB = {
    "account_id": 1,
    "project_id": 2,
    "environment_id": 3,
    "name": "Nightly build",
    "settings": {"threads": 4, "target_name": "prod"},
    "execute_steps": ["dbt build"],
    "generate_docs": False,
    "run_generate_sources": False,
    "triggers": {
        "github_webhook": False,
        "git_provider_webhook": False,
        "schedule": True,
        "on_merge": False,
    },
    "schedule": {"cron": "0 6 * * *"},
}


def jobs_file(repo, proj, name="jobs.yml", jobs=None):
    d = repo / proj / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(
        yaml.safe_dump({"jobs": {"nightly": JOB} if jobs is None else jobs})
    )


def _jcfg(g, **kw):
    base = {
        "orchestration": "platform",
        "jobs_as_code_version": "1.21.0",
        "platform_host": "ab123.us1.dbt.com",
        "platform_plan": "starter",
        "jobs_sync": "manual",
    }
    return g.JConfig(**{**base, **kw})


def test_audit_validates_the_jobs_files_offline(repo, capsys):
    project(repo, ".", "jaffle")
    jobs_file(repo, ".")
    g, fake = gates(repo), Fake()
    assert g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g)) == []
    [(argv, cwd, env)] = [c for c in fake.calls if "validate" in c[0]]
    assert argv == [*g.jobs_as_code_argv("1.21.0"), "validate", "jobs/*.yml"]
    assert cwd == repo and "--online" not in argv and "DBT_API_KEY" not in env
    assert "scaffold-dbt-audit: .: 1 jobs file(s) valid" in capsys.readouterr().out


def test_audit_skips_a_project_without_a_jobs_folder(repo, capsys):
    project(repo, "core", "core")
    project(repo, "mkt", "mkt")
    jobs_file(repo, "mkt")
    g, fake = gates(repo), Fake()
    assert g.audit(repo, _cfg(g, ["core", "mkt"]), fake, jobs=_jcfg(g)) == []
    out = capsys.readouterr().out
    assert "scaffold-dbt-audit: core: no jobs/ folder; jobs validate skipped" in out
    assert [c[1] for c in fake.calls if "validate" in c[0]] == [repo / "mkt"]


def test_audit_fails_a_jobs_folder_without_yml(repo):
    project(repo, ".", "jaffle")
    (repo / "jobs").mkdir()
    g, fake = gates(repo), Fake()
    errors = g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g))
    assert errors == [
        (
            ".: jobs/ has no *.yml file: add the jobs YAML, or remove the folder if the"
            " project uses no dbt platform jobs"
        )
    ]
    assert not [c for c in fake.calls if "validate" in c[0]]


def test_audit_fails_a_yaml_suffix(repo):
    """Review Focus 1: validate reads .yaml, but plan and sync read only *.yml."""
    project(repo, ".", "jaffle")
    jobs_file(repo, ".")
    jobs_file(repo, ".", name="more.yaml")
    g = gates(repo)
    errors = g.audit(repo, _cfg(g, ["."]), Fake(), jobs=_jcfg(g))
    assert errors == [
        ".: jobs/more.yaml: rename to .yml: dbt-jobs-as-code plan and sync read only *.yml"
    ]


def test_audit_fails_jobs_files_that_declare_no_job(repo):
    """D5: the tool exits 0 on `jobs: {}`; the gate does not trust that exit code."""
    project(repo, ".", "jaffle")
    jobs_file(repo, ".", jobs={})
    g, fake = gates(repo), Fake()
    errors = g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g))
    assert errors == [
        ".: jobs/*.yml declares no job: dbt-jobs-as-code passes an empty file, so the gate fails it"
    ]


SECRET_MSG = (
    "set secret values in the dbt platform, not in jobs YAML (the platform masks"
    " them, so every plan shows a change)"
)


def test_audit_fails_a_job_that_sets_a_secret(repo):
    """Probe P3: dbt masks a secret's value, so every plan shows an UPDATE."""
    project(repo, ".", "jaffle")
    env = [{"DBT_ENV_SECRET_KEY": "fake"}, {"DBT_ENV_SECRET_B": "fake"}, "odd"]
    jobs_file(
        repo,
        ".",
        jobs={
            "nightly": {**JOB, "custom_environment_variables": env},
            "plain": JOB,
            "hourly": {
                **JOB,
                "custom_environment_variables": [{"DBT_ENV_SECRET_A": 1}],
            },
            "broken": {**JOB, "custom_environment_variables": "not a list"},
        },
    )
    g, fake = gates(repo), Fake()
    errors = g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g))
    assert errors == [
        ".: jobs/jobs.yml: job hourly sets the secret DBT_ENV_SECRET_A and job nightly"
        " sets the secrets DBT_ENV_SECRET_B, DBT_ENV_SECRET_KEY: " + SECRET_MSG
    ]  # jobs in file order (safe_dump sorts the keys), names sorted
    assert not [c for c in fake.calls if "validate" in c[0]]


def test_audit_passes_a_job_that_sets_a_plain_variable(repo):
    """Absence sibling: a DBT_ variable that is not a secret passes."""
    project(repo, ".", "jaffle")
    env = [{"DBT_TARGET_SCHEMA": "analytics"}]
    jobs_file(repo, ".", jobs={"nightly": {**JOB, "custom_environment_variables": env}})
    g, fake = gates(repo), Fake()
    assert g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g)) == []
    assert len([c for c in fake.calls if "validate" in c[0]]) == 1


def test_audit_reports_a_failed_validate(repo):
    project(repo, ".", "jaffle")
    jobs_file(repo, ".")
    g = gates(repo)
    fake = Fake({"validate": (1, "Traceback\nKeyError: 'name'")})
    [error] = g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g))
    assert error.startswith(".: dbt-jobs-as-code validate failed (exit 1):")
    assert "KeyError: 'name'" in error


def test_audit_runs_no_validate_when_self_hosted(repo):
    project(repo, ".", "jaffle")
    jobs_file(repo, ".")
    g, fake = gates(repo), Fake()
    assert (
        g.audit(repo, _cfg(g, ["."]), fake, jobs=_jcfg(g, orchestration="self-hosted"))
        == []
    )
    assert not [c for c in fake.calls if "validate" in c[0]]  # absence sibling


def test_main_audit_needs_the_platform_keys(repo, monkeypatch, capsys):
    project(repo, ".", "jaffle")
    _dbt_yml(repo)
    data = yaml.safe_load((repo / "scripts/scaffold/dbt.yml").read_text())
    del data["orchestration"]
    (repo / "scripts/scaffold/dbt.yml").write_text(yaml.safe_dump(data))
    monkeypatch.chdir(repo)
    assert gates(repo).main(["audit"]) == 1
    assert "lacks orchestration: run the scaffold update" in capsys.readouterr().out
