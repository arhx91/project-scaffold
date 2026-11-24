"""The pin-freshness report (backlog Idea 25): .github/scripts/pin_freshness.py and its weekly workflow."""

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from packaging.version import Version

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "pin_freshness", REPO / ".github/scripts/pin_freshness.py"
)
pf = importlib.util.module_from_spec(_spec)
sys.modules["pin_freshness"] = (
    pf  # dataclasses look the module up while the class is built
)
_spec.loader.exec_module(pf)

NOW = datetime(2026, 11, 24, 6, 17, tzinfo=UTC)
OLD = (NOW - timedelta(days=30)).isoformat()


def _file(
    package: str,
    version: str,
    *,
    uploaded: str = OLD,
    yanked: bool = False,
    sdist: bool = False,
) -> dict:
    name = package.replace("-", "_")
    filename = (
        f"{name}-{version}.tar.gz" if sdist else f"{name}-{version}-py3-none-any.whl"
    )
    return {"filename": filename, "upload-time": uploaded, "yanked": yanked}


def _fake(files_by_package: dict[str, list[dict]]) -> pf.Fetch:
    return lambda package: {"files": files_by_package[package]}


def _pins_at(overrides: dict[str, str] | None = None) -> dict[str, list[dict]]:
    """A PyPI where the latest release of each watched package equals its pin, unless overridden."""
    pins = pf.load_pins()
    files = {pkg: [_file(pkg, str(pins[key]))] for key, pkg in pf.WATCHED.items()}
    for key, version in (overrides or {}).items():
        pkg = pf.WATCHED[key]
        files[pkg].append(_file(pkg, version))
    return files


def _rows(overrides: dict[str, str] | None = None) -> list:
    return pf.check(pf.load_pins(), _fake(_pins_at(overrides)), NOW)


# --- the pins file ---------------------------------------------------------------------------------------------------


def test_every_pins_key_is_watched_or_unwatched_with_a_reason():
    """A new pin cannot slip past the report: it must be added to WATCHED or get a reason in UNWATCHED."""
    keys = set(pf.load_pins())
    assert len(keys) > 20  # presence: the real pins file was read
    assert set(pf.WATCHED) & set(pf.UNWATCHED) == set()
    assert keys == set(pf.WATCHED) | set(pf.UNWATCHED)
    assert all(reason.strip() for reason in pf.UNWATCHED.values())


def test_every_watched_pin_is_a_version():
    pins = pf.load_pins()
    for key in pf.WATCHED:
        Version(str(pins[key]))  # raises InvalidVersion on a typo


# --- latest_release --------------------------------------------------------------------------------------------------


def test_latest_release_skips_prereleases_dev_releases_yanked_unparsable_and_new():
    recent = (NOW - timedelta(days=2)).isoformat()
    files = [
        _file("tool", "1.2.0"),
        _file("tool", "1.2.1", sdist=True),
        _file("tool", "1.3.0", yanked=True),
        _file("tool", "1.4.0rc1"),
        _file("tool", "1.4.0.dev3"),
        _file("tool", "1.5.0", uploaded=recent),  # inside the 7-day cooldown
        {"filename": "tool-9.9.9.win32.exe", "upload-time": OLD, "yanked": False},
    ]
    assert pf.latest_release("tool", _fake({"tool": files}), NOW) == Version("1.2.1")


def test_the_cooldown_counts_from_the_first_upload_of_a_version():
    """A wheel added later to an old release does not restart its cooldown."""
    late = (NOW - timedelta(days=1)).isoformat()
    files = [
        _file("tool", "1.0.0"),
        _file("tool", "2.0.0"),
        _file("tool", "2.0.0", uploaded=late, sdist=True),
    ]
    assert pf.latest_release("tool", _fake({"tool": files}), NOW) == Version("2.0.0")


def test_a_version_with_one_file_not_yanked_still_counts():
    files = [
        _file("tool", "1.0.0"),
        _file("tool", "2.0.0", yanked=True),
        _file("tool", "2.0.0", sdist=True),
    ]
    assert pf.latest_release("tool", _fake({"tool": files}), NOW) == Version("2.0.0")


def test_latest_release_without_a_usable_release_is_an_error():
    with pytest.raises(LookupError, match="no final release older than 7 days"):
        pf.latest_release("tool", _fake({"tool": [_file("tool", "2.0.0b1")]}), NOW)


