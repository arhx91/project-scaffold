# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6", "pathspec>=1.0"]
# ///
"""Deterministic logic for /scaffold:new-project, /scaffold:adopt and /scaffold:update-project (spec §2.2).

The skills only interview and call this."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import json
import keyword
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pathspec
import yaml

ROOT = Path(__file__).resolve().parents[1]
PACKS_DIR = ROOT / "template/packs"
PINS = yaml.safe_load((ROOT / "template/pins.yml").read_text())
DBT_TOOL_PYTHON = "3.12"  # dbt_gates.TOOL_PYTHON: the parity test keeps them equal
COPIER = "copier@" + PINS["copier_version"]["default"]
DEFAULT_SRC = "gh:arhx91/project-scaffold"
# plugin version = template version: the installed plugin renders and updates to its own tag
PLUGIN_VERSION = json.loads((ROOT / ".claude-plugin/plugin.json").read_text())[
    "version"
]
GH_ALIAS = re.compile(r"gh:(?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?")
TEMPLATE_COMMIT = re.compile(
    r"v(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-\d+-g[0-9a-f]+)?"
)
PLUGIN_UPDATE = "/plugin marketplace update arhx91-scaffold, then /plugin update scaffold@arhx91-scaffold"
# one source with docs/scaffold/about.md.jinja; tuple because str.startswith takes a tuple, not a list
REMOTE_PREFIXES = tuple(PINS["remote_src_prefixes"]["default"])
LOCAL_SRC_REFUSAL = (
    "client projects must be rendered from the published template (gh:…), not a local checkout"
    " — it would record your local path in .copier-answers.scaffold.yml"
)
# answers the skill consumes itself; never passed to copier
SKILL_ONLY = frozenset({"personal_overlay", "run_ci", "exclude_owned"})
DEFAULT_DECISIONS_DIR = "docs/decisions"
# where existing repos keep ADRs, in order of preference; the skill proposes the first that holds a record
DECISIONS_CANDIDATES = (
    "docs/decisions",
    "docs/adr",
    "doc/adr",
    "adr",
    "docs/architecture/decisions",
)


# scaffold-owned folders: a ledger inside one would turn its owned files into never-updated seeds
SCAFFOLD_OWNED_DIRS = ("docs/scaffold", "scripts/scaffold", ".claude", ".github")


def decisions_dir_error(value: str) -> str | None:
    """Mirror of copier.yml's decisions_dir validator (parity test)."""
    segments = value.split("/")
    if (
        len(value.split()) != 1
        or value.startswith("/")
        or value.endswith("/")
        or "." in segments
        or ".." in segments
        # the trailing "/" makes this a folder match: docs/scaffolding is not under docs/scaffold
        or (value + "/").startswith(tuple(d + "/" for d in SCAFFOLD_OWNED_DIRS))
        # a folder above one (docs, scripts): `{{ decisions_dir }}/**` would cover it too
        or any((d + "/").startswith(value + "/") for d in SCAFFOLD_OWNED_DIRS)
    ):
        return (
            "decisions_dir must be a relative path inside the repo, without a trailing slash, spaces or ./.. segments,"
            " and neither inside nor above docs/scaffold, scripts/scaffold, .claude and .github"
        )
    return None


def detect_decisions_dir(dest: Path) -> str:
    """Spec §2.2 practice 6 / C5: the first candidate folder holding at least one Markdown record."""
    for rel in DECISIONS_CANDIDATES:
        if (dest / rel).is_dir() and any((dest / rel).glob("*.md")):
            return rel
    return DEFAULT_DECISIONS_DIR


# mirror of copier.yml's base_branch validator (parity test, plan R6)
BASE_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]*")
BASE_BRANCH_ERROR = (
    "base_branch must be a branch name: letters, digits and . _ / -, starting with a letter or digit,"
    " without '..' or '//', and not ending in '/', '.' or '.lock'"
)


def base_branch_error(value: str) -> str | None:
    if (
        not BASE_BRANCH.fullmatch(value)
        or ".." in value
        or "//" in value
        or value.endswith(("/", ".", ".lock"))
    ):
        return BASE_BRANCH_ERROR
    return None


# the dbt pack's answers (template/packs/dbt/questions.yml; parity tests). dbt-oss 2.0.5 parses only these four
# adapters (decision 0005 P6): postgres and fabric stay v1-only.
DBT_ADAPTERS = frozenset(
    {"bigquery", "snowflake", "databricks", "postgres", "fabric", "duckdb"}
)
V2_OSS_ADAPTERS = frozenset({"bigquery", "snowflake", "duckdb", "databricks"})
# mirror of the version validators in template/packs/dbt/questions.yml: fullmatch, so no trailing newline passes
EXACT_VERSION = re.compile(r"\d+\.\d+\.\d+")
# a dbt_projects entry goes into shell, Makefile pathspecs and a pre-commit regex unescaped (H1, review M6)
PROJECT_CHARS = re.compile(r"[A-Za-z0-9_./-]+")
DBT_VERSION_ANSWERS = (
    "dbt_version",
    "dbt_adapter_version",
    "dbt_bouncer_version",
    "sql_formatter_version",
)
# decision 0005 P3: the first dbt-bouncer release with `baseline` and `run --baseline` (copier's validator: parity test)
BOUNCER_BASELINE_MIN = "4.0.0"
DASH_PROJECT = "dbt_projects entries cannot start with - (a command would read the folder as an option)"


def _version(v: str) -> tuple[int, ...]:
    """An exact X.Y.Z as numbers, so 10.0.0 sorts above 4.0.0."""
    return tuple(int(n) for n in v.split("."))


def bouncer_floor_error(version: object) -> str | None:
    """Ruben 2026-10-02: a dbt-bouncer pin without baselines is refused, never run in an advisory mode."""
    if (
        isinstance(version, str)
        and EXACT_VERSION.fullmatch(version)
        and _version(version) < _version(BOUNCER_BASELINE_MIN)
    ):
        return (
            f"dbt-bouncer {version} has no baseline support; the dbt pack needs {BOUNCER_BASELINE_MIN} or later."
            " Upgrade the team's pin, then run the command again"
        )
    return None


def dbt_errors(answers: dict) -> list[str]:
    """The dbt answers copier's choices cannot refuse (spec §3.1, C9, S18)."""
    # N3: copier always supplies these; the adopt and add-pack code reads them by key
    errors = [
        f"{k} is required with the dbt pack"
        for k in ("dbt_projects", "dbt_adapter", "engine", "sql_formatter")
        if k not in answers
    ]
    engine = answers.get("engine", "v1")
    adapter = answers.get("dbt_adapter")
    if engine == "v2-oss" and adapter not in V2_OSS_ADAPTERS:
        errors.append(f"engine v2-oss has no {adapter} adapter")
    orchestration = answers.get("orchestration", "self-hosted")
    if orchestration not in ORCHESTRATIONS:
        errors.append(choice_error("orchestration", orchestration, ORCHESTRATIONS))
    projects = answers.get("dbt_projects", ["."])
    if not isinstance(projects, list) or not projects:
        errors.append("dbt_projects needs at least one folder")
        projects = []
    for p in projects:
        # a trailing `/` or a `.` segment below the root would double or skew every rendered path
        segments = p.split("/") if isinstance(p, str) else []
        if (
            not isinstance(p, str)
            or not PROJECT_CHARS.fullmatch(p)
            or p.startswith("/")
            or ".." in segments
            or (p != "." and ("." in segments or "" in segments))
        ):
            errors.append("dbt_projects entries are relative folders inside the repo")
        elif p.startswith("-"):
            errors.append(DASH_PROJECT)
    for p in sorted(
        {p for p in projects if isinstance(p, str) and projects.count(p) > 1}
    ):
        errors.append(f"dbt_projects lists {p!r} twice")
    for name in DBT_VERSION_ANSWERS:
        value = answers.get(name, "")
        if name == "dbt_adapter_version" and engine == "v2-oss" and value == "":
            continue  # dbt-oss ships its adapters
        if not isinstance(value, str) or not EXACT_VERSION.fullmatch(value):
            errors.append(f"{name} must be an exact version X.Y.Z")
        elif name == "dbt_bouncer_version" and (err := bouncer_floor_error(value)):
            errors.append(err)
    version = answers.get("dbt_version", "")
    if isinstance(version, str) and EXACT_VERSION.fullmatch(version):
        major = "2" if engine == "v2-oss" else "1"
        if version.split(".")[0] != major:
            errors.append(
                f"engine {engine} needs a {major}.x dbt_version, not {version}"
            )
    errors += billed_errors(answers)
    errors += platform_errors(answers)
    return errors


BILLED_ADAPTERS = ("bigquery", "fabric", "duckdb")  # decision B4: duckdb for tests only
DATABASE_NAME = re.compile(r"[A-Za-z0-9_.-]+\Z")
SCHEMA_NAME = re.compile(r"[A-Za-z0-9_]+\Z")
LOCATION = re.compile(r"[A-Za-z0-9-]+\Z")
PROD_TARGET = (
    "dbt_prod_targets.{p} needs a database (letters, digits, _ . -)"
    " and a schema (letters, digits, _)"
)


CAP_ERROR = "bigquery_maximum_bytes_billed must be a positive number of bytes"
DEFAULT_MAXIMUM_BYTES_BILLED = 10_000_000_000  # questions.yml's default (R18)
# the billed tier on fabric (v0.5.0, design §6.3)
FABRIC_HOST = re.compile(r"[a-z0-9-]+\.datawarehouse\.fabric\.microsoft\.com\Z")
FABRIC_HOST_ERROR = (
    "fabric_sql_host must be the SQL endpoint of the workspace,"
    " <name>.datawarehouse.fabric.microsoft.com"
)
# three run_query attempts of 1200 seconds fit the build job's timeout-minutes: 60
MAX_QUERY_TIMEOUT = 1200
DEFAULT_QUERY_TIMEOUT = 1200  # questions.yml's default (R18)
TIMEOUT_ERROR = (
    f"fabric_query_timeout must be between 1 and {MAX_QUERY_TIMEOUT} seconds"
)
FABRIC_MIN_ADAPTER = (
    1,
    12,
    0,
)  # older dbt-fabric versions use ODBC, which the runner lacks
FABRIC_VERSION_ERROR = (
    "the billed tier on fabric needs dbt_adapter_version 1.12.0 or later"
)
FABRIC_CI_IS_PROD = (
    "on fabric, dbt_ci_database must not be a production warehouse of dbt_prod_targets"
)


def copier_bool(value: object) -> bool:
    """A bool answer as copier 9.18.2 (unchanged in 9.19.1) reads it (copier._tools.cast_to_bool): "false",
    "no", "off" and "0" are false, so validate() and copier agree on a string answer.
    None reads as false here, but copier refuses a null bool answer: billed_errors refuses it first."""
    try:
        return bool(float(value))
    except (TypeError, ValueError):
        pass
    if isinstance(value, str):
        lower = value.strip().lower()
        if lower in {"", "n", "no", "f", "false", "off", "~", "null", "none"}:
            return False
        if lower in {"y", "yes", "t", "true", "on"}:
            return True
    return bool(value)


