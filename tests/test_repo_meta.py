import json
import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from helpers import load_yaml_docs, version_tuple

REPO = Path(__file__).resolve().parents[1]


def _versions() -> tuple[str, str]:
    plugin = json.loads((REPO / ".claude-plugin/plugin.json").read_text())
    market = json.loads((REPO / ".claude-plugin/marketplace.json").read_text())
    entry = next(p for p in market["plugins"] if p["name"] == "scaffold")
    return plugin["version"], entry["version"]


def test_manifest_versions_agree():
    plugin_v, market_v = _versions()
    assert plugin_v == market_v


def test_plugin_version_is_plain_semver():
    """scaffold.py turns the plugin version into the template tag v<X.Y.Z> and compares it with
    the project's _commit as an int tuple; a suffix (rc1, dev) would break both."""
    plugin_v, _ = _versions()
    assert re.fullmatch(r"\d+\.\d+\.\d+", plugin_v), plugin_v


def test_migration_versions_not_ahead_of_the_plugin():
    """R15: the upper bound of D17's (previous release, HEAD]: no migration for a version this plugin is not."""
    plugin_v, _ = _versions()
    versions = {
        e["version"]
        for e in yaml.safe_load((REPO / "template/migrations.yml").read_text())
    }
    versions |= {
        m["version"] for m in load_yaml_docs(REPO / "copier.yml")[0]["_migrations"]
    }
    assert "v0.2.0" in versions  # presence sibling
    assert [v for v in versions if version_tuple(v) > version_tuple(plugin_v)] == []


def test_manifest_version_matches_release_input():
    """Release workflow sets SCAFFOLD_RELEASE_VERSION from its dispatch input (spec §6, SPEC-I3)."""
    wanted = os.environ.get("SCAFFOLD_RELEASE_VERSION")
    if wanted is None:
        pytest.skip("SCAFFOLD_RELEASE_VERSION not set")
    assert _versions() == (wanted, wanted)


def test_release_wires_version_input_into_make_ci():
    """Without this wiring the version==input gate above silently skips in the release run."""
    wf = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())
    ci_jobs = [
        job
        for job in wf["jobs"].values()
        if any(step.get("run") == "make ci" for step in job.get("steps", []))
    ]
    assert ci_jobs, "no release job runs `make ci`"
    for job in ci_jobs:
        env = {**wf.get("env", {}), **job.get("env", {})}
        assert env.get("SCAFFOLD_RELEASE_VERSION") == "${{ inputs.version }}"


def test_release_runs_the_serial_tests_after_make_ci():
    """Task 2+3 review Minor 5: make ci runs the tests in parallel; the release also runs them in one process."""
    jobs = yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())["jobs"]
    runs = [step.get("run") for step in jobs["verify"]["steps"]]
    assert "make ci" in runs
    assert runs[runs.index("make ci") + 1] == "make test-serial"


MAIN_GUARD = "Releases run only from main. This run started from {ref}."


def _release_jobs() -> dict:
    return yaml.safe_load((REPO / ".github/workflows/release.yml").read_text())["jobs"]


def test_release_runs_only_from_main():
    """A dispatch from another branch must not tag and release an unmerged commit. Hardening 2: the verify job
    fails on such a dispatch. A job `if` would skip the job, and a skipped job shows green."""
    jobs = _release_jobs()
    assert "verify" in jobs and "release" in jobs  # presence sibling: the jobs are read
    assert [n for n, job in jobs.items() if "if" in job] == []

    def needs_verify(name: str) -> bool:
        needs = jobs[name].get("needs", [])
        needs = [needs] if isinstance(needs, str) else needs
        return "verify" in needs or any(needs_verify(n) for n in needs)

    assert [n for n in jobs if n != "verify" and not needs_verify(n)] == []
    # the guard runs first, before the checkout and the slow gates
    guard = jobs["verify"]["steps"][0]
    assert guard["env"] == {"REF": "${{ github.ref }}"}
    # a failed guard or verify that continues on error shows green again
    assert "if" not in guard and not guard.get("continue-on-error")
    assert not jobs["verify"].get("continue-on-error")


