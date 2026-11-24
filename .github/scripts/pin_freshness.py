"""Report the team pins in template/pins.yml that fall behind their latest PyPI release (backlog Idea 25).

Dependabot cannot read pins.yml (a copier question file), so nothing raises these pins on its own. Raising one is a
deliberate change, often with a migration (backlog Hardening 32), so this script only reports. The weekly workflow
pin-freshness.yml puts the report into one GitHub issue.

Exit code: 0 when every watched pin is current, 1 when at least one is behind, 2 on an error.
"""

import argparse
import json
import sys
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import yaml
from packaging.version import InvalidVersion, Version

REPO = Path(__file__).resolve().parents[2]
PINS = REPO / "template/pins.yml"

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

_GITHUB = "a GitHub release, not a PyPI package (Idea 25 left these out)"
_ACTION = "a GitHub Action: Dependabot bumps the scaffold's own workflows, not this pin (Idea 25 left these out)"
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


def load_pins(path: Path = PINS) -> dict[str, object]:
    """Every pins.yml key with its default value."""
    return {
        key: spec["default"] for key, spec in yaml.safe_load(path.read_text()).items()
    }


def fetch_pypi(package: str) -> dict:
    url = f"https://pypi.org/pypi/{package}/json"
    req = urllib.request.Request(
        url, headers={"User-Agent": "project-scaffold-pin-freshness"}
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def latest_release(package: str, fetch: Fetch = fetch_pypi) -> Version:
    """The highest final release with at least one file that is not yanked. Pre-releases and dev releases are skipped,
    because a team pin never moves to one."""
    releases = fetch(package)["releases"]
    candidates = []
    for text, files in releases.items():
        try:
            v = Version(text)
        except InvalidVersion:
            continue
        if v.is_prerelease or v.is_devrelease:
            continue
        if not any(not f.get("yanked", False) for f in files):
            continue
        candidates.append(v)
    if not candidates:
        raise LookupError(f"{package}: PyPI lists no final release")
    return max(candidates)


def is_behind(pinned: Version, latest: Version) -> bool:
    """True when the pin falls far enough behind the latest release to open the issue.

    The rule follows where each version scheme puts its breaking changes. From 0.1 upward that is the minor number
    (ruff 0.16 -> 0.17) or the major number, so a patch release alone does not count: the issue then stays a signal
    to act on, not a list that never empties. A 0.0.x project (ty) puts every change in the patch number, so any
    newer release counts.
    """
    if pinned.release[:2] == (0, 0):
        return latest > pinned
    return (latest.major, latest.minor) > (pinned.major, pinned.minor)


def check(pins: dict[str, object], fetch: Fetch = fetch_pypi) -> list[Row]:
    rows = []
    for key, package in WATCHED.items():
        pinned = Version(str(pins[key]))
        latest = latest_release(package, fetch)
        rows.append(Row(key, package, pinned, latest, is_behind(pinned, latest)))
    return rows


def report(rows: list[Row]) -> str:
    behind = [r for r in rows if r.behind]
    lines = [
        f"{len(behind)} of {len(rows)} watched team pins in `template/pins.yml` are behind their latest PyPI release.",
        "",
        "| Key | Package | Pinned | Latest | Status |",
        "| --- | --- | --- | --- | --- |",
    ]
    for r in sorted(rows, key=lambda r: (not r.behind, r.key)):
        status = (
            "behind"
            if r.behind
            else "current"
            if r.latest <= r.pinned
            else "patch only (not counted)"
        )
        lines.append(
            f"| `{r.key}` | {r.package} | {r.pinned} | {r.latest} | {status} |"
        )
    lines += [
        "",
        (
            "Raising a pin changes what every adopted team runs. Read the release notes first: a ruff or sqlfluff "
            "bump can change lint results and needs a migration (backlog Hardening 32). The weekly workflow "
            "`pin-freshness.yml` updates this issue and closes it when every pin is current."
        ),
    ]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None, fetch: Fetch = fetch_pypi) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--pins",
        type=Path,
        default=PINS,
        help="the pins file (default: template/pins.yml)",
    )
    args = parser.parse_args(argv)
    try:
        rows = check(load_pins(args.pins), fetch)
    except Exception as exc:  # noqa: BLE001 (any failure is exit 2 with the reason, never a silent "current")
        print(f"pin-freshness: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    sys.stdout.write(report(rows))
    return 1 if any(r.behind for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main())