def copier_int(value: object) -> int | None:
    """An int answer as copier 9.18.2 (unchanged in 9.19.1) reads it (`int(value)`), or None when copier
    cannot read it either."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def maximum_bytes_billed(answers: dict) -> int | None:
    """The cap as copier records it: its default when the answer is left out (R18)."""
    return copier_int(
        answers.get("bigquery_maximum_bytes_billed", DEFAULT_MAXIMUM_BYTES_BILLED)
    )


def query_timeout(answers: dict) -> int | None:
    """The Fabric statement timeout as copier records it: its default when the answer is left out (R18)."""
    return copier_int(answers.get("fabric_query_timeout", DEFAULT_QUERY_TIMEOUT))


def prod_target_errors(
    targets, projects: list[str], fabric_ci: str | None = None
) -> list[str]:
    """fabric_ci: on fabric, the CI warehouse, which no production target can name (D1)."""
    if not isinstance(targets, dict):
        return ["dbt_prod_targets must map each dbt project to its database and schema"]
    for p in projects:
        if p not in targets:
            return [f"dbt_prod_targets has no entry for {p}"]
    for p, t in targets.items():
        if p not in projects:
            return [f"dbt_prod_targets names {p}, which is not in dbt_projects"]
        if (
            not isinstance(t, dict)
            or not DATABASE_NAME.match(str(t.get("database") or ""))
            or not SCHEMA_NAME.match(str(t.get("schema") or ""))
        ):
            return [PROD_TARGET.format(p=p)]
        if fabric_ci is not None and str(t.get("database") or "") == fabric_ci:
            return [FABRIC_CI_IS_PROD]
    return []


def billed_errors(answers: dict) -> list[str]:
    """The billed-tier answers (v0.4.0, spec §4); the copier validators of questions.yml mirror each message.
    R13: copier reads every --data answer by its type, a hidden one too, so a null or unreadable answer is
    refused before the tier is read."""
    if "dbt_billed_tier" in answers and answers["dbt_billed_tier"] is None:
        return ["dbt_billed_tier must be true or false"]
    cap = maximum_bytes_billed(answers)
    if cap is None:
        return [CAP_ERROR]
    timeout = query_timeout(answers)
    if timeout is None:
        return [TIMEOUT_ERROR]
    if not copier_bool(answers.get("dbt_billed_tier", False)):
        return []
    adapter = answers.get("dbt_adapter")
    if adapter not in BILLED_ADAPTERS:
        return [
            f"the billed tier supports bigquery and fabric in this release (duckdb for tests), not {adapter}"
        ]
    errors = []
    version = answers.get("dbt_adapter_version", "")
    if (
        adapter == "fabric"
        and isinstance(version, str)
        and EXACT_VERSION.fullmatch(version)
        and tuple(int(n) for n in version.split(".")) < FABRIC_MIN_ADAPTER
    ):
        errors.append(FABRIC_VERSION_ERROR)
    if not answers.get("dbt_ci_database"):
        errors.append("dbt_ci_database is needed for the billed tier")
    errors += prod_target_errors(
        answers.get("dbt_prod_targets", {}),
        answers.get("dbt_projects", ["."]),
        fabric_ci=str(answers.get("dbt_ci_database") or "")
        if adapter == "fabric"
        else None,
    )
    if adapter == "bigquery":
        if not LOCATION.match(str(answers.get("bigquery_location", ""))):
            errors.append(
                "bigquery_location must name the location of the production datasets, for example EU or us-east1"
            )
        if answers.get("bigquery_billing", "on-demand") == "on-demand" and cap <= 0:
            errors.append(CAP_ERROR)
    if adapter == "fabric":
        if not FABRIC_HOST.match(str(answers.get("fabric_sql_host", ""))):
            errors.append(FABRIC_HOST_ERROR)
        if not 1 <= timeout <= MAX_QUERY_TIMEOUT:
            errors.append(TIMEOUT_ERROR)
    return errors


ORCHESTRATIONS = ("self-hosted", "platform")
PLATFORM_PLANS = ("starter", "enterprise")  # D2: the Developer plan has no API
JOBS_SYNC = ("workflow", "manual")
# a lower-case host name with at least one dot: no scheme, path, port or trailing dot (D2)
PLATFORM_HOST = re.compile(
    r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+\Z"
)
# vendor facts §8: dbt Labs turns these URLs off on 2027-02-03
RETIRED_HOST = "getdbt.com"
PLATFORM_BILLED = (
    "orchestration platform runs the billed build in the dbt platform's own CI job:"
    " answer dbt_billed_tier false"
)
PLAN_ERROR = (
    "dbt_platform_plan must be starter or enterprise (the Developer plan has no API)"
)
HOST_ERROR = (
    "dbt_platform_host must be a lower-case host name such as ab123.us1.dbt.com,"
    " without https:// or a path"
)


def choice_error(name: str, value: object, choices: tuple[str, ...]) -> str:
    """copier's own refusal (9.18.2, unchanged in 9.19.1) of a str answer outside its choices (copier._user_data.Question._parse_answer),
    so validate() and copier print the same line (parity tests)."""
    return f"Invalid choice for '{name}': {str(value)!r} is not in {list(choices)}"


def is_platform(answers: dict) -> bool:
    return answers.get("orchestration", "self-hosted") == "platform"


def is_fabric_billed(answers: dict) -> bool:
    """The billed tier on fabric: the answers that get the Fabric CI risk record (design §6.5)."""
    return (
        copier_bool(answers.get("dbt_billed_tier", False))
        and answers.get("dbt_adapter") == "fabric"
    )


def platform_errors(answers: dict) -> list[str]:
    """dbt platform orchestration (v0.4.2, D2 and D3); the copier validators of questions.yml mirror each message.
    The answers are asked only under the platform, so a self-hosted repo's hidden answers are not checked, except
    dbt_jobs_sync: copier checks the choices of a hidden --data answer too."""
    sync = answers.get("dbt_jobs_sync", "manual")
    errors = (
        [] if sync in JOBS_SYNC else [choice_error("dbt_jobs_sync", sync, JOBS_SYNC)]
    )
    if not is_platform(answers):
        return errors
    if copier_bool(answers.get("dbt_billed_tier", False)):
        errors.append(PLATFORM_BILLED)
    plan = answers.get("dbt_platform_plan", "")
    projects = answers.get("dbt_projects", ["."])
    if plan not in PLATFORM_PLANS:
        errors.append(PLAN_ERROR)
    elif plan == "starter" and isinstance(projects, list) and len(projects) > 1:
        errors.append(
            f"dbt platform Starter allows one project, and dbt_projects lists"
            f" {len(projects)}: use Enterprise, or one dbt project"
        )
    host = answers.get("dbt_platform_host", "")
    if not isinstance(host, str) or not PLATFORM_HOST.match(host):
        errors.append(HOST_ERROR)
    elif host == RETIRED_HOST or host.endswith(f".{RETIRED_HOST}"):
        errors.append(
            f"dbt_platform_host {host} is a getdbt.com address, which dbt Labs turns off"
            " on 2027-02-03: use the access URL in your account settings, for example"
            " ab123.us1.dbt.com"
        )
    return errors


# the team's own pins, in the A12 order after the pre-commit hook rev: the two locks, then requirements*.txt
LOCKS = ("uv.lock", "poetry.lock")
REQUIREMENT_PIN = re.compile(
    r"^\s*(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*==\s*(?P<version>[^\s;#]+)"
)
DBT_PROJECT = "dbt_project.yml"
PROFILES = "profiles.yml"
# require-dbt-version that names one exact version: "1.10.13", "==1.10.13" or a one-item list of either
EXACT_REQUIRE = re.compile(r"(?:==\s*)?v?(?P<version>\d+\.\d+\.\d+)")


def _dist(name: str) -> str:
    """PEP 503 normalised distribution name: dbt_core, DBT.Core and dbt-core are one package."""
    return re.sub(r"[-_.]+", "-", name).lower()


def _pin(version: object) -> str | None:
    """An exact X.Y.Z, without a leading v. A prerelease (rc, a, b, dev) is never a pin (research §1.1)."""
    v = str(version).strip().removeprefix("v")
    return v if EXACT_VERSION.fullmatch(v) else None


def _locked(dest: Path, dist: str) -> list[tuple[str, str]]:
    """Every (source file, version) that a lock or a requirements*.txt `==` line gives for `dist`, in A12 order."""
    found: list[tuple[str, str]] = []
    for name in LOCKS:
        path = dest / name
        if not path.is_file():
            continue
        try:
            packages = tomllib.loads(path.read_text()).get("package") or []
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            continue  # a lock we cannot read names nothing; the skill still asks or falls back
        found += [
            (name, str(p["version"]))
            for p in packages
            if isinstance(p, dict)
            and _dist(str(p.get("name", ""))) == dist
            and "version" in p
        ]
    for path in sorted(dest.glob("requirements*.txt")):
        for line in path.read_text(errors="replace").splitlines():
            m = REQUIREMENT_PIN.match(line)
            if m and _dist(m["name"]) == dist:
                found.append((path.name, m["version"]))
    return found


def team_pin(
    dest: Path,
    dist: str,
    hook_ids: tuple[str, ...] = (),
    notes: list[str] | None = None,
    precommit: dict | None = None,
) -> tuple[str, str] | None:
    """The team's own exact version of `dist` and where it came from (A12): the rev of a pre-commit repo with one
    of `hook_ids`, then uv.lock, poetry.lock and requirements*.txt. team_precommit drops the scaffold: blocks, so
    the scaffold's own hooks never count as the team's. A source that gives no exact release is skipped, and named
    in `notes` when it is given (L2). `precommit`: team_precommit(dest), when the caller read it already."""
    if precommit is None:
        precommit = team_precommit(dest)
    candidates = [
        (PRECOMMIT, str(repo.get("rev", "")))
        for repo in precommit.get("repos") or []
        if isinstance(repo, dict)
        # a `repo: local` or `meta` hook has no rev: it names no version, so it is not a source (plan F7)
        and repo.get("repo") not in ("local", "meta")
        and {h.get("id") for h in repo.get("hooks") or [] if isinstance(h, dict)}
        & set(hook_ids)
    ]
    for source, version in [*candidates, *_locked(dest, _dist(dist))]:
        if v := _pin(version):
            return v, source
        if notes is not None:
            notes.append(f"{source} pins {dist} {version}, not an exact X.Y.Z; skipped")
    return None


def dbt_projects_in(dest: Path) -> list[str]:
    """The folders of the tracked dbt_project.yml files, `.` for the root, sorted. dbt_packages/ is git-ignored,
    so installed packages never count. [] when dest is not a git repo (S29)."""
    r = git(dest, "ls-files", "-z", "--", f"*{DBT_PROJECT}", DBT_PROJECT, check=False)
    if r.returncode != 0:
        return []
    folders = {
        str(Path(f).parent)
        for f in r.stdout.split("\0")
        if Path(f).name == DBT_PROJECT and "dbt_packages" not in Path(f).parts
    }
    return sorted(folders)


def dbt_mesh(dest: Path, projects: list[str]) -> bool:
    """A project lists upstream projects in its dependencies.yml: the gates then parse with dbt-loom."""
    return any(
        _yaml_file(dest / p / "dependencies.yml").get("projects") for p in projects
    )


def _yaml_file(path: Path) -> dict:
    try:
        loaded = yaml.safe_load(path.read_text()) if path.is_file() else None
    except (yaml.YAMLError, UnicodeDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _profiles_adapter(dest: Path, projects: list[str]) -> str | None:
    """The `type:` of the first output of a committed profiles.yml (root first, then each project folder). The
    profile that a dbt_project.yml `profile:` names comes before the others (Task 8 review M3)."""
    tracked = set(git(dest, "ls-files", "-z", check=False).stdout.split("\0"))
    named = {str(_yaml_file(dest / p / DBT_PROJECT).get("profile")) for p in projects}
    for folder in [".", *projects]:
        rel = str(Path(folder) / PROFILES)
        if rel not in tracked:
            continue
        candidates = [
            (name, outputs)
            for name, profile in _yaml_file(dest / rel).items()
            if name != "config"
            and isinstance(profile, dict)
            and isinstance(outputs := profile.get("outputs"), dict)
            and outputs
        ]
        if not candidates:
            continue
        _, outputs = next((c for c in candidates if str(c[0]) in named), candidates[0])
        first = next(iter(outputs.values()))
        adapter = first.get("type") if isinstance(first, dict) else None
        return adapter if adapter in DBT_ADAPTERS else None
    return None


def _required_dbt_version(dest: Path, projects: list[str]) -> str | None:
    """A require-dbt-version that names one exact version, the same in every project that sets one."""
    versions = set()
    for folder in projects:
        req = _yaml_file(dest / folder / DBT_PROJECT).get("require-dbt-version")
        if req is None:
            continue
        items = req if isinstance(req, list) else [req]
        m = EXACT_REQUIRE.fullmatch(str(items[0]).strip()) if len(items) == 1 else None
        if not m:
            return None  # a range: the skill asks
        versions.add(m["version"])
    return versions.pop() if len(versions) == 1 else None


def detect_dbt(dest: Path) -> dict | None:
    """The dbt answers an adopt can propose (Task 8): the team's pins first, then the scaffold pins. None without a
    tracked dbt project. A None value means the skill asks, and its `sources` entry is None too (review M5).
    `notes` names each team pin that was skipped, and an adapter choice it could not make (L2): the adopt skill
    prints them. Files only: no network."""
    projects = dbt_projects_in(dest)
    if not projects:
        return None
    sources: dict[str, str | None] = {}
    notes: list[str] = []
    precommit = team_precommit(dest)  # read once (Task 8 review M6)

    def team(key: str, pin: tuple[str, str] | None) -> str | None:
        sources[key] = f"team {pin[1]}" if pin else None
        return pin[0] if pin else None

    def or_scaffold(key: str, pin: tuple[str, str] | None, scaffold: str) -> str:
        if pin:
            sources[key] = f"team {pin[1]}"
            return pin[0]
        sources[key] = "scaffold pin"
        return PINS[scaffold]["default"]

    # L1: one pinned adapter wins; among several, profiles.yml decides, else the skill asks
    pinned = {
        a: pin
        for a in sorted(DBT_ADAPTERS)
        if (pin := team_pin(dest, f"dbt-{a}", notes=notes, precommit=precommit))
    }
    profiles_adapter = _profiles_adapter(dest, projects)
    adapter, adapter_pin = None, None
    if len(pinned) == 1:
        adapter, adapter_pin = next(iter(pinned.items()))
    elif profiles_adapter in pinned:
        adapter, adapter_pin = profiles_adapter, pinned[profiles_adapter]
    elif pinned:
        notes.append(
            f"several adapters pinned ({', '.join(pinned)}) and {PROFILES} does not decide"
        )
    else:
        adapter = profiles_adapter
    adapter_version = team("dbt_adapter_version", adapter_pin)

    dbt_version = team(
        "dbt_version", team_pin(dest, "dbt-core", notes=notes, precommit=precommit)
    )
    if dbt_version is None and (required := _required_dbt_version(dest, projects)):
        dbt_version = required
        sources["dbt_version"] = f"team {DBT_PROJECT} require-dbt-version"

    hooks = {
        h.get("id")
        for r in precommit.get("repos") or []
        if isinstance(r, dict)
        for h in r.get("hooks") or []
        if isinstance(h, dict)
    }
    # a team pin of shandy-sqlfmt in a lock or in requirements*.txt (A12 sources; Task 8 review M1)
    sqlfmt = "sqlfmt" in hooks or bool(_locked(dest, "shandy-sqlfmt"))
    if sqlfmt:
        formatter_pin = team_pin(dest, "shandy-sqlfmt", ("sqlfmt",), notes, precommit)
    else:
        formatter_pin = team_pin(
            dest, "sqlfluff", ("sqlfluff-lint", "sqlfluff-fix"), notes, precommit
        )

    deps = [_yaml_file(dest / p / "dependencies.yml") for p in projects]
    return {
        "dbt_projects": projects,
        "dbt_adapter": adapter,
        "dbt_version": dbt_version,
        "dbt_adapter_version": adapter_version,
        "dbt_bouncer_version": or_scaffold(
            "dbt_bouncer_version",
            # R2 (A12): the rev of the team's dbt-bouncer hook first, as for the formatter
            team_pin(dest, "dbt-bouncer", ("dbt-bouncer",), notes, precommit),
            "dbt_bouncer_pin",
        ),
        "sql_formatter": "sqlfmt" if sqlfmt else "sqlfluff",
        "sql_formatter_version": or_scaffold(
            "sql_formatter_version",
            formatter_pin,
            "sqlfmt_pin" if sqlfmt else "sqlfluff_pin",
        ),
        "mesh": dbt_mesh(dest, projects),
        "packages": any(d.get("packages") for d in deps)
        or any((dest / p / "packages.yml").is_file() for p in projects),
        "sources": sources,
        "notes": notes,
        # v0.6.0: Hardening 35 and 14. Read here for the skill; adopt reads them again for its plan and record
        "sqlfluff_hooks": _sqlfluff_ids(precommit),
        "ci_workflows": dbt_ci_workflows(dest),
    }


def detect_base_branch(dest: Path) -> str | None:
    """Spec §2.2 practice 5: the remote's default branch, from refs/remotes/origin/HEAD. None when git does not
    know it (no remote, or a shallow single-branch fetch): then the skill asks (plan R5)."""
    r = git(
        dest,
        "symbolic-ref",
        "--quiet",
        "--short",
        "refs/remotes/origin/HEAD",
        check=False,
    )
    name = r.stdout.strip().removeprefix("origin/")
    return (
        name if r.returncode == 0 and name and base_branch_error(name) is None else None
    )


def unborn_branch(dest: Path) -> str:
    """The branch the first commit of a fresh `git init` lands on: the base of a new project (plan R5)."""
    return git(dest, "symbolic-ref", "--short", "HEAD").stdout.strip()


ANSWERS_FILE = ".copier-answers.scaffold.yml"  # D20
LEGACY_ANSWERS_FILE = ".copier-answers.yml"  # v0.1.x: means "migrate", never "adopt"
BASELINE = ".scaffold/guard.baseline"  # one rule with guard.BASELINE and migrate.BASELINE (parity tests)
ADOPTION_RECORD = "adopt-project-scaffold"  # <decisions_dir>/NNNN-adopt-project-scaffold.md (spec §2.2 practice 6)
MIGRATION_RECORD = "scaffold-migration-record"  # written by migrate.py practices when no adoption record exists
ADD_PACK_RECORD = "scaffold-add-pack"  # <decisions_dir>/NNNN-scaffold-add-pack-<pack>.md (Task 10), framework too
# <decisions_dir>/NNNN-scaffold-warehouse-egress.md: the billed tier's egress record (A35), framework too
WAREHOUSE_RECORD = "scaffold-warehouse-egress"
# <decisions_dir>/NNNN-scaffold-platform-egress.md: the platform's egress record (D11), framework too
PLATFORM_RECORD = "scaffold-platform-egress"
# <decisions_dir>/NNNN-scaffold-fabric-ci-risk.md: the Fabric CI risk record (v0.5.0, design §6.5), framework too.
# The warehouse script's self-check reads its status (RISK_SUFFIX in dbt_warehouse.py).
RISK_RECORD = "scaffold-fabric-ci-risk"
# P3: the warehouse script's DENY_SET, in the same order (parity test in tests/test_dbt_warehouse.py).
# R-AA: EXECUTE is left out on purpose. A database-wide DENY EXECUTE is untested on Fabric. The risk record names it.
DENY_SET: tuple[str, ...] = (
    "ALTER",
    "CREATE SCHEMA",
    "CREATE TABLE",
    "CREATE VIEW",
    "DELETE",
    "INSERT",
    "UPDATE",
)
RECORD_NUMBER = re.compile(r"^(\d{3,})-")


def next_record_number(folder: Path, *more: Path) -> str:
    """One more than the highest leading number of the *.md records in the folder(s), at least four digits (R8).

    `more`: further folders that count as one with `folder` (the preview's render of the decisions folder)."""
    names = [f.name for d in (folder, *more) if d.is_dir() for f in d.glob("*.md")]
    found = [m[1] for n in names if (m := RECORD_NUMBER.match(n))]
    width = max([4, *(len(n) for n in found)])
    return str(max([0, *(int(n) for n in found)]) + 1).zfill(width)


def today() -> str:
    return datetime.now().astimezone().date().isoformat()


def baseline_entries(path: Path) -> int:
    lines = path.read_text().splitlines() if path.is_file() else []
    return sum(
        int(ln.split("\t")[3]) for ln in lines if ln.strip() and not ln.startswith("#")
    )


# final review I2: a required check is red on every pull request while the risk record is proposed, also on the
# pull request that accepts it
FABRIC_REQUIRED_CHECK = (
    " Make it required only after the team accepts the Fabric CI risk record. While that record is `proposed`,"
    " the check fails on every pull request."
)
# v0.5.1 review M1, M2: the lakehouse DENY. The guide (contract test), the egress record and the risk record use
# these words. Microsoft Learn ("What is the SQL analytics endpoint for a lakehouse?") says the endpoint is read-only
# for table data, but it allows views, functions and stored procedures. The DENY on the endpoint is untested.
LAKEHOUSE_DENY = (
    "A lakehouse in the workspace has a SQL endpoint too. A lakehouse SQL endpoint refuses table writes through"
    " T-SQL, but it allows views, functions and stored procedures. So connect to the SQL endpoint of each lakehouse"
    " in the workspace, and run the lakehouse DENY once:"
    " `DENY ALTER, CREATE SCHEMA, CREATE VIEW ON DATABASE::<lakehouse> TO [<CI app>]`. The set covers what dbt"
    " writes there: a schema and a view. The scaffold did not test a DENY on a lakehouse SQL endpoint. It is an"
    " inference that Fabric accepts it there and that the Contributor role reaches the endpoint. The self-check"
    " does not read a lakehouse SQL endpoint."
)


# Hardening 52: a required status check needs branch protection or a ruleset. Finance's private repository on
# GitHub Free got HTTP 403 on both routes: "Upgrade to GitHub Pro or make this repository public". GitHub's pages
# on protected branches and rulesets do not state the plan rule in their body text. INTERNAL is an inference: an
# internal repository exists only in a GitHub Enterprise organization, so branch protection is available there.
BRANCH_PROTECTION: dict[str | None, str] = {
    "PUBLIC": "The repository is public, so branch protection and rulesets are available on every GitHub plan.",
    "INTERNAL": (
        "The repository is internal, so it belongs to a GitHub Enterprise organization, where branch protection"
        " is available."
    ),
    "PRIVATE": (
        "The repository is private. On GitHub Free, a private repository has no branch protection or rulesets,"
        " and the API answers HTTP 403. A private repository needs GitHub Pro (personal account), or GitHub Team"
        " or Enterprise (organization)."
    ),
    None: (
        "Branch protection needs a public repository, or a paid GitHub plan for a private one: GitHub Pro"
        " (personal account), or GitHub Team or Enterprise (organization). Check the visibility in the"
        " repository settings on GitHub."
    ),
}


def open_decisions(answers: dict, visibility: str | None = None) -> list[str]:
    """The team decisions the scaffold cannot take (spec §2.2 practices 3 and 6). `visibility`: the repository's
    visibility on GitHub, from `repo_visibility`. None (unknown) gives the generic branch-protection sentence."""
    base = answers["base_branch"]
    decisions = [
        f"Whether `scaffold-ci` becomes a required status check on `{base}` (branch protection). Open. "
        + BRANCH_PROTECTION[visibility]
    ]
    if copier_bool(answers.get("dbt_billed_tier", False)):
        decisions.append(
            f"Whether `scaffold-dbt-warehouse` becomes a required status check on `{base}`. Open."
            + (FABRIC_REQUIRED_CHECK if is_fabric_billed(answers) else "")
        )
    if is_fabric_billed(
        answers
    ):  # design §6.5: a fixed line, the record's number is not known here
        folder = answers.get("decisions_dir", DEFAULT_DECISIONS_DIR)
        decisions.append(
            f"Whether the team accepts the Fabric CI risk ({folder}/NNNN-{RISK_RECORD}.md)."
            " Open: the billed build waits for it."
        )
    if is_platform(answers):
        decisions.append(
            f"Whether `scaffold-dbt-jobs` (the plan job) becomes a required status check on `{base}`. Open."
        )
    return decisions


def adoption_record(
    answers: dict,
    number: str,
    entries: int,
    date: str,
    *,
    new: bool,
    exclude: str = "not needed",
    dbt: dict | None = None,
    pr_templates: list[str] | None = None,
    visibility: str | None = None,
) -> str:
    """`dbt` (the dbt pack): its `sources` and `baselines`, from adopt (S31); None without the pack.
    `pr_templates`: the team templates that adopt found (Hardening 34). `visibility`: the repository's visibility
    on GitHub, or None when the script could not read it (Hardening 52)."""
    packs = ", ".join(answers.get("packs") or []) or "none (core only)"
    how = (
        "This project was started from project-scaffold."
        if new
        else "project-scaffold was adopted into this existing repository."
    )
    return "\n".join(
        [
            f"# {number} — Adopt project-scaffold ({date}, scaffold.py)",
            "",
            "**Status:** proposed — the team confirms the open decisions below",
            "**Supersedes:** —",
            "**Spec:** project-scaffold, `docs/scaffold/about.md`",
            "",
            "## Context",
            "",
            (
                f"{how} From now on the scaffold judges only what changes after adoption: the guard baseline records"
                " the suppressions that exist today, and the ratchet stops that debt from growing."
            ),
            "",
            "## Choice",
            "",
            f"- Packs: {packs}.",
            (
                f"- Base branch: `{answers['base_branch']}`. The reviewer, the guard ratchet and `scaffold-ci.yml`"
                " compare with it."
            ),
            (
                f"- Guard baseline: `{BASELINE}`, {entries} baselined suppression(s). It never grows;"
                " `make scaffold-guard-prune` removes fixed debt."
            ),
            # manual: the instruction rides along, so the team can still apply it after the adopt run is gone
            f"- Pre-commit exclude for scaffold-owned files: {exclude}",
            *pr_template_record_lines(answers, pr_templates or []),
            *(dbt_record_lines(answers, dbt) if dbt is not None else []),
            "",
            "## Open team decisions",
            "",
            *(f"- {d}" for d in open_decisions(answers, visibility)),
            "",
            "## Consequences accepted",
            "",
            "- The team's own CI and `make ci` stay as they are; `scaffold-ci.yml` runs next to them.",
            "- Existing tests are not retrofitted with mutation evidence; new and changed tests carry it, except for code in slim paths.",
            "",
        ]
    )


def write_guard_baseline(dest: Path) -> int:
    """Spec §2.2 practice 2: adopt always writes the baseline, even an empty one, through the rendered target."""
    subprocess.run(
        ["make", "scaffold-guard-baseline"],
        cwd=dest,
        capture_output=True,
        text=True,
        check=True,
    )
    return baseline_entries(dest / BASELINE)


# --- the dbt pack's framework files (spec §3.4, §3.8, A15, A18): created only when missing, never rendered ---------
BOUNCER_CONFIG = (
    "dbt-bouncer.yml"  # one rule with dbt_gates.BOUNCER_CONFIG (parity test)
)
BOUNCER_BASELINE = (
    ".dbt-bouncer-baseline.json"  # one rule with dbt_gates.BASELINE_FILE (parity test)
)
SQLFLUFF_CONFIG = ".sqlfluff"
# S32: one table with dbt_gates.SQLFLUFF_DIALECT (parity test). Decision 0005 P5: sqlfluff has no fabric dialect
SQLFLUFF_DIALECT = {
    "bigquery": "bigquery",
    "snowflake": "snowflake",
    "databricks": "databricks",
    "postgres": "postgres",
    "duckdb": "duckdb",
    "fabric": "tsql",
}
FRAMEWORK_HEADER = "# Written once by project-scaffold adopt (framework file). The team owns it from now on."
# spec §3.8 "Every model has a description"
BOUNCER_SEED = f"""{FRAMEWORK_HEADER}
dbt_artifacts_dir: target
manifest_checks:
  - name: check_model_description_populated
"""
# spec §3.4, A20, 0005 P8. S33: one placeholder and str.replace, so the Jinja braces stay literal
SQLFLUFF_SEED = (
    FRAMEWORK_HEADER
    + """
[sqlfluff]
templater = jinja
dialect = @DIALECT@
ignore = templating
@MACROS@
[sqlfluff:templater:jinja:macros]
env_var_stub = {% macro env_var(k, d='') %}{{ d or 'env' }}{% endmacro %}
"""
)
SQLFLUFF_MACROS = "\n[sqlfluff:templater:jinja]\nload_macros_from_path = macros\n"


def sqlfluff_seed(dialect: str, has_macros: bool) -> str:
    """The seed .sqlfluff for one project. Hardening 42 (a): sqlfluff 4.3.0 crashes (exit 1, a traceback) when
    load_macros_from_path names a missing folder, so the line is there only when the project has macros/."""
    return SQLFLUFF_SEED.replace("@DIALECT@", dialect).replace(
        "@MACROS@", SQLFLUFF_MACROS if has_macros else ""
    )


BOUNCER_BASELINE_TARGET = "scaffold-dbt-bouncer-baseline"
DBT_DIR = (
    ".scaffold/dbt/"  # the gates write profiles.yml there: it must stay ignored (S30)
)


def _in(project: str, name: str) -> str:
    return (Path(project) / name).as_posix()


def dbt_refusal(dest: Path, answers: dict, *, adding: bool = True) -> str | None:
    """The dbt pack's preconditions at adopt and add-pack (Task 9), before any side effect; None means go.
    The `.scaffold/dbt/` ignore check needs the render: dbt_ignore_refusal (S30). `adding` False (the change
    mode, A36): the pack is installed, so its bouncer baselines exist and are not checked."""
    projects = answers.get("dbt_projects", ["."])
    for p in projects:
        if not (dest / p / DBT_PROJECT).is_file():
            return f"dbt_projects lists {p}, but {_in(p, DBT_PROJECT)} does not exist"
    if answers.get("engine") == "v2-oss":
        for p in projects:
            if _yaml_file(dest / p / "dependencies.yml").get("projects"):
                return (
                    f"engine v2-oss cannot resolve cross-project refs ({_in(p, 'dependencies.yml')} lists projects):"
                    " use engine v1, whose gates resolve them through dbt-loom"
                )
    if copier_bool(answers.get("dbt_billed_tier", False)) and dbt_mesh(dest, projects):
        return (
            "the billed tier does not support dbt mesh (cross-project refs) in this release:"
            " answer dbt_billed_tier false, and the free gates still run"
        )
    if is_platform(answers) and dbt_mesh(dest, projects):
        return PLATFORM_MESH
    if err := bouncer_floor_error(answers.get("dbt_bouncer_version")):
        return err
    for p in projects if adding else []:
        if (dest / p / BOUNCER_BASELINE).exists():
            return (
                f"{_in(p, BOUNCER_BASELINE)} already exists: the dbt pack takes each bouncer baseline once"
                " (remove it only if an aborted run left it)"
            )
    return None


def dbt_pin_argvs(answers: dict, mesh: bool = False) -> list[list[str]]:
    """R1 (spec §3.1 trial resolve): each pinned tool the gates run, in the argv shape of dbt_gates.dbt_argv,
    bouncer_argv and formatter_tool (parity test), with --version: uvx resolves and installs it, and runs nothing.
    `mesh`: the gates add dbt-loom on v1 (plan F6). Under the platform, dbt-jobs-as-code is a fourth tool."""
    if answers.get("engine") == "v2-oss":
        dbt = [
            "uvx",
            "--python",
            DBT_TOOL_PYTHON,
            "--from",
            f"dbt-oss=={answers['dbt_version']}",
            "dbt",
        ]
    else:
        loom = (
            ["--with", f"dbt-loom=={PINS['dbt_loom_pin']['default']}"] if mesh else []
        )
        duck = (  # R-AC: dbt_gates.dbt_argv pins DuckDB on the duckdb adapter
            ["--with", f"duckdb=={PINS['duckdb_pin']['default']}"]
            if answers.get("dbt_adapter") == "duckdb"
            else []
        )
        dbt = [
            "uvx",
            "--python",
            DBT_TOOL_PYTHON,
            "--from",
            f"dbt-core=={answers['dbt_version']}",
            "--with",
            f"dbt-{answers['dbt_adapter']}=={answers['dbt_adapter_version']}",
            *loom,
            *duck,
            "dbt",
        ]
    bouncer = [
        "uvx",
        "--python",
        DBT_TOOL_PYTHON,
        "--from",
        f"dbt-bouncer=={answers['dbt_bouncer_version']}",
        "dbt-bouncer",
    ]
    v = answers["sql_formatter_version"]
    if answers.get("sql_formatter") == "sqlfmt":
        formatter = [
            "uvx",
            "--python",
            DBT_TOOL_PYTHON,
            "--from",
            f"shandy-sqlfmt[jinjafmt]=={v}",
            "sqlfmt",
        ]
    else:
        formatter = [
            "uvx",
            "--python",
            DBT_TOOL_PYTHON,
            "--from",
            f"sqlfluff=={v}",
            "sqlfluff",
        ]
    tools = [dbt, bouncer, formatter]
    if is_platform(answers):  # D6: the jobs script runs dbt-jobs-as-code
        tools.append(
            [
                "uvx",
                "--python",
                DBT_TOOL_PYTHON,
                "--from",
                f"dbt-jobs-as-code=={PINS['dbt_jobs_as_code_pin']['default']}",
                "dbt-jobs-as-code",
            ]
        )
    return [[*argv, "--version"] for argv in tools]


PIN_TAIL = 8  # the resolver's explanation; uv prints it in the last lines


def _run_pin(argv: list[str], cwd: Path) -> subprocess.CompletedProcess:
    env = {**os.environ, "DBT_SEND_ANONYMOUS_USAGE_STATS": "false", "NO_COLOR": "1"}
    try:
        return subprocess.run(
            argv, cwd=cwd, env=env, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as e:  # no uvx: the same line as the gates' runner
        return subprocess.CompletedProcess(
            argv, 127, f"cannot run {argv[0]}: {e.strerror}", ""
        )


PIN_RUN = _run_pin  # the unit tests replace it: they never reach the network


def dbt_pin_refusal(answers: dict, run=None, mesh: bool = False) -> str | None:
    """R1: every answered pin installs, before any write. Network, like the uvx copier render. The check runs in a
    scratch folder, so no tool reads the team's files. None means go."""
    run = run or PIN_RUN
    failures = []
    with tempfile.TemporaryDirectory(prefix="scaffold-pins-") as tmp:
        for argv in dbt_pin_argvs(answers, mesh):
            r = run(argv, Path(tmp))
            if r.returncode:
                out = f"{r.stdout or ''}{r.stderr or ''}".strip().splitlines()[
                    -PIN_TAIL:
                ]
                failures.append(
                    "\n".join(
                        [
                            f"{' '.join(argv)} failed (exit {r.returncode}):",
                            *(f"  {ln}" for ln in out),
                        ]
                    )
                )
    if not failures:
        return None
    return (
        "the dbt pins do not install: "
        + "\n".join(failures)
        + "\nPick versions that install together, then run the command again"
    )


def merged_managed(rendered: Path, dest: Path, rel: str) -> str | None:
    """The text a managed file has after copier's sync task: the team's file with the render's blocks in it."""
    sync_blocks = rendered / "scripts/scaffold/sync_blocks.py"
    if not sync_blocks.is_file():
        return None
    sb = _load(sync_blocks, "preview_sync_blocks")
    for t in sb.TARGETS:
        source = rendered / sb.BLOCKS / (t.source + getattr(sb, "SUFFIX", ""))
        if t.path != rel or not source.is_file():
            continue
        old = _read_managed(sb, dest / t.path)
        parts = sb.parse_source(source.read_text(), t.source)
        preamble = parts.pop(sb.PREAMBLE, None)
        return sb.apply(
            old if old is not None else (preamble + "\n" if preamble else ""),
            t,
            parts,
        )[0]
    return None


def dbt_ignore_refusal(rendered: Path, dest: Path) -> str | None:
    """S30: git ignores `.scaffold/dbt/` once the render's .gitignore block is in. Checked in a scratch repo with
    that .gitignore (and the team's .scaffold/.gitignore, which can un-ignore it): dest itself is unchanged yet."""
    gitignore = merged_managed(rendered, dest, ".gitignore") or ""
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        git(scratch, "init", "-q")
        (scratch / ".gitignore").write_text(gitignore)
        if (dest / ".scaffold/.gitignore").is_file():
            (scratch / ".scaffold").mkdir()
            shutil.copy2(
                dest / ".scaffold/.gitignore", scratch / ".scaffold/.gitignore"
            )
        probe = f"{DBT_DIR}profiles.yml"
        if (
            git(
                scratch, "check-ignore", "-q", "--no-index", probe, check=False
            ).returncode
            == 0
        ):
            return None
    return (
        f"git would not ignore {DBT_DIR} after the render (check .gitignore and .scaffold/.gitignore for a rule that"
        f" un-ignores it): the dbt gates write a generated profiles.yml there, which must never be committed"
    )


# N2: every file sqlfluff reads its config from, and the section that makes it a sqlfluff config (None: any)
SQLFLUFF_CONFIGS = {
    "setup.cfg": re.compile(r"^\[sqlfluff", re.MULTILINE),
    "tox.ini": re.compile(r"^\[sqlfluff", re.MULTILINE),
    "pep8.ini": re.compile(r"^\[sqlfluff", re.MULTILINE),
    SQLFLUFF_CONFIG: None,
    "pyproject.toml": re.compile(r"^\[tool\.sqlfluff", re.MULTILINE),
}


def sqlfluff_config(dest: Path, project: str) -> str | None:
    """The team's sqlfluff config that applies to the project, or None. sqlfluff reads the files above in each
    folder from the project up to the repo root and nests them, so a seed would override any of them."""
    folder = Path(project)
    for d in [folder, *folder.parents]:
        for name, section in SQLFLUFF_CONFIGS.items():
            path = dest / d / name
            if path.is_file() and (
                section is None or section.search(path.read_text(errors="replace"))
            ):
                return (d / name).as_posix()
    return None


def _dbt_seeds(dest: Path, answers: dict) -> dict[str, str]:
    """The per-project framework files the team does not have yet: path -> text."""
    seeds: dict[str, str] = {}
    for p in answers["dbt_projects"]:
        files = {BOUNCER_CONFIG: BOUNCER_SEED}
        if (
            answers.get("sql_formatter") == "sqlfluff"
            and sqlfluff_config(dest, p) is None
        ):
            files[SQLFLUFF_CONFIG] = sqlfluff_seed(
                SQLFLUFF_DIALECT[answers["dbt_adapter"]],
                (dest / p / "macros").is_dir(),
            )
        for name, text in files.items():
            if not (dest / p / name).exists():
                seeds[_in(p, name)] = text
    return seeds


def dbt_framework_plan(dest: Path, answers: dict) -> list[str]:
    """What write_dbt_framework creates, and the guard rebaseline before it (A18)."""
    return [
        f"framework edit    {BASELINE} (rebaselined for pack dbt)",
        *(f"framework create  {rel}" for rel in _dbt_seeds(dest, answers)),
        *(
            f"framework create  {_in(p, BOUNCER_BASELINE)}"
            for p in answers["dbt_projects"]
        ),
    ]


def take_bouncer_baselines(dest: Path) -> None:
    """The rendered target (dbt_gates.py bouncer-baseline): network for uvx, and a dbt parse per project."""
    subprocess.run(
        ["make", BOUNCER_BASELINE_TARGET],
        cwd=dest,
        capture_output=True,
        text=True,
        check=True,
    )


def rebaseline_guard(dest: Path, pack: str) -> None:
    """A18: the pack's rules replace the core rule for their extensions, so the guard baseline moves that debt to
    them and gets the `# rebaselined for pack <pack>` line that ratchet case 4b accepts."""
    subprocess.run(
        [
            "uv",
            "run",
            "--script",
            "scripts/scaffold/guard.py",
            "--rebaseline-pack",
            pack,
        ],
        cwd=dest,
        capture_output=True,
        text=True,
        check=True,
    )


def write_dbt_seeds(dest: Path, answers: dict) -> list[str]:
    """The missing dbt-bouncer.yml (and, where no sqlfluff config applies, .sqlfluff) per project."""
    seeds = _dbt_seeds(dest, answers)
    for rel, text in seeds.items():
        (dest / rel).write_text(text)
    return list(seeds)


def write_dbt_framework(dest: Path, answers: dict) -> list[str]:
    """The missing dbt-bouncer.yml (and, for a sqlfluff team, .sqlfluff) per project, then the bouncer baselines.
    A team file at these paths stays the team's. Returns the paths it wrote; a failed make raises
    CalledProcessError after the config files exist."""
    seeds = write_dbt_seeds(dest, answers)
    take_bouncer_baselines(dest)
    return [
        *seeds,
        *(
            _in(p, BOUNCER_BASELINE)
            for p in answers["dbt_projects"]
            if (dest / p / BOUNCER_BASELINE).is_file()
        ),
    ]


def bouncer_failures(dest: Path, project: str) -> int:
    """The baselined failures of one project: the rule of the rendered guard.bouncer_total. N4: a file without a
    `failures` list is a ValueError that names it, so adopt and add-pack exit 3 instead of a traceback."""
    rel = _in(project, BOUNCER_BASELINE)
    try:
        failures = json.loads((dest / rel).read_text())["failures"]
        if not isinstance(failures, list):
            raise TypeError(f"failures is a {type(failures).__name__}, not a list")
    except (ValueError, KeyError, TypeError) as e:
        raise ValueError(
            f"{rel} is not a dbt-bouncer baseline ({type(e).__name__}: {e}); check the output of"
            f" make {BOUNCER_BASELINE_TARGET}"
        ) from e
    return len(failures)


def dbt_sources(dest: Path, answers: dict) -> dict[str, str]:
    """S31: where each tool version came from. detect_dbt's source when the answer is the detected value (for the
    adapter and the formatter, of the same tool), else `answer`. Read before copier writes anything."""
    found = detect_dbt(dest) or {}
    tool = {
        "dbt_adapter_version": "dbt_adapter",
        "sql_formatter_version": "sql_formatter",
    }
    sources: dict[str, str] = {}
    for key in DBT_VERSION_ANSWERS:
        source = (found.get("sources") or {}).get(key)
        same = found.get(key) == answers.get(key) and (
            key not in tool or found.get(tool[key]) == answers.get(tool[key])
        )
        sources[key] = source if source and same else "answer"
    return sources


def _names(items: list[str], quote: str = "`") -> str:
    return ", ".join(f"{quote}{i}{quote}" for i in items)


def _record_command(command: str) -> str:
    """`dbt build` stays one code span. `make ci (runs dbt test)` becomes `make ci` (runs `dbt test`)."""
    if m := re.fullmatch(r"(?P<make>make \S+) \(runs (?P<runs>.+)\)", command):
        return f"`{m['make']}` (runs {_names(m['runs'].split(', '))})"
    return f"`{command}`"


def skips_lint_hook(answers: dict) -> bool:
    return answers.get("sql_formatter") == "sqlfluff" and not copier_bool(
        answers.get("dbt_lint_hook", True)
    )


def pr_template_record_lines(answers: dict, templates: list[str]) -> list[str]:
    """Hardening 34: the record names the team templates. Without the block, it says why the scaffold adds none.
    With the block (a file at the managed path), it names the other templates (review Minor 4)."""
    if copier_bool(answers.get("pr_template_block", True)):
        if not templates:
            return []
        return [
            (
                f"- Pull request template: the scaffold block is in `{PR_TEMPLATE}`. The team also keeps"
                f" {_names(templates)}. The team checks which template GitHub shows."
            )
        ]
    none = (
        f"The scaffold adds no `{PR_TEMPLATE}` and no `scaffold:core` checklist block."
    )
    keep = "The answer `pr_template_block: false` keeps this at each update."
    if templates and all(t.endswith("/") for t in templates):
        # review Minor 3: GitHub's docs say a folder template is chosen by query parameter, not which one wins
        return [
            (
                f"- Pull request template: the team keeps its own templates ({_names(templates)}), chosen with the"
                f" `template` query parameter. {none} So the team's set of templates stays as it is. {keep}"
            )
        ]
    kept = (
        f"its own ({_names(templates)})"
        if templates
        else "its own (`pr_template_block` is false)"
    )
    return [
        (
            f"- Pull request template: the team keeps {kept}. GitHub shows one template only, so the scaffold adds no"
            f" `{PR_TEMPLATE}` and no `scaffold:core` checklist block. {keep}"
        )
    ]


def lint_hook_record_lines(answers: dict, hooks: list[str]) -> list[str]:
    """Hardening 35: the record says why the scaffold-dbt-lint commit hook is not there."""
    if not skips_lint_hook(answers):
        return []
    why = (
        f"The team's pre-commit config runs sqlfluff already ({_names(hooks)}), so each commit lints its SQL once."
        if hooks
        else "The answer `dbt_lint_hook` is false."
    )
    return [
        f"- Commit hook `scaffold-dbt-lint`: not added. {why} The lint gate `make scaffold-dbt-lint` stays."
    ]


def dbt_detections(dest: Path, answers: dict) -> tuple[dict, dict]:
    """Hardening 35 and 14, for adopt and add-pack: the team's sqlfluff hooks and its workflows that run dbt.
    `dbt_lint_hook: false` becomes an answer only when the answers leave it out and a team hook runs sqlfluff."""
    try:
        hooks = team_sqlfluff_hooks(dest)
    except (SystemExit, yaml.YAMLError):
        hooks = []  # adopt_plan refuses the file below, with the file name
    found = {"sqlfluff_hooks": hooks, "ci_workflows": dbt_ci_workflows(dest)}
    if (
        "dbt_lint_hook" not in answers
        and answers.get("sql_formatter") == "sqlfluff"
        and hooks
    ):
        answers = {**answers, "dbt_lint_hook": False}
    return answers, found


def adopt_detections(dest: Path, answers: dict) -> tuple[dict, dict]:
    """v0.6.0 group A: what adopt reads from the team's repository before the render. A detected value becomes an
    answer only when the answers file leaves it out, and only when it differs from the default. copier stores
    the answer, so a later update renders the same without detecting again."""
    found: dict = {"pr_templates": team_pr_templates(dest)}
    if "pr_template_block" not in answers and not keeps_pr_template_block(
        dest, found["pr_templates"]
    ):
        answers = {**answers, "pr_template_block": False}
    if "dbt" in answers.get("packs", []):
        answers, dbt_found = dbt_detections(dest, answers)
        found.update(dbt_found)
    return answers, found


def detection_plan(answers: dict, found: dict) -> list[str]:
    """The plan lines of adopt_detections, for the user's approval."""
    lines = []
    if not copier_bool(answers.get("pr_template_block", True)):
        templates = found.get("pr_templates") or []
        why = (
            f"the team template {_names(templates)} stays the one GitHub shows"
            if len(templates) == 1
            else f"the team templates {_names(templates)} stay"
            if templates
            else "pr_template_block is false"
        )
        lines.append(f"block  {'skip':<13}  {PR_TEMPLATE} [scaffold:core]: {why}")
    if "dbt" not in answers.get("packs", []):
        return lines  # pack leakage: a core adopt names no dbt tool
    return lines + dbt_detection_plan(answers, found)


def dbt_detection_plan(answers: dict, found: dict) -> list[str]:
    """The plan lines of dbt_detections. Review I1: `scaffold-ci` runs no dbt build, run or test, so only the billed
    tier's warehouse build overlaps with a team workflow."""
    lines = []
    if skips_lint_hook(answers):
        hooks = found.get("sqlfluff_hooks") or []
        why = (
            f"the team hook {hooks[0]} runs sqlfluff already"
            if len(hooks) == 1
            else f"the team hooks {', '.join(hooks)} run sqlfluff already"
            if hooks
            else "dbt_lint_hook is false"
        )
        lines.append(
            f"hook   {'skip':<13}  scaffold-dbt-lint [scaffold:dbt]: {why}. The lint gate make scaffold-dbt-lint stays"
        )
    billed = copier_bool(answers.get("dbt_billed_tier", False))
    for path, commands in (found.get("ci_workflows") or {}).items():
        why = (
            "scaffold-dbt-warehouse also builds each pull request. The team decides whether both builds stay"
            if billed
            else "scaffold-ci runs no dbt build, run or test, so this workflow stays the team's build and test of"
            " the data"
        )
        action = "next to" if billed else "keep"
        lines.append(f"ci     {action:<13}  {path} ({', '.join(commands)}): {why}")
    return lines


def dbt_record_lines(answers: dict, dbt: dict) -> list[str]:
    """The dbt pack's lines of the adoption (or add-pack) record: projects, engine, adapter, each tool version with
    its source, and the bouncer baselines (`baselines` None: the make failed)."""
    sources = dbt.get("sources") or {}
    projects = dbt.get("dbt_projects") or answers["dbt_projects"]
    adapter = answers["dbt_adapter"]

    def tool(label: str, key: str) -> str:
        return f"- {label}: {answers[key]} ({sources.get(key) or 'answer'})"

    lines = [
        f"- dbt projects: {', '.join(f'`{p}`' for p in projects)}. Engine: {answers['engine']}. Adapter: {adapter}.",
        tool("dbt", "dbt_version"),
    ]
    if answers.get(
        "dbt_adapter_version"
    ):  # empty on v2-oss: dbt-oss ships its adapters
        lines.append(tool(f"dbt-{adapter}", "dbt_adapter_version"))
    lines += [
        tool("dbt-bouncer", "dbt_bouncer_version"),
        tool(answers["sql_formatter"], "sql_formatter_version"),
    ]
    if copier_bool(answers.get("dbt_billed_tier", False)):
        if adapter == "duckdb":
            lines.append("- Billed tier: on (duckdb, tests only).")
        elif adapter == "fabric":
            lines.append(
                f"- Billed tier: on (Fabric, CI warehouse `{answers['dbt_ci_database']}`, workload identity)."
            )
        elif answers.get("bigquery_billing", "on-demand") == "on-demand":
            cap = maximum_bytes_billed(answers)
            lines.append(
                f"- Billed tier: on (BigQuery, on-demand, maximum_bytes_billed {cap})."
            )
        else:
            lines.append(
                "- Billed tier: on (BigQuery, editions: the cost rule is enforced by review)."
            )
    if is_platform(answers):
        base = answers.get("base_branch", "main")
        sync = (
            f"the `scaffold-dbt-jobs` workflow on a push to `{base}`"
            if answers.get("dbt_jobs_sync") == "workflow"
            else "manual, with `make scaffold-dbt-jobs-sync` after each merge"
        )
        lines.append(
            f"- Orchestration: dbt platform, {answers['dbt_platform_plan'].capitalize()} plan,"
            f" `{answers['dbt_platform_host']}`. Jobs are code in `jobs/*.yml`. Sync: {sync}. The free gates parse"
            f" with engine {answers['engine']}. The platform's environments choose their own dbt version."
        )
    lines += lint_hook_record_lines(answers, dbt.get("sqlfluff_hooks") or [])
    if workflows := dbt.get("ci_workflows"):
        # review I1: say what does not overlap. Only the billed tier builds models, so only then is there a choice
        overlap = (
            " `scaffold-dbt-warehouse` also builds and tests the changed models of each pull request, and each"
            " build bills. The team decides whether both builds stay."
            if copier_bool(answers.get("dbt_billed_tier", False))
            else " So these workflows stay the team's build and test of the data."
        )
        lines.append(
            "- Team workflows that run dbt: `scaffold-ci` runs no `dbt build`, `run` or `test`. It parses, lints"
            f" and runs dbt-bouncer.{overlap}"
        )
        lines += [
            f"  - `{path}`: {', '.join(_record_command(c) for c in commands)}"
            for path, commands in workflows.items()
        ]
    baselines = dbt.get("baselines")
    if baselines is None:
        return [
            *lines,
            f"- Bouncer baselines: not taken: run make {BOUNCER_BASELINE_TARGET}",
        ]
    return lines + [
        f"- Bouncer baseline `{_in(p, BOUNCER_BASELINE)}`: {n} baselined failures"
        for p, n in baselines.items()
    ]


def _record_path(
    dest: Path,
    answers: dict,
    rendered: Path | None = None,
    name: str = ADOPTION_RECORD,
    *,
    later: int = 0,
) -> str:
    """`later`: the records this run writes before this one, so a preview names the number the run writes."""
    folder = answers.get("decisions_dir", DEFAULT_DECISIONS_DIR)
    more = [rendered / folder] if rendered is not None else []
    number = next_record_number(dest / folder, *more)
    return f"{folder}/{str(int(number) + later).zfill(len(number))}-{name}.md"


def framework_plan(
    dest: Path, answers: dict, rendered: Path | None = None
) -> list[str]:
    """The preview lines. `rendered` (the pre-check render): the records copier will create count too, so the
    previewed number is the one write_framework writes after copier ran (R8)."""
    return [
        f"framework create  {BASELINE}",
        *(
            dbt_framework_plan(dest, answers)
            if "dbt" in answers.get("packs", [])
            else []
        ),
        f"framework create  {_record_path(dest, answers, rendered)}",
        *(
            [
                f"framework create  {_record_path(dest, answers, rendered, WAREHOUSE_RECORD, later=1)}"
            ]
            if copier_bool(answers.get("dbt_billed_tier", False))
            else []
        ),
        *(
            [
                f"framework create  {_record_path(dest, answers, rendered, RISK_RECORD, later=2)}"
            ]
            if is_fabric_billed(answers)
            else []
        ),
        *(
            [
                f"framework create  {_record_path(dest, answers, rendered, PLATFORM_RECORD, later=1)}"
            ]
            if is_platform(answers)
            else []
        ),
    ]


def write_dbt_pack_files(
    dest: Path, answers: dict, dbt: dict
) -> tuple[list[str], dict, subprocess.CalledProcessError | None]:
    """write_dbt_framework, then the baselines counted from the written files (S31). A failed bouncer baseline is
    returned, not raised, so the caller still writes its record. A malformed baseline raises ValueError (N4)."""
    seeds = list(_dbt_seeds(dest, answers))
    try:
        written = write_dbt_framework(dest, answers)
    except subprocess.CalledProcessError as e:
        return [r for r in seeds if (dest / r).is_file()], {**dbt, "baselines": None}, e
    baselines = {p: bouncer_failures(dest, p) for p in answers["dbt_projects"]}
    return written, {**dbt, "baselines": baselines}, None


def write_dbt_pack(
    dest: Path, answers: dict, dbt: dict
) -> tuple[list[str], dict, subprocess.CalledProcessError | None]:
    """A18, then the dbt framework files: the rebaseline, write_dbt_framework, and the baselines counted from the
    written files (S31). A failed bouncer baseline is returned, not raised, so the caller still writes its record."""
    rebaseline_guard(dest, "dbt")
    return write_dbt_pack_files(dest, answers, dbt)


def write_framework(
    dest: Path,
    answers: dict,
    *,
    new: bool,
    exclude: str = "not needed",
    dbt: dict | None = None,
    pr_templates: list[str] | None = None,
) -> list[str]:
    """The framework files of adopt (spec §2 amendment to §1.2): created once, never touched again. With the dbt
    pack (`dbt`: its sources), the guard rebaseline and the dbt files come before the record, which names them.
    A failed bouncer baseline still writes the record ("not taken"), then raises (exit 3, A9)."""
    entries = write_guard_baseline(dest)
    written, failed = [BASELINE], None
    if dbt is not None:
        dbt_written, dbt, failed = write_dbt_pack(dest, answers, dbt)
        written += dbt_written
        entries = baseline_entries(dest / BASELINE)  # after the rebaseline
    rel = _record_path(
        dest, answers
    )  # numbered after copier ran: a rendered record (logfire ADR) counts
    number = Path(rel).name.split("-", 1)[0]
    (dest / rel).parent.mkdir(parents=True, exist_ok=True)
    (dest / rel).write_text(
        adoption_record(
            answers,
            number,
            entries,
            today(),
            new=new,
            exclude=exclude,
            dbt=dbt,
            pr_templates=pr_templates,
            # the module global, looked up at run time: tests fake it
            visibility=repo_visibility(dest),
        )
    )
    written.append(rel)
    # A35: the egress record, after the adoption record
    if copier_bool(answers.get("dbt_billed_tier", False)):
        written.append(write_warehouse_record(dest, answers))
    if is_fabric_billed(answers):  # design §6.5, after the egress record
        written.append(write_risk_record(dest, answers))
    if is_platform(answers):  # D11, after the adoption record
        written.append(write_platform_record(dest, answers))
    if failed is not None:
        raise failed
    return written


# The origin URL forms on github.com: https, scp-like ssh and ssh. gh sends a request to the host in the URL, so
# any other host (another forge, an intranet host, GitHub Enterprise, an ssh alias) gets no call at all.
GITHUB_COM_ORIGIN = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)[^/]+/[^/]+"
)


