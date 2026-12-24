import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from scripts import check_constraints as checker
from scripts.check_constraints import check_constraints


def test_exact_pins_include_build_tools_and_normalize_names():
    installed = [
        ("nfv-core-auth", "0.1.0"),
        ("typing_extensions", "4.16.0"),
        ("typing-extensions", "4.16.0"),
        ("pip", "26.3.1"),
        ("setuptools", "84.2.1"),
    ]
    pins = ["# generated", "", "typing-extensions==4.16.0", "pip==26.3.1", "setuptools==84.2.1"]
    assert not check_constraints(pins, installed)
    assert check_constraints(pins, installed[:-1])


def test_reports_missing_stale_and_changed_pins():
    errors = check_constraints(["django==5.2.19", "old==1"], [("Django", "5.2.20"), ("new", "2")])
    assert errors == [
        "Missing pin: new==2",
        "Unused pin: old==1",
        "Wrong pin: django==5.2.19 (installed 5.2.20)",
    ]


@pytest.mark.parametrize("alias", ["typing_extensions", "Typing.Extensions", "typing-extensions"])
def test_conflicting_metadata_is_rejected_in_both_orders(alias):
    installed = [("typing_extensions", "4.16.0"), (alias, "4.15.0")]
    pins = ["typing-extensions==4.16.0"]
    for entries in (installed, reversed(installed)):
        assert "Conflicting" in check_constraints(pins, entries)[0]


@pytest.mark.parametrize(
    "pins",
    [
        [],
        ["# comment", ""],
        ["django>=5"],
        ["==5"],
        ["django=="],
        ["django==5.*"],
        ["django==not-a-version"],
        ["foo_bar==5", "Foo.Bar==5"],
    ],
)
def test_rejects_empty_malformed_or_duplicate_pins(pins):
    errors = check_constraints(pins, [])
    assert errors[0].startswith(("No dependency pins", "Invalid exact pin", "Duplicate pin"))


def test_unsupported_python_stops_before_reading_metadata(monkeypatch):
    monkeypatch.setattr(checker.sys, "version_info", (3, 12))
    with pytest.raises(SystemExit, match="Python 3.11"):
        checker.main()


def test_cli_detects_missing_pin_in_copy_of_real_constraints(tmp_path):
    script = Path(checker.__file__)
    copy = shutil.copy(script, tmp_path)
    pins = script.with_name("constraints.txt").read_text().splitlines()
    (tmp_path / "constraints.txt").write_text(
        "\n".join(line for line in pins if not line.startswith("mysql-connector-python=="))
    )
    result = subprocess.run([sys.executable, copy], capture_output=True, text=True)
    assert result.returncode == 1
    if sys.version_info[:2] == (3, 11):
        assert "Missing pin: mysql-connector-python==" in result.stderr
    else:
        assert "Python 3.11" in result.stderr


def test_mysql_extra_does_not_request_development_tools():
    project = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]
    extras = project["optional-dependencies"]

    def names(requirements):
        return {canonicalize_name(Requirement(line).name) for line in requirements}

    runtime = names(project["dependencies"] + extras["mysql"])
    assert "mysql-connector-python" in runtime
    assert runtime.isdisjoint(names(extras["dev"]))