@pytest.mark.parametrize(
    ("ref", "rc"),
    [
        ("refs/heads/main", 0),
        ("refs/heads/feat/v0.7.0", 1),
        ("refs/tags/v0.6.0", 1),
        ("refs/heads/main-old", 1),
    ],
)
def test_release_guard_fails_off_main_with_a_message(ref, rc):
    """Hardening 2: the guard step runs as GitHub runs it with `shell: bash` (bash --noprofile --norc -eo pipefail)
    and names the ref it started from."""
    guard = _release_jobs()["verify"]["steps"][0]
    assert guard["shell"] == "bash"  # without it, GitHub runs bash -e: no pipefail
    r = subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", guard["run"]],
        env={**os.environ, "REF": ref},
        capture_output=True,
        text=True,
        check=False,
    )
    assert r.returncode == rc, r.stdout + r.stderr
    message = MAIN_GUARD.format(ref=ref)
    assert (message in r.stdout) is bool(rc), r.stdout


def _precommit_repos() -> list[dict]:
    return yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text())["repos"]


def test_dependabot_watches_the_precommit_pins():
    """Hardening 2: Dependabot raises the hook revs of the repository's own .pre-commit-config.yaml. Without a
    `# frozen: vX.Y.Z` comment it would move a SHA pin to the HEAD of the hook's default branch (GitHub docs,
    supported ecosystems, pre-commit), so each SHA pin carries one."""
    updates = yaml.safe_load((REPO / ".github/dependabot.yml").read_text())["updates"]
    by_ecosystem = {u["package-ecosystem"]: u for u in updates}
    assert set(by_ecosystem) == {"github-actions", "uv", "pre-commit"}
    precommit = by_ecosystem["pre-commit"]
    assert precommit["directory"] == "/"
    assert precommit["schedule"] == {"interval": "weekly"}
    assert precommit["cooldown"] == {"default-days": 7}
    # one group: a rev and the Go module pin of the same tool can land in one pull request
    assert precommit["groups"] == {"pre-commit": {"patterns": ["*"]}}
    text = (REPO / ".pre-commit-config.yaml").read_text()
    revs = re.findall(r"^\s*rev: (.*)$", text, re.MULTILINE)
    assert len(revs) == len([r for r in _precommit_repos() if r["repo"] != "local"])
    assert revs  # presence sibling: the revs are read
    assert [
        r
        for r in revs
        if not re.fullmatch(r'"[0-9a-f]{40}"  # frozen: v\d+\.\d+\.\d+', r)
    ] == []


def _gitleaks_frozen_version() -> str:
    text = (REPO / ".pre-commit-config.yaml").read_text()
    m = re.search(
        r"repo: https://github.com/gitleaks/gitleaks\n\s*rev: \"[0-9a-f]{40}\"  # frozen: (v[\d.]+)",
        text,
    )
    assert m, "no frozen gitleaks rev"
    return m[1]


def test_ci_runs_secret_scan():
    """Spec §6: the repo scans itself for secrets once, via pre-commit, in `make ci`."""
    make = (REPO / "Makefile").read_text().splitlines()
    ci_prereqs = (
        next(ln for ln in make if ln.startswith("ci:")).split(":", 1)[1].split()
    )
    assert "audit" in ci_prereqs
    audit = make[make.index("audit:") + 1]
    assert "pre-commit run gitleaks-tree --all-files --hook-stage manual" in audit
    cfg = yaml.safe_load((REPO / ".pre-commit-config.yaml").read_text())
    hooks = {h["id"]: h for r in cfg["repos"] for h in r["hooks"]}
    tree = hooks["gitleaks-tree"]
    assert tree["entry"] == (
        "template/project/scripts/scaffold/secret-scan.sh"
        " --skip-list scripts/secret-scan-skip.lines"
    )
    assert tree["stages"] == ["manual"] and tree["always_run"] is True
    # Hardening 2: Dependabot can raise the gitleaks rev alone, so the Go module pin must follow it
    assert tree["additional_dependencies"] == [
        f"github.com/zricethezav/gitleaks/v8@{_gitleaks_frozen_version()}"
    ]


def _skip_entries(text: str) -> list[str]:
    return [
        ln.strip()
        for ln in text.splitlines()
        if ln.strip() and not ln.lstrip().startswith(("#", "{"))
    ]


def test_repo_secret_scan_skips_the_core_folders_only():
    """v0.5.3: the repo's own scan uses the template script with its own skip list. That list equals the core
    lines of the template's list, so the repo skips what a project without packs skips, and no more."""
    tmpl = REPO / "template/project/scripts/scaffold/secret-scan-skip.lines.jinja"
    core = _skip_entries(tmpl.read_text())
    assert ".venv/" in core  # presence sibling: the core lines are read
    assert _skip_entries((REPO / "scripts/secret-scan-skip.lines").read_text()) == core