# --- is_behind -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pinned", "latest", "behind"),
    [
        ("1.12.5", "1.12.5", False),  # current
        ("1.12.5", "1.12.7", False),  # a patch release alone does not count (dbt-core)
        ("4.0.0", "4.8.0", True),  # a minor release counts (dbt-bouncer)
        ("1.12.5", "2.0.0", True),  # a major release counts
        ("0.16.9", "0.16.12", False),  # 0.x: a patch release does not count
        (
            "0.16.9",
            "0.17.0",
            True,
        ),  # 0.x: the minor number carries the breaking changes (ruff)
        ("0.0.84", "0.0.109", True),  # 0.0.x: every release counts (ty)
        ("0.0.84", "0.0.84", False),
        (
            "2.0.0",
            "1.9.0",
            False,
        ),  # a pin ahead of PyPI (a yanked latest) is not behind
    ],
)
def test_is_behind(pinned, latest, behind):
    assert pf.is_behind(Version(pinned), Version(latest)) is behind


# --- report and signature --------------------------------------------------------------------------------------------


def test_report_labels_and_orders_the_rows():
    pins = pf.load_pins()
    core = Version(str(pins["dbt_core_pin"]))
    rows = _rows(
        {
            "ruff_version": "9.0.0",
            "dbt_core_pin": f"{core.major}.{core.minor}.{core.micro + 3}",
        }
    )
    out = pf.report(rows)
    table = [ln for ln in out.splitlines() if ln.startswith("| `")]
    assert len(table) == len(pf.WATCHED)
    assert table[0].startswith("| `ruff_version` |") and table[0].endswith(
        "| behind |"
    )  # behind rows first
    assert any(
        ln.startswith("| `dbt_core_pin` |")
        and ln.endswith("| newer patch (not counted) |")
        for ln in table
    )
    assert any(
        ln.startswith("| `dbt_loom_pin` |") and ln.endswith("| current |")
        for ln in table
    )
    assert out.rstrip().endswith("<!-- pin-freshness-signature: ruff_version=9.0 -->")
    # the paragraph states the rules of decide(): only a pin that enters the set is news
    assert (
        "comments when one does (a pin falls behind, or its latest major.minor moves)"
        in out
    )
    assert "it stays closed until a new pin falls behind." in out


def test_the_signature_ignores_a_new_patch_and_a_0_0_x_bump():
    pins = pf.load_pins()
    ty = Version(str(pins["ty_version"]))
    first = pf.signature(
        _rows({"sqlfluff_pin": "9.1.0", "ty_version": f"0.0.{ty.micro + 5}"})
    )
    later = pf.signature(
        _rows({"sqlfluff_pin": "9.1.4", "ty_version": f"0.0.{ty.micro + 9}"})
    )
    moved = pf.signature(
        _rows({"sqlfluff_pin": "9.2.0", "ty_version": f"0.0.{ty.micro + 9}"})
    )
    assert first == later == ["sqlfluff_pin=9.1", "ty_version=0.0"]
    assert moved == ["sqlfluff_pin=9.2", "ty_version=0.0"]


# --- the issue -------------------------------------------------------------------------------------------------------


def _issue(state: str, reason: str, rows: list) -> "pf.Issue":
    return pf.Issue(7, state, reason, pf.report(rows))


BEHIND = {"ruff_version": "9.0.0"}
MOVED = {"ruff_version": "9.1.0"}
TWO = {"ruff_version": "9.0.0", "sqlfluff_pin": "9.0.0"}


@pytest.mark.parametrize(
    ("issue", "now", "actions"),
    [
        (None, {}, []),  # nothing behind, no issue
        (None, BEHIND, ["create"]),
        (("OPEN", "", BEHIND), BEHIND, ["edit"]),  # same set: silent body edit
        (
            ("OPEN", "", BEHIND),
            MOVED,
            ["comment", "edit"],
        ),  # a new minor: the comment notifies, before the edit
        (
            ("OPEN", "", TWO),
            BEHIND,
            ["edit"],
        ),  # a team raised sqlfluff: a pin leaving the set is not news
        (
            ("OPEN", "REOPENED", BEHIND),
            BEHIND,
            ["edit"],
        ),  # reopened by hand: the open rules apply
        (
            ("OPEN", "", BEHIND),
            {},
            ["edit", "close"],
        ),  # the edit resets the stored signature
        (("CLOSED", "NOT_PLANNED", BEHIND), BEHIND, []),  # held on purpose
        (
            ("CLOSED", "NOT_PLANNED", TWO),
            BEHIND,
            [],
        ),  # raising one held pin keeps the hold
        (("CLOSED", "NOT_PLANNED", BEHIND), MOVED, ["reopen", "comment", "edit"]),
        (
            ("CLOSED", "COMPLETED", {}),
            BEHIND,
            ["reopen", "comment", "edit"],
        ),  # the job closed it, behind again
        (
            ("CLOSED", "COMPLETED", BEHIND),
            BEHIND,
            ["reopen", "comment", "edit"],
        ),  # closed by hand as done
        (("CLOSED", "COMPLETED", BEHIND), {}, []),
    ],
)
def test_decide(issue, now, actions):
    existing = None if issue is None else _issue(issue[0], issue[1], _rows(issue[2]))
    assert pf.decide(existing, _rows(now)) == actions


