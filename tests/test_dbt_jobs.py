"""dbt_jobs.py without network: a fake runner stands in for dbt-jobs-as-code. The real tool runs in tests/e2e."""

import json
import subprocess

import pytest
import yaml
from helpers import REPO, load_module

SCRIPTS = REPO / "template/project/scripts/scaffold"
JOBS_SRC = (
    SCRIPTS
    / "{% if 'dbt' in packs and (orchestration | default('self-hosted')) == 'platform' %}dbt_jobs.py{% endif %}"
)
GATES_SRC = SCRIPTS / "{% if 'dbt' in packs %}dbt_gates.py{% endif %}"
CONFIG = {
    "projects": ["."],
    "engine": "v1",
    "adapter": "bigquery",
    "dbt_version": "1.12.5",
    "adapter_version": "1.12.1",
    "bouncer_version": "4.0.0",
    "sql_formatter": "sqlfluff",
    "sql_formatter_version": "4.3.0",
    "dbt_loom_version": "0.9.6",
    "duckdb_version": "1.5.6",
    "base_branch": "main",
    "orchestration": "platform",
    "jobs_as_code_version": "1.21.0",
    "platform_host": "ab123.us1.dbt.com",
    "platform_plan": "starter",
    "jobs_sync": "workflow",
}
JOB = {"account_id": 1, "project_id": 2, "environment_id": 3, "name": "Nightly"}
# F5: the shape of plan --json, with a job update's DeepDiff as the tool serializes it
PLAN = {
    "job_changes": [
        {
            "action": "UPDATE",
            "type": "Job",
            "identifier": "nightly",
            "project_id": 2,
            "environment_id": 3,
            "differences": {
                "values_changed": {
                    "root['settings']['threads']": {"new_value": 8, "old_value": 4}
                },
                "iterable_item_added": {"root['execute_steps'][1]": "dbt test"},
            },
        },
        {
            "action": "DELETE",
            "type": "Job",
            "identifier": "weekly",
            "project_id": 2,
            "environment_id": 3,
            "differences": {},
        },
    ],
    "env_var_overwrite_changes": [
        {
            "action": "UPDATE",
            "type": "Env Var Overwrite",
            "identifier": "nightly:DBT_ENV_SECRET_KEY",
            "project_id": 2,
            "environment_id": 3,
            "differences": {"old_value": "s3cret-old", "new_value": "s3cret-new"},
        }
    ],
}
TOKEN = {"DBT_API_KEY": "fake-token-for-tests"}


@pytest.fixture
def repo(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path, check=True)
    d = tmp_path / "scripts/scaffold"
    d.mkdir(parents=True)
    for name in ("inputs.py", "guard.py"):
        (d / name).write_text((SCRIPTS / name).read_text())
    (d / "dbt_gates.py").write_text(GATES_SRC.read_text())
    (d / "dbt_jobs.py").write_text(JOBS_SRC.read_text())
    (d / "dbt.yml").write_text(yaml.safe_dump(CONFIG))
    (tmp_path / "dbt_project.yml").write_text("name: jaffle\nprofile: jaffle\n")
    return tmp_path


def jobs_mod(repo):
    return load_module(repo / "scripts/scaffold/dbt_jobs.py", "dbt_jobs_under_test")


def with_jobs(repo, proj="."):
    (repo / proj / "jobs").mkdir(parents=True, exist_ok=True)
    (repo / proj / "jobs/jobs.yml").write_text(
        yaml.safe_dump({"jobs": {"nightly": JOB}})
    )


class Fake:
    def __init__(self, out="", code=0):
        self.calls, self.out, self.code = [], out, code

    def __call__(self, argv, cwd, env):
        self.calls.append((argv, cwd, env))
        return subprocess.CompletedProcess(argv, self.code, self.out, None)


def config(m, repo):
    return m.gates.load_config(repo), m.gates.load_jconfig(repo)


def test_plan_runs_the_tool_scoped_and_renders_the_report(repo, tmp_path):
    with_jobs(repo)
    m, fake = jobs_mod(repo), Fake(json.dumps(PLAN))
    report = tmp_path / "plan.md"
    assert m.plan(repo, *config(m, repo), report, run=fake, environ=TOKEN) == []
    [(argv, cwd, env)] = fake.calls
    assert argv == [
        *m.gates.jobs_as_code_argv("1.21.0"),
        "plan",
        "jobs/*.yml",
        "-l",
        "--json",
    ]
    assert cwd == repo and env["DBT_BASE_URL"] == "https://ab123.us1.dbt.com"
    text = report.read_text()
    assert text.startswith(m.MARKER)
    rows = [ln for ln in text.splitlines() if ln.startswith("| ") and "---" not in ln][
        1:
    ]
    assert [r.split(" | ")[0] for r in rows] == [
        "| DELETE",
        "| UPDATE",
        "| UPDATE",
    ]  # deletions first
    assert "`settings.threads`, `execute_steps[1]`" in text
    assert "the scaffold-dbt-jobs workflow runs sync" in text