def repo_visibility(dest: Path, run=subprocess.run, which=shutil.which) -> str | None:
    """Hardening 52: the repository's visibility on GitHub (PUBLIC, PRIVATE or INTERNAL), read through `gh`. gh is
    optional, so None means unknown: gh is missing, there is no `origin` remote, `origin` is not on github.com,
    or gh is not logged in, offline or slow. I1: the script names the `origin` URL, because gh on its own
    prefers an `upstream` remote. gh sends a request to the host in that URL, so the script calls gh only for
    github.com (GITHUB_COM_ORIGIN)."""
    if which("gh") is None:
        return None
    try:
        origin = run(
            ["git", "remote", "get-url", "origin"],
            cwd=dest,
            capture_output=True,
            text=True,
            timeout=20,
        )
        url = origin.stdout.strip()
        if origin.returncode != 0 or not GITHUB_COM_ORIGIN.fullmatch(url):
            return None
        out = run(
            ["gh", "repo", "view", url, "--json", "visibility", "--jq", ".visibility"],
            cwd=dest,
            capture_output=True,
            text=True,
            timeout=20,
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    visibility = out.stdout.strip()
    if out.returncode == 0 and visibility in ("PUBLIC", "PRIVATE", "INTERNAL"):
        return visibility
    return None


def platform_refusal(
    os_name: str = os.name, platform: str = sys.platform, which=shutil.which
) -> str | None:
    """Spec §5.3: WSL only in this chapter. Copier runs the template's sh tasks and migrations with
    shell=True, which is cmd.exe on native Windows, even from Git Bash."""
    if os_name != "posix" or platform in ("cygwin", "msys"):
        return "native Windows is not supported in this release: run the scaffold inside WSL"
    if which("make") is None:
        return "make not found: install make (every scaffold gate is a make target)"
    return None


def timestamp() -> str:
    # local time, tz-aware: the user reads it in the branch name
    return datetime.now().astimezone().strftime("%Y%m%d-%H%M")


def free_branch(dest: Path, prefix: str) -> str:
    """`<prefix>-<YYYYMMDD-HHMM>`, with `-2`, `-3` and so on when an earlier run in the same minute kept that name."""
    base = name = f"{prefix}-{timestamp()}"
    n = 1
    while (
        git(
            dest, "show-ref", "--verify", "-q", f"refs/heads/{name}", check=False
        ).returncode
        == 0
    ):
        n += 1
        name = f"{base}-{n}"
    return name


def git(dest: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=dest, capture_output=True, text=True, check=check
    )


LEGACY_LAYOUT = (
    "docs/scaffold.md",
    "scripts/guard.py",
)  # two v0.1.x paths the one-shape layout no longer has


def is_legacy_project(dest: Path) -> bool:
    """A v0.1.x project of this template: its answers file names project-scaffold, or (a fork or mirror under
    another name) the project still has the v0.1.x layout (final review M2)."""
    f = dest / LEGACY_ANSWERS_FILE
    if not f.is_file():
        return False
    src = str((yaml.safe_load(f.read_text()) or {}).get("_src_path", ""))
    if src.rstrip("/").removesuffix(".git").endswith("project-scaffold"):
        return True
    return all((dest / rel).is_file() for rel in LEGACY_LAYOUT)


def _undo_new(dest: Path, existed: bool) -> list[str]:
    """`new` checked that dest was missing or empty, so everything in it belongs to this run (plan R9).

    Returns the paths it could not remove: the caller must not claim a clean rollback then."""
    left: list[str] = []

    def note(
        func, path, exc
    ) -> None:  # onexc (3.12+) passes the exception, onerror (3.11) an exc_info tuple
        left.append(str(path))

    def remove_tree(path: Path) -> None:
        # the repo's ruff targets 3.12 (pyproject); this script's own header allows 3.11, where onexc is missing
        if sys.version_info >= (3, 12):  # noqa: UP036
            shutil.rmtree(path, onexc=note)
        else:
            shutil.rmtree(path, onerror=note)

    if not existed:
        if dest.exists() or dest.is_symlink():
            remove_tree(dest)
        return left
    for child in dest.iterdir():
        if child.is_dir() and not child.is_symlink():
            remove_tree(child)
        else:
            try:
                child.unlink(missing_ok=True)
            except OSError:
                left.append(str(child))
    return left


def adopt_refusal(dest: Path, answers: dict, *, new: bool = False) -> str | None:
    """Adopt preconditions (spec §1.1), checked before any side effect; None means go.

    `new` (the adopt step of `new`, on a fresh git init + bootstrap) skips the clean-tree check, the
    pyproject refusal and the python-pack refusal; the top-folder, adopted and legacy refusals still apply."""
    top = git(dest, "rev-parse", "--show-toplevel", check=False)
    if top.returncode or Path(top.stdout.strip()).resolve() != dest.resolve():
        return f"{dest} is not the top folder of a git repository"
    if not new:
        if git(dest, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode:
            return (
                "the repository has no commit yet: adopt needs a clean, committed tree"
            )
        if git(dest, "status", "--porcelain").stdout.strip():
            return "the working tree is not clean: commit or stash first"
    if (dest / ANSWERS_FILE).exists():
        return f"already adopted ({ANSWERS_FILE} exists): use /scaffold:update-project"
    if is_legacy_project(dest):
        return "this is a v0.1.x scaffold project: run /scaffold:update-project to migrate it to the one-shape layout"
    if (dest / BASELINE).exists():
        return f"{BASELINE} already exists: adopt creates it once (remove it only if an aborted adopt left it)"
    if (
        git(dest, "check-ignore", "-q", "--no-index", BASELINE, check=False).returncode
        == 0
    ):
        return (
            f"git would ignore {BASELINE} (see `git check-ignore -v --no-index {BASELINE}`): the guard baseline"
            " must be committed, so stop ignoring .scaffold/ first"
        )
    # R3: `new` is the python pack's only path in this release
    if not new and "python" in answers.get("packs", []):
        if (dest / "pyproject.toml").exists():
            return (
                "the python pack refuses a repo that already has pyproject.toml"
                " (adopting existing Python repos is out of scope in this chapter)"
            )
        return "the python pack is for new projects only in this release: adopt with no packs (core only)"
    if "dbt" in answers.get("packs", []):
        return dbt_refusal(dest, answers)
    return None


class _Loader(yaml.SafeLoader):
    """copier's `!include` as an opaque marker, so copier.yml parses as plain YAML."""


_Loader.add_constructor(
    "!include", lambda loader, node: {"__include__": loader.construct_scalar(node)}
)


# how copier.yml's _skip_if_exists spells decisions_dir: narrow even when copier renders it with no answers
DECISIONS_DIR_EXPR = "{{ decisions_dir | default('docs/decisions', true) }}"


def skip_patterns(answers: dict) -> list[str]:
    """copier's _skip_if_exists (the seed class), with decisions_dir filled in as copier renders it."""
    files = [ROOT / "copier.yml", *sorted(PACKS_DIR.glob("*/questions.yml"))]
    raw = [
        p
        for f in files
        for d in yaml.load_all(f.read_text(), Loader=_Loader)
        if isinstance(d, dict)
        for p in d.get("_skip_if_exists", [])
    ]
    decisions = str(answers.get("decisions_dir", DEFAULT_DECISIONS_DIR))
    return [p.replace(DECISIONS_DIR_EXPR, decisions) for p in raw]


def _seed_spec(patterns: list[str]) -> pathspec.PathSpec:
    """The patterns are root-relative (as copier and ownership.yml mean them): anchor each one, or a
    slash-less seed like `README.md` would also match a scaffold-owned file of that name deeper down."""
    return pathspec.PathSpec.from_lines(
        "gitignore", [p if p.startswith("/") else f"/{p}" for p in patterns]
    )


def render_preview(data_file: Path, out: Path, ref: str, src: str) -> Path:
    """Spec §1.4: the same answers, ref and source as the real run, tasks skipped, into a temp dir."""
    subprocess.run(
        [
            "uvx",
            COPIER,
            "copy",
            "--trust",
            "--defaults",
            "--skip-tasks",  # decision 0002 P5
            "--quiet",
            "--data-file",
            str(data_file),
            "--vcs-ref",
            ref,
            src,
            str(out),
        ],
        check=True,
    )
    return out


def _files(root: Path) -> list[str]:
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    )


def owned_collisions(rendered: Path, dest: Path, patterns: list[str]) -> list[str]:
    """Owned = rendered minus seeds minus the answers file; any that already exists aborts the adopt."""
    seeds = _seed_spec(patterns)
    return [
        r
        for r in _files(rendered)
        if r != ANSWERS_FILE and not seeds.match_file(r) and (dest / r).exists()
    ]


def _load(path: Path, name: str):
    """Import the preview's sync_blocks.py by path, leaving no __pycache__ behind."""
    spec = importlib.util.spec_from_file_location(
        name, path, loader=importlib.machinery.SourceFileLoader(name, str(path))
    )
    mod = importlib.util.module_from_spec(spec)
    before, sys.dont_write_bytecode = sys.dont_write_bytecode, True
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.dont_write_bytecode = before
    return mod


def _read_managed(sb, path: Path) -> str | None:
    """A managed file as the copier task's sync reads it: strict UTF-8, CRLF folded to LF (sync_blocks._read).
    An older ref's sync_blocks.py (v0.2.0, `adopt --ref`) has no _read: the same rule, spelled here."""
    if hasattr(sb, "_read"):
        return sb._read(path)[0]
    if not path.exists():
        return None
    return path.read_bytes().decode().replace("\r\n", "\n")


def _sync_preview(
    sb, rendered: Path, dest: Path, t
) -> tuple[str | None, dict, str] | None:
    """One target of the copier task's block sync, in memory: the old text, the parts and the new text. None when
    the render has no block source for the target."""
    # an older ref's sync_blocks.py (v0.2.0, v0.2.1: `adopt --ref`) has no SUFFIX: its sources have no suffix
    source = rendered / sb.BLOCKS / (t.source + getattr(sb, "SUFFIX", ""))
    if not source.is_file():
        return None
    # read as the copier task's sync reads it (strict UTF-8, CRLF folded), so the two cannot disagree
    try:
        old = _read_managed(sb, dest / t.path)
    except UnicodeDecodeError as e:
        raise SystemExit(
            f"{t.path} is not UTF-8 text ({e.reason} at byte {e.start});"
            " the managed-block sync reads it as UTF-8"
        ) from e
    parts = sb.parse_source(source.read_text(), t.source)
    preamble = parts.pop(sb.PREAMBLE, None)
    new = sb.apply(
        old if old is not None else (preamble + "\n" if preamble else ""), t, parts
    )
    # an older sync_blocks.py returns the text alone
    return old, parts, new[0] if isinstance(new, tuple) else new


def synced_precommit(rendered: Path, dest: Path) -> str | None:
    """The team's .pre-commit-config.yaml as the copier task's sync will leave it (Hardening 6). The real run edits
    the exclude after copier, so the dry run runs the same edit on this text. Defensive (review Minor 7): the sync
    writes only blocks inside `repos:`, so today the raw file gives the same outcome. The update dry run reads the
    raw file for that reason."""
    path = dest / PRECOMMIT
    current = path.read_bytes().decode() if path.is_file() else None
    sync_blocks = rendered / "scripts/scaffold/sync_blocks.py"
    if not sync_blocks.is_file():
        return current
    sb = _load(sync_blocks, "preview_sync_blocks")
    for t in sb.TARGETS:
        if t.path == PRECOMMIT and (synced := _sync_preview(sb, rendered, dest, t)):
            return synced[2]
    return current


def adopt_plan(rendered: Path, dest: Path, patterns: list[str]) -> list[str]:
    """What the adopt will do, for the user's approval (spec §1.6 step 1)."""
    seeds = _seed_spec(patterns)
    lines = []
    for r in _files(rendered):
        if r == ANSWERS_FILE:
            continue
        if seeds.match_file(r):
            state = "keep (exists)" if (dest / r).exists() else "create       "
            lines.append(f"seed   {state}  {r}")
        else:
            lines.append(f"owned  add            {r}")
    sync_blocks = rendered / "scripts/scaffold/sync_blocks.py"
    if not sync_blocks.is_file():
        return lines
    sb = _load(sync_blocks, "preview_sync_blocks")
    for t in sb.TARGETS:
        # dry run of the copier task's own merge, result discarded: its refusals come before any change
        if (synced := _sync_preview(sb, rendered, dest, t)) is None:
            continue
        old, parts, _ = synced
        target = dest / t.path
        have = sb.blocks_in(old, t.style, t.path) if old is not None else {}
        for part in parts:
            action = (
                "create file"
                if not target.exists()
                else "refresh"
                if part in have
                else "insert"
            )
            lines.append(f"block  {action:<13}  {t.path} [scaffold:{part}]")
    if (rendered / "scripts/scaffold/settings.lines").is_file():
        # settings_text reads the lines and settings.json under one root: a scratch copy of both
        with tempfile.TemporaryDirectory() as tmp:
            for rel in (sb.SETTINGS_LINES, sb.SETTINGS_RETIRED):
                if (rendered / rel).is_file():
                    (Path(tmp) / rel).parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(rendered / rel, Path(tmp) / rel)
            if (dest / sb.SETTINGS).is_file():
                (Path(tmp) / sb.SETTINGS).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(dest / sb.SETTINGS, Path(tmp) / sb.SETTINGS)
            sb.settings_text(Path(tmp))
        action = "merge" if (dest / ".claude/settings.json").exists() else "create file"
        lines.append(
            f"block  {action:<13}  .claude/settings.json (scripts/scaffold/settings.lines)"
        )
    return lines


PRECOMMIT = ".pre-commit-config.yaml"
# the team hooks that rewrite files: each rewrite of an owned file is a conflict at the next template update
FORMATTER_HOOKS = frozenset(
    {
        "black",
        "ruff-format",
        "ruff",
        "autopep8",
        "yapf",
        "isort",
        "prettier",
        "end-of-file-fixer",
        "trailing-whitespace",
        "mixed-line-ending",
        "pretty-format-json",
        "sqlfmt",
        "sqlfluff-fix",
    }
)
EXCLUDE_PLAN = f"{PRECOMMIT}: top-level exclude for scaffold-owned files (approved): "
EXCLUDE_OUTCOMES = {  # add-pack record lines (plan Task 4)
    "refreshed": "refreshed with the owned paths of {source}",
    "unchanged": "unchanged",
    "not found": "not refreshed: the top-level exclude does not hold the adopt-day pattern (declined at adopt, or"
    " changed by the team). Add `{paths}` to it by hand if the team's hooks rewrite those files",
    "not found, none new": "not refreshed: the top-level exclude does not hold the adopt-day pattern (declined at"
    " adopt, or changed by the team). This run adds no owned path, so nothing is needed by hand",
    # review Minor 1: the team's own line already covers each owned path
    "not found, covered": "not refreshed: the top-level exclude does not hold the adopt-day pattern (declined at"
    " adopt, or changed by the team). The line already covers every owned path, so nothing is needed by hand",
    # review Minor 3: a `new` project, or an adopt that added no line, has nothing that a team declined
    "no exclude": "not refreshed: the file has no top-level exclude (adopt did not add one, or the project was made"
    " with new). If the team's hooks rewrite those files, add `{paths}` by hand",
    "no exclude, none new": "not refreshed: the file has no top-level exclude (adopt did not add one, or the project"
    " was made with new). This run adds no owned path, so nothing is needed by hand",
}
# review Minor 1: after `refreshed` or `unchanged`, the paths that the team's real line still does not cover
EXCLUDE_MISSES = ". The line does not cover `{paths}`. If the team's hooks rewrite these files, add them to the line by hand"


def exclude_plan_line(text: str, regex: str) -> str:
    """Hardening 6: the plan line of an approved exclude names the outcome of the real run. It runs the same edit in
    memory, on the text that the real run edits, so the user never approves "added" for a run that ends in manual."""
    outcome = add_precommit_exclude(text, regex)[1]
    if outcome == "manual":
        return f"{EXCLUDE_PLAN}manual, the script does not change the file: {manual_exclude(text, regex)}"
    return f"edit {EXCLUDE_PLAN}{outcome}"


def exclude_misses(text: str | None, paths: list[str]) -> list[str] | None:
    """The paths that the team's one top-level exclude does not match, read as pre-commit reads it (Python `re`,
    `search`). None when the file has no such line, or more than one, or a value that is not a valid pattern."""
    if text is None or len(TOP_EXCLUDE.findall(text)) != 1:
        return None
    try:
        value = yaml.safe_load(text).get("exclude")
        pattern = re.compile(value) if isinstance(value, str) else None
    except (yaml.YAMLError, AttributeError, re.error):
        return None
    return None if pattern is None else [p for p in paths if not pattern.search(p)]


def exclude_outcome_line(
    outcome: str,
    new_owned: list[str],
    source: str,
    *,
    before: str | None = None,
    after: str | None = None,
    owned: list[str] | None = None,
) -> str:
    """The record and console line of an exclude outcome. A run that adds no owned path (the billed tier off) names
    no path to add by hand (v0.4.2 release check). `source` names what brought the new paths: `the <pack> pack`
    for add-pack, or `template <ref>` for a plain update (Hardening 4). With the team file `before` and `after` the edit, and
    the `owned` paths of the new render, the by-hand paths are the ones the team's real line misses (review Minor 1),
    and a file without a top-level exclude gets its own words (review Minor 3)."""
    paths, misses = new_owned, None
    if outcome == "not found" and before is not None and not TOP_EXCLUDE.search(before):
        outcome = "no exclude"
    elif owned is not None:
        misses = exclude_misses(after if outcome == "refreshed" else before, owned)
    if outcome == "not found" and misses is not None:
        paths, misses = misses, None
        if not paths:
            outcome = "not found, covered"
    if outcome in ("not found", "no exclude") and not paths:
        outcome += ", none new"
    line = EXCLUDE_OUTCOMES[outcome].format(source=source, paths="`, `".join(paths))
    return line + EXCLUDE_MISSES.format(paths="`, `".join(misses)) if misses else line


# the first version whose adopt wrote the top-level exclude: an older project has no adopt-day pattern to refresh
EXCLUDE_SINCE = (0, 2, 2)


def update_exclude_regexes(
    recorded: dict, data: dict, ref: str, src: str
) -> tuple[str, str, list[str], list[str]]:
    """Hardening 4: the scaffold part of the exclude before and after a plain update, from the file lists of two
    preview renders (ruling S17), never the working tree: the project's own `_commit` with the recorded answers, and
    `ref` with the answers the update passes. Also the owned paths that only the new part covers, and every owned
    path of the new render (review Minor 1: the by-hand paths are the ones the team's real line misses)."""
    answers = {k: v for k, v in recorded.items() if not str(k).startswith("_")}
    files = []
    with tempfile.TemporaryDirectory(prefix="scaffold-update-") as tmp:
        for name, commit, values in (
            ("old", str(recorded["_commit"]), answers),
            ("new", ref, {**answers, **data}),
        ):
            (Path(tmp) / f"{name}.json").write_text(json.dumps(values))
            out = render_preview(
                Path(tmp) / f"{name}.json", Path(tmp) / name, commit, src
            )
            files.append(_files(out))
    old, new = owned_exclude_regex(files[0]), owned_exclude_regex(files[1])
    owned = [r for r in files[1] if re.search(new, r)]
    return old, new, [r for r in owned if not re.search(old, r)], owned


def update_exclude_refresh(
    before: str, regexes: tuple[str, str, list[str], list[str]], ref: str
) -> tuple[str, str | None, str]:
    """Hardening 4 for update: the team file after the refresh, the edit line (None unless `refreshed`) and the
    outcome line."""
    old, new, new_owned, owned = regexes
    after, outcome = refresh_precommit_exclude(before, old, new)
    edit = (
        f"edit   {PRECOMMIT}: the scaffold exclude gains the owned paths of template {ref}"
        if outcome == "refreshed"
        else None
    )
    line = exclude_outcome_line(
        outcome, new_owned, f"template {ref}", before=before, after=after, owned=owned
    )
    return after, edit, line


TOP_REPOS = re.compile(r"^repos:", re.MULTILINE)
TOP_EXCLUDE = re.compile(r"^exclude:(?P<value>[^\r\n]*)", re.MULTILINE)
GLOBAL_FLAGS = re.compile(
    r"\(\?[aiLmsux]+\)"
)  # (?x) and the like: only valid at the start of a pattern


def team_precommit(dest: Path) -> dict:
    """The team's .pre-commit-config.yaml without the scaffold: blocks; {} when there is none."""
    path = dest / PRECOMMIT
    if not path.is_file():
        return {}
    text = path.read_bytes().decode().replace("\r\n", "\n")
    sb = _load(ROOT / "template/project/scripts/scaffold/sync_blocks.py", "sync_blocks")
    lines = text.splitlines()
    for begin, end, _ in sorted(
        sb.blocks_in(text, "yaml", PRECOMMIT).values(), reverse=True
    ):
        del lines[begin : end + 1]
    loaded = yaml.safe_load("\n".join(lines))
    return loaded if isinstance(loaded, dict) else {}


def team_hook_ids(precommit: dict) -> list[str]:
    """Every hook id of the team (Hardening 5): FORMATTER_HOOKS is a closed list, so `detect` prints these too, and
    the adopt skill can ask about a formatter the list does not know, such as a `local` hook with the id `fmt`."""
    return sorted(
        {
            h["id"]
            for r in precommit.get("repos") or []
            if isinstance(r, dict)
            for h in r.get("hooks") or []
            if isinstance(h, dict) and isinstance(h.get("id"), str)
        }
    )


def team_formatter_hooks(dest: Path) -> list[str]:
    return [h for h in team_hook_ids(team_precommit(dest)) if h in FORMATTER_HOOKS]


def _sqlfluff_ids(precommit: dict) -> list[str]:
    """The hook ids that start with `sqlfluff` (sqlfluff-lint, sqlfluff-fix, a team's own local hook)."""
    return [h for h in team_hook_ids(precommit) if h.startswith("sqlfluff")]


def team_sqlfluff_hooks(dest: Path) -> list[str]:
    """Hardening 35: the team's own sqlfluff hooks. With one, the scaffold adds no scaffold-dbt-lint hook, so each
    commit lints its SQL once. The scaffold: blocks do not count."""
    return _sqlfluff_ids(team_precommit(dest))


# the managed path of the scaffold:core pull request block (sync_blocks.TARGETS)
PR_TEMPLATE = ".github/PULL_REQUEST_TEMPLATE.md"
# where GitHub reads a pull request template, in the order its docs list them: the root, docs/ and .github/
PR_TEMPLATE_FOLDERS = ("", "docs", ".github")
PR_TEMPLATE_NAMES = (
    "pull_request_template",
    "pull_request_template.md",
    "pull_request_template.txt",
)


def team_pr_templates(dest: Path) -> list[str]:
    """Hardening 34: the team's pull request templates outside the managed path, in any case. A folder (the
    PULL_REQUEST_TEMPLATE/ form for several templates) ends in `/`. Names come from the folder listing, so a
    case-insensitive file system cannot mistake `.github/pull_request_template.md` for the managed path."""
    found = []
    for folder in PR_TEMPLATE_FOLDERS:
        base = dest / folder
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir(), key=lambda p: p.name):
            rel = f"{folder}/{entry.name}" if folder else entry.name
            name = entry.name.lower()
            # GitHub: names are not case sensitive, and can have an extension such as .md or .txt
            if name in PR_TEMPLATE_NAMES and entry.is_file():
                if rel != PR_TEMPLATE:
                    found.append(rel)
            elif name == "pull_request_template" and entry.is_dir():
                found.append(f"{rel}/")
    return found


