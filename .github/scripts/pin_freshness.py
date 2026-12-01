"""Report the team pins in template/pins.yml that fall behind their latest PyPI release (backlog Idea 25).

Dependabot cannot read pins.yml (a copier question file), so nothing raises these pins on its own. Raising one is a
deliberate change, often with a migration (backlog Hardening 32), so this script only reports. It never edits code.

Without options it prints the report. With --sync-issue (the weekly workflow pin-freshness.yml) it keeps one GitHub
issue up to date:
- it creates the issue when a pin first falls behind, and closes it when no pin is behind;
- it edits the body silently while no pin enters the set of behind pins, and posts a comment when one does (a pin
  falls behind, or its latest major.minor moves), so a GitHub notification means news. A pin that leaves the set
  (a team raised it) is not news: it only edits the body;
- an issue closed as "not planned" means "we hold these pins on purpose": it stays closed until a pin enters the set.
While ty is watched, the issue in practice stays open, because ty ships several releases a week. Its value is the
comments, and ty itself comments only once (a 0.0.x pin always has the signature `ty_version=0.0`).

Exit code: 0 on success (behind or not), 2 on an error. A PyPI or pins.yml error stops the run before the issue
is touched.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from packaging.utils import (
    InvalidSdistFilename,
    InvalidWheelFilename,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import Version

REPO = Path(__file__).resolve().parents[2]
PINS = REPO / "template/pins.yml"
# A release counts only after this many days, like the cooldown in .github/dependabot.yml: a broken release is
# usually yanked or fixed within days, and a pin never moves to one.
COOLDOWN = timedelta(days=7)
TITLE = "Team pins in template/pins.yml are behind PyPI"
SIGNATURE = re.compile(r"<!-- pin-freshness-signature: (.*?) -->")

# pins.yml key -> PyPI package. Every key of pins.yml is in WATCHED or in UNWATCHED (tests/test_pin_freshness.py).
WATCHED = {
    "ty_version": "ty",
    "ruff_version": "ruff",
    "pre_commit_version": "pre-commit",
    "dbt_core_pin": "dbt-core",
    "dbt_oss_pin": "dbt-oss",
    "dbt_bouncer_pin": "dbt-bouncer",
    "sqlfluff_pin": "sqlfluff",
    "sqlfmt_pin": "shandy-sqlfmt",
    "dbt_loom_pin": "dbt-loom",
    "mssql_python_pin": "mssql-python",
    "azure_identity_pin": "azure-identity",
    "dbt_jobs_as_code_pin": "dbt-jobs-as-code",
}

_GITHUB = "a GitHub release, not a PyPI package: this job reads PyPI only"
_ACTION = "a GitHub Action, not a PyPI package: this job reads PyPI only"
UNWATCHED = {
    "copier_version": "test_repo_meta.py fails when Dependabot bumps copier in pyproject.toml",
    "duckdb_pin": "test_the_duckdb_pin_matches_the_lock fails when Dependabot bumps duckdb in uv.lock",
    "structlog_min": "a floor (>=), not a pin: a newer release is not drift",
    "pydantic_settings_min": "a floor (>=), not a pin: a newer release is not drift",
    "gitleaks_version": _GITHUB,
    "gitleaks_rev": _GITHUB,
    "gitleaks_go_module": "a Go module path, not a version",
    "checkout_version": _ACTION,
    "checkout_sha": _ACTION,
    "setup_uv_version": _ACTION,
    "setup_uv_sha": _ACTION,
    "cache_version": _ACTION,
    "cache_sha": _ACTION,
    "google_auth_version": _ACTION,
    "google_auth_sha": _ACTION,
    "uv_audit_enabled": "a switch, not a version",
    "remote_src_prefixes": "a list of source prefixes, not a version",
    "runner_image": "a GitHub runner image, not a PyPI package",
}

Fetch = Callable[[str], dict]


@dataclass(frozen=True)
class Row:
    key: str
    package: str
    pinned: Version
    latest: Version
    behind: bool


@dataclass(frozen=True)
class Issue:
    number: int
    state: str  # OPEN or CLOSED
    state_reason: (
        str  # COMPLETED, NOT_PLANNED or REOPENED (gh's stateReason), "" when unknown
    )
    body: str


def load_pins(path: Path = PINS) -> dict[str, object]:
    """Every pins.yml key with its default value."""
    return {
        key: spec["default"] for key, spec in yaml.safe_load(path.read_text()).items()
    }


def fetch_pypi(package: str) -> dict:
    """PyPI's Simple JSON API (PEP 691 and 700): every file with its `yanked` flag and `upload-time`. The `releases`
    key of the older JSON API is deprecated (docs.pypi.org/api/json)."""
    url = f"https://pypi.org/simple/{package}/"
    headers = {
        "Accept": "application/vnd.pypi.simple.v1+json",
        "User-Agent": "project-scaffold-pin-freshness",
    }
    with urllib.request.urlopen(
        urllib.request.Request(url, headers=headers), timeout=30
    ) as resp:
        return json.load(resp)


def _file_version(filename: str) -> Version | None:
    try:
        if filename.endswith(".whl"):
            return parse_wheel_filename(filename)[1]
        return parse_sdist_filename(filename)[1]
    except (InvalidWheelFilename, InvalidSdistFilename):
        return None  # an old .egg or .exe upload: no release a team pins


def latest_release(
    package: str, fetch: Fetch = fetch_pypi, now: datetime | None = None
) -> Version:
    """The highest final release that has a file that is not yanked and whose first upload is older than COOLDOWN.
    Pre-releases and dev releases never count, because a team pin never moves to one."""
    now = now or datetime.now(UTC)
    first_upload: dict[Version, datetime] = {}
    usable: set[Version] = set()
    for f in fetch(package)["files"]:
        v = _file_version(f["filename"])
        if v is None or v.is_prerelease or v.is_devrelease:
            continue
        uploaded = datetime.fromisoformat(f["upload-time"])
        first_upload[v] = min(first_upload.get(v, uploaded), uploaded)
        if not f.get("yanked"):
            usable.add(v)
    candidates = [v for v in usable if now - first_upload[v] >= COOLDOWN]
    if not candidates:
        raise LookupError(
            f"{package}: PyPI lists no final release older than {COOLDOWN.days} days"
        )
    return max(candidates)


def is_behind(pinned: Version, latest: Version) -> bool:
    """True when the latest release is at least one minor version ahead of the pin (Idea 25: "a minor version
    behind"). A patch release alone does not count, so the issue stays a signal to act on. A 0.0.x project (ty) puts
    every change in the patch number, so there any newer release counts.
    """
    if pinned.release[:2] == (0, 0):
        return latest > pinned
    return (latest.major, latest.minor) > (pinned.major, pinned.minor)


def check(
    pins: dict[str, object], fetch: Fetch = fetch_pypi, now: datetime | None = None
) -> list[Row]:
    rows = []
    for key, package in WATCHED.items():
        pinned = Version(str(pins[key]))
        latest = latest_release(package, fetch, now)
        rows.append(Row(key, package, pinned, latest, is_behind(pinned, latest)))
    return rows


def signature(rows: list[Row]) -> list[str]:
    """The set of behind pins at major.minor level: `key=X.Y` per behind pin, sorted. A ty patch release or a
    second patch of a minor that is already listed leaves it unchanged, so it posts no new comment."""
    return sorted(
        f"{r.key}={r.latest.major}.{r.latest.minor}" for r in rows if r.behind
    )


def _status(r: Row) -> str:
    if r.behind:
        return "behind"
    if r.latest > r.pinned:
        return "newer patch (not counted)"
    return "current"


def report(rows: list[Row]) -> str:
    behind = [r for r in rows if r.behind]
    lines = [
        f"{len(behind)} of {len(rows)} watched team pins in `template/pins.yml` are behind their latest PyPI release.",
        "",
        f"| Key | Package | Pinned | Latest ({COOLDOWN.days}+ days old) | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in sorted(rows, key=lambda r: (not r.behind, r.key)):
        lines.append(
            f"| `{r.key}` | {r.package} | {r.pinned} | {r.latest} | {_status(r)} |"
        )
    lines += [
        "",
        (
            "Raising a pin changes what every adopted team runs. Read the release notes first: a ruff or sqlfluff "
            "bump can change lint results and needs a migration (backlog Hardening 32). The weekly workflow "
            "`pin-freshness.yml` edits this issue silently while no new pin falls behind. It comments when one "
            "does (a pin falls behind, or its latest major.minor moves), not when a pin is raised. It closes the "
            "issue when no pin is behind. To hold these pins on purpose, close the issue as "
            '"not planned": it stays closed until a new pin falls behind.'
        ),
        "",
        f"<!-- pin-freshness-signature: {' '.join(signature(rows))} -->",
    ]
    return "\n".join(lines) + "\n"


def stored_signature(body: str) -> list[str]:
    m = SIGNATURE.search(body)
    return m.group(1).split() if m else []


def decide(issue: Issue | None, rows: list[Row]) -> list[str]:
    """The issue actions for this run, in the order sync_issue runs them. An empty list: do nothing.

    The comment runs before the edit: the edit stores the new signature, so if the comment failed after it, next
    week would see no change and the news would be lost. Closing also edits the body, so a later reopen compares
    against an empty set, not the last one.
    """
    new = signature(rows)
    if not new:
        return ["edit", "close"] if issue is not None and issue.state == "OPEN" else []
    if issue is None:
        return ["create"]
    entered = bool(set(new) - set(stored_signature(issue.body)))
    if issue.state == "OPEN":
        return ["comment", "edit"] if entered else ["edit"]
    if issue.state_reason == "NOT_PLANNED" and not entered:
        return []  # held on purpose: stay closed until a pin enters the set
    return ["reopen", "comment", "edit"]


def change_comment(issue: Issue, rows: list[Row]) -> str:
    """For an open issue: the pins that entered the set. For a reopen: the whole set, because the reader closed
    the issue and the body they last saw may be old."""
    new = signature(rows)
    if issue.state == "OPEN":
        old = set(stored_signature(issue.body))
        new = [s for s in new if s not in old]
        lead = "New or moved behind pins"
    else:
        lead = "Reopened. Behind pins"
    listed = ", ".join(f"`{s.replace('=', '` to ')}" for s in new)
    return f"{lead}: {listed}. The table in the issue body is current."


Run = Callable[[list[str], str | None], str]


def run_gh(args: list[str], stdin: str | None = None) -> str:
    return subprocess.run(
        ["gh", *args], input=stdin, capture_output=True, text=True, check=True
    ).stdout


def find_issue(repo: str, gh: Run = run_gh) -> Issue | None:
    """The newest issue with TITLE, open or closed. It lists issues instead of using --search: the search index lags
    new issues, and two quick runs could then both create one."""
    out = gh(
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "all",
            "--limit",
            "1000",  # newest first: the one issue must stay in the window as other issues are created
            "--json",
            "number,title,state,stateReason,body",
        ],
        None,
    )
    mine = [i for i in json.loads(out) if i["title"] == TITLE]
    if not mine:
        return None
    i = max(mine, key=lambda i: i["number"])
    return Issue(i["number"], i["state"], i.get("stateReason") or "", i["body"])


def sync_issue(repo: str, rows: list[Row], gh: Run = run_gh) -> list[str]:
    issue = find_issue(repo, gh)
    actions = decide(issue, rows)
    body = report(rows)
    for action in actions:
        if action == "create":
            gh(
                [
                    "issue",
                    "create",
                    "--repo",
                    repo,
                    "--title",
                    TITLE,
                    "--body-file",
                    "-",
                ],
                body,
            )
        elif action == "reopen":
            gh(["issue", "reopen", str(issue.number), "--repo", repo], None)
        elif action == "edit":
            gh(
                [
                    "issue",
                    "edit",
                    str(issue.number),
                    "--repo",
                    repo,
                    "--body-file",
                    "-",
                ],
                body,
            )
        elif action == "comment":
            gh(
                [
                    "issue",
                    "comment",
                    str(issue.number),
                    "--repo",
                    repo,
                    "--body-file",
                    "-",
                ],
                change_comment(issue, rows),
            )
        elif action == "close":
            gh(
                [
                    "issue",
                    "close",
                    str(issue.number),
                    "--repo",
                    repo,
                    "--comment",
                    "No watched team pin is behind.",
                ],
                None,
            )
    return actions


def main(
    argv: list[str] | None = None, fetch: Fetch = fetch_pypi, gh: Run = run_gh
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--pins",
        type=Path,
        default=PINS,
        help="the pins file (default: template/pins.yml)",
    )
    parser.add_argument(
        "--sync-issue",
        action="store_true",
        help="create, edit, comment on or close the issue",
    )
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY"),
        help="owner/name for --sync-issue",
    )
    args = parser.parse_args(argv)
    if args.sync_issue and not args.repo:
        parser.error("--sync-issue needs --repo or GITHUB_REPOSITORY")
    try:
        rows = check(load_pins(args.pins), fetch)
        sys.stdout.write(report(rows))
        if args.sync_issue:
            actions = sync_issue(args.repo, rows, gh)
            print(f"pin-freshness: issue actions: {', '.join(actions) or 'none'}")
    # any failure is exit 2 with the reason, never a silent success
    except Exception as exc:  # noqa: BLE001
        detail = getattr(exc, "stderr", "") or ""
        print(
            f"pin-freshness: {type(exc).__name__}: {exc} {detail}".rstrip(),
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