def _run(*cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["uv", "run", *cmd], cwd=REPO, capture_output=True, text=True, check=False
    )


def test_repo_workflows_and_precommit_config_lint_clean():
    workflows = sorted(str(p) for p in (REPO / ".github/workflows").glob("*.yml"))
    assert workflows, "no workflows found"
    for cmd in [
        ("actionlint", *workflows),
        (
            "zizmor",
            "--offline",
            "--persona",
            "auditor",
            "--min-severity",
            "low",
            ".github/workflows/",
        ),
        ("pre-commit", "validate-config", ".pre-commit-config.yaml"),
    ]:
        r = _run(*cmd)
        assert r.returncode == 0, f"{cmd[0]}:\n{r.stdout}{r.stderr}"


def test_packaging_is_an_explicit_dev_dependency():
    """Ledger 77: bump_tools.py imports packaging, and the tests load bump_tools.py; the dev group must name it."""
    dev = tomllib.loads((REPO / "pyproject.toml").read_text())["dependency-groups"][
        "dev"
    ]
    names = {re.split(r"[<>=!~ \[]", d, maxsplit=1)[0].lower() for d in dev}
    assert "copier" in names  # presence sibling: the parse found the group
    assert "packaging" in names


def test_make_lint_checks_the_line_length_of_template_scripts():
    """Ledger 55: template scripts ship into projects whose ruff.toml sets line-length = 120."""
    lint = (
        (REPO / "Makefile").read_text().split("\nlint:\n", 1)[1].split("\ntest:", 1)[0]
    )
    assert (
        "uv run ruff check $(wildcard scripts) .github/scripts template/project/scripts tests"
        in lint
    )  # presence sibling
    assert (
        "uv run ruff check --line-length 120 --extend-select E501 template/project/scripts"
        in lint
    )
    # S19: ruff's walk skips a brace-named pack script (no .py suffix), so each lint line names them
    pack_scripts = re.search(
        r"^PACK_SCRIPTS := (.*)$", (REPO / "Makefile").read_text(), re.MULTILINE
    )
    assert pack_scripts and "bump_tools.py{% endif %}" in pack_scripts[1]
    assert [
        ln
        for ln in lint.splitlines()
        if "uv run ruff" in ln
        and "template/project/scripts" in ln
        and "$(PACK_SCRIPTS)" not in ln
    ] == []


def test_make_lint_reads_each_script_as_its_oldest_python(tmp_path):
    """Hardening 63: the scripts declare Python 3.11 and this repository runs a newer one, so `make lint` accepted a
    backslash inside an f-string expression, which 3.11 refuses."""
    shown = subprocess.run(
        ["make", "-n", "lint"], cwd=REPO, capture_output=True, text=True, check=True
    ).stdout
    (line,) = (ln for ln in shown.splitlines() if "--target-version py311" in ln)
    args = shlex.split(line)
    named = {a for a in args if a.endswith(("scripts", "}"))}
    scripts = [
        p.relative_to(REPO)
        for folder in ("scripts", "template/project/scripts")
        for p in (REPO / folder).rglob("*.py*")
        if p.is_file()
        and p.suffix != ".pyc"
        and 'requires-python = ">=3.11"' in p.read_text()
    ]
    assert len(scripts) >= 10
    # ruff walks a folder for .py files only, so a brace-named pack script has to be an argument
    assert [
        str(p)
        for p in scripts
        if str(p) not in named
        and not (p.suffix == ".py" and any(str(p).startswith(f"{n}/") for n in named))
    ] == []
    ruff = [a for a in args if a not in named]
    planted = tmp_path / "planted.py"
    for text, code in (("print(f\"{'\\n'.join([])}\")\n", 1), ('print(f"{[]}")\n', 0)):
        planted.write_text(text)
        ran = subprocess.run(
            [*ruff, str(planted)], cwd=REPO, capture_output=True, text=True, check=False
        )
        assert ran.returncode == code, ran.stdout + ran.stderr


def test_make_ci_still_runs_the_render_matrix():
    """§5.2 split: make test leaves the matrix out for speed; make ci, which CI and the release run, keeps it."""
    mk = (REPO / "Makefile").read_text()
    assert re.search(r"^ci: lint test matrix audit$", mk, re.MULTILINE)
    assert 'uv run pytest -m "not e2e and not matrix"' in mk
    assert "uv run pytest -m matrix -o addopts=" in mk
    pyproject = (REPO / "pyproject.toml").read_text()
    assert '"matrix: ' in pyproject