def keeps_pr_template_block(dest: Path, templates: list[str]) -> bool:
    """The block goes into the file at the managed path when it exists (exact case), as before. Without that file,
    a team template elsewhere means no block: sync_blocks would create a second template, and GitHub shows one."""
    github = dest / ".github"
    at_managed = github.is_dir() and any(
        p.name == Path(PR_TEMPLATE).name and p.is_file() for p in github.iterdir()
    )
    return at_managed or not templates


WORKFLOWS = ".github/workflows"
# the global flags of dbt-core 1.12.5 (`dbt --help`) that take a value: only these can take the next word
DBT_VALUE_FLAGS = (
    r"--(?:defer-state|deprecated-favor-state|indirect-selection|log-format-file|log-format|log-level-file"
    r"|log-level|log-path|maximum-seed-size-mib|printer-width|profile|record-timing-info|state|target"
    r"|warn-error-options)|-[rt]"
)
# `dbt build`, `uv run dbt --no-use-colors test`, `.venv/bin/dbt run`; never `dbt run-operation` or `dbt-core`
DBT_COMMAND = re.compile(
    # a global flag takes `=value`, or its own word (`--log-format json`) if it is a flag that takes a value
    rf"(?<![\w.-])dbt(?:\s+(?:(?:{DBT_VALUE_FLAGS})\s+(?!-)\S+|--?[\w-]+(?:=\S+)?))*"
    r"\s+(?P<cmd>build|run|test)(?![\w-])"
)
# `make ci`, `make -j2 lint test`, `$(MAKE) test`: the words up to a shell separator
MAKE_COMMAND = re.compile(
    r"(?:(?<![\w.$-])make|\$\(MAKE\)|\$\{MAKE\})(?P<args>(?:[ \t]+[^\s;&|]+)*)"
)
MAKE_RULE = re.compile(r"^(?P<targets>[^\s:=#][^:=#]*?)\s*::?(?!=)(?P<prereqs>[^=]*)$")


def _code_lines(text: str) -> str:
    """Shell text without its comment lines, so `# dbt build runs elsewhere` does not count."""
    lines = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    # a backslash at the end of a line continues the command on the next line
    return re.sub(r"\\\n", " ", "\n".join(lines))


def _make_rules(dest: Path) -> dict[str, tuple[list[str], str]]:
    """The team Makefile as target -> (prerequisites, recipe text). Variables and includes are not resolved."""
    path = dest / "Makefile"
    if not path.is_file():
        return {}
    rules: dict[str, tuple[list[str], str]] = {}
    current: list[str] = []
    for line in path.read_text(errors="replace").splitlines():
        if line.startswith("\t"):
            for t in current:
                rules[t] = (rules[t][0], rules[t][1] + line[1:] + "\n")
        elif m := MAKE_RULE.match(line):
            current = m["targets"].split()
            for t in current:
                old = rules.get(t, ([], ""))
                rules[t] = (old[0] + m["prereqs"].split(), old[1])
        elif line.strip() and not line.lstrip().startswith("#"):
            current = []
    return rules


def _make_targets(args: str) -> list[str] | None:
    """The targets of one make call. None when it reads another Makefile (-C, -f): that file is not followed."""
    words = args.split()
    if any(
        w.startswith(("-C", "-f", "--directory", "--file", "--makefile")) for w in words
    ):
        return None
    return [w for w in words if not w.startswith("-") and "=" not in w]


