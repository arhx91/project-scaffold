"""dbt_gates.py without network: a fake runner stands in for uvx. The real tools run in tests/e2e/test_dbt_gates.py."""

import json
import shlex
import subprocess
import tomllib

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
        "scaffold-dbt-typecheck: core: dbt parse passed"
        " (dbt-core 1.12.5, dbt-duckdb 1.11.0 (versions from dbt.yml))"
    ) in out
    assert (
        "scaffold-dbt-typecheck: mkt: dbt parse passed"
        " (dbt-core 1.12.5, dbt-duckdb 1.11.0, dbt-loom 0.9.6 (versions from dbt.yml))"
    ) in out


def test_typecheck_names_dbt_oss_alone(repo, capsys):
    project(repo, ".", "jaffle")
    g = gates(repo)
    cfg = _cfg(g, ["."], engine="v2-oss", dbt_version="2.0.5", adapter_version="")
    assert g.typecheck(repo, cfg, run=Fake()) == []
    assert (
        "scaffold-dbt-typecheck: .: dbt parse passed (dbt-oss 2.0.5 (versions from dbt.yml))"
        in capsys.readouterr().out
    )


@pytest.mark.parametrize("engine", ["v1", "v2-oss"])
def test_parse_disables_partial_parse_and_errors_on_a_dropped_node(repo, engine):
    """Hardening 41 (c): a test whose ref() names a missing model is disabled with a warning, and parse exits 0.
    Saved partial-parse state hides even that warning, so the gate always parses in full (v0.8.0 probe A)."""
    project(repo, ".", "jaffle")
    g = gates(repo)
    kw = (
        {"engine": engine, "dbt_version": "2.0.5", "adapter_version": ""}
        if engine == "v2-oss"
        else {}
    )
    fake = Fake()
    assert g.typecheck(repo, _cfg(g, ["."], **kw), run=fake) == []
    ((argv, env),) = [(a, e) for a, _, e in fake.calls if "parse" in a]
    i = argv.index("parse")
    assert argv[i - 3 : i] == [
        "--no-partial-parse",
        "--warn-error-options",
        '{"error": ["NodeNotFoundOrDisabled"]}',
    ]
    # v2-oss lets an exported DBT_PARTIAL_PARSE=true beat the flag. The gate's env wins over os.environ in RUN.
    assert env["DBT_PARTIAL_PARSE"] == "false"


@pytest.mark.parametrize(
    ("engine", "version", "off"),
    [
        ("v1", "1.12.5", True),
        ("v1", "1.12.0rc1", True),
        ("v1", "1.13.0", True),
        ("v1", "1.11.2", False),
        ("v1", "1.9.4", False),
        ("v1", "main", False),  # no two numbers: no crash
        ("v2-oss", "2.0.11", False),
    ],
)
def test_parse_turns_the_v2_parser_off_only_where_dbt_knows_it(
    repo, engine, version, off
):
    """Hardening 59 (a): the v2 parser of dbt-core 1.12 reports a missing model as a warning of its own, so a broken
    ref passes. Older dbt-core and dbt-oss print a note about the variable, and strict warnings make it an error."""
    project(repo, ".", "jaffle")
    g = gates(repo)
    adapter = "" if engine == "v2-oss" else "1.11.0"
    cfg = _cfg(g, ["."], engine=engine, dbt_version=version, adapter_version=adapter)
    fake = Fake()
    assert g.typecheck(repo, cfg, run=fake) == []
    ((_, _, env),) = fake.calls
    assert env.get("DBT_ENGINE_USE_V2_PARSER") == ("false" if off else None)
    assert env["DBT_PARTIAL_PARSE"] == "false"


WARN_ERROR_CLASH = "dbt.cli.exceptions.DbtUsageException: warn_error_options: not allowed with argument warn_error"
DROPPED = "Test 'test.p.t' (tests/t.sql) depends on a node named 'nope' in package '' which was not found"


def _event(name: str, msg: str) -> str:
    return json.dumps({"info": {"name": name, "msg": msg}, "data": {}})


@pytest.mark.parametrize(
    ("code", "log", "expected"),
    [
        (0, _event("ParseInfo", "Performance info: x"), []),
        (
            0,
            f"{_event('NodeNotFoundOrDisabled', DROPPED)}\n{_event('NodeNotFoundOrDisabled', 'second')}",
            [f".: dbt parse failed: {DROPPED}\nsecond"],
        ),
        (
            2,
            f"{_event('MainReportVersion', 'Running with dbt')}\n{_event('MainEncounteredError', DROPPED)}",
            [f".: dbt parse failed: Running with dbt\n{DROPPED}"],
        ),
    ],
    ids=["healthy", "warn_error-false", "warn_error-true"],
)
def test_parse_works_next_to_warn_error(repo, code, log, expected):
    """Hardening 59 (c): dbt-core refuses --warn-error-options when the team sets warn_error, true or false. The gate
    parses again without the option. With false, dbt only warns and exits 0, so the gate reads the event."""
    project(repo, ".", "jaffle")
    g = gates(repo)
    fake = Fake(
        fail={
            "--warn-error-options": (2, WARN_ERROR_CLASH),
            "--log-format": (code, log),
        }
    )
    assert g.typecheck(repo, _cfg(g, ["."]), run=fake) == expected
    (first, _, env), (second, _, env_again) = fake.calls
    i = second.index("parse")
    assert second[i - 6 : i] == [
        "--no-partial-parse",
        "--log-format",
        "json",
        "--log-level",
        "info",
        "--no-quiet",
    ]
    assert env_again == env and second[i:] == first[first.index("parse") :]


def test_parse_runs_once_after_another_failure(repo):
    project(repo, ".", "jaffle")
    g = gates(repo)
    fake = Fake(fail={"parse": (2, "Compilation Error in model x")})
    assert g.typecheck(repo, _cfg(g, ["."]), run=fake) == [
        ".: dbt parse failed: Compilation Error in model x"
    ]
    assert len(fake.calls) == 1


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
    verbs = [next(v for v in ("deps", "parse") if v in a) for a, _, _ in fake.calls]
    assert verbs == ["deps", "parse"]  # PARSE_FLAGS sit between dbt and parse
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
    # Hardening 42 (b): no SQL changed, so the one call is the smoke run, and the ignored file is not in it
    ((argv, _, _),) = fake.calls
    assert "--exclude-rules" in argv and argv[-1] == "models/a.sql"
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


