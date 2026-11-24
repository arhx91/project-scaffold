"""The pin-freshness report (backlog Idea 25): .github/scripts/pin_freshness.py and its weekly workflow."""

import importlib.util
import sys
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


def _fake(releases_by_package: dict[str, dict]) -> pf.Fetch:
    return lambda package: {"releases": releases_by_package[package]}


def _file(yanked: bool = False) -> dict:
    return {"filename": "x.whl", "yanked": yanked}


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


def test_latest_release_skips_prereleases_dev_releases_yanked_and_empty():
    fetch = _fake(
        {
            "tool": {
                "1.2.0": [_file()],
                "1.3.0": [_file(yanked=True)],
                "1.4.0rc1": [_file()],
                "1.4.0.dev3": [_file()],
                "1.5.0": [],
                "not-a-version": [_file()],
            }
        }
    )
    assert pf.latest_release("tool", fetch) == Version("1.2.0")


def test_latest_release_without_a_final_release_is_an_error():
    with pytest.raises(LookupError, match="no final release"):
        pf.latest_release("tool", _fake({"tool": {"2.0.0b1": [_file()]}}))


def _all_current_fetch() -> pf.Fetch:
    pins = pf.load_pins()
    return _fake({pkg: {str(pins[key]): [_file()]} for key, pkg in pf.WATCHED.items()})


def test_main_exits_0_when_every_pin_is_current(capsys):
    assert pf.main([], fetch=_all_current_fetch()) == 0
    out = capsys.readouterr().out
    assert out.startswith(f"0 of {len(pf.WATCHED)} watched team pins")


def test_main_exits_1_and_lists_the_pin_that_is_behind(capsys):
    pins = pf.load_pins()
    releases = {pkg: {str(pins[key]): [_file()]} for key, pkg in pf.WATCHED.items()}
    pinned = Version(str(pins["dbt_core_pin"]))
    releases["dbt-core"][f"{pinned.major + 1}.0.0"] = [_file()]
    assert pf.main([], fetch=_fake(releases)) == 1
    out = capsys.readouterr().out
    assert out.startswith(f"1 of {len(pf.WATCHED)} watched team pins")
    assert (
        f"| `dbt_core_pin` | dbt-core | {pinned} | {pinned.major + 1}.0.0 | behind |"
        in out
    )


def test_main_exits_2_on_a_fetch_error(capsys):
    def broken(package: str) -> dict:
        raise OSError("PyPI unreachable")

    assert pf.main([], fetch=broken) == 2
    assert "PyPI unreachable" in capsys.readouterr().err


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