def _make_runs(rules: dict, target: str, seen: set[str]) -> list[str]:
    """The dbt commands that `make <target>` runs: its recipe, its prerequisites and its own `$(MAKE) x` calls."""
    if target in seen or target not in rules:
        return []
    seen.add(target)
    prereqs, recipe = rules[target]
    found = [f"dbt {m['cmd']}" for m in DBT_COMMAND.finditer(_code_lines(recipe))]
    calls = [
        t
        for m in MAKE_COMMAND.finditer(_code_lines(recipe))
        for t in _make_targets(m["args"]) or []
    ]
    for t in [*prereqs, *calls]:
        found += _make_runs(rules, t, seen)
    return found


def _workflow_runs(text: str) -> list[str]:
    """The `run:` text of each step. A file that does not parse counts as one run text, without its comments."""
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return [text]
    jobs = data.get("jobs") if isinstance(data, dict) else None
    return [
        step["run"]
        for job in (jobs.values() if isinstance(jobs, dict) else [])
        if isinstance(job, dict)
        for step in job.get("steps") or []
        if isinstance(step, dict) and isinstance(step.get("run"), str)
    ]


def dbt_ci_workflows(dest: Path) -> dict[str, list[str]]:
    """Hardening 14, spec §4.2 "Existing CI": the team workflows whose steps run `dbt build`, `dbt run` or
    `dbt test`, directly or through a target of the team Makefile. The scaffold's own workflows do not count."""
    folder = dest / WORKFLOWS
    if not folder.is_dir():
        return {}
    owned = _seed_spec(
        yaml.safe_load((ROOT / "template/ownership.yml").read_text())["owned"]
    )
    rules = _make_rules(dest)
    found: dict[str, list[str]] = {}
    for path in sorted(folder.iterdir(), key=lambda p: p.name):
        rel = f"{WORKFLOWS}/{path.name}"
        if (
            path.suffix not in (".yml", ".yaml")
            or not path.is_file()
            or owned.match_file(rel)
        ):
            continue
        commands: list[str] = []
        for run in _workflow_runs(path.read_text(errors="replace")):
            code = _code_lines(run)
            commands += [f"dbt {m['cmd']}" for m in DBT_COMMAND.finditer(code)]
            for m in MAKE_COMMAND.finditer(code):
                for t in _make_targets(m["args"]) or []:
                    runs = sorted(set(_make_runs(rules, t, set())))
                    if runs:
                        commands.append(f"make {t} (runs {', '.join(runs)})")
        if commands:
            found[rel] = sorted(set(commands))
    return found


def owned_exclude_regex(rendered: list[str] | None = None) -> str:
    """One anchored regex for the owned class of ownership.yml: `dir/**` is a prefix, `*` stays in one folder.
    No owned pattern is templated (decisions_dir lives in seed and framework), so nothing is filled in.
    With `rendered` (the project's file list), only the patterns that match a rendered path count: a core-only
    adopt must not hide a team's own `ruff.toml` or `pytest.ini` from its hooks."""
    owned = yaml.safe_load((ROOT / "template/ownership.yml").read_text())["owned"]
    if rendered is not None:
        owned = [p for p in owned if any(_seed_spec([p]).match_files(rendered))]
    if not owned:  # `^(?:)` would match every path and hide the whole repository from the team's hooks
        raise ValueError("no owned path to exclude")
    parts = [
        p[:-2].replace(".", r"\.").replace("*", "[^/]*")
        if p.endswith("/**")
        else p.replace(".", r"\.").replace("*", "[^/]*") + "$"
        for p in owned
    ]
    return "^(?:" + "|".join(parts) + ")"


def add_precommit_exclude(text: str, regex: str) -> tuple[str, str]:
    """The one approved team edit outside a block: pre-commit has one top-level exclude, and a block inside
    repos: cannot set it. Edits the text, not a YAML dump, so the team's formatting and comments stay."""
    if m := TOP_EXCLUDE.search(text):
        old = m["value"].strip()
        if len(old) > 1 and old[0] == old[-1] == "'":
            old = old[1:-1].replace("''", "'")
        # a block scalar, double quotes, a tag or a comment: the team's own form, not ours to rewrite
        elif not old or old[0] in "|>\"'&*!{[%@`" or " #" in old:
            return text, "manual"
        # inline flags apply to the whole pattern: combining would change what they mean
        if old.startswith("(?"):
            return text, "manual"
        team, value, outcome = old, f"(?:{old})|{regex}", "combined"
        new = (
            text[: m.start("value")]
            + f" {_single_quoted(value)}"
            + text[m.end("value") :]
        )
    elif r := TOP_REPOS.search(text):
        team, value, outcome = None, regex, "added"
        nl = "\r\n" if "\r\n" in text else "\n"
        new = (
            text[: r.start()]
            + f"exclude: {_single_quoted(value)}{nl}"
            + text[r.start() :]
        )
    else:
        return text, "manual"
    # the safety net: the team's pattern read as YAML reads it, its hooks load the same, the exclude as meant
    try:
        before, after = yaml.safe_load(text), yaml.safe_load(new)
    except yaml.YAMLError:
        return text, "manual"
    if (
        not isinstance(before, dict)
        or not isinstance(after, dict)
        or before.get("exclude") != team
        or after.get("repos") != before.get("repos")
        or after.get("exclude") != value
    ):
        return text, "manual"
    return new, outcome


def _single_quoted(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def manual_exclude(text: str, regex: str) -> str:
    """What the team does by hand after a `manual` outcome. It never drops the team's pattern (ruling S15): a
    line that only replaced or duplicated their exclude would lose it, as YAML keeps only the last key."""
    keys = len(TOP_EXCLUDE.findall(text))
    if keys == 0:
        return f"add the line below by hand\n  `exclude: {_single_quoted(regex)}`"
    try:
        team = (yaml.safe_load(text) or {}).get("exclude")
    except (yaml.YAMLError, AttributeError):
        team = None
    if keys > 1:
        values = ", ".join(f"`{v.strip()}`" for v in TOP_EXCLUDE.findall(text))
        return (
            f"merge by hand: the file has {keys} top-level exclude keys ({values}) and YAML keeps only the last;"
            f" keep one key whose pattern has each team pattern and `{regex}` as alternatives"
        )
    if not isinstance(team, str) or GLOBAL_FLAGS.match(team):
        return (
            f"merge by hand: add `{regex}` as one more alternative to the team's top-level exclude"
            f" `{json.dumps(team)}`"
        )
    value = f"(?:{team})|{regex}"
    # single quotes fold a newline (a block-scalar value): fall back to a double-quoted, escaped form
    quoted = _single_quoted(value)
    if yaml.safe_load(f"exclude: {quoted}") != {"exclude": value}:
        quoted = json.dumps(value)
    return f"replace the top-level exclude with the line below by hand\n  `exclude: {quoted}`"


def refresh_precommit_exclude(text: str, old: str, new: str) -> tuple[str, str]:
    """Add-pack (plan F4): the adopt-day exclude holds the owned patterns of that day's render. A pack can add an
    owned path no core pattern covers (the deps workflow), so the scaffold part of the top-level exclude becomes the
    new render's. The team's own alternatives stay. "not found": the team declined the exclude or changed our part."""
    if old == new:
        return text, "unchanged"
    if len(TOP_EXCLUDE.findall(text)) != 1:
        return text, "not found"
    m = TOP_EXCLUDE.search(text)
    if new in m["value"]:
        return text, "unchanged"
    if old not in m["value"]:
        return text, "not found"
    refreshed = (
        text[: m.start("value")]
        + m["value"].replace(old, new, 1)
        + text[m.end("value") :]
    )
    # the safety net of add_precommit_exclude: the hooks load the same, and the exclude changed only in our part
    try:
        before, after = yaml.safe_load(text), yaml.safe_load(refreshed)
    except yaml.YAMLError:
        return text, "not found"
    if (
        not isinstance(before, dict)
        or not isinstance(after, dict)
        or not isinstance(before.get("exclude"), str)
        or after.get("repos") != before.get("repos")
        or after.get("exclude") != before["exclude"].replace(old, new, 1)
    ):
        return text, "not found"
    return refreshed, "refreshed"


def overlay_model(answers: dict) -> str | None:
    wants = answers.get("audience") == "personal" or answers.get("personal_overlay")
    if not wants:
        return None
    return json.loads((ROOT / "overlay/personal/config.json").read_text())[
        "review_model"
    ]


def adopt(
    answers: dict,
    dest: Path,
    ref: str,
    src: str,
    *,
    new: bool = False,
    dry_run: bool = False,
) -> int:
    """The one code path of `adopt` and `new` (spec §1.1): pre-check, plan, branch, copier, framework, overlay."""
    with tempfile.TemporaryDirectory(prefix="scaffold-adopt-") as scratch:
        # never in dest.parent, which can be read-only (M7)
        data_file = Path(scratch) / "answers.json"
        copy_cmd = copier_argv(data_file, dest, ref, src)
        if dry_run and new:  # nothing exists yet to check against
            print(dest.parent, " ".join(copy_cmd))
            return 0
        if "base_branch" not in answers:
            found = unborn_branch(dest) if new else detect_base_branch(dest)
            if found is None:
                print(
                    'the base branch is unknown (origin/HEAD is not set): add "base_branch" to the answers;'
                    " /scaffold:adopt asks for it",
                    file=sys.stderr,
                )
                return 2
            # git accepts names the template refuses (`feat+x`): name the cause, not a failed render (Task 7)
            if err := base_branch_error(found):
                print(
                    f"the new git init's branch {found!r} (git's init.defaultBranch) cannot be the base branch:"
                    f' {err}; add "base_branch" to the answers or change init.defaultBranch',
                    file=sys.stderr,
                )
                return 2
            answers = {**answers, "base_branch": found}
            print(
                f"base_branch: {found} (detected from {'the new git init' if new else 'origin/HEAD'})"
            )
        answers, detected = (
            adopt_detections(dest, answers) if not new else (answers, {})
        )
        data_file.write_text(json.dumps(copier_data(answers)))
        with tempfile.TemporaryDirectory() as tmp:
            # network, bad ref, no uvx: one line and exit 2, no traceback
            try:
                rendered = render_preview(data_file, Path(tmp) / "preview", ref, src)
            except (subprocess.CalledProcessError, OSError) as e:
                print(
                    f"the pre-check render failed with exit code {getattr(e, 'returncode', e)}; no template file"
                    " was written (check network access and the template ref)",
                    file=sys.stderr,
                )
                return 2
            patterns = skip_patterns(answers)
            # the exclude covers the owned files of this project only, read while the preview exists
            exclude_regex = owned_exclude_regex(_files(rendered))
            if hits := owned_collisions(rendered, dest, patterns):
                print(
                    "adopt refused before any change — these scaffold-owned paths already exist:",
                    *hits,
                    sep="\n  ",
                    file=sys.stderr,
                )
                return 2
            # a sync_blocks refusal, found here instead of inside copier's task
            try:
                plan = adopt_plan(rendered, dest, patterns)
                # read before copier adds its blocks: only the team's own hooks count
                hooks = team_formatter_hooks(dest)
            except SystemExit as e:
                print(f"adopt refused before any change — {e}", file=sys.stderr)
                return 2
            dbt = None
            if "dbt" in answers.get("packs", []):
                # R1: the answered pins install together (network), checked before any write
                if err := dbt_ignore_refusal(rendered, dest) or dbt_pin_refusal(
                    answers, mesh=dbt_mesh(dest, answers["dbt_projects"])
                ):
                    print(f"adopt refused before any change — {err}", file=sys.stderr)
                    return 2
                # S31: read before copier writes anything; the baselines are counted after write_dbt_framework
                dbt = {
                    "dbt_projects": answers["dbt_projects"],
                    "sources": dbt_sources(dest, answers),
                    "sqlfluff_hooks": detected.get("sqlfluff_hooks", []),
                    "ci_workflows": detected.get("ci_workflows", {}),
                }
            plan += detection_plan(answers, detected)
            # Hardening 5: an explicit yes counts without a known formatter hook (a local `fmt` hook, say). With
            # no team file, the team has no hook at all, so the line is not needed.
            add_exclude = (
                bool(answers.get("exclude_owned")) and (dest / PRECOMMIT).is_file()
            )
            # with add_exclude, the edit's own outcome replaces this after copier ran
            exclude = "declined" if hooks else "not needed"
            if add_exclude:  # the edit runs after copier's sync: the plan runs it on that text, in memory
                plan.append(
                    exclude_plan_line(
                        synced_precommit(rendered, dest) or "", exclude_regex
                    )
                )
            plan += framework_plan(dest, answers, rendered)
            print("\n".join(plan))
        if dry_run:
            print(dest.parent, " ".join(copy_cmd))
            return 0
        branch = None
        if (
            not new
        ):  # R2 of v0.2.0: the adopt lands on its own branch, never on the team's
            branch = free_branch(dest, "scaffold-adopt")
            if git(dest, "switch", "-c", branch, check=False).returncode:
                print(
                    f"could not create branch {branch} (git refused the name)",
                    file=sys.stderr,
                )
                return 2
            print(f"created branch {branch}")
        where = f" after creating branch {branch}" if branch else ""
        leave = (
            f" To leave: restore the tree, then `git switch -` and `git branch -D {branch}`"
            if branch
            else ""
        )
        try:
            subprocess.run(copy_cmd, cwd=dest.parent, check=True)
        except (subprocess.CalledProcessError, OSError) as e:
            # like update: exit 2 stays "refused, nothing changed", whatever copier's own exit code was
            print(
                f"copier failed (exit {getattr(e, 'returncode', e)}){where}; its output is above. The tree may be"
                f" partly written.{leave}",
                file=sys.stderr,
            )
            return COPIER_FAILED
        if add_exclude:  # after copier: its sync_blocks task wrote the blocks first
            path = dest / PRECOMMIT
            regex = exclude_regex
            old = path.read_bytes().decode()
            text, exclude = add_precommit_exclude(old, regex)
            if exclude == "manual":
                exclude = f"manual: {manual_exclude(old, regex)}"
                print(f"{PRECOMMIT}: {exclude}")
            else:
                path.write_bytes(text.encode())
        try:
            written = write_framework(
                dest,
                answers,
                new=new,
                exclude=exclude,
                dbt=dbt,
                pr_templates=detected.get("pr_templates", []),
            )
        except (subprocess.CalledProcessError, OSError, ValueError) as e:
            # a failed make prints its gate errors on stdout (dbt_gates.py) and its own line on stderr
            output = [getattr(e, n, None) for n in ("stdout", "stderr")]
            detail = "\n".join(o.strip() for o in output if o and o.strip()) or str(e)
            print(
                f"writing the framework files failed after copier ran{where}: {detail}. The tree is partly"
                f" written.{leave}",
                file=sys.stderr,
            )
            return COPIER_FAILED
        for rel in written:
            print(f"framework wrote   {rel}")
    write_overlay(dest, overlay_model(answers))
    return 0


# one rule with the rendered scripts/scaffold/guard.py (parity test)
CONFLICT_PATTERN = "^(" + "<" * 7 + " before updating|" + ">" * 7 + " after updating)"


def conflict_scan(dest: Path) -> list[str]:
    """Spec §1.6 step 3: markers copier left (it exits 0 with them) plus unmerged paths.
    Mirrors the rendered guard's check_conflicts, failing closed when git cannot answer (parity test)."""
    grep = subprocess.run(
        ["git", "grep", "--untracked", "-z", "-nIE", CONFLICT_PATTERN],
        cwd=dest,
        capture_output=True,
        text=True,
        check=False,
    )
    if grep.returncode > 1:
        return [f"conflict-marker scan failed: {grep.stderr.strip()}"]
    found = [
        f"{p}:{n}: conflict marker left by a template update"
        for p, n, _ in (
            rec.split("\0", 2) for rec in filter(None, grep.stdout.split("\n"))
        )
    ]
    diff = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=U"],
        cwd=dest,
        capture_output=True,
        text=True,
        check=False,
    )
    if diff.returncode != 0:
        return [*found, f"conflict-marker scan failed: {diff.stderr.strip()}"]
    return found + [
        f"{p}: unmerged (git status UU) — resolve it, then git add"
        for p in diff.stdout.splitlines()
    ]


def derive_names(project_name: str) -> tuple[str, str]:
    # literally copier.yml's slug/pkg expressions, so bootstrap and render agree on src/<pkg>/
    slug = project_name.lower().replace(" ", "-").replace("_", "-")
    return slug, slug.replace("-", "_")


def _packs(packs_dir: Path) -> dict[str, dict]:
    return {
        p.name: yaml.safe_load((p / "pack.yml").read_text())
        for p in packs_dir.iterdir()
        if (p / "pack.yml").exists()
    }


def validate(answers: dict, packs_dir: Path = PACKS_DIR) -> list[str]:
    errors: list[str] = []
    name = answers.get("project_name", "")
    _, pkg = derive_names(name)
    if not name:
        errors.append("project_name is required")
    elif name != " ".join(name.split()):
        errors.append(
            "project_name: no leading/trailing whitespace, tabs or runs of spaces"
        )
    # R11: the package name only matters when the python pack makes src/<pkg>/
    elif "python" in answers.get("packs", []) and (
        not pkg.isidentifier() or keyword.iskeyword(pkg)
    ):
        errors.append(
            f"project_name {name!r} gives package {pkg!r}, not a valid Python identifier"
        )
    known = _packs(packs_dir)
    for p in answers.get("packs", []):
        if p not in known:
            errors.append(f"unknown pack: {p}")
    if (
        sum(
            1
            for p in answers.get("packs", [])
            if known.get(p, {}).get("mode") == "subdir"
        )
        > 1
    ):
        errors.append("at most one subdir pack")
    if answers.get("audience") == "personal" and answers.get("agent_layer") is False:
        errors.append("personal projects always have the agent layer")
    # copier.yml: agent_layer defaults to true
    agent = answers.get("audience") == "personal" or answers.get("agent_layer", True)
    if answers.get("personal_overlay") and not (
        answers.get("audience") == "client" and agent
    ):
        errors.append(
            "personal_overlay is only valid for audience=client with agent_layer=yes"
        )
    if not agent and "claude_commits" in answers:
        errors.append("claude_commits is only asked when agent_layer=yes")
    if "decisions_dir" in answers and (
        err := decisions_dir_error(str(answers["decisions_dir"]))
    ):
        errors.append(err)
    if "base_branch" in answers:
        value = answers["base_branch"]
        # a JSON true or 1.10 would reach copier as "True" or "1.1": the wrong branch name (Task 7)
        if not isinstance(value, str):
            errors.append(
                f"base_branch must be a string, not {value!r}: {BASE_BRANCH_ERROR}"
            )
        elif err := base_branch_error(value):
            errors.append(err)
    # v0.6.0: adopt detects these two, and an answers file can set them
    for key in ("pr_template_block", "dbt_lint_hook"):
        if key in answers and not isinstance(answers[key], bool):
            errors.append(f"{key} must be true or false")
    if "dbt" in answers.get("packs", []):
        errors += dbt_errors(answers)
    return errors


def bootstrap_commands(
    answers: dict, packs_dir: Path, dest: Path
) -> list[tuple[Path, list[str]]]:
    slug, pkg = derive_names(answers["project_name"])
    cmds = []
    for name in answers["packs"]:
        pack = _packs(packs_dir)[name]
        if (dest / pack["marker"]).exists():
            continue
        cwd = dest.parent if pack["mode"] == "subdir" else dest
        for cmd in pack["bootstrap"]:
            cmds.append((cwd, cmd.format(pkg=pkg, slug=slug, **answers).split()))
    return cmds


def copier_data(answers: dict) -> dict:
    return {k: v for k, v in answers.items() if k not in SKILL_ONLY}


def copier_argv(
    answers_file: Path, dest: Path, ref: str, src: str = DEFAULT_SRC
) -> list[str]:
    return [
        "uvx",
        COPIER,
        "copy",
        "--trust",
        "--defaults",
        "--data-file",
        str(answers_file),
        "--vcs-ref",
        ref,
        src,
        str(dest),
    ]


def ls_remote_tag(url: str, ref: str) -> int:
    """Exit code of `git ls-remote --exit-code`: 0 found, 2 no such ref, else unreachable.

    Module-level so the unit tests replace it and never touch the network."""
    return subprocess.run(
        ["git", "ls-remote", "--exit-code", "--tags", url, ref],
        capture_output=True,
        # never hang on a credential prompt; a private repo without HTTPS auth fails fast instead
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=False,
    ).returncode


def remote_url(src: str) -> str:
    """copier's `gh:owner/repo` alias as the URL git itself understands; other remotes pass through."""
    if m := GH_ALIAS.fullmatch(src):
        return f"https://github.com/{m['repo']}.git"
    return src


def missing_release(src: str) -> str | None:
    """V3-B1: the marketplace serves main, so a plugin version can be installed before its tag
    exists. Checked before any side effect; returns the refusal, or None when the tag exists."""
    tag = f"v{PLUGIN_VERSION}"
    url = remote_url(src)
    rc = ls_remote_tag(url, f"refs/tags/{tag}")
    if rc == 0:
        return None
    if rc == 2:
        return (
            f"plugin {tag} has no template release yet (tag {tag} missing at {url}) — it was"
            " installed from an unreleased main; run the release workflow, or reinstall the"
            " released plugin"
        )
    return (
        f"could not check {url} for tag {tag} (git ls-remote exit {rc}) — check network access"
        " and HTTPS git credentials (e.g. `gh auth setup-git`)"
    )


def parse_template_version(commit: str) -> tuple[int, int, int]:
    """`_commit` as copier records it: `v0.1.2`, or the describe form `v0.1.2-2-gc94f9a5` of an
    untagged render (→ its base version). Anything else is refused, never guessed."""
    if m := TEMPLATE_COMMIT.fullmatch(commit):
        return int(m["major"]), int(m["minor"]), int(m["patch"])
    raise ValueError(
        f"cannot read the template version from _commit {commit!r} in the answers file"
        " (expected vX.Y.Z or vX.Y.Z-N-g<hash>)"
    )


def personal_review_skill(rendered: str, model: str) -> str:
    _, fm, body = rendered.split("---", 2)
    fm = (
        fm.replace("name: isolated-review\n", "name: isolated-review-personal\n")
        + f"model: {model}\n"
    )
    if "name: isolated-review-personal" not in fm:
        raise ValueError(
            "could not derive isolated-review-personal skill:"
            " frontmatter 'name: isolated-review' not found"
        )
    return f"---{fm}---{body}"


def write_overlay(dest: Path, model: str | None) -> list[Path]:
    if model is None:
        return []
    src = dest / ".claude/skills/isolated-review/SKILL.md"
    if not src.exists():
        raise SystemExit(
            f"cannot write personal overlay: {src} not found (agent layer off?)"
        )
    target = dest / ".claude/skills/isolated-review-personal/SKILL.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(personal_review_skill(src.read_text(), model))
    return [target]


PRISTINE = "scaffold/pristine.json"  # one rule with scripts/migrate.py (parity test)
PRISTINE_GITIGNORE = "scaffold/pristine-gitignore-lines"  # same lifecycle as PRISTINE
GITIGNORE_LINES = "scripts/gitignore.lines"  # the v0.1.x legacy block's source
LEGACY_TARGETS_FILE = "scaffold/legacy-targets"
LEGACY_TARGETS_PREVIOUS = "scaffold/legacy-targets.previous"  # one rule with migrate.py (parity test, plan R10)
# neutral: the list can hold a parked collision or a gitignore line the team never edited
LEFTOVERS_HEADER = "review these v0.1.x leftovers by hand; nothing was lost:"
MIGRATING = "scaffold/migrating"  # migrate.py before/after; a crashed run's marker is removed as stale
RENAME_COMMIT_MSG = "chore(scaffold): rename .copier-answers.yml to .copier-answers.scaffold.yml (v0.2.0 migration, step 0)"
# synced by blocks, never a copier-rendered file in v0.1.x: no pristine form to compare against
NOT_PRISTINE = frozenset({".gitignore"})
# the one-shape layout starts here: a project below it gets the v0.1.x migration (pristine hashes, R1)
ONE_SHAPE = (0, 2, 0)
COPIER_FAILED = 3  # distinct from 1 (conflicts left): copier itself exits 1 on a failed migration task


