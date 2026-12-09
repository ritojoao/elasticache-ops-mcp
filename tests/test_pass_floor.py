"""The pass-floor gate: a junit report with fewer passing tests than tests/pass_floor.txt fails the CI step."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_pass_floor", ROOT / "scripts" / "check-pass-floor.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _report(path: Path, tests: int, failures: int = 0, errors: int = 0, skipped: int = 0) -> Path:
    path.write_text(
        f'<?xml version="1.0"?><testsuites><testsuite name="pytest" tests="{tests}" failures="{failures}" '
        f'errors="{errors}" skipped="{skipped}"/></testsuites>',
        encoding="utf-8",
    )
    return path


def _gate(tmp_path: Path, monkeypatch, floor: int = 10) -> ModuleType:
    mod = _load()
    monkeypatch.setattr(mod, "FLOOR", tmp_path / "floor.txt")
    (tmp_path / "floor.txt").write_text(f"{floor}\n", encoding="utf-8")
    return mod


def test_committed_floor_is_a_positive_integer():
    floor = (ROOT / "tests" / "pass_floor.txt").read_text(encoding="utf-8").split()
    assert len(floor) == 1 and int(floor[0]) > 0


@pytest.mark.parametrize("tests", [10, 11])
def test_pass_count_at_or_above_the_floor_passes(tmp_path: Path, monkeypatch, tests: int):
    mod = _gate(tmp_path, monkeypatch)
    assert mod.main(["check", str(_report(tmp_path / "junit.xml", tests))]) == 0


def test_one_below_the_floor_fails(tmp_path: Path, monkeypatch):
    mod = _gate(tmp_path, monkeypatch)
    assert mod.main(["check", str(_report(tmp_path / "junit.xml", 9))]) == 1


@pytest.mark.parametrize("kind", ["failures", "errors", "skipped"])
def test_failures_errors_and_skips_do_not_count_as_passed(tmp_path: Path, monkeypatch, kind: str):
    mod = _gate(tmp_path, monkeypatch)
    report = _report(tmp_path / "junit.xml", 10, **{kind: 1})
    assert mod.passed(report) == 9
    assert mod.main(["check", str(report)]) == 1


def test_nested_suites_are_summed(tmp_path: Path):
    mod = _load()
    nested = tmp_path / "junit.xml"
    nested.write_text(
        '<?xml version="1.0"?><testsuites>'
        '<testsuite name="a" tests="5" skipped="1"/><testsuite name="b" tests="5" failures="2"/></testsuites>',
        encoding="utf-8",
    )
    assert mod.passed(nested) == 7


def test_a_bare_testsuite_root_is_read(tmp_path: Path):
    mod = _load()
    bare = tmp_path / "junit.xml"
    bare.write_text('<?xml version="1.0"?><testsuite name="a" tests="4" errors="1"/>', encoding="utf-8")
    assert mod.passed(bare) == 3


def test_an_empty_report_fails(tmp_path: Path, monkeypatch):
    mod = _gate(tmp_path, monkeypatch)
    empty = tmp_path / "junit.xml"
    empty.write_text('<?xml version="1.0"?><testsuites/>', encoding="utf-8")
    assert mod.passed(empty) == 0
    assert mod.main(["check", str(empty)]) == 1