def test_a_reopen_comment_names_the_whole_set():
    """Closed by hand with the set unchanged: a diff would be empty, so the comment lists every behind pin."""
    closed = _issue("CLOSED", "COMPLETED", _rows(TWO))
    comment = pf.change_comment(closed, _rows(TWO))
    assert comment.startswith(
        "Reopened. Behind pins: `ruff_version` to 9.0, `sqlfluff_pin` to 9.0."
    )


def test_an_open_comment_names_only_the_pins_that_entered():
    opened = _issue("OPEN", "", _rows(BEHIND))
    comment = pf.change_comment(opened, _rows(TWO))
    assert comment.startswith("New or moved behind pins: `sqlfluff_pin` to 9.0.")


class FakeGh:
    def __init__(self, issues: list[dict]):
        self.issues = issues
        self.calls: list[tuple[list[str], str | None]] = []

    def __call__(self, args: list[str], stdin: str | None) -> str:
        self.calls.append((args, stdin))
        return json.dumps(self.issues) if args[:2] == ["issue", "list"] else ""


def test_sync_finds_the_newest_issue_with_the_exact_title_and_comments_on_a_change():
    old = pf.report(_rows(BEHIND))
    gh = FakeGh(
        [
            {
                "number": 3,
                "title": pf.TITLE,
                "state": "CLOSED",
                "stateReason": "COMPLETED",
                "body": "",
            },
            {
                "number": 9,
                "title": pf.TITLE,
                "state": "OPEN",
                "stateReason": None,
                "body": old,
            },
            {
                "number": 12,
                "title": pf.TITLE + " (copy)",
                "state": "OPEN",
                "stateReason": None,
                "body": "",
            },
        ]
    )
    assert pf.sync_issue("o/r", _rows(MOVED), gh) == ["comment", "edit"]
    listed, comment, edit = gh.calls
    assert "--search" not in listed[0]  # the search index lags new issues
    assert edit[0][:3] == ["issue", "edit", "9"] and "ruff_version=9.1" in edit[1]
    assert (
        comment[0][:3] == ["issue", "comment", "9"]
        and "New or moved behind pins: `ruff_version` to 9.1." in comment[1]
    )


def test_closing_writes_the_empty_signature_first():
    gh = FakeGh(
        [
            {
                "number": 4,
                "title": pf.TITLE,
                "state": "OPEN",
                "stateReason": "",
                "body": pf.report(_rows(BEHIND)),
            }
        ]
    )
    assert pf.sync_issue("o/r", _rows({}), gh) == ["edit", "close"]
    _, edit, close = gh.calls
    assert edit[1].rstrip().endswith("<!-- pin-freshness-signature:  -->")
    assert close[0][:3] == ["issue", "close", "4"]


def test_main_creates_the_issue_and_exits_0(capsys):
    gh = FakeGh([])
    assert (
        pf.main(["--sync-issue", "--repo", "o/r"], fetch=_fake(_pins_at(BEHIND)), gh=gh)
        == 0
    )
    assert gh.calls[1][0][:2] == ["issue", "create"]
    assert "issue actions: create" in capsys.readouterr().out


def test_main_exits_2_on_a_fetch_error_and_never_touches_the_issue(capsys):
    def broken(package: str) -> dict:
        raise OSError("PyPI unreachable")

    gh = FakeGh([])
    assert pf.main(["--sync-issue", "--repo", "o/r"], fetch=broken, gh=gh) == 2
    assert gh.calls == []
    assert "PyPI unreachable" in capsys.readouterr().err