def restore_paths() -> list[str]:
    """The managed paths a v0.1.x update restores (template/migrations.yml)."""
    return [
        e["path"]
        for e in yaml.safe_load((ROOT / "template/migrations.yml").read_text())
        if e["action"] == "restore"
    ]


def move_sources() -> list[str]:
    """The old paths migrate.py `before` moves (template/migrations.yml; scaffold.py's own rename excluded)."""
    return [
        e["path"]
        for e in yaml.safe_load((ROOT / "template/migrations.yml").read_text())
        if e["action"] == "move" and not e.get("performed_by")
    ]


def git_dir(dest: Path) -> Path:
    return Path(git(dest, "rev-parse", "--absolute-git-dir").stdout.strip())


def write_pristine(dest: Path, recorded: dict, src: str) -> Path:
    """Spec §5.1 step 0 (R1): sha256 of every managed file the project's own `_commit` rendered, so the
    migration can tell an untouched v0.1.x file from an edited one. Outside the tree: invisible to copier.

    Keys: the restore paths and the move sources (at their OLD paths) of template/migrations.yml that exist in
    that old render, minus NOT_PRISTINE. The after-stage replaces an untouched restore path with the fresh form;
    the before-stage leaves an untouched move source in place, so copier removes it and renders the new path
    clean (a moved file has no base in the old render, and copier merges it against an empty file).
    Beside it, PRISTINE_GITIGNORE: the lines v0.1.x's sync_gitignore task wrote into the legacy .gitignore
    block, which are the non-blank lines of the old render's scripts/gitignore.lines (the render skips tasks,
    so it has no .gitignore). The after-migration drops those lines silently instead of reporting them.
    `_commit` goes to --vcs-ref unchanged, describe form included (decision 0002 P9); `src` is update's
    resolved source (`_src_path`, or the default when the answers file lacks it)."""
    answers = {k: v for k, v in recorded.items() if not str(k).startswith("_")}
    with tempfile.TemporaryDirectory() as tmp:
        data_file = Path(tmp) / "answers.json"
        data_file.write_text(json.dumps(answers))
        old = render_preview(
            data_file,
            Path(tmp) / "old",
            str(recorded["_commit"]),
            src,
        )
        hashes = {
            p: hashlib.sha256((old / p).read_bytes()).hexdigest()
            for p in [*restore_paths(), *move_sources()]
            if p not in NOT_PRISTINE and (old / p).is_file()
        }
        lines_file = old / GITIGNORE_LINES
        block = (
            [ln.strip() for ln in lines_file.read_text().splitlines() if ln.strip()]
            if lines_file.is_file()
            else None
        )
    target = git_dir(dest) / PRISTINE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(hashes, indent=2, sort_keys=True) + "\n")
    # no record: the after-migration keeps every legacy line (a lost ignore rule may expose a secret)
    if block is not None:
        (git_dir(dest) / PRISTINE_GITIGNORE).write_text(
            "".join(f"{ln}\n" for ln in block)
        )
    return target


def _drop_pristine(dest: Path) -> None:
    for rel in (PRISTINE, PRISTINE_GITIGNORE):
        (git_dir(dest) / rel).unlink(missing_ok=True)


def update_argv(ref: str, data: dict[str, str]) -> list[str]:
    cmd = ["uvx", COPIER, "update", "--trust", "--defaults", "-a", ANSWERS_FILE]
    for key, value in data.items():
        cmd += ["--data", f"{key}={value}"]
    return [*cmd, "--vcs-ref", ref]


def _rollback(dest: Path, branch: str) -> None:
    """Back to the state before `update` ran. The tree was verified clean on this same commit just before the
    branch was created, so a hard reset to HEAD drops only the staged rename and whatever a fixer hook rewrote.
    check=False: a rollback hiccup must never turn into a traceback."""
    git(dest, "reset", "-q", "--hard", "HEAD", check=False)
    _drop_pristine(dest)
    git(dest, "switch", "-q", "-", check=False)
    git(dest, "branch", "-D", branch, check=False)


def recorded_base_branch_error(answers_file: Path, kept: object) -> str | None:
    """An unquoted `1.10` loads as the float 1.1: copier would cast it to the wrong branch name "1.1"."""
    if isinstance(kept, str) and base_branch_error(kept) is None:
        return None
    return (
        f"base_branch in {answers_file.name} is {kept!r}, not a branch name (YAML reads an unquoted 1.10"
        " as the number 1.1): quote it, or run the update again with --base-branch <name>"
    )


def _exclude_regexes(
    recorded: dict, data: dict, ref: str, src: str
) -> tuple[str, str, list[str], list[str]] | None:
    """update_exclude_regexes, or None after one line on stderr: network, bad ref, no uvx."""
    try:
        return update_exclude_regexes(recorded, data, ref, src)
    except (subprocess.CalledProcessError, OSError) as e:
        print(
            f"the pre-check render of the pre-commit exclude failed with exit code {getattr(e, 'returncode', e)};"
            " nothing was changed (check network access and the template ref)",
            file=sys.stderr,
        )
        return None


@dataclass(frozen=True)
class UpdateRun:
    """What update() decided before it changes anything: the real run and the preview share it."""

    recorded: dict
    data: dict[str, str]
    target: str
    src: str
    legacy: bool
    migrating: bool
    refresh: bool
    # the name in the commit before the update: a v0.1.x update renames the file
    answers_name: str


# a git hook or `git rebase -x` sets these: git in the clone would then write to the real repository
# UV_PROJECT and UV_WORKING_DIR* send the `uv add` of a migration to another project
PREVIEW_UNSET = (
    "UV_PROJECT",
    "UV_PROJECT_ENVIRONMENT",
    "UV_WORKING_DIR",
    "UV_WORKING_DIRECTORY",
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_PREFIX",
)
# the lines of the scripts that an update runs
OWN_OUTPUT = ("sync_blocks: ", "migrate ", "bump_tools: ")
CLONE_CONFIG = (
    "core.hooksPath=/dev/null",
    "user.name=scaffold preview",
    "user.email=preview@localhost",
    "commit.gpgsign=false",
    "maintenance.auto=false",
    "gc.auto=0",
)


@contextlib.contextmanager
def preview_env():
    """No `uv add` of a migration installs the project (UV_PROJECT_ENVIRONMENT can name a real environment)."""
    saved = dict(os.environ)
    for name in PREVIEW_UNSET:
        os.environ.pop(name, None)
    os.environ["UV_NO_SYNC"] = "1"
    # a timeout of an agent's shell sends SIGTERM, which ends Python before the temporary folder is deleted
    old = signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, old)
        os.environ.clear()
        os.environ.update(saved)


def preview_update(dest: Path, run: UpdateRun) -> int:
    """Hardening 51: the real update in a temporary clone of the last commit. Exit 0, or 2 when it failed."""
    if git(dest, "rev-parse", "--show-prefix").stdout.strip():
        print(
            f"the preview needs the top folder of the repository, and {dest} is a subfolder",
            file=sys.stderr,
        )
        return 2
    committed = git(dest, "show", f"HEAD:{run.answers_name}", check=False)
    if (
        committed.returncode
        or committed.stdout != (dest / run.answers_name).read_text()
    ):
        print(
            f"{run.answers_name} has changes that are not committed: commit the file first (the preview reads the"
            " last commit)",
            file=sys.stderr,
        )
        return 2
    if git(dest, "status", "--porcelain").stdout.strip():
        print(
            "note: the preview leaves out the changes that are not committed. Commit or stash them before the"
            " update itself."
        )
    with preview_env(), tempfile.TemporaryDirectory(prefix="scaffold-preview-") as tmp:
        clone = Path(tmp) / dest.name
        config = [arg for pair in CLONE_CONFIG for arg in ("-c", pair)]
        made = git(
            Path(tmp), "clone", "-q", *config, str(dest), str(clone), check=False
        )
        if made.returncode:
            print(
                f"the preview could not clone {dest}; nothing was changed:\n{made.stderr}",
                file=sys.stderr,
            )
            return 2
        exclude = Path(
            git(
                dest,
                "rev-parse",
                "--path-format=absolute",
                "--git-path",
                "info/exclude",
            ).stdout.strip()
        )
        if exclude.is_file():  # local ignore rules are not part of a clone
            (clone / ".git/info").mkdir(exist_ok=True)
            shutil.copy(exclude, clone / ".git/info/exclude")
        print(
            "preview: the update runs in a temporary clone. Your project does not change.",
            flush=True,
        )
        rc = run_update(clone, run, preview=True)
    if rc not in (0, 1):
        print(f"the preview failed; nothing was changed in {dest}", file=sys.stderr)
        return 2
    return 0


SETTINGS = ".claude/settings.json"
# "Updating to vX" is for each project below X. "Updating a vX project" is for a project at X or below: its steps
# are the ones that an old project has to take by hand
UPDATING = re.compile(
    r"^### (Updating (to|a) v(\d+\.\d+\.(?:\d+|x))\b.*)$", re.MULTILINE
)
REQUIREMENT = re.compile(
    r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;]*)"
)


def _at(dest: Path, base: str, path: str) -> str | None:
    shown = git(dest, "show", f"{base}:./{path}", check=False)
    return None if shown.returncode else shown.stdout


def _now(dest: Path, path: str) -> str | None:
    return (dest / path).read_text() if (dest / path).is_file() else None


def untracked(dest: Path) -> frozenset[str]:
    out = git(dest, "ls-files", "-o", "--exclude-standard", "-z").stdout
    return frozenset(filter(None, out.split("\0")))


def changed_files(
    dest: Path, base: str, known: frozenset[str] = frozenset()
) -> list[tuple[str, str, int, int]]:
    """(A, M or D, path, lines added, lines removed) against the commit before the update. `known`: untracked files
    from before it, which git hides from the clean-tree check with status.showUntrackedFiles=no."""
    before = set(
        git(dest, "ls-tree", "-r", "--name-only", "-z", base).stdout.split("\0")
    )
    rows = []
    for rec in filter(
        None,
        git(
            dest, "diff", "--numstat", "--no-renames", "--relative", "-z", base
        ).stdout.split("\0"),
    ):
        plus, minus, path = rec.split("\t", 2)
        kind = (
            "D" if not os.path.lexists(dest / path) else "M" if path in before else "A"
        )
        rows.append(
            (
                kind,
                path,
                int(plus) if plus != "-" else 0,
                int(minus) if minus != "-" else 0,
            )
        )
    for path in untracked(dest) - known:
        file = dest / path
        plain = file.is_file() and not file.is_symlink()
        rows.append(("A", path, len(file.read_bytes().splitlines()) if plain else 0, 0))
    return sorted(set(rows), key=lambda r: r[1])


def _requirements(text: str | None) -> dict[str, str]:
    data = tomllib.loads(text or "")
    project = data.get("project", {})
    lists = [
        project.get("dependencies", []),
        *project.get("optional-dependencies", {}).values(),
    ]
    lists += data.get("dependency-groups", {}).values()
    found: dict[str, set[str]] = {}
    for spec in (s for specs in lists for s in specs if isinstance(s, str)):
        if m := REQUIREMENT.match(spec):
            found.setdefault(_dist(m[1]), set()).add(m[2].strip())
    # two groups can name one tool, one of them without a version
    return {name: " or ".join(sorted(v - {""})) for name, v in found.items()}


def _permissions(text: str | None) -> set[tuple[str, str]]:
    perms = json.loads(text or "{}").get("permissions", {})
    return {
        (lst, e)
        for lst, entries in perms.items()
        if isinstance(entries, list)
        for e in entries
    }


def old_scaffold_paths() -> list[str]:
    """Paths that an older template owned (template/migrations.yml). A moved seed and project.mk are the team's."""
    ownership = yaml.safe_load((ROOT / "template/ownership.yml").read_text())
    owned = _seed_spec(ownership["owned"])
    entries = yaml.safe_load((ROOT / "template/migrations.yml").read_text())
    return [".claude/skills/review/**"] + [
        e["path"]
        for e in entries
        if e["action"] == "delete"
        or (e["action"] == "move" and owned.match_file(e["to"]))
    ]


def old_tool_lines(answers: dict) -> list[str]:
    """Hardening 62 (a): a stored tool version below the scaffold's pin, with the command that changes it."""
    if "dbt" not in (answers.get("packs") or []):
        return []
    formatter = answers.get("sql_formatter")
    lines = []
    for tool, key, pin_key in (
        ("dbt-bouncer", "dbt_bouncer_version", "dbt_bouncer_pin"),
        (formatter, "sql_formatter_version", f"{formatter}_pin"),
    ):
        if pin_key not in PINS or (stored := _pin(answers.get(key))) is None:
            continue
        pin = PINS[pin_key]["default"]
        if _version(stored) < _version(pin):
            lines.append(
                f"  {tool} {stored}, the scaffold pins {pin}: uvx {COPIER} update --vcs-ref=:current:"
                f" -a {ANSWERS_FILE} --trust --defaults -d {key}={pin}"
            )
    return lines


def update_summary(
    dest: Path,
    base: str,
    answers_name: str,
    target: str,
    known: frozenset[str] = frozenset(),
) -> list[str]:
    """What the update changed, read from git and the files, never from what the run meant to do."""
    old = yaml.safe_load(_at(dest, base, answers_name) or "") or {}
    try:
        new = yaml.safe_load(_now(dest, ANSWERS_FILE) or "") or {}
    except yaml.YAMLError:
        new = None
    # conflict markers in the answers file give an error, or one long string
    if not isinstance(new, dict):
        new = {**old, "_commit": target}
    out = ["", f"template {old.get('_commit')} -> {new.get('_commit')}"]
    try:
        low, high = (parse_template_version(str(a.get("_commit"))) for a in (old, new))
    except ValueError:
        low = high = (0, 0, 0)
    sections = []
    for title, kind, text in UPDATING.findall((ROOT / "README.md").read_text()):
        version = _version(text.replace("x", "9999"))
        if low < version <= high if kind == "to" else low <= version < high:
            sections.append(f"  {title}")
    if sections:
        out += ["read these sections of the scaffold README:", *sections]
    spec = _seed_spec(
        yaml.safe_load((ROOT / "template/ownership.yml").read_text())["owned"]
        + old_scaffold_paths()
    )
    rows = changed_files(dest, base, known)
    for title, mine in (
        ("files of the scaffold", True),
        ("files of your team, or shared with the scaffold", False),
    ):
        part = [r for r in rows if spec.match_file(r[1]) is mine]
        out.append(f"{title}: {len(part)}")
        out += [
            f"  {kind} {path} (+{plus} -{minus})" for kind, path, plus, minus in part
        ]
    try:
        was, now = (
            _requirements(_at(dest, base, "pyproject.toml")),
            _requirements(_now(dest, "pyproject.toml")),
        )
        moved = [
            f"  {n} {was[n]} -> {v}"
            for n, v in sorted(now.items())
            if n in was and was[n] != v
        ]
    # conflict markers, another encoding or an odd shape
    except (ValueError, TypeError, AttributeError):
        moved = ["  not read: pyproject.toml"]
    if moved:
        out += ["versions in pyproject.toml:", *moved]
    if git(dest, "check-ignore", "-q", SETTINGS, check=False).returncode == 0:
        out.append(f"permissions: not listed, because git ignores {SETTINGS}")
    else:
        try:
            had, has = (
                _permissions(_at(dest, base, SETTINGS)),
                _permissions(_now(dest, SETTINGS)),
            )
            perms = [f"  + {lst}: {e}" for lst, e in sorted(has - had)] + [
                f"  - {lst}: {e}" for lst, e in sorted(had - has)
            ]
        except (ValueError, TypeError, AttributeError):
            perms = [f"  not read: {SETTINGS}"]
        if perms:
            out += [f"permissions in {SETTINGS}:", *perms]
    if tools := old_tool_lines(new):
        out += [
            (
                "tool versions older than the scaffold's. A pin of your team is a good reason to keep one. A newer"
                " dbt-bouncer can report failures that the baseline does not hold. Commit the update first:"
            ),
            *tools,
        ]
    return out


def update(
    dest: Path, ref: str | None, dry_run: bool, base_branch: str | None = None
) -> int:
    """Bring a project to the installed plugin's template version (or an explicit --ref).

    Exit 0 ok, 1 conflicts left, 2 refused or rolled back (nothing changed), 3 copier failed."""
    current = dest / ANSWERS_FILE
    if current.is_file():
        answers_file, legacy = current, False
    # another template's .copier-answers.yml is never renamed
    elif is_legacy_project(dest):
        answers_file, legacy = dest / LEGACY_ANSWERS_FILE, True
    else:
        print(
            f"neither {ANSWERS_FILE} nor a project-scaffold {LEGACY_ANSWERS_FILE} found in {dest}"
            " — not a scaffolded project",
            file=sys.stderr,
        )
        return 2
    recorded = yaml.safe_load(answers_file.read_text()) or {}
    try:
        project = parse_template_version(str(recorded.get("_commit", "")))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    plugin = parse_template_version(f"v{PLUGIN_VERSION}")
    project_v = "v" + ".".join(map(str, project))
    if project > plugin:
        print(
            f"project is on template {project_v} but the installed plugin is v{PLUGIN_VERSION}"
            f" — update the plugin first: {PLUGIN_UPDATE}",
            file=sys.stderr,
        )
        return 2
    if base_branch is not None and (err := base_branch_error(base_branch)):
        print(err, file=sys.stderr)
        return 2
    rename = False
    if project == plugin and ref is None:
        if base_branch is None or recorded.get("base_branch") == base_branch:
            already = (
                f" The base branch is already {base_branch}." if base_branch else ""
            )
            print(
                f"already at plugin version v{PLUGIN_VERSION} — nothing to update.{already} Update the plugin"
                f" to get a newer template ({PLUGIN_UPDATE}); to redo a bad update use"
                " `copier recopy` or the abandon steps"
            )
            return 0
        # a renamed default branch (Review Focus 4): the same template version, only the answer changes
        ref, rename = str(recorded["_commit"]), True
        print(
            f"already at plugin version v{PLUGIN_VERSION}; updating at {ref} to record base_branch {base_branch}"
        )
    src = str(recorded.get("_src_path", DEFAULT_SRC))
    if (
        (ref is None or rename)
        and src.startswith(REMOTE_PREFIXES)
        and (err := missing_release(src))
    ):
        print(err, file=sys.stderr)
        return 2
    # C5: without --data, `--defaults` silently takes the default for an answer the file lacks.
    # The detected folder is a best guess (the first candidate holding a *.md record), never a certainty.
    data = (
        {}
        if "decisions_dir" in recorded
        else {"decisions_dir": detect_decisions_dir(dest)}
    )
    # the flag also replaces a recorded answer: a renamed default branch (plan R5)
    if base_branch is not None:  # validated above
        if recorded.get("base_branch") != base_branch:
            data["base_branch"] = base_branch
    elif "base_branch" not in recorded:
        if (found := detect_base_branch(dest)) is None:
            print(
                "base_branch is not in the answers file and origin/HEAD is not set: run the update again with"
                " --base-branch <the branch pull requests merge into>",
                file=sys.stderr,
            )
            return 2
        data["base_branch"] = found
    elif err := recorded_base_branch_error(answers_file, recorded["base_branch"]):
        print(err, file=sys.stderr)
        return 2
    target = ref or f"v{PLUGIN_VERSION}"
    # by version, not by answers-file name: a rerun after an aborted run already has the rename committed
    migrating = project < ONE_SHAPE
    # Hardening 4: a version bump refreshes the adopt-day exclude. A renamed base branch adds no owned path.
    # Review Minor 5: a file without a top-level exclude has nothing to refresh, and copier's sync writes only
    # blocks, so the file has none after copier either. The two preview renders are then skipped (20 to 40 s).
    refresh = (
        not rename
        and project >= EXCLUDE_SINCE
        and (dest / PRECOMMIT).is_file()
        and TOP_EXCLUDE.search((dest / PRECOMMIT).read_bytes().decode()) is not None
    )
    run = UpdateRun(
        recorded, data, target, src, legacy, migrating, refresh, answers_file.name
    )
    top = git(dest, "rev-parse", "--absolute-git-dir", check=False)
    if top.returncode:
        print(f"{dest} is not a git repository: {top.stderr.strip()}", file=sys.stderr)
        return 2
    # the rollback switches back by name (`switch -`), which a detached HEAD does not have
    if git(dest, "symbolic-ref", "-q", "HEAD", check=False).returncode:
        print(
            "HEAD is detached: switch to a branch first (the update branch starts from it)",
            file=sys.stderr,
        )
        return 2
    if dry_run:
        return preview_update(dest, run)
    # early: a dirty tree is refused before the slow render (the late check below is for the reset window)
    if git(dest, "status", "--porcelain").stdout.strip():
        print(
            "the working tree is not clean: commit or stash first (copier refuses to update a dirty tree)",
            file=sys.stderr,
        )
        return 2
    return run_update(dest, run)