def test_the_report_never_shows_a_value(repo, tmp_path):
    """Review Focus 3 and D7: an overwrite's current value can be a secret."""
    with_jobs(repo)
    m = jobs_mod(repo)
    report = tmp_path / "plan.md"
    m.plan(repo, *config(m, repo), report, run=Fake(json.dumps(PLAN)), environ=TOKEN)
    text = report.read_text()
    assert "`nightly:DBT_ENV_SECRET_KEY`" in text  # presence: the row is there
    for value in ("s3cret-old", "s3cret-new", "dbt test", "| 8 |", "| 4 |"):
        assert value not in text, value


def test_plan_without_jobs_folders_needs_no_token(repo, tmp_path, capsys):
    """Review Focus 4."""
    m, fake = jobs_mod(repo), Fake()
    report = tmp_path / "plan.md"
    assert m.plan(repo, *config(m, repo), report, run=fake, environ={}) == []
    assert fake.calls == []
    assert "No dbt project has a `jobs/` folder" in report.read_text()
    assert (
        "scaffold-dbt-jobs-plan: .: no jobs/ folder; skipped" in capsys.readouterr().out
    )


def test_plan_without_a_token_names_the_secret(repo, tmp_path):
    with_jobs(repo)
    m, fake = jobs_mod(repo), Fake()
    report = tmp_path / "plan.md"
    errors = m.plan(
        repo, *config(m, repo), report, run=fake, environ={"DBT_API_KEY": ""}
    )
    assert errors == [
        (
            "DBT_API_KEY is empty: set it from the repository secret DBT_API_KEY_READONLY"
            " (see the dbt platform egress record)"
        )
    ]
    assert fake.calls == []
    assert "the plan failed" in report.read_text()


def test_a_failed_plan_writes_a_failure_report(repo, tmp_path):
    """Review Focus 2: an older plan never stays on the pull request."""
    with_jobs(repo)
    m = jobs_mod(repo)
    report = tmp_path / "plan.md"
    report.write_text("an older plan")
    errors = m.plan(repo, *config(m, repo), report, run=Fake("", code=1), environ=TOKEN)
    assert errors == [".: dbt-jobs-as-code plan failed (exit 1); its log is above"]
    text = report.read_text()
    assert text.startswith(m.MARKER) and "the plan failed" in text
    assert "an older plan" not in text


def test_plan_refuses_a_job_that_sets_a_secret(repo, tmp_path):
    """Probe P3: plan and sync read the jobs files through jobs_inputs too."""
    (repo / "jobs").mkdir()
    job = {**JOB, "custom_environment_variables": [{"DBT_ENV_SECRET_KEY": "fake"}]}
    (repo / "jobs/jobs.yml").write_text(yaml.safe_dump({"jobs": {"nightly": job}}))
    m, fake = jobs_mod(repo), Fake()
    report = tmp_path / "plan.md"
    [error] = m.plan(repo, *config(m, repo), report, run=fake, environ=TOKEN)
    assert error.startswith(
        ".: jobs/jobs.yml: job nightly sets the secret DBT_ENV_SECRET_KEY: set secret"
    )
    assert fake.calls == []
    assert "the plan failed" in report.read_text()


@pytest.mark.parametrize(
    "out",
    [
        "not json",
        json.dumps({"jobs": []}),
        json.dumps(
            {"job_changes": [{"action": "RENAME"}], "env_var_overwrite_changes": []}
        ),
    ],
)
def test_an_unknown_plan_shape_is_an_error_line(repo, tmp_path, out):
    with_jobs(repo)
    m = jobs_mod(repo)
    errors = m.plan(
        repo, *config(m, repo), tmp_path / "p.md", run=Fake(out), environ=TOKEN
    )
    assert len(errors) == 1 and "dbt-jobs-as-code 1.21.0" in errors[0], errors


