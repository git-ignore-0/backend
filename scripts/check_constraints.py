"""Compare the clean dev + MySQL installation with the pip-compile pins."""

import sys
from importlib.metadata import distributions
from pathlib import Path

from packaging.utils import InvalidName, canonicalize_name
from packaging.version import InvalidVersion, Version


def check_constraints(lines, installed):
    actual = {}
    for raw_name, version in installed:
        name = canonicalize_name(raw_name)
        if name in actual and actual[name] != version:
            return [f"Conflicting versions of {name}: {actual[name]} and {version}"]
        actual[name] = version
    actual.pop("nfv-core-auth", None)  # The editable project itself.

    pins = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, version = line.partition("==")
        try:
            name = canonicalize_name(name, validate=True)
            Version(version)
        except (InvalidName, InvalidVersion):
            return [f"Invalid exact pin: {line}"]
        if name in pins:
            return [f"Duplicate pin: {name}"]
        pins[name] = version
    if not pins:
        return ["No dependency pins found"]

    errors = [
        f"Missing pin: {name}=={actual[name]}" for name in sorted(actual.keys() - pins.keys())
    ]
    errors.extend(
        f"Unused pin: {name}=={pins[name]}" for name in sorted(pins.keys() - actual.keys())
    )
    for name in sorted(pins.keys() & actual.keys()):
        if actual[name] != pins[name]:
            errors.append(f"Wrong pin: {name}=={pins[name]} (installed {actual[name]})")
    return errors


def main():
    if sys.version_info[:2] != (3, 11):
        raise SystemExit("Check constraints in a clean Python 3.11 environment.")
    lines = Path(__file__).with_name("constraints.txt").read_text().splitlines()
    installed = ((dist.name, dist.version) for dist in distributions())
    errors = check_constraints(lines, installed)
    if errors:
        raise SystemExit("\n".join(errors))


if __name__ == "__main__":
    main()