# Hardening 42 (b): a change without SQL still runs the formatter once over every input file, as a smoke run.
# v0.8.0 probe C-alt: sqlfluff with zero rules (one rule switched on and off again) parses each file and loads the
# config and the macros, so a crash or unparseable SQL in an unchanged file fails, and style debt does not.
SMOKE_RULES = ["--rules", "LT01", "--exclude-rules", "LT01"]
SQLFMT = {"sql_formatter": "sqlfmt", "sql_formatter_version": "0.32.0"}
UNTOUCHED = (
    ".: sqlfluff cannot parse SQL in files this change did not touch (smoke run, exit 1); the output above names "
    "each file; fix it or list it in .sqlfluffignore"
)
PRS = "== [models/a.sql] FAIL\nL:   5 | P:  14 |  PRS | Found unparsable section: '> > 0'\n"


def _holds(argv: list[str], part: list[str]) -> bool:
    return any(argv[i : i + len(part)] == part for i in range(len(argv)))


def _no_sql_changed(repo, runner, **kw) -> list[str]:
    """lint on a feature branch whose only change is a README: two committed models, none changed."""
    project(repo, ".", "jaffle")
    (repo / "models/a.sql").write_text("select 1\n")
    (repo / "models/b.sql").write_text("select 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    (repo / "README.md").write_text("no sql here\n")
    return gates(repo).lint(repo, _cfg(gates(repo), ["."], **kw), run=runner)


def _answer(code: int, stdout: str, stderr: str = ""):
    calls = []

    def runner(argv, cwd, env):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, code, stdout, stderr)

    runner.calls = calls
    return runner


def test_lint_runs_a_smoke_run_when_no_sql_changed(repo, capsys):
    fake = Fake()
    assert _no_sql_changed(repo, fake) == []
    ((argv, cwd, _),) = fake.calls
    assert _holds(argv, SMOKE_RULES) and cwd == repo
    assert argv[-2:] == ["models/a.sql", "models/b.sql"]
    assert argv[argv.index("--templater") + 1] == "jinja"
    out = capsys.readouterr().out
    assert "sqlfluff: 0 changed of 2 files" in out
    assert "scaffold-dbt-lint: .: no SQL changed; smoke run over 2 files" in out


def test_smoke_parse_error_names_the_untouched_files(repo, capsys):
    assert _no_sql_changed(repo, _answer(1, PRS)) == [UNTOUCHED]
    assert "PRS" in capsys.readouterr().out


def test_smoke_crash_keeps_the_crash_line(repo, capsys):
    assert _no_sql_changed(repo, _answer(1, "", TRACEBACK)) == [CRASH.format(1)]
    assert "Path does not exist: macros" in capsys.readouterr().out