def test_render_plan_says_no_change_and_names_the_manual_sync(repo):
    m = jobs_mod(repo)
    text = m.render_plan([(".", []), ("mkt", [])], "manual", "develop")
    assert text.count("no change") == 2
    assert "run `make scaffold-dbt-jobs-sync` after the merge into `develop`" in text
    assert m.field_paths("root['schedule']['cron']") == "schedule.cron"
    assert m.field_paths("root['execute_steps'][1]") == "execute_steps[1]"


@pytest.mark.parametrize("sync", ["workflow", "manual"])
def test_render_plan_makes_no_claim_about_the_token(repo, sync):
    # the v0.4.2 release check: the secret held a write token, and the comment said "read-only token"
    m = jobs_mod(repo)
    text = m.render_plan([(".", [])], sync, "main")
    assert "The plan only reads from dbt platform." in text  # presence sibling
    assert "read-only token" not in text


def test_plan_without_a_report_file_prints_the_report_once(repo, capsys):
    m = jobs_mod(repo)
    assert m.plan(repo, *config(m, repo), None, run=Fake(), environ={}) == []
    assert capsys.readouterr().out.count(m.MARKER) == 1


def test_sync_runs_the_tool_scoped_and_streams_its_log(repo):
    with_jobs(repo)
    m, fake = jobs_mod(repo), Fake()
    assert m.sync(repo, *config(m, repo), run=fake, environ=TOKEN) == []
    [(argv, _, env)] = fake.calls
    assert argv == [*m.gates.jobs_as_code_argv("1.21.0"), "sync", "jobs/*.yml", "-l"]
    assert env["DBT_BASE_URL"] == "https://ab123.us1.dbt.com"
    assert env["LOGURU_LEVEL"] == "INFO"  # no DEBUG dump of the job payload


def test_sync_refuses_a_job_that_sets_a_secret(repo):
    """Probe P3: sync reads the jobs files through jobs_inputs too."""
    (repo / "jobs").mkdir()
    job = {**JOB, "custom_environment_variables": [{"DBT_ENV_SECRET_KEY": "fake"}]}
    (repo / "jobs/jobs.yml").write_text(yaml.safe_dump({"jobs": {"nightly": job}}))
    m, fake = jobs_mod(repo), Fake()
    [error] = m.sync(repo, *config(m, repo), run=fake, environ=TOKEN)
    assert error.startswith(
        ".: jobs/jobs.yml: job nightly sets the secret DBT_ENV_SECRET_KEY: set secret"
    )
    assert fake.calls == []


def test_sync_without_a_token_names_the_environment_secret(repo):
    with_jobs(repo)
    m, fake = jobs_mod(repo), Fake()
    assert m.sync(repo, *config(m, repo), run=fake, environ={}) == [
        (
            "DBT_API_KEY is empty: set it from the secret DBT_API_KEY of the environment"
            " scaffold-dbt-jobs, or export a token with job admin rights for a manual sync"
        )
    ]
    assert fake.calls == []


def test_a_failed_sync_says_that_some_jobs_can_have_changed(repo):
    with_jobs(repo)
    m = jobs_mod(repo)
    [error] = m.sync(repo, *config(m, repo), run=Fake(code=1), environ=TOKEN)
    assert error == (
        ".: dbt-jobs-as-code sync failed (exit 1); its log is above. A sync that stops"
        " can leave some jobs changed: fix the cause, then run it again"
    )


@pytest.mark.parametrize("cmd", ["plan", "sync"])
def test_every_call_is_scoped_with_l_and_nothing_wider(repo, tmp_path, cmd):
    """A28: an unscoped run acts on the whole account."""
    with_jobs(repo)
    m, fake = jobs_mod(repo), Fake(json.dumps(PLAN))
    cfg, jobs = config(m, repo)
    if cmd == "plan":
        m.plan(repo, cfg, jobs, tmp_path / "p.md", run=fake, environ=TOKEN)
    else:
        m.sync(repo, cfg, jobs, run=fake, environ=TOKEN)
    assert fake.calls  # zero-input rule
    for argv, _, _ in fake.calls:
        assert "-l" in argv
        assert not {"-p", "-e", "--account-id", "--online"} & set(argv), argv


def test_main_refuses_a_self_hosted_repo(repo, monkeypatch, capsys):
    data = {**CONFIG, "orchestration": "self-hosted"}
    (repo / "scripts/scaffold/dbt.yml").write_text(yaml.safe_dump(data))
    monkeypatch.chdir(repo)
    assert jobs_mod(repo).main(["sync"]) == 1
    assert (
        "scaffold-dbt-jobs-sync: orchestration is self-hosted: turn the platform on"
        " with scaffold.py update --answers"
    ) in capsys.readouterr().out