def run_update(dest: Path, run: UpdateRun, preview: bool = False) -> int:
    """The update itself, from the branch to the summary. `preview`: dest is the temporary clone, so the lines that
    name the branch, or how to leave it, stay out."""
    recorded, data, target, src = run.recorded, run.data, run.target, run.src
    legacy, migrating, refresh = run.legacy, run.migrating, run.refresh
    base, known = git(dest, "rev-parse", "HEAD").stdout.strip(), untracked(dest)
    cmd = update_argv(target, data)
    regexes = None
    # an aborted earlier run may have left these; after() must see only this run's hashes and list, and a left
    # marker would defer copier's sync task on a later update
    state = git_dir(dest)
    if not migrating and (state / LEGACY_TARGETS_FILE).is_file():
        # R10: keep the last migration's leftovers for the v0.2.1 migration record, and never reprint them as this
        # run's; a v0.1.x run still drops a stale list, because its own after() writes a fresh one
        (state / LEGACY_TARGETS_FILE).replace(state / LEGACY_TARGETS_PREVIOUS)
    for stale in (PRISTINE, PRISTINE_GITIGNORE, LEGACY_TARGETS_FILE, MIGRATING):
        (git_dir(dest) / stale).unlink(missing_ok=True)
    if "decisions_dir" in data:
        print(
            f"decisions_dir is not in the answers file; passing the detected {data['decisions_dir']} (a best guess)"
        )
    if "base_branch" in data:
        print(f"base_branch: passing {data['base_branch']}")
    # before the branch: a failed render (network, bad ref) then leaves nothing to undo
    if refresh and (regexes := _exclude_regexes(recorded, data, target, src)) is None:
        return 2
    if migrating:
        # before the branch: a failed render (network, bad ref) then leaves nothing to undo
        try:
            write_pristine(dest, recorded, src)
        except (subprocess.CalledProcessError, OSError) as e:
            print(
                f"rendering the project's own template version {recorded['_commit']} failed"
                f" ({getattr(e, 'returncode', e)}); nothing was changed (check network access and the template ref)",
                file=sys.stderr,
            )
            return 2
    # just before the branch (after the slow render): the rollback's reset --hard relies on this check
    if git(dest, "status", "--porcelain").stdout.strip():
        _drop_pristine(dest)
        print(
            "the working tree is not clean: commit or stash first (copier refuses to update a dirty tree)",
            file=sys.stderr,
        )
        return 2
    branch = free_branch(dest, "scaffold-update")
    if git(dest, "switch", "-c", branch, check=False).returncode:
        _drop_pristine(dest)
        print(
            f"could not create branch {branch} (git refused the name)", file=sys.stderr
        )
        return 2
    if not preview:
        print(f"created branch {branch}", flush=True)
    if legacy:
        # The one commit the tooling makes (spec §5.1 step 0): copier refuses a dirty tree, and a staged rename
        # counts as dirty. The team's hooks run normally (R2); a failing hook rolls everything back.
        moved = git(dest, "mv", LEGACY_ANSWERS_FILE, ANSWERS_FILE, check=False)
        commit = (
            git(dest, "commit", "-q", "-m", RENAME_COMMIT_MSG, check=False)
            if moved.returncode == 0
            else moved
        )
        if commit.returncode:
            _rollback(dest, branch)
            print(
                f"the v0.1.x answers-file rename was refused; nothing was changed:\n{commit.stdout}{commit.stderr}",
                file=sys.stderr,
            )
            return 2
        print(
            f"the update makes one commit: {RENAME_COMMIT_MSG}"
            if preview
            else f"committed on {branch}: {RENAME_COMMIT_MSG}",
            flush=True,
        )
    try:
        # the preview holds copier's output back: copier and uv print progress lines that say nothing about the change
        ran = subprocess.run(
            cmd, cwd=dest, check=False, capture_output=preview, text=preview
        )
        rc = ran.returncode
    except OSError as e:
        if preview:
            print(f"could not run {cmd[0]} ({e})", file=sys.stderr)
            return COPIER_FAILED
        print(
            f"could not run {cmd[0]} ({e}) after creating branch {branch}. To leave: `git switch -` and"
            f" `git branch -D {branch}`",
            file=sys.stderr,
        )
        return COPIER_FAILED
    if rc:
        if preview:
            print(
                f"{ran.stdout or ''}{ran.stderr or ''}\ncopier failed (exit {rc}); its output is above",
                file=sys.stderr,
            )
            return COPIER_FAILED
        renamed = " (it holds the answers-file rename commit)" if legacy else ""
        print(
            f"copier failed (exit {rc}) after creating branch {branch}{renamed}; its output is above."
            f" The tree may be partly written. To leave: restore the tree, then `git switch -` and"
            f" `git branch -D {branch}`",
            file=sys.stderr,
        )
        return COPIER_FAILED
    if preview:
        for ln in (ran.stdout or "").splitlines():
            if ln.startswith(OWN_OUTPUT):
                print(ln)
    # after() wrote this list (the stale one is gone): shown even when conflicts are left
    if (legacy_targets := git_dir(dest) / LEGACY_TARGETS_FILE).is_file():
        print(f"{LEFTOVERS_HEADER}\n{legacy_targets.read_text()}")
    # Hardening 4, as add-pack's plan F4: after copier, whose sync_blocks task rewrote the blocks of the same file
    if regexes is not None and (dest / PRECOMMIT).is_file():
        before = (dest / PRECOMMIT).read_bytes().decode()
        text, edit, line = update_exclude_refresh(before, regexes, target)
        if edit:
            (dest / PRECOMMIT).write_bytes(text.encode())
            print(edit)
        print(f"pre-commit exclude: {line}")
    hits = conflict_scan(dest)
    try:
        print("\n".join(update_summary(dest, base, run.answers_name, target, known)))
    except Exception as e:  # noqa: BLE001 the update is done: a summary never hides its conflicts or its exit code
        print(
            f"the summary failed ({type(e).__name__}: {e}): read git status and git diff",
            file=sys.stderr,
        )
        if preview:
            return COPIER_FAILED
    if hits:
        print(
            "the update leaves conflicts in these places:"
            if preview
            else "the update left conflicts; resolve them, then run make scaffold-guard:",
            *hits,
            sep="\n  ",
        )
        return 1
    return 0


ADDABLE_PACKS = ("dbt",)  # the python pack is for new projects only (D19)
# R19: the answers that update --answers (the change mode, A36) can change; the platform answers since v0.4.2
CHANGE_ANSWERS = frozenset(
    {
        "orchestration",
        "dbt_platform_plan",
        "dbt_platform_host",
        "dbt_jobs_sync",
        "dbt_billed_tier",
        "dbt_ci_database",
        "dbt_prod_targets",
        "bigquery_location",
        "bigquery_billing",
        "bigquery_maximum_bytes_billed",
        "fabric_sql_host",
        "fabric_query_timeout",
        "dbt_adapter",
        "dbt_adapter_version",
        "dbt_version",  # Hardening 45 (c): a dbt bump without raw copier. The pin check runs on it too
        "dbt_lint_hook",  # v0.6.0 review I3: render-only, so a project adopted earlier can switch it
    }
)
PLATFORM_MESH = (
    "orchestration platform does not support dbt mesh (cross-project refs) in this"
    " release: the free gates need a dbt platform token in GitHub to resolve the"
    " upstream projects. Use orchestration self-hosted, engine v1 and dbt-loom"
)
# design §6.5: the sweep keeps the schemas of open pull requests, and the new adapter's records need a turn-on
ADAPTER_SWITCH = (
    "this run changes dbt_adapter while the billed tier is on: run make scaffold-dbt-cleanup for each open"
    " pull request, turn the billed tier off with dbt_billed_tier false, change dbt_adapter, then turn the"
    " tier on in a second run"
)
BILLED_TO_PLATFORM = (
    "this run turns the billed tier off and the platform on: copier then deletes the"
    " nightly sweep, and the pull request datasets stay. Close the open pull requests,"
    " run the sweep (gh workflow run scaffold-dbt-sweep.yml), turn the billed tier off"
    " with dbt_billed_tier false, then turn the platform on in a second run"
)


def pack_questions(pack: str) -> set[str]:
    """The question names of template/packs/<pack>/questions.yml (copier's `_` settings are not questions)."""
    docs = yaml.load_all(
        (PACKS_DIR / pack / "questions.yml").read_text(), Loader=_Loader
    )
    return {
        k for d in docs if isinstance(d, dict) for k in d if not str(k).startswith("_")
    }


REBASELINE_COMMAND = (
    "uv run --script scripts/scaffold/guard.py --rebaseline-pack {pack}"
)


def add_pack_record(
    answers: dict,
    pack: str,
    number: str,
    entries: int,
    date: str,
    dbt: dict,
    *,
    rebaselined: bool = True,
    exclude: str = "unchanged",
) -> str:
    """The framework record of `update --add-pack` (Task 10), next to the adoption record. N5: a step that was not
    taken (`rebaselined` False, `baselines` None) is named with its command."""
    packs = ", ".join(answers["packs"])
    guard = (
        f"- Guard baseline: `{BASELINE}`, rebaselined for pack {pack}"
        f" (`# rebaselined for pack {pack}`), {entries} baselined suppression(s)."
        if rebaselined
        else f"- Guard baseline: `{BASELINE}`, not rebaselined for pack {pack}: run"
        f" `{REBASELINE_COMMAND.format(pack=pack)}`"
    )
    return "\n".join(
        [
            f"# {number} — Add the {pack} pack to project-scaffold ({date}, scaffold.py)",
            "",
            "**Status:** proposed — the team confirms the tool versions below",
            "**Supersedes:** —",
            "**Spec:** project-scaffold, `docs/scaffold/about.md`",
            "",
            "## Context",
            "",
            (
                f"The {pack} pack was added to this adopted repository with `scaffold.py update --add-pack {pack}`."
                " The scaffold judges only what changes after the pack arrives: the pack's rules replace the core"
                " rule for their file types, so the guard baseline moved the existing suppressions in those files"
                " to the pack's rules, and the bouncer baselines record today's failures."
            ),
            "",
            "## Choice",
            "",
            f"- Packs: {packs}.",
            guard,
            f"- Pre-commit exclude: {exclude}.",
            *dbt_record_lines(answers, dbt),
            "",
            "## Consequences accepted",
            "",
            f"- The {pack} gates run in `make scaffold-ci` and `scaffold-ci.yml` from now on.",
            "- Existing models are not retrofitted: the baselines hold today's debt, and the ratchet stops it growing.",
            "",
        ]
    )


def _turns_billed_on(old: dict, merged: dict) -> bool:
    """The run turns the billed tier on: the egress record is written once, then."""
    return copier_bool(merged.get("dbt_billed_tier", False)) and not copier_bool(
        old.get("dbt_billed_tier", False)
    )


def _newest_record(dest: Path, answers: dict, name: str) -> str | None:
    """The file name of the record of this kind with the highest number, or None: what a new one supersedes."""
    folder = dest / answers.get("decisions_dir", DEFAULT_DECISIONS_DIR)
    found = [
        (int(m[1]), f.name)
        for f in (folder.glob(f"*-{name}.md") if folder.is_dir() else [])
        if (m := RECORD_NUMBER.match(f.name))
    ]
    return max(found)[1] if found else None


def write_warehouse_record(dest: Path, answers: dict) -> str:
    """Write the egress record with the next number; returns its path. A second turn-on supersedes the newest
    earlier egress record (design §6.5)."""
    old = _newest_record(dest, answers, WAREHOUSE_RECORD)
    rel = _record_path(dest, answers, name=WAREHOUSE_RECORD)
    (dest / rel).parent.mkdir(parents=True, exist_ok=True)
    (dest / rel).write_text(
        warehouse_record(
            answers, Path(rel).name.split("-", 1)[0], today(), supersedes=old
        )
    )
    return rel


def write_risk_record(dest: Path, answers: dict) -> str:
    """Write the Fabric CI risk record with the next number, after the egress record; returns its path."""
    old = _newest_record(dest, answers, RISK_RECORD)
    rel = _record_path(dest, answers, name=RISK_RECORD)
    (dest / rel).parent.mkdir(parents=True, exist_ok=True)
    (dest / rel).write_text(
        risk_record(answers, Path(rel).name.split("-", 1)[0], today(), supersedes=old)
    )
    return rel


def _deny_names() -> str:
    """P3: the DENY of the risk and egress records, built from the mirror of the warehouse script's DENY_SET."""
    return ", ".join(DENY_SET)


def _prod_warehouses(answers: dict) -> str:
    return ", ".join(
        f"`{d}`"
        for d in sorted({t["database"] for t in answers["dbt_prod_targets"].values()})
    )


def warehouse_record(
    answers: dict, number: str, date: str, *, supersedes: str | None = None
) -> str:
    """A35: the egress ADR of the billed tier (spec §4.6), a framework record numbered with the team's records.
    P5: the **Adapter:** line under **Status:** tells the warehouse script's guard which adapter it is for."""
    adapter = answers.get("dbt_adapter")
    fabric = adapter == "fabric"
    ci = answers["dbt_ci_database"]
    schemas = ", ".join(
        f"`{t['schema']}_pr_<number>`" for t in answers["dbt_prod_targets"].values()
    )
    if (
        answers.get("dbt_adapter") == "bigquery"
        and answers.get("bigquery_billing", "on-demand") == "on-demand"
    ):
        cost = f"`maximum_bytes_billed` {maximum_bytes_billed(answers)} caps each CI query."
    elif fabric:  # design §6.5: the timeout, and the shared capacity as a review item
        cost = (
            "Fabric stops each dbt statement of the CI profile after"
            f" `fabric_query_timeout` {query_timeout(answers)} seconds. The capacity caps cost. CI and"
            " production share one Fabric capacity, so CI load can slow production."
            " Review item: the team checks the capacity load after the first pull requests."
        )
    else:  # R12
        cost = (
            "No byte cap applies: the warehouse capacity caps cost, and the cost rule is enforced by review."
            " Team action: run CI in a small reservation or a separate on-demand CI project."
        )
    if answers.get("dbt_adapter") == "bigquery":  # R21: the team confirms this identity
        prod = ", ".join(
            f"`{t['database']}.{t['schema']}`"
            for t in answers["dbt_prod_targets"].values()
        )
        identity = (
            "- CI identity: the workload identity pool's `principalSet` for this repository (the repository"
            f" variable `SCAFFOLD_WIF_PROVIDER`). Grant it BigQuery User on `{ci}` and BigQuery Data Viewer on"
            f" each production dataset ({prod}). The team grants this in the cloud project: the scaffold cannot"
            " enforce it from the repository. The build makes this principalSet an OWNER of each pull request"
            " dataset, so the nightly sweep, which runs as another member of the set, can drop it. This needs no"
            " other grant."
        )
    elif (
        fabric
    ):  # design §6.5: the CI app, its workspace role and the DENY on production
        identity = (
            "- CI identity: the Entra app in the repository variable `SCAFFOLD_FABRIC_CLIENT_ID`, in the tenant"
            " `SCAFFOLD_FABRIC_TENANT_ID`. It logs in with two federated credentials for this repository: one for"
            " pull requests, and one for the default branch of the repository, where GitHub runs the nightly sweep."
            f" Give it the Contributor role on the workspace of `{ci}`. Give it a DENY of {_deny_names()} on each production warehouse"
            f" ({_prod_warehouses(answers)}), as docs/packs/dbt.md shows (section 'The CI identity on Fabric')."
            f" Give it the same DENY on every other warehouse in the workspace, except `{ci}`."
            " Production deploys must use another service principal, because the DENY blocks every identity that"
            " shares this app. The team grants this in the workspace: the scaffold cannot enforce it from the"
            " repository. Each build checks the DENY on the production warehouses before it builds. It does not"
            " check the other warehouses. The Fabric CI risk record names what the DENY does not stop."
        )
    else:
        identity = "- CI identity: none. DuckDB runs on the runner itself (tests only)."
    login = (
        "a federated credential on an Entra app"
        if fabric
        else "workload identity federation"
    )
    kind = "schemas" if fabric else "datasets"
    where = f"the CI warehouse `{ci}`" if fabric else f"`{ci}`"
    return "\n".join(
        [
            f"# {number} — The billed tier queries the warehouse from GitHub ({date}, scaffold.py)",
            "",
            "**Status:** proposed — the team confirms the CI identity and the data paths below",
            f"**Adapter:** {adapter}",
            f"**Supersedes:** {f'`{supersedes}`' if supersedes else '—'}",
            "**Spec:** project-scaffold, `docs/scaffold/about.md`",
            "",
            "## Context",
            "",
            (
                "The billed tier builds each pull request's changed dbt models in the warehouse. GitHub-hosted runners"
                f" query the warehouse with a short-lived token from keyless login ({login})."
            ),
            "",
            "## Choice",
            "",
            (
                f"- Pull request {kind}: {schemas} in {where}, dropped when the pull request closes and by a nightly"
                " sweep."
            ),
            f"- Cost: {cost}",
            identity,
            *([f"- {LAKEHOUSE_DENY}"] if fabric else []),  # v0.5.1 review M2
            (
                "- Production state comes from parsing the base branch. The base branch is not always what is deployed:"
                " a model merged but not yet built in production fails the pre-check, which names it."
            ),
            "",
            "## Data paths to confirm",
            "",
            (
                "- dbt data tests log failure counts, not rows. Rows can appear in unit-test diffs and in warehouse error"
                f" messages in the workflow log (inference). Keep failing rows in the pull request {kind} with"
                " `store_failures`, not in the log."
            ),
            "- A pull request from a fork gets no warehouse credentials, and the build skips it.",
            "",
            "## Open team decisions",
            "",
            # R21: the change mode writes no other record that holds this decision
            f"- Whether `scaffold-dbt-warehouse` becomes a required status check on `{answers['base_branch']}`. Open."
            + (FABRIC_REQUIRED_CHECK if fabric else ""),
            "",
            "## Consequences accepted",
            "",
            "- Each pull request that changes a model costs warehouse time.",
            "",
        ]
    )


def risk_record(
    answers: dict, number: str, date: str, *, supersedes: str | None = None
) -> str:
    """Design §6.5: the Fabric CI risk record, written with the status proposed. The warehouse script's self-check
    blocks the Fabric build until the newest one has the status accepted on the base branch (D7). R-Z (Ruben
    2026-11-16, amends D8): one text. The evidence is probe F9 and findings R4. The bypass paths were not probed."""
    base = answers["base_branch"]
    return "\n".join(
        [
            f"# {number} — Pull request code can change the production warehouse on Fabric ({date}, scaffold.py)",
            "",
            "**Status:** proposed",
            f"**Supersedes:** {f'`{supersedes}`' if supersedes else '—'}",
            "**Spec:** project-scaffold, `docs/scaffold/about.md`",
            "",
            "## Context",
            "",
            (
                "The billed tier builds each pull request in the CI warehouse"
                f" `{answers['dbt_ci_database']}`. Its CI identity is an Entra app with the Contributor role on the"
                " workspace. That role gives the app CONTROL on each warehouse in the workspace, production too. To"
                f" stop mistakes, the app has a DENY of {_deny_names()} on each production warehouse"
                f" ({_prod_warehouses(answers)}). Each build checks that this DENY is in place before it builds."
                " The team applies the same DENY on every other warehouse in the workspace, except the CI warehouse."
                " Other warehouses in the workspace have no DENY unless the team adds one, and the build does not"
                " check them."
            ),
            "",
            LAKEHOUSE_DENY,  # v0.5.1 review M2
            "",
            "## Risk",
            "",
            (
                "Treat unreviewed pull request code as able to get past the DENY and then write to or drop"
                " production. The DENY stops mistakes, not this."
            ),
            "",
            "- In testing, the CI app removed a schema-level DENY by taking ownership of the schema.",
            "- Under the database-wide DENY, the app keeps CONTROL, TAKE OWNERSHIP and EXECUTE.",
            "- The ways around the database-wide DENY were not tested.",
            "",
            (
                "The DENY binds T-SQL only. A workspace Contributor can likely change or delete Fabric items, such as"
                " a warehouse, through the Fabric portal or the REST API. No T-SQL DENY binds that."
            ),
            "",
            "## Ways to close the gap",
            "",
            (
                "- A reviewer gate. A GitHub environment with required reviewers holds each billed job until a"
                " person approves it. The federated credential then uses the subject of that environment. When the"
                " billed jobs move into the environment, delete the federated credential with the subject that ends"
                " in `:pull_request`. Cost: a private repository needs GitHub Enterprise for required reviewers, and"
                " each billed build waits for a reviewer. docs/packs/dbt.md shows the setup (section 'Hardening on"
                " GitHub Enterprise')."
            ),
            (
                "- A CI identity with no production role. Cost: Fabric cannot query across workspaces. So the CI"
                " identity cannot read production, the build cannot defer to it, and CI needs its own workspace with"
                " its own copy of the source data. The billed tier in this release does not support that setup."
            ),
            "",
            "## Decision for the team",
            "",
            (
                "- Set the status to `accepted` to accept this risk, or to `rejected`. Then merge this record into"
                f" `{base}`. The Fabric billed build runs only when the newest risk record on `{base}` has the"
                " status `accepted`. With `rejected`, the build stays blocked. Turn the billed tier off, or close the"
                " gap and then set the status to `accepted`."
            ),
            (
                "- Make `scaffold-dbt-warehouse` a required status check only after the team accepts this record."
                " While a risk record is `proposed`, the check fails on every pull request, also on the pull request"
                " that accepts it. If the check is already required, an admin merges that pull request, or the team"
                " lifts the rule for it."
            ),
            "",
        ]
    )


# D11, vendor facts §3: the token kind per plan. Starter has no service tokens for jobs, so both are personal.
# Task 0 probe P1 checks the Starter plan token.
PLATFORM_TOKENS = {
    "starter": {
        "plan": "a personal access token of a user with a Read-only license",
        "sync": "a personal access token of a user with a Developer license (Owner or Member group)",
    },
    "enterprise": {
        "plan": "a service token with the Job Viewer permission set, for the projects in `jobs/*.yml`",
        "sync": "a service token with the Job Admin permission set, for the same projects",
    },
}


def _turns_platform_on(old: dict, merged: dict) -> bool:
    """The run turns the platform on: the egress record is written once, then."""
    return is_platform(merged) and not is_platform(old)


def write_platform_record(dest: Path, answers: dict) -> str:
    """Write the platform egress record with the next number; returns its path."""
    rel = _record_path(dest, answers, name=PLATFORM_RECORD)
    (dest / rel).parent.mkdir(parents=True, exist_ok=True)
    (dest / rel).write_text(
        platform_record(answers, Path(rel).name.split("-", 1)[0], today())
    )
    return rel


def platform_record(answers: dict, number: str, date: str) -> str:
    """D11: the egress ADR of the platform (spec §4.6), a framework record numbered with the team's records."""
    plan = answers["dbt_platform_plan"]
    tokens = PLATFORM_TOKENS[plan]
    base = answers["base_branch"]
    workflow = answers.get("dbt_jobs_sync", "manual") == "workflow"
    if workflow:
        sync = (
            f"- Sync token: the secret `DBT_API_KEY` of the environment `scaffold-dbt-jobs`: {tokens['sync']}."
            f" Only the push job on `{base}` uses it."
        )
    else:
        sync = (
            "- Sync token: not in GitHub. After each merge, a person runs `make scaffold-dbt-jobs-sync` with"
            f" {tokens['sync']}."
        )
    choice = [
        (
            f"- Plan token: the repository secret `DBT_API_KEY_READONLY`: {tokens['plan']}. Every pull request"
            " job of this repository can read it, because an environment cannot fence a pull request job. It reads"
            " job settings, runs and environment variable values in its scope, except the values of"
            " `DBT_ENV_SECRET_` variables, which dbt masks."
        ),
        sync,
    ]
    if plan == "starter":
        choice.append(
            "- On the Starter plan, both tokens are personal. They stop working when that person leaves or loses"
            " the license. Name the people here."
        )
    decisions = [
        *(
            [
                (
                    f"- Restrict the environment `scaffold-dbt-jobs` to the branch `{base}` (Settings, Environments,"
                    " Deployment branches) before you add its secret. GitHub creates a missing environment at the"
                    " first run that names it, with no branch rule. Without the rule, a branch author can add a job"
                    " that reads the sync token. Open."
                )
            ]
            if workflow
            else []
        ),
        (
            "- One jobs source for each dbt environment: only the `jobs/` folders of this repository sync to the"
            " dbt environments that `jobs/*.yml` names. A second repository or folder that syncs to the same"
            " environment deletes these jobs at its next sync, because `-l` limits by environment, not by"
            " repository. Open."
        ),
        "- Rotate the tokens on a team calendar: dbt platform documents no expiry. Open.",
        # R21 of v0.4.0: the change mode writes no other record that holds this decision
        f"- Whether `scaffold-dbt-jobs` (the plan job) becomes a required status check on `{base}`. Open.",
    ]
    return "\n".join(
        [
            f"# {number} — GitHub holds dbt platform tokens ({date}, scaffold.py)",
            "",
            "**Status:** proposed — the team confirms the tokens and the open decisions below",
            "**Supersedes:** —",
            "**Spec:** project-scaffold, `docs/scaffold/about.md`",
            "",
            "## Context",
            "",
            (
                "The dbt platform jobs of this repository are code in `jobs/*.yml`, applied with dbt-jobs-as-code."
                " The dbt platform already processes this data. The new fact is that GitHub holds tokens to it. The"
                f" tools call `https://{answers['dbt_platform_host']}`."
            ),
            "",
            "## Choice",
            "",
            *choice,
            "",
            "## Data paths to confirm",
            "",
            "- The plan comment names jobs and environment variables, never their values.",
            "- A pull request from a fork or from Dependabot gets no token, and the plan skips it.",
            (
                "- If the account restricts IP addresses (Enterprise+), allow the GitHub-hosted runners, or the jobs"
                " workflow cannot reach the API."
            ),
            "",
            "## Open team decisions",
            "",
            *decisions,
            "",
            "## Consequences accepted",
            "",
            (
                "- A job that someone edits in the dbt platform UI changes back on the next sync, when its name ends in"
                " `[[identifier]]`. A job without `[[identifier]]` is never changed or deleted by sync."
            ),
            "",
        ]
    )