def test_lint_with_changed_sql_runs_no_smoke_run(repo):
    project(repo, ".", "jaffle")
    (repo / "models/old.sql").write_text("select 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _on_feature(repo)
    (repo / "models/new.sql").write_text("select 2\n")
    fake = Fake()
    assert gates(repo).lint(repo, _cfg(gates(repo), ["."]), run=fake) == []
    ((argv, _, _),) = fake.calls
    assert not _holds(argv, SMOKE_RULES) and "--exclude-rules" not in argv
    assert argv[-1] == "models/new.sql"


def _sqlfmt_files(repo, code: int, stdout: str, stderr: str = "") -> list[str]:
    project(repo, ".", "jaffle")
    cfg = _cfg(gates(repo), ["."], **SQLFMT)
    return gates(repo).lint_files(
        repo, cfg, ["models/a.sql"], run=_answer(code, stdout, stderr)
    )


def test_sqlfmt_traceback_is_a_crash_not_findings(repo, capsys):
    """v0.8.0 probe C-fmt: a bad [tool.sqlfmt] in pyproject.toml exits 1 with a traceback (SqlfmtConfigError)."""
    tb = "Traceback (most recent call last):\nsqlfmt.exception.SqlfmtConfigError: Config file contains key nosuch\n"
    assert _sqlfmt_files(repo, 1, "", tb) == [
        ".: sqlfmt crashed (exit 1); the output above names the cause"
    ]
    assert "SqlfmtConfigError" in capsys.readouterr().out


def test_sqlfmt_exit_2_is_a_parse_error(repo, capsys):
    """sqlfmt 0.32.0 --help: exit 2 is a handled exception caused by errors in a user code file."""
    err = "sqlfmt encountered an error: Unterminated multiline token 'jinja_expression_start'\n"
    assert _sqlfmt_files(repo, 2, err) == [
        ".: sqlfmt cannot parse a file (exit 2); the output above names it"
    ]
    assert "Unterminated multiline token" in capsys.readouterr().out


def test_sqlfmt_any_other_exit_is_a_crash(repo):
    """sqlfmt documents exits 0, 1 and 2 only. Any other exit is no finding, as for sqlfluff (K4)."""
    assert _sqlfmt_files(repo, 127, "uvx: command not found") == [
        ".: sqlfmt crashed (exit 127); the output above names the cause"
    ]


def test_sqlfmt_smoke_passes_format_debt(repo, capsys):
    runner = _answer(1, "models/a.sql failed formatting check.\n")
    assert _no_sql_changed(repo, runner, **SQLFMT) == []
    (argv,) = runner.calls
    tail = ["--check", "--quiet", "--no-progressbar", "--no-color"]
    assert argv[-6:] == [*tail, "models/a.sql", "models/b.sql"] and "--diff" not in argv
    out = capsys.readouterr().out
    assert "smoke run over 2 files" in out and "failed formatting check." not in out


def test_sqlfmt_smoke_fails_on_a_parse_error(repo):
    runner = _answer(2, "sqlfmt encountered an error: Unterminated multiline token\n")
    assert _no_sql_changed(repo, runner, **SQLFMT) == [
        ".: sqlfmt cannot parse a file (exit 2); the output above names it"
    ]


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


# Hardening 45 (v0.8.0 probe B): the gates run the dbt that the project's uv.lock holds. P_DBT is the probe's
# single-version lock: dbt-core and dbt-duckdb are direct, the other three transitive.
P_DBT = {
    "dbt-core": "1.11.17",
    "dbt-duckdb": "1.10.1",
    "duckdb": "2.0.1",
    "dbt-common": "1.39.0",
    "dbt-adapters": "1.24.6",
}
NO_SOLUTION = (
    "  × No solution found when resolving tool dependencies:\n"
    "  ╰─▶ Because dbt-loom==0.9.6 depends on dbt-core>=1.6.0 and you require dbt-core==1.5.11, we can conclude"
    " that your requirements are unsatisfiable."
)


def _lock_entry(name: str, version: str, markers: tuple[str, ...] = ()) -> str:
    forked = f"resolution-markers = {json.dumps(list(markers))}\n" if markers else ""
    return (
        f'\n[[package]]\nname = "{name}"\nversion = "{version}"\n'
        f'source = {{ registry = "https://pypi.org/simple" }}\n{forked}'
    )


def _uv_lock(root, versions: dict, forks: dict | None = None):
    """A uv.lock in TOML: one entry per package of `versions`, and per package of `forks` one entry for each
    (version, markers) pair."""
    text = 'version = 1\nrevision = 3\nrequires-python = ">=3.12"\n'
    text += "".join(_lock_entry(n, v) for n, v in versions.items())
    for name, entries in (forks or {}).items():
        text += "".join(_lock_entry(name, v, m) for v, m in entries)
    (root / "uv.lock").write_text(text)


def test_load_config_takes_versions_from_uv_lock(repo):
    _dbt_yml(repo)
    _uv_lock(repo, P_DBT)
    cfg = gates(repo).load_config(repo)
    assert (cfg.dbt_version, cfg.adapter_version, cfg.duckdb_version) == (
        "1.11.17",
        "1.10.1",
        "2.0.1",
    )
    assert cfg.extra_with == ("dbt-common==1.39.0", "dbt-adapters==1.24.6")
    assert cfg.dbt_loom_version == "0.9.6"  # the lock has no dbt-loom: dbt.yml's
    assert cfg.pin_source == "uv.lock"


def test_load_config_takes_dbt_loom_from_uv_lock(repo):
    _dbt_yml(repo)
    _uv_lock(repo, {**P_DBT, "dbt-loom": "0.9.5"})
    assert gates(repo).load_config(repo).dbt_loom_version == "0.9.5"


def test_load_config_falls_back_when_the_lock_lacks_the_adapter(repo):
    _dbt_yml(repo)
    _uv_lock(repo, {"dbt-core": "1.11.17", "duckdb": "2.0.1"})
    cfg = gates(repo).load_config(repo)
    assert (cfg.dbt_version, cfg.adapter_version, cfg.duckdb_version) == (
        "1.12.5",
        "1.11.0",
        "1.5.6",
    )
    assert cfg.extra_with == () and cfg.pin_source == "dbt.yml"


def test_v2_oss_ignores_the_lock(repo):
    _dbt_yml(repo, engine="v2-oss", dbt_version="2.0.5", adapter_version="")
    _uv_lock(repo, {**P_DBT, "dbt-oss": "2.0.4"})
    g = gates(repo)
    cfg = g.load_config(repo)
    assert (cfg.dbt_version, cfg.pin_source, cfg.extra_with) == ("2.0.5", "dbt.yml", ())
    (repo / "uv.lock").write_text("not [toml\n")  # not even read
    assert g.load_config(repo).pin_source == "dbt.yml"


def test_poetry_lock_and_requirements_are_ignored(repo):
    _dbt_yml(repo)
    (repo / "poetry.lock").write_text(
        "".join(_lock_entry(n, v) for n, v in P_DBT.items())
    )
    (repo / "requirements.txt").write_text("dbt-core==1.11.17\ndbt-duckdb==1.10.1\n")
    cfg = gates(repo).load_config(repo)
    assert (cfg.dbt_version, cfg.pin_source) == ("1.12.5", "dbt.yml")


def test_lock_fork_picks_the_312_entry(repo):
    _dbt_yml(repo)
    _uv_lock(
        repo,
        {k: v for k, v in P_DBT.items() if k != "duckdb"},
        forks={
            "duckdb": [
                ("1.4.4", ("python_full_version < '3.13'",)),
                ("2.0.1", ("python_full_version >= '3.13'",)),
            ]
        },
    )
    assert gates(repo).load_config(repo).duckdb_version == "1.4.4"


def test_lock_fork_without_a_312_entry_is_a_gate_error(repo, monkeypatch, capsys):
    _dbt_yml(repo)
    _uv_lock(
        repo,
        {k: v for k, v in P_DBT.items() if k != "dbt-core"},
        forks={
            "dbt-core": [
                (
                    "1.11.17",
                    ("python_full_version >= '3.13' and python_full_version < '3.14'",),
                ),
                ("1.11.16", ("python_full_version >= '3.14'",)),
            ]
        },
    )
    g = gates(repo)
    with pytest.raises(
        g.GateError,
        match=r"uv.lock holds several versions of dbt-core and none \(or more than one\) is for Python 3\.12: the"
        " gates cannot pick one",
    ):
        g.load_config(repo)
    monkeypatch.chdir(repo)
    assert g.main(["lint"]) == 1  # every gate loads the configuration
    assert capsys.readouterr().out.startswith("scaffold-dbt-lint: uv.lock holds")


def test_a_fork_outside_lock_mode_is_not_judged(repo):
    """A Python project whose uv.lock locks no dbt can fork duckdb by Python version. The gates do not read that
    lock, so the fork is no error. In lock mode, the same fork still is."""
    _dbt_yml(repo)
    no_312 = [
        ("1.5.6", ("python_full_version >= '3.13' and python_full_version < '3.14'",)),
        ("2.0.1", ("python_full_version >= '3.14'",)),
    ]
    _uv_lock(repo, {"pandas": "2.3.0"}, forks={"duckdb": no_312})
    g = gates(repo)
    cfg = g.load_config(repo)
    assert (cfg.pin_source, cfg.dbt_version, cfg.duckdb_version) == (
        "dbt.yml",
        "1.12.5",
        "1.5.6",
    )
    locked = {k: v for k, v in P_DBT.items() if k != "duckdb"}
    _uv_lock(repo, locked, forks={"duckdb": no_312})
    with pytest.raises(
        g.GateError, match=r"uv.lock holds several versions of duckdb and none"
    ):
        g.load_config(repo)


def test_a_malformed_uv_lock_names_the_file(repo):
    _dbt_yml(repo)
    (repo / "uv.lock").write_text("[[package]\nname = \n")
    g = gates(repo)
    with pytest.raises(g.GateError, match="uv.lock: not valid TOML"):
        g.load_config(repo)


def test_dbt_argv_adds_the_locked_dbt_common_and_adapters(repo):
    _dbt_yml(repo)
    _uv_lock(repo, P_DBT)
    g = gates(repo)
    argv = g.dbt_argv(g.load_config(repo), mesh=False)
    assert argv[:5] == ["uvx", "--python", "3.12", "--from", "dbt-core==1.11.17"]
    for spec in (
        "dbt-duckdb==1.10.1",
        "dbt-common==1.39.0",
        "dbt-adapters==1.24.6",
        "duckdb==2.0.1",
    ):
        assert argv[argv.index(spec) - 1] == "--with", spec
    assert argv[-1] == "dbt"


def test_deps_key_changes_when_the_locked_adapter_moves(repo):
    """K5: a Dependabot bump of the adapter in uv.lock installs the packages again, once."""
    project(repo, ".", "jaffle", packages=True)
    (repo / "package-lock.yml").write_text("packages: []\nsha1_hash: x\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _dbt_yml(repo)
    g, fake = gates(repo), Fake()
    for adapter in ("1.10.1", "1.10.1", "1.10.2"):
        _uv_lock(repo, {**P_DBT, "dbt-duckdb": adapter})
        g.typecheck(repo, g.load_config(repo), run=fake)
    assert sum("deps" in a for a, _, _ in fake.calls) == 2


def _locked_cfg(repo, packages=False):
    project(repo, ".", "jaffle", packages=packages)
    if packages:
        (repo / "package-lock.yml").write_text("packages: []\nsha1_hash: x\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    _dbt_yml(repo)
    _uv_lock(repo, P_DBT)
    g = gates(repo)
    return g, g.load_config(repo)


def test_parse_names_uv_lock_when_the_versions_do_not_install(repo):
    g, cfg = _locked_cfg(repo)
    (error,) = g.typecheck(repo, cfg, run=Fake(fail={"parse": (1, NO_SOLUTION)}))
    assert error == (
        ".: the dbt versions in uv.lock do not install with the gate's tools: "
        + NO_SOLUTION.strip()
    )
    # with dbt.yml as the source, the same failure keeps the parse line
    (error,) = g.typecheck(
        repo, _cfg(g, ["."]), run=Fake(fail={"parse": (1, NO_SOLUTION)})
    )
    assert error.startswith(".: dbt parse failed: ")


def test_deps_names_uv_lock_when_the_versions_do_not_install(repo):
    """With packages, dbt deps runs first, so the clash shows up there."""
    g, cfg = _locked_cfg(repo, packages=True)
    (error,) = g.typecheck(repo, cfg, run=Fake(fail={"deps": (1, NO_SOLUTION)}))
    assert "the dbt versions in uv.lock do not install" in error
    assert "network" not in error


def test_audit_names_uv_lock_when_the_versions_do_not_install(repo):
    g, cfg = _locked_cfg(repo, packages=True)
    (error,) = g.audit(repo, cfg, run=Fake(fail={"--lock": (1, NO_SOLUTION)}))
    assert error.startswith(".: the dbt versions in uv.lock do not install")
    assert "network" not in error


def test_deps_upgrade_names_uv_lock_when_the_versions_do_not_install(repo, tmp_path):
    g, cfg = _locked_cfg(repo, packages=True)
    (error,) = g.deps_upgrade(
        repo, cfg, tmp_path / "u.md", run=Fake(fail={"--upgrade": (1, NO_SOLUTION)})
    )
    assert error.startswith(".: the dbt versions in uv.lock do not install")


def test_duckdb_version_failure_goes_to_stderr_with_exit_1(repo, monkeypatch, capsys):
    monkeypatch.chdir(repo)  # no dbt.yml
    assert gates(repo).main(["duckdb-version"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""  # make's $(...) gets nothing that reads as a version
    assert "scripts/scaffold/dbt.yml is missing" in captured.err


def _pep723_dependencies(path) -> set[str]:
    text = path.read_text()
    block = text.split("# /// script\n", 1)[1].split("# ///\n", 1)[0]
    meta = tomllib.loads("\n".join(ln.removeprefix("# ") for ln in block.splitlines()))
    return set(meta["dependencies"])


def test_scripts_that_import_dbt_gates_declare_its_dependencies():
    """uv run --script installs only the running script's dependencies, and a script that imports dbt_gates runs
    its imports too."""
    own = _pep723_dependencies(SRC)
    assert "packaging>=24" in own
    folder = REPO / "template/project/scripts/scaffold"
    importers = [
        f
        for f in folder.iterdir()
        if f.is_file() and 'importlib.import_module("dbt_gates")' in f.read_text()
    ]
    assert len(importers) == 2  # dbt_warehouse.py and dbt_jobs.py
    for f in importers:
        assert own <= _pep723_dependencies(f), f.name


def test_tools_line_names_the_version_source(repo, capsys):
    g, cfg = _locked_cfg(repo)
    assert g.typecheck(repo, cfg, run=Fake()) == []
    assert (
        "scaffold-dbt-typecheck: .: dbt parse passed"
        " (dbt-core 1.11.17, dbt-duckdb 1.10.1 (versions from uv.lock))"
    ) in capsys.readouterr().out


def test_lock_reader_agrees_with_scaffold_detect(repo):
    """One lock rule with scaffold.py _locked, which detect reads at adopt (parity test, as SQLFLUFF_CONFIGS)."""
    _uv_lock(repo, P_DBT)
    found = gates(repo).lock_versions(repo, list(P_DBT))
    assert found == P_DBT
    for name, version in found.items():
        assert SCAFFOLD._locked(repo, name) == [("uv.lock", version)], name


# --- mutate-run: the dbt runner of make scaffold-mutate (mutation helper Task 7) ---
# The canned events and run results keep the shape of the Task 1 probe (dbt-core 1.12.7 and dbt-oss 2.0.11): the
# status comes from the LogTestResult (Q007) events of the JSON log, the message from target/run_results.json.

PAID = "unit_test.probe.order_status.order_status_paid"
OPEN = "unit_test.probe.order_status.order_status_open"
NOT_NULL = "test.probe.not_null_order_status_order_id.d9c262d8f1"
ROWS = "test.probe.rows_exist_order_status.0a1b2c3d4e"
SKIP = "test.probe.unique_order_status_order_id.5f6a7b8c9d"
V1_DIFF = "\n\nactual differs from expected:\n\n@@,order_id,status\r\n→ ,1       ,paid→open\r\n\n"
V1_BAD_SQL = (
    "Runtime Error in unit_test order_status_open (models/schema.yml)\n  An error occurred during execution of unit"
    " test 'order_status_open'.\n   Runtime Error\n    Parser Error: syntax error at or near \")\""
)
V1_NO_PARENT = (
    "Compilation Error in model stg_orders (models/schema.yml)\n  Not able to get columns for unit test"
    ' \'stg_orders\' from relation "probe"."main"."stg_orders" because the relation doesn\'t exist'
)
V2_NO_PARENT = (
    "Remote database error while fetching schema for unit test upstream relation from `given`"
    ' \'"probe"."main"."stg_orders"\''
)
V2_FAILED = "test failed (dbt-oss records no row diff; see logs/dbt.log)"


def _q007(uid: str, status: str) -> str:
    return json.dumps(
        {
            "info": {
                "name": "LogTestResult",
                "code": "Q007",
                "level": "info",
                "msg": f"{status} {uid}",
            },
            "data": {"node_info": {"unique_id": uid}, "status": status},
        }
    )


class DbtTest:
    """A fake dbt run: `dbt test` prints canned Q007 events (with uv's own lines around them) and writes a canned
    target/run_results.json. `results` maps unique_id to (event status, run results status, message);
    event status None means no event for that node."""

    def __init__(self, results, code=1, extra=""):
        self.results, self.code, self.extra, self.calls = results, code, extra, []

    def __call__(self, argv, cwd, env):
        self.calls.append((argv, cwd, env))
        rows = [
            {"unique_id": u, "status": s, "message": m}
            for u, (_, s, m) in self.results.items()
        ]
        (cwd / "target").mkdir(parents=True, exist_ok=True)
        (cwd / "target/run_results.json").write_text(
            json.dumps({"metadata": {"dbt_schema_version": "x"}, "results": rows})
        )
        events = [_q007(u, e) for u, (e, _, _) in self.results.items() if e]
        out = "\n".join(["Installed 40 packages in 50ms", *events, self.extra])
        return subprocess.CompletedProcess(argv, self.code, out, "")


def _probe(repo, path=".", **kw):
    project(repo, path, "probe", **kw)
    return gates(repo)


def test_mutate_run_prints_one_line_per_result(repo, capsys):
    g = _probe(repo)
    fake = DbtTest(
        {
            PAID: ("pass", "pass", None),
            OPEN: ("fail", "fail", V1_DIFF),
            NOT_NULL: ("error", "error", V1_BAD_SQL),
            ROWS: ("warn", "warn", "Got 0 results, configured to warn if = 0"),
            # the probe saw skipped only in dbt build; the event pins that a skipped status prints no line
            SKIP: ("skipped", "skipped", None),
        }
    )
    names = [
        "order_status_paid",
        "order_status_open",
        "not_null_order_status_order_id",
        "rows_exist_order_status",
        "unique_order_status_order_id",
        "no_such_test",
    ]
    cfg = _cfg(g, ["."])
    assert (
        g.mutate_run(repo, cfg, "models/order_status.sql", names, False, None, run=fake)
        == []
    )
    assert capsys.readouterr().out.splitlines() == [
        "PASSED order_status_paid",
        "FAILED order_status_open - actual differs from expected: @@,order_id,status → ,1 ,paid→open",
        (
            "ERROR not_null_order_status_order_id - Runtime Error in unit_test order_status_open (models/schema.yml)"
            " An error occurred during execution of unit test 'order_status_open'. Runtime Error"
            ' Parser Error: syntax error at or near ")"'
        ),
        "FAILED rows_exist_order_status - warn: Got 0 results, configured to warn if = 0",
    ]
    ((argv, cwd, env),) = fake.calls
    assert argv == [
        *g.dbt_argv(cfg, False),
        "--log-format",
        "json",
        "test",
        "--select",
        *names,
    ]
    assert cwd == repo
    # dbt's partial parse stays on, and dbt finds the team's own profile
    assert "DBT_PARTIAL_PARSE" not in env and "--profiles-dir" not in argv
    assert env["DBT_SEND_ANONYMOUS_USAGE_STATS"] == "false"


def test_mutate_run_reads_a_v2_oss_failure_from_the_log(repo, capsys):
    """dbt-oss writes a failing unit test as status error, message Error, in run_results.json: the event says fail."""
    g = _probe(repo)
    fake = DbtTest({PAID: ("fail", "error", "Error"), OPEN: ("pass", "pass", "Pass")})
    cfg = _cfg(g, ["."], engine="v2-oss", dbt_version="2.0.11", adapter_version="")
    ids = ["order_status_paid", "order_status_open"]
    assert (
        g.mutate_run(repo, cfg, "models/order_status.sql", ids, False, None, run=fake)
        == []
    )
    assert capsys.readouterr().out.splitlines() == [
        f"FAILED order_status_paid - {V2_FAILED}",
        "PASSED order_status_open",
    ]


def test_mutate_run_full_selects_the_unit_tests_and_prints_their_names(repo, capsys):
    g = _probe(repo)
    fake = DbtTest({PAID: ("fail", "fail", V1_DIFF), OPEN: ("pass", "pass", None)})
    cfg = _cfg(g, ["."])
    assert (
        g.mutate_run(repo, cfg, "models/order_status.sql", [], True, None, run=fake)
        == []
    )
    out = capsys.readouterr().out.splitlines()
    assert [ln.split(" - ")[0] for ln in out] == [
        "FAILED order_status_paid",
        "PASSED order_status_open",
    ]
    ((argv, _, _),) = fake.calls
    assert argv[-2:] == ["--select", "test_type:unit"]


def test_mutate_run_reads_no_stale_run_results(repo, capsys):
    """A run_results.json of an earlier run is not this run's: its message would explain another failure."""
    g = _probe(repo)
    (repo / "target").mkdir()
    old = {"results": [{"unique_id": PAID, "status": "fail", "message": "an old diff"}]}
    (repo / "target/run_results.json").write_text(json.dumps(old))

    def no_results(argv, cwd, env):
        return subprocess.CompletedProcess(argv, 1, _q007(PAID, "error"), "")

    cfg = _cfg(g, ["."])
    ids = ["order_status_paid"]
    assert (
        g.mutate_run(
            repo, cfg, "models/order_status.sql", ids, False, None, run=no_results
        )
        == []
    )
    assert capsys.readouterr().out.splitlines() == ["ERROR order_status_paid"]


@pytest.mark.parametrize(
    ("engine", "message"), [("v1", V1_NO_PARENT), ("v2-oss", V2_NO_PARENT)]
)
@pytest.mark.parametrize("target", [None, "dev"])
def test_mutate_run_prints_the_parents_hint_after_a_missing_parent(
    repo, capsys, engine, message, target
):
    g = _probe(repo, "dbt")
    kw = (
        {"engine": engine, "dbt_version": "2.0.11", "adapter_version": ""}
        if engine == "v2-oss"
        else {}
    )
    cfg = _cfg(g, ["dbt"], **kw)
    # 20 results after the errors: the core shows the last 15 output lines, and the hint must be among them
    more = {
        f"test.probe.extra_{i}.0a1b2c3d4e": ("pass", "pass", None) for i in range(20)
    }
    fake = DbtTest(
        {
            OPEN: ("error", "error", message),
            PAID: ("error", "error", message),
            NOT_NULL: ("error", "error", message),  # a data test needs no hint
            **more,
        }
    )
    extra = [f"extra_{i}" for i in range(20)]
    ids = [
        "order_status_open",
        "order_status_paid",
        "not_null_order_status_order_id",
        *extra,
    ]
    assert (
        g.mutate_run(
            repo, cfg, "dbt/models/order_status.sql", ids, False, target, run=fake
        )
        == []
    )
    out = capsys.readouterr().out.splitlines()
    dbt = shlex.join(g.dbt_argv(cfg, False))
    # the target right after the verb: a command cut before its end still builds in the target
    flag = f" --target {target}" if target else ""
    hint = (
        "hint: if the parents of order_status are missing in the target, build them empty: cd dbt && "
        f'{dbt} build{flag} --select "+order_status" --exclude order_status --empty --resource-type seed'
        " --resource-type model"
    )
    # one hint per model, after every result line, and no line the result regex reads
    assert [ln.split(" - ")[0] for ln in out] == [
        "ERROR order_status_open",
        "ERROR order_status_paid",
        "ERROR not_null_order_status_order_id",
        *[f"PASSED {e}" for e in extra],
        hint,
    ]
    assert fake.calls[0][1] == repo / "dbt"


def test_mutate_run_prints_no_hint_after_another_error(repo, capsys):
    g = _probe(repo)
    fake = DbtTest({OPEN: ("error", "error", V1_BAD_SQL)})
    cfg = _cfg(g, ["."])
    assert (
        g.mutate_run(
            repo,
            cfg,
            "models/order_status.sql",
            ["order_status_open"],
            False,
            None,
            run=fake,
        )
        == []
    )
    assert not any(
        ln.startswith("hint:") for ln in capsys.readouterr().out.splitlines()
    )


def test_mutate_run_hint_for_a_v1_mesh_project_names_the_resolver(repo, capsys):
    project(repo, "mkt", "mkt", upstream=["core_platform"])
    (repo / "mkt/dbt_loom.config.yml").write_text("manifests: []\n")
    g = gates(repo)
    cfg = _cfg(g, ["mkt"])
    fake = DbtTest({OPEN: ("error", "error", V1_NO_PARENT)})
    ids = ["order_status_open"]
    assert g.mutate_run(repo, cfg, "mkt/models/m.sql", ids, False, None, run=fake) == []
    hint = capsys.readouterr().out.splitlines()[-1]
    loom = shlex.quote(str((repo / "mkt/dbt_loom.config.yml").resolve()))
    dbt = shlex.join(g.dbt_argv(cfg, True))
    assert "dbt-loom==0.9.6" in dbt
    assert hint.startswith(
        "hint: if the parents of order_status are missing in the target, build them empty:"
        f" cd mkt && DBT_LOOM_CONFIG={loom} {dbt} build --select"
    ), hint


@pytest.mark.parametrize("where", ["env", "dbt_project"])
def test_mutate_run_deletes_and_reads_run_results_in_the_target_path(
    repo, monkeypatch, capsys, where
):
    """dbt writes run_results.json to DBT_TARGET_PATH, else to target-path of dbt_project.yml."""
    g = _probe(repo)
    monkeypatch.delenv("DBT_TARGET_PATH", raising=False)
    if where == "env":
        monkeypatch.setenv("DBT_TARGET_PATH", "out_env")
        folder = repo / "out_env"
    else:
        (repo / "dbt_project.yml").write_text(
            yaml.safe_dump(
                {"name": "probe", "profile": "probe", "target-path": "out_yml"}
            )
        )
        folder = repo / "out_yml"
    folder.mkdir()
    stale = {
        "results": [{"unique_id": PAID, "status": "fail", "message": "an old diff"}]
    }
    (folder / "run_results.json").write_text(json.dumps(stale))
    seen = []

    def run(argv, cwd, env):
        seen.append((folder / "run_results.json").exists())  # deleted before dbt runs
        fresh = {
            "results": [{"unique_id": PAID, "status": "fail", "message": "this run"}]
        }
        (folder / "run_results.json").write_text(json.dumps(fresh))
        return subprocess.CompletedProcess(argv, 1, _q007(PAID, "fail"), "")

    cfg = _cfg(g, ["."])
    ids = ["order_status_paid"]
    assert (
        g.mutate_run(repo, cfg, "models/order_status.sql", ids, False, None, run=run)
        == []
    )
    assert seen == [False]
    assert capsys.readouterr().out.splitlines() == [
        "FAILED order_status_paid - this run"
    ]


def test_a_uv_lock_hint_reaches_the_core_whole(repo, capsys):
    """Hardening 45: a uv.lock that pins dbt adds --with extras, so the hint passes the core's 300-character cut.
    The core's _tail keeps a hint line whole and shows it even after 20 more lines."""
    g, cfg = _locked_cfg(repo)
    assert cfg.extra_with  # presence: the lock adds --with extras
    fake = DbtTest({OPEN: ("error", "error", V1_NO_PARENT)})
    ids = ["order_status_open"]
    assert (
        g.mutate_run(repo, cfg, "models/order_status.sql", ids, False, "ci", run=fake)
        == []
    )
    out = capsys.readouterr().out
    (hint,) = [ln for ln in out.splitlines() if ln.startswith("hint:")]
    assert len(hint) > 300 and hint.endswith("--resource-type model"), hint
    mutate = load_module(
        REPO / "template/project/scripts/scaffold/mutate.py", "mutate_for_dbt_hint"
    )
    filler = "\n".join(f"uv: line {i}" for i in range(20))
    assert f"  {hint}" in mutate._tail(f"{out}{filler}\n")


def test_mutate_run_passes_the_target_only_when_set(repo):
    g = _probe(repo)
    cfg = _cfg(g, ["."])
    for target, tail in (
        (None, ["--select", "t"]),
        ("prod_like", ["--select", "t", "--target", "prod_like"]),
    ):
        fake = DbtTest({})
        g.mutate_run(repo, cfg, "models/m.sql", ["t"], False, target, run=fake)
        ((argv, _, _),) = fake.calls
        assert argv[-len(tail) :] == tail and argv.count("--target") == (
            1 if target else 0
        ), argv


def test_mutate_run_outside_any_project_is_an_error(repo):
    g = _probe(repo, "dbt")
    fake = DbtTest({})
    errors = g.mutate_run(
        repo, _cfg(g, ["dbt"]), "src/calc.sql", ["t"], False, None, run=fake
    )
    refusal = (
        "src/calc.sql is in no dbt project of scripts/scaffold/dbt.yml; name a file inside a dbt project, or add a"
        " runner line for these ids to docs/scaffold/mutate-runner.lines"
    )
    assert errors == [refusal]
    assert fake.calls == []


def test_mutate_run_names_a_dbt_run_that_ran_no_test(repo, capsys):
    """dbt stops before any test (a compile error of the project): the error carries dbt's last lines."""
    g = _probe(repo)
    fake = DbtTest({}, code=2, extra="Compilation Error in model order_status")
    errors = g.mutate_run(
        repo, _cfg(g, ["."]), "models/order_status.sql", ["t"], False, None, run=fake
    )
    assert len(errors) == 1 and errors[0].startswith(
        ".: dbt test ran no test (exit 2): "
    ), errors
    assert "Compilation Error in model order_status" in errors[0]
    assert capsys.readouterr().out == ""  # no hint: the profile is not the cause


@pytest.mark.parametrize(
    "message",
    [
        "Error: Invalid value for '--profiles-dir': Path '/home/x/.dbt' does not exist.",
        "Runtime Error\n  Could not find profile named 'shop'",
        '[error] [InvalidConfig (dbt1005)]: no profiles.yml found (searched: ["/x/profiles.yml"])',
        "[error] [InvalidConfig (dbt1005)]: No profiles.yml found at `/nope/profiles.yml`.",
        "[error] [IoError (dbt1001)]: Profile 'shop' not found in profiles.yml",
    ],
)
def test_mutate_run_hints_at_a_missing_profile(repo, capsys, message):
    """Hardening 61 (b): without the hint, the last line sends the reader to the ids in tests:, the wrong cause."""
    g = _probe(repo)
    fake = DbtTest({}, code=2, extra=_event("MainEncounteredError", message))
    errors = g.mutate_run(
        repo, _cfg(g, ["."]), "models/order_status.sql", ["t"], False, None, run=fake
    )
    assert len(errors) == 1 and "dbt test ran no test" in errors[0]
    hint = (
        "hint: dbt found no profile. Set DBT_PROFILES_DIR and DBT_ENGINE_PROFILES_DIR to the folder that holds"
        " your profiles.yml (docs/scaffold/testing.md, the dbt section)"
    )
    assert capsys.readouterr().out.splitlines() == [hint]


def test_mutate_run_with_every_name_unknown_prints_nothing(repo, capsys):
    g = _probe(repo)
    fake = DbtTest({}, code=0)
    assert (
        g.mutate_run(
            repo,
            _cfg(g, ["."]),
            "models/m.sql",
            ["no_such_test"],
            False,
            None,
            run=fake,
        )
        == []
    )
    assert capsys.readouterr().out == ""


def test_mutate_run_on_v2_oss_refuses_a_mesh_project(repo):
    project(repo, "mkt", "mkt", upstream=["core_platform"])
    (repo / "mkt/dbt_loom.config.yml").write_text("manifests: []\n")
    g = gates(repo)
    fake = DbtTest({})
    errors = g.mutate_run(
        repo,
        _cfg(g, ["mkt"], engine="v2-oss"),
        "mkt/models/m.sql",
        ["t"],
        False,
        None,
        run=fake,
    )
    # the message of parse(), unchanged
    assert errors == [
        "mkt: engine v2-oss cannot resolve cross-project refs (dbt-loom runs on v1 only): depends on core_platform"
    ]
    assert fake.calls == []


def test_mutate_run_on_a_v1_mesh_project_runs_dbt_loom(repo, capsys):
    project(repo, "mkt", "mkt", upstream=["core_platform"])
    (repo / "mkt/dbt_loom.config.yml").write_text("manifests: []\n")
    g = gates(repo)
    fake = DbtTest({PAID: ("pass", "pass", None)})
    cfg = _cfg(g, ["mkt"])
    ids = ["order_status_paid"]
    assert g.mutate_run(repo, cfg, "mkt/models/m.sql", ids, False, None, run=fake) == []
    ((argv, _, env),) = fake.calls
    assert argv[: len(g.dbt_argv(cfg, True))] == g.dbt_argv(cfg, True)
    assert env["DBT_LOOM_CONFIG"] == str((repo / "mkt/dbt_loom.config.yml").resolve())


def test_parse_messages_are_unchanged_after_the_mesh_env_extract(repo):
    """mesh_env holds the mesh part of parse(); parse adds PARSE_ENV itself, and its messages stay as they were."""
    project(repo, "core", "core")
    project(repo, "mkt", "mkt", upstream=["core_platform"])
    project(repo, "two", "two", upstream=["a", "b"])
    g = gates(repo)
    v1 = _cfg(g, ["core", "mkt", "two"])
    assert g.mesh_env(repo, v1, "core") == (g.ENV, [])
    assert g.mesh_env(repo, v1, "mkt") == (
        {},
        [
            "mkt: depends on project core_platform but has no dbt_loom.config.yml (the mesh resolver)"
        ],
    )
    assert g.mesh_env(repo, v1, "two")[1] == [
        "two: depends on projects a, b but has no dbt_loom.config.yml (the mesh resolver)"
    ]
    (repo / "mkt/dbt_loom.config.yml").write_text("manifests: []\n")
    env, errors = g.mesh_env(repo, v1, "mkt")
    assert errors == [] and "DBT_PARTIAL_PARSE" not in env
    assert env == {
        **g.ENV,
        "DBT_LOOM_CONFIG": str((repo / "mkt/dbt_loom.config.yml").resolve()),
    }
    fake = Fake()
    assert g.typecheck(repo, _cfg(g, ["core", "mkt"]), run=fake) == []
    ((argv, env),) = [
        (a, e) for a, c, e in fake.calls if "parse" in a and c == repo / "mkt"
    ]
    assert env["DBT_PARTIAL_PARSE"] == "false" and env["DBT_LOOM_CONFIG"].endswith(
        "mkt/dbt_loom.config.yml"
    )
    assert "dbt-loom==0.9.6" in argv


def test_main_mutate_run_takes_the_target_from_the_environment(
    repo, monkeypatch, capsys
):
    project(repo, ".", "jaffle")
    _dbt_yml(repo)
    monkeypatch.chdir(repo)
    g = gates(repo)
    seen = []

    def spy(root, cfg, file, ids, full, target, run=None):
        seen.append((file, ids, full, target))
        return ["boom"] if ids == ["fail"] else []

    monkeypatch.setattr(g, "mutate_run", spy)
    monkeypatch.setenv("SCAFFOLD_MUTATE_DBT_TARGET", "")
    assert g.main(["mutate-run", "--file", "models/m.sql", "a", "b"]) == 0
    monkeypatch.setenv("SCAFFOLD_MUTATE_DBT_TARGET", "dev")
    assert g.main(["mutate-run", "--file", "models/m.sql", "--full"]) == 0
    assert g.main(["mutate-run", "--file", "models/m.sql", "fail"]) == 1
    assert seen == [
        ("models/m.sql", ["a", "b"], False, None),
        ("models/m.sql", [], True, "dev"),
        ("models/m.sql", ["fail"], False, "dev"),
    ]
    assert capsys.readouterr().out == "scaffold-dbt-mutate-run: boom\n"
    for bad in (
        ["mutate-run", "--file", "m.sql"],
        ["mutate-run", "--file", "m.sql", "--full", "a"],
    ):
        with pytest.raises(SystemExit) as usage:
            g.main(bad)
        assert usage.value.code == 2


DBT_RUNNER_ID = r"^(?!.*\.py(::|$))\S+$"
DBT_NAMED = "uv run --python 3.12 --script scripts/scaffold/dbt_gates.py mutate-run --file {file} {ids}"
DBT_FULL = "uv run --python 3.12 --script scripts/scaffold/dbt_gates.py mutate-run --file {file} --full"
RESULT = r"^(?P<kind>PASSED|FAILED|ERROR) (?P<id>[^\s\[]+(?:\[.*?\])?)(?: - (?P<message>.*))?$"


@pytest.mark.parametrize(
    "packs", [["dbt"], ["python", "dbt"]], ids=["dbt", "python-dbt"]
)
def test_a_dbt_render_has_a_runner_line_that_owns_a_dbt_name(tmp_path, packs):
    p = render(tmp_path / "p", sync=True, **{**DBT_ANSWERS, "packs": packs})
    mutate = load_module(p / "scripts/scaffold/mutate.py", "mutate_for_dbt_runner")
    owned = "scripts/scaffold/mutate-runner.lines"
    lines, errors = mutate.parse_runner((p / owned).read_text(), owned)
    assert errors == [] and len(lines) == len(packs)
    line = mutate.owner(lines, "order_status_paid")
    assert (line.pattern.pattern, line.named, line.full) == (
        DBT_RUNNER_ID,
        DBT_NAMED,
        DBT_FULL,
    )
    assert line.result.pattern == RESULT
    # the one result format: a dbt result line reads as the core reads every pack's lines
    hit = line.result.search("FAILED order_status_paid - warn: Got 1 result")
    assert (hit["kind"], hit["id"], hit["message"]) == (
        "FAILED",
        "order_status_paid",
        "warn: Got 1 result",
    )
    assert (
        line.result.search("hint: if the parents of order_status are missing") is None
    )
    if "python" in packs:
        assert mutate.owner(lines, "tests/t.py::test_a").named.startswith(
            "uv run --locked pytest"
        )
        assert mutate.owner(lines, "tests/t.py::test_a") is not line
    else:
        assert mutate.owner(lines, "tests/t.py::test_a") is None