def test_test_targets_run_in_parallel_and_a_serial_target_exists():
    mk = (REPO / "Makefile").read_text()
    targets = dict(re.findall(r"^([a-z-]+):\n\t(.+)$", mk, re.MULTILINE))
    assert "-n auto --dist loadfile" in targets["test"]
    assert "-n auto --dist loadfile" in targets["matrix"]
    assert "-n" not in targets["test-serial"].split()
    assert "pytest-xdist" in (REPO / "pyproject.toml").read_text()


def test_copier_pin_matches_the_template_pin():
    """The scaffold's tests run the copier in pyproject.toml. Teams run the copier in template/pins.yml.
    A one-sided bump (as a Dependabot pull request makes) would test one version and ship another."""
    deps = tomllib.loads((REPO / "pyproject.toml").read_text())["dependency-groups"]
    pins = [
        d
        for group in deps.values()
        for d in group
        if isinstance(d, str) and d.startswith("copier==")
    ]
    assert len(pins) == 1, pins
    template_pin = load_yaml_docs(REPO / "template/pins.yml")[0]["copier_version"][
        "default"
    ]
    assert pins[0] == f"copier=={template_pin}"


# Idea 33: Dependabot raises the pins of the repository's own workflows and .pre-commit-config.yaml. It never
# raises template/pins.yml, so the template would ship an older pin than the repository runs. These two tests
# make such a Dependabot pull request fail until pins.yml has the same pins. The key prefix of each action in
# pins.yml (<prefix>_sha and <prefix>_version):
ACTION_PIN_KEYS = {
    "actions/checkout": "checkout",
    "astral-sh/setup-uv": "setup_uv",
    "actions/cache": "cache",
    "google-github-actions/auth": "google_auth",
}
PIN_PARITY_HINT = "update template/pins.yml in this Dependabot pull request"


def _template_pins() -> dict:
    return {
        k: v["default"]
        for k, v in load_yaml_docs(REPO / "template/pins.yml")[0].items()
    }


def test_template_action_pins_match_the_repo_workflows():
    """Idea 33: for each action that the repository's workflows use, the SHA and the version equal pins.yml."""
    pins = _template_pins()
    # every action pin of the template has a mapping here, so a new one is not left out of the comparison
    assert {k for k in pins if k.endswith("_sha")} == {
        f"{prefix}_sha" for prefix in ACTION_PIN_KEYS.values()
    }
    used: dict[str, set[tuple[str, str]]] = {}
    for wf in sorted((REPO / ".github/workflows").glob("*.yml")):
        for ln in wf.read_text().splitlines():
            if not re.match(r"\s*(- )?uses:", ln):
                continue
            uses = ln.split("uses:", 1)[1].strip()
            m = re.fullmatch(
                r"([\w.-]+/[\w.-]+)@([0-9a-f]{40})  # (v\d+\.\d+\.\d+)", uses
            )
            assert m, (
                f"{wf.name}: action not pinned as <owner>/<name>@<sha>  # <version>: {uses}"
            )
            used.setdefault(m[1], set()).add((m[2], m[3]))
    unmapped = sorted(set(used) - set(ACTION_PIN_KEYS))
    assert unmapped == [], (
        f"add these actions to ACTION_PIN_KEYS (and to pins.yml): {unmapped}"
    )
    compared = [
        (
            action,
            pin,
            (
                pins[f"{ACTION_PIN_KEYS[action]}_sha"],
                pins[f"{ACTION_PIN_KEYS[action]}_version"],
            ),
        )
        for action, repo_pins in used.items()
        for pin in repo_pins
    ]
    assert compared  # presence sibling: at least one action was compared
    mismatched = [
        (action, repo, tmpl) for action, repo, tmpl in compared if repo != tmpl
    ]
    assert mismatched == [], (
        f"{PIN_PARITY_HINT}: (action, repo pin, template pin) {mismatched}"
    )


def test_template_gitleaks_pin_matches_the_repo_hook():
    """Idea 33: the gitleaks hook of the template has the rev and the version of the repository's own hook."""
    pins = _template_pins()
    text = (REPO / ".pre-commit-config.yaml").read_text()
    rev = re.search(
        r"repo: https://github.com/gitleaks/gitleaks\n\s*rev: \"([0-9a-f]{40})\"", text
    )
    assert rev, "no gitleaks rev"
    assert (pins["gitleaks_rev"], pins["gitleaks_version"]) == (
        rev[1],
        _gitleaks_frozen_version(),
    ), PIN_PARITY_HINT