def add_pack(
    dest: Path,
    pack: str,
    pack_answers: dict,
    ref: str | None,
    dry_run: bool,
    change: bool = False,
) -> int:
    """`update --add-pack`: add a pack to an adopted repo (Task 10). The update rules, a pre-check of the new owned
    paths against two previews, copier update on a branch, then the rebaseline, the framework files and the record.
    With `change`, the pack is installed already: the answers change, and the pack's one-time steps (rebaseline,
    seeds, bouncer baselines, add-pack record) are skipped (A36). A run that turns the billed tier on writes the
    egress record (A35).

    Exit 0 ok, 1 conflicts left, 2 refused or rolled back (nothing changed), 3 a step after copier failed."""
    mode = "update" if change else "add-pack"
    if pack not in ADDABLE_PACKS:
        print(
            f"only the {', '.join(ADDABLE_PACKS)} pack can be added to an adopted repo",
            file=sys.stderr,
        )
        return 2
    answers_file = dest / ANSWERS_FILE
    # S40: adopted = the answers file exists, as in adopt_refusal
    if not answers_file.is_file():
        print(
            f"{dest} is not adopted ({ANSWERS_FILE} not found): run /scaffold:adopt first",
            file=sys.stderr,
        )
        return 2
    status = git(dest, "status", "--porcelain", check=False)
    if status.returncode or status.stdout.strip():
        print(
            "the working tree is not clean: commit or stash first (copier refuses to update a dirty tree)",
            file=sys.stderr,
        )
        return 2
    recorded = yaml.safe_load(answers_file.read_text()) or {}
    packs = list(recorded.get("packs") or [])
    if pack in packs and not change:
        print(
            f"this repository already has the {pack} pack ({ANSWERS_FILE}): nothing to add",
            file=sys.stderr,
        )
        return 2
    if change and pack not in packs:
        print(
            f"this repository has no {pack} pack: add it with --add-pack {pack}",
            file=sys.stderr,
        )
        return 2
    # N1: the answers hold the pack's questions only; a `packs` key would replace the merged list in copier's data
    if unknown := sorted(set(pack_answers) - pack_questions(pack)):
        print(
            f"{', '.join(unknown)}: not a question of the {pack} pack; the --answers file holds only the"
            f" pack's answers ({', '.join(sorted(pack_questions(pack)))})",
            file=sys.stderr,
        )
        return 2
    # R19: other dbt answers need the one-time pack steps, which the change mode skips
    if change and (other := sorted(set(pack_answers) - CHANGE_ANSWERS)):
        print(
            f"{', '.join(other)}: the --answers change mode takes only the billed-tier and"
            " platform answers in this release (and dbt_adapter, dbt_adapter_version, dbt_version,"
            " dbt_lint_hook)",
            file=sys.stderr,
        )
        return 2
    try:
        project = parse_template_version(str(recorded.get("_commit", "")))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if project > parse_template_version(f"v{PLUGIN_VERSION}"):
        print(
            f"project is on template v{'.'.join(map(str, project))} but the installed plugin is v{PLUGIN_VERSION}"
            f" — update the plugin first: {PLUGIN_UPDATE}",
            file=sys.stderr,
        )
        return 2
    # update()'s C5 fills these in; add-pack takes them as recorded, so an older answers file updates first
    if missing := [k for k in ("base_branch", "decisions_dir") if k not in recorded]:
        print(
            f"{ANSWERS_FILE} has no {' or '.join(missing)}: run /scaffold:update-project first",
            file=sys.stderr,
        )
        return 2
    # N7: update()'s refusal; add-pack has no --base-branch, so the fix is the update-project run
    if err := recorded_base_branch_error(answers_file, recorded["base_branch"]):
        print(err, file=sys.stderr)
        return 2
    src = str(recorded.get("_src_path", DEFAULT_SRC))
    if (
        ref is None
        and src.startswith(REMOTE_PREFIXES)
        and (err := missing_release(src))
    ):
        print(err, file=sys.stderr)
        return 2
    ref = ref or f"v{PLUGIN_VERSION}"
    # S39: copier's own `_` keys never go into a --data-file
    old = {k: v for k, v in recorded.items() if not str(k).startswith("_")}
    merged = {**old, **pack_answers, "packs": packs if change else [*packs, pack]}
    detected: dict = {}
    if (
        not change
    ):  # review I2: the other way to the dbt pack runs the dbt detections of adopt
        merged, detected = dbt_detections(dest, merged)
        if "dbt_lint_hook" in merged and "dbt_lint_hook" not in pack_answers:
            # only pack_answers reach copier's --data
            pack_answers = {**pack_answers, "dbt_lint_hook": merged["dbt_lint_hook"]}
    # D12: the sweep goes with the billed tier; the datasets of open pull requests need it first
    if (
        change
        and copier_bool(old.get("dbt_billed_tier", False))
        and is_platform(merged)
        and not is_platform(old)
    ):
        print(BILLED_TO_PLATFORM, file=sys.stderr)
        return 2
    if (
        change
        and copier_bool(old.get("dbt_billed_tier", False))
        and copier_bool(merged.get("dbt_billed_tier", False))
        and merged.get("dbt_adapter") != old.get("dbt_adapter")
    ):
        print(ADAPTER_SWITCH, file=sys.stderr)
        return 2
    if errors := validate(merged):
        print("\n".join(errors), file=sys.stderr)
        return 2
    if err := dbt_refusal(dest, merged, adding=not change):
        print(err, file=sys.stderr)
        return 2
    # R1: before the renders and any write
    if err := dbt_pin_refusal(merged, mesh=dbt_mesh(dest, merged["dbt_projects"])):
        print(f"{mode} refused before any change — {err}", file=sys.stderr)
        return 2
    patterns = skip_patterns(merged)
    with tempfile.TemporaryDirectory(prefix="scaffold-add-pack-") as tmp:
        renders = []
        for name, data in (("old", old), ("new", merged)):
            (Path(tmp) / f"{name}.json").write_text(json.dumps(data))
            try:
                renders.append(
                    render_preview(
                        Path(tmp) / f"{name}.json", Path(tmp) / name, ref, src
                    )
                )
            except (subprocess.CalledProcessError, OSError) as e:
                print(
                    f"the pre-check render failed with exit code {getattr(e, 'returncode', e)}; nothing was changed"
                    " (check network access and the template ref)",
                    file=sys.stderr,
                )
                return 2
        before, rendered = renders
        seeds = _seed_spec(patterns)
        added = sorted(set(_files(rendered)) - set(_files(before)) - {ANSWERS_FILE})
        owned = [r for r in added if not seeds.match_file(r)]
        # Hardening 30: copier update removes the owned files that the new render drops, for example the billed
        # tier's files when it turns off. The plan names each one that the repository holds.
        removed = [
            r
            for r in sorted(
                set(_files(before)) - set(_files(rendered)) - {ANSWERS_FILE}
            )
            if not seeds.match_file(r) and (dest / r).exists()
        ]
        # plan F4: the adopt-day exclude names the owned patterns of the old render; the pack can add more
        exclude_old = owned_exclude_regex(_files(before))
        exclude_new = owned_exclude_regex(_files(rendered))
        precommit_text = (
            (dest / PRECOMMIT).read_bytes().decode()
            if (dest / PRECOMMIT).is_file()
            else ""
        )
        exclude_preview = refresh_precommit_exclude(
            precommit_text, exclude_old, exclude_new
        )[1]
        new_owned = [r for r in owned if not re.search(exclude_old, r)]
        # review Minor 1: every owned path of the new render, to name what the team's real line misses
        covered_new = [r for r in _files(rendered) if re.search(exclude_new, r)]
        if hits := [r for r in owned if (dest / r).exists()]:
            print(
                f"{mode} refused before any change — these scaffold-owned paths of the {pack} pack already exist:",
                *hits,
                sep="\n  ",
                file=sys.stderr,
            )
            return 2
        try:
            blocks = [
                ln
                for ln in adopt_plan(rendered, dest, patterns)
                if ln.startswith("block") and ln.split()[1] in ("insert", "create")
            ]
        except SystemExit as e:
            print(f"{mode} refused before any change — {e}", file=sys.stderr)
            return 2
        if err := dbt_ignore_refusal(rendered, dest):
            print(f"{mode} refused before any change — {err}", file=sys.stderr)
            return 2
        plan = [
            *(f"owned  add            {r}" for r in owned),
            *(f"owned  remove         {r}" for r in removed),
            *(
                f"seed   create         {r}"
                for r in added
                if seeds.match_file(r) and not (dest / r).exists()
            ),
            *blocks,
            *dbt_detection_plan(merged, detected),
            *(
                [
                    f"edit   {PRECOMMIT}: the scaffold exclude gains the {pack} pack's owned paths"
                ]
                if exclude_preview == "refreshed"
                else []
            ),
            *([] if change else dbt_framework_plan(dest, merged)),
            *(
                []
                if change
                else [
                    f"framework create  {_record_path(dest, merged, rendered, f'{ADD_PACK_RECORD}-{pack}')}"
                ]
            ),
            *(
                [
                    "framework create  "
                    + _record_path(
                        dest,
                        merged,
                        rendered,
                        WAREHOUSE_RECORD,
                        later=0 if change else 1,
                    )
                ]
                if _turns_billed_on(old, merged)
                else []
            ),
            *(
                [
                    "framework create  "
                    + _record_path(
                        dest,
                        merged,
                        rendered,
                        RISK_RECORD,
                        later=1 if change else 2,
                    )
                ]
                if _turns_billed_on(old, merged) and is_fabric_billed(merged)
                else []
            ),
            *(
                [
                    "framework create  "
                    + _record_path(
                        dest,
                        merged,
                        rendered,
                        PLATFORM_RECORD,
                        later=0 if change else 1,
                    )
                ]
                if _turns_platform_on(old, merged)
                else []
            ),
        ]
        print("\n".join(plan))
    # S31: read before copier writes anything
    dbt = {
        "dbt_projects": merged["dbt_projects"],
        "sources": dbt_sources(dest, merged),
        "sqlfluff_hooks": detected.get("sqlfluff_hooks", []),
        "ci_workflows": detected.get("ci_workflows", {}),
    }
    # S40: a list answer goes to --data as JSON, which copier reads as YAML
    data = {
        k: json.dumps(v) if isinstance(v, (list, dict)) else v
        for k, v in {
            **pack_answers,
            "packs": merged["packs"],
        }.items()  # N1: the merged packs last
    }
    cmd = update_argv(ref, data)
    if dry_run:
        print(dest, " ".join(cmd))
        return 0
    # the rollback switches back by name (`switch -`), which a detached HEAD does not have
    if git(dest, "symbolic-ref", "-q", "HEAD", check=False).returncode:
        print(
            "HEAD is detached: switch to a branch first (the update branch starts from it)",
            file=sys.stderr,
        )
        return 2
    # again after the slow renders: the rollback's reset and clean rely on a clean tree here
    if git(dest, "status", "--porcelain").stdout.strip():
        print(
            "the working tree is not clean: commit or stash first (copier refuses to update a dirty tree)",
            file=sys.stderr,
        )
        return 2
    branch = free_branch(dest, "scaffold-update")
    if git(dest, "switch", "-c", branch, check=False).returncode:
        print(
            f"could not create branch {branch} (git refused the name)", file=sys.stderr
        )
        return 2
    print(f"created branch {branch}")
    try:
        rc = subprocess.run(cmd, cwd=dest, check=False).returncode
    except OSError as e:
        print(f"could not run {cmd[0]} ({e})", file=sys.stderr)
        rc = None
    if rc != 0:
        # the tree was clean on this commit just before the branch: every untracked file is copier's
        git(dest, "clean", "-fdq", check=False)
        _rollback(dest, branch)
        print(
            f"copier update failed{f' (exit {rc})' if rc is not None else ''}; its output is above. The"
            f" {mode} was rolled back: branch {branch} is gone and nothing was"
            " changed",
            file=sys.stderr,
        )
        return 2
    hits = conflict_scan(dest)
    if hits:
        print(
            "the update left conflicts; resolve them, then run make scaffold-guard:",
            *hits,
            sep="\n  ",
        )
    # plan F4: after copier, whose sync_blocks task rewrote the blocks of the same file
    exclude, before_text, text = "unchanged", "", ""
    if (dest / PRECOMMIT).is_file():
        before_text = (dest / PRECOMMIT).read_bytes().decode()
        text, exclude = refresh_precommit_exclude(before_text, exclude_old, exclude_new)
        if exclude == "refreshed":
            (dest / PRECOMMIT).write_bytes(text.encode())
            print(
                f"edit   {PRECOMMIT}: the scaffold exclude gains the {pack} pack's owned paths"
            )
    elif exclude_old != exclude_new:
        exclude = "not found"
    exclude_line = exclude_outcome_line(
        exclude,
        new_owned,
        f"the {pack} pack",
        before=before_text,
        after=text,
        owned=covered_new,
    )
    leave = (
        f" To leave: restore the tree, then `git switch -` and `git branch -D {branch}`"
    )
    if change:  # A36: no one-time pack step runs again
        if _turns_billed_on(old, merged):
            try:
                rel = write_warehouse_record(dest, merged)
            except OSError as e:
                print(
                    f"writing the egress record failed on branch {branch}: {e}.{leave}",
                    file=sys.stderr,
                )
                return COPIER_FAILED
            print(f"framework wrote   {rel}")
            if is_fabric_billed(merged):  # design §6.5, after the egress record
                try:
                    rel = write_risk_record(dest, merged)
                except OSError as e:
                    print(
                        f"writing the risk record failed on branch {branch}: {e}.{leave}",
                        file=sys.stderr,
                    )
                    return COPIER_FAILED
                print(f"framework wrote   {rel}")
        if _turns_platform_on(old, merged):
            try:
                rel = write_platform_record(dest, merged)
            except OSError as e:
                print(
                    f"writing the egress record failed on branch {branch}: {e}.{leave}",
                    file=sys.stderr,
                )
                return COPIER_FAILED
            print(f"framework wrote   {rel}")
        print(f"pre-commit exclude: {exclude_line}")
        return 1 if hits else 0
    # step 5, in order: A18's rebaseline, the seeds, the bouncer baselines, the record. N5: a failed step leaves
    # the record naming what was not taken, and the exit-3 message the commands that are left, in order. Every
    # failure is shown, and the framework files on disk are listed even when a step after them failed.
    failures: list[Exception] = []
    left: list[str] = []
    framework = [
        *_dbt_seeds(dest, merged),
        *(_in(p, BOUNCER_BASELINE) for p in merged["dbt_projects"]),
    ]
    written: list[str] = []
    rebaselined = False
    try:
        rebaseline_guard(dest, pack)
        rebaselined = True
    except (subprocess.CalledProcessError, OSError) as e:
        failures.append(e)
        left.append(REBASELINE_COMMAND.format(pack=pack))
    try:
        if rebaselined:
            written, dbt, dbt_failed = write_dbt_pack_files(dest, merged, dbt)
            failures += [dbt_failed] if dbt_failed else []
        else:  # the bouncer baseline needs the seeded dbt-bouncer.yml when the user runs it later
            written, dbt = write_dbt_seeds(dest, merged), {**dbt, "baselines": None}
    except (subprocess.CalledProcessError, OSError, ValueError) as e:
        failures.append(e)
        written = [r for r in framework if (dest / r).is_file()]
        dbt = {**dbt, "baselines": None}
    if dbt["baselines"] is None:
        left.append(f"make {BOUNCER_BASELINE_TARGET}")
    rel: str | None = _record_path(dest, merged, name=f"{ADD_PACK_RECORD}-{pack}")
    try:
        text = add_pack_record(
            merged,
            pack,
            Path(rel).name.split("-", 1)[0],
            baseline_entries(dest / BASELINE),
            today(),
            dbt,
            rebaselined=rebaselined,
            exclude=exclude_line,
        )
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        (dest / rel).write_text(text)
    except (OSError, ValueError) as e:
        failures.append(e)
        rel = None
    egress = risk = None
    if _turns_billed_on(old, merged):  # A35, after the add-pack record
        try:
            egress = write_warehouse_record(dest, merged)
        except OSError as e:
            failures.append(e)
        if is_fabric_billed(merged):  # design §6.5, after the egress record
            try:
                risk = write_risk_record(dest, merged)
            except OSError as e:
                failures.append(e)
    if _turns_platform_on(old, merged):  # D11, after the add-pack record
        try:
            egress = write_platform_record(dest, merged)
        except OSError as e:
            failures.append(e)
    for path in [*written, *([rel] if rel else []), *(p for p in (egress, risk) if p)]:
        print(f"framework wrote   {path}")
    if failures:
        details = []
        for failed in failures:
            output = [getattr(failed, n, None) for n in ("stdout", "stderr")]
            details.append(
                "\n".join(o.strip() for o in output if o and o.strip()) or str(failed)
            )
        first = " (resolve the conflicts first)" if hits else ""
        print(
            f"a step after the copier update failed on branch {branch}: {'; '.join(details)}. The tree is partly"
            f" written.{' The record names the steps not taken.' if rel else ''}",
            *(
                [f"the steps left, in this order{first}:", *(f"  {c}" for c in left)]
                if left
                else []
            ),
            leave.strip(),
            sep="\n",
            file=sys.stderr,
        )
        return COPIER_FAILED
    return 1 if hits else 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("new", "adopt"):
        p = sub.add_parser(name)
        p.add_argument("--answers", type=Path, required=True)
        p.add_argument("--dest", type=Path, required=True)
        p.add_argument("--ref", help="template ref; default v<plugin version>")
        p.add_argument("--src", default=DEFAULT_SRC)
        p.add_argument("--dry-run", action="store_true")
        p.add_argument(
            "--allow-local-src",
            action="store_true",
            help="testing only: let a client render use a local --src (records the local path)",
        )
    sub.choices["adopt"].add_argument(
        "--new",
        action="store_true",
        help="the adopt step of `new`: no clean-tree check, pyproject refusal or branch",
    )
    upd = sub.add_parser("update")
    upd.add_argument("--dest", type=Path, required=True)
    upd.add_argument(
        "--ref",
        help="template ref; default v<plugin version>; does not override the"
        " project-newer-than-plugin refusal",
    )
    upd.add_argument("--dry-run", action="store_true")
    upd.add_argument(
        "--base-branch",
        help="the branch pull requests merge into; replaces a recorded answer",
    )
    upd.add_argument(
        "--add-pack",
        choices=ADDABLE_PACKS,
        help="add this pack to an adopted repo (needs --answers with the pack's answers)",
    )
    upd.add_argument(
        "--answers",
        type=Path,
        help="a JSON file of answers: with --add-pack, the pack's answers;"
        " alone, answers of an installed pack to change (A36)",
    )
    for name in ("personal-skill", "detect"):
        sub.add_parser(name).add_argument("--dest", type=Path, required=True)
    args = ap.parse_args(argv)
    args.dest = args.dest.resolve()
    if args.cmd == "personal-skill":
        write_overlay(
            args.dest,
            json.loads((ROOT / "overlay/personal/config.json").read_text())[
                "review_model"
            ],
        )
        return 0
    if args.cmd == "detect":
        precommit = team_precommit(args.dest)
        hook_ids = team_hook_ids(precommit)
        print(
            json.dumps(
                {
                    "decisions_dir": detect_decisions_dir(args.dest),
                    "base_branch": detect_base_branch(args.dest),
                    "formatter_hooks": [h for h in hook_ids if h in FORMATTER_HOOKS],
                    "precommit_hooks": hook_ids,
                    "precommit_exclude": precommit.get("exclude"),
                    "dbt": detect_dbt(args.dest),
                    "pr_templates": team_pr_templates(args.dest),
                }
            )
        )
        return 0
    # spec §5.3: before update, adopt or new touch anything
    if err := platform_refusal():
        print(err, file=sys.stderr)
        return 2
    if args.cmd == "update":
        if args.add_pack or args.answers is not None:
            if args.answers is None or args.base_branch is not None:
                ap.error(
                    "--add-pack needs --answers, and --answers takes no --base-branch"
                )
            pack_answers = json.loads(args.answers.read_text())
            if args.add_pack:
                return add_pack(
                    args.dest,
                    args.add_pack,
                    pack_answers,
                    args.ref,
                    dry_run=args.dry_run,
                )
            # A36: the change mode; dbt is the one pack with answers to change
            return add_pack(
                args.dest,
                "dbt",
                pack_answers,
                args.ref,
                dry_run=args.dry_run,
                change=True,
            )
        return update(args.dest, args.ref, args.dry_run, args.base_branch)

    answers = json.loads(args.answers.read_text())
    if errors := validate(answers):
        print("\n".join(errors), file=sys.stderr)
        return 2
    if args.cmd == "new" and not answers.get("packs"):  # C1
        print(
            "new needs at least one pack; a core-only scaffold is an adopt (/scaffold:adopt)",
            file=sys.stderr,
        )
        return 2
    if args.cmd == "new" and "dbt" in answers["packs"]:  # C8
        print("new dbt projects: not yet; adopt an existing dbt repo", file=sys.stderr)
        return 2
    remote = args.src.startswith(REMOTE_PREFIXES)
    if answers.get("audience") == "client" and not remote and not args.allow_local_src:
        print(LOCAL_SRC_REFUSAL, file=sys.stderr)
        return 2
    # before any side effect: a missing tag must not leave a half-made destination
    if args.ref is None and remote and (err := missing_release(args.src)):
        print(err, file=sys.stderr)
        return 2
    ref = args.ref or f"v{PLUGIN_VERSION}"
    # steps run with cwd=dest.parent: a relative local --src must be anchored to the caller's cwd
    src = str(Path(args.src).resolve()) if Path(args.src).exists() else args.src
    if args.cmd == "adopt":
        if err := adopt_refusal(args.dest, answers, new=args.new):
            print(err, file=sys.stderr)
            return 2
        return adopt(answers, args.dest, ref, src, new=args.new, dry_run=args.dry_run)
    if args.dest.exists() and any(args.dest.iterdir()):
        print(
            f"{args.dest} is not empty: new needs a missing or empty directory"
            " (use /scaffold:adopt for an existing repo)",
            file=sys.stderr,
        )
        return 2
    steps = [(args.dest.parent, ["git", "init", str(args.dest)])]
    steps += bootstrap_commands(answers, PACKS_DIR, args.dest)
    if args.dry_run:
        for cwd, cmd in steps:
            print(cwd, " ".join(cmd))
        return adopt(answers, args.dest, ref, src, new=True, dry_run=True)
    existed = args.dest.exists()
    rc = 2  # R9: every way out that does not reach a 0 from adopt is a failure, and is rolled back
    try:
        for cwd, cmd in steps:
            subprocess.run(cmd, cwd=cwd, check=True)
        # the refusals that hold for a fresh repo too (spec §1.1, plan R17): top folder, adopted, legacy, baseline
        if err := adopt_refusal(args.dest, answers, new=True):
            print(err, file=sys.stderr)
            rc = 2
        else:
            rc = adopt(answers, args.dest, ref, src, new=True)
    # SystemExit too (e.g. write_overlay after copier): R9 rolls back any failure after git init
    except (subprocess.CalledProcessError, OSError, SystemExit) as e:
        print(f"new: a setup step failed: {e}", file=sys.stderr)
        rc = 2
    finally:  # also on KeyboardInterrupt or an unexpected error, which then propagates after the rollback
        if rc:
            if left := _undo_new(args.dest, existed):
                print(
                    f"new rollback incomplete: {args.dest} is NOT as it was before this run;"
                    " remove these by hand:",
                    *left,
                    sep="\n  ",
                    file=sys.stderr,
                )
            else:
                print(
                    f"new rolled back: {args.dest} is as it was before this run (missing or empty)",
                    file=sys.stderr,
                )
    return 2 if rc else 0


if __name__ == "__main__":
    sys.exit(main())
