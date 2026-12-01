"""dbt platform orchestration with the real dbt-jobs-as-code of pins.yml: validate offline, and plan without a token.
Network is needed only for the uvx install. plan and sync against an account are release checks (Task 9)."""

import os
import subprocess

import pytest
import yaml
from dbt_fixture import adopted_dbt_repo
from helpers import PLATFORM_ANSWERS

pytestmark = pytest.mark.e2e

PLATFORM = {
    k: PLATFORM_ANSWERS[k]
    for k in (
        "orchestration",
        "dbt_platform_plan",
        "dbt_platform_host",
        "dbt_jobs_sync",
    )
}
JOB = {
    "account_id": 1,
    "project_id": 2,
    "environment_id": 3,
    "name": "Nightly build [[nightly]]",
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


def make(repo, target, **env):
    return subprocess.run(
        ["make", target],
        cwd=repo,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
    )


def write_jobs(repo, jobs):
    (repo / "jobs").mkdir(exist_ok=True)
    (repo / "jobs/jobs.yml").write_text(yaml.safe_dump({"jobs": jobs}))


def test_the_audit_validates_real_jobs_offline(tmp_path):
    repo = adopted_dbt_repo(tmp_path, **PLATFORM)
    r = make(repo, "scaffold-dbt-audit")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "no jobs/ folder; jobs validate skipped" in r.stdout
    write_jobs(repo, {"nightly": JOB})
    r = make(repo, "scaffold-dbt-audit")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 jobs file(s) valid (dbt-jobs-as-code validate, offline)" in r.stdout


def test_the_audit_fails_an_empty_job_list_and_a_broken_job(tmp_path):
    repo = adopted_dbt_repo(tmp_path, **PLATFORM)
    write_jobs(repo, {})
    r = make(repo, "scaffold-dbt-audit")
    assert r.returncode != 0 and "declares no job" in r.stdout, r.stdout
    write_jobs(repo, {"nightly": {k: v for k, v in JOB.items() if k != "name"}})
    r = make(repo, "scaffold-dbt-audit")
    assert r.returncode != 0
    assert "dbt-jobs-as-code validate failed (exit 1)" in r.stdout, r.stdout


def test_plan_without_a_token_fails_before_the_api_and_writes_the_report(tmp_path):
    repo = adopted_dbt_repo(tmp_path, **PLATFORM)
    write_jobs(repo, {"nightly": JOB})
    report = tmp_path / "plan.md"
    r = make(
        repo, "scaffold-dbt-jobs-plan", SCAFFOLD_REPORT=str(report), DBT_API_KEY=""
    )
    assert r.returncode != 0
    assert "DBT_API_KEY is empty" in r.stdout, r.stdout
    assert report.read_text().startswith("<!-- scaffold-dbt-jobs-plan -->")
