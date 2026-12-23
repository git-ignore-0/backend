"""Plan whole-file pytest shards and verify their actual reports before deployment."""

import argparse
import json
import os
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from tempfile import TemporaryDirectory

SEED = Path(__file__).resolve().parents[1] / ".github/pytest-times-69.json"


def valid_seconds(value):
    return type(value) in (int, float) and 0 < value <= 86400


def read_times(path):
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, RecursionError) as exc:
        print(f"Ignoring unreadable pytest timings: {exc}", file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        return {}
    return {name: value for name, value in data.items() if valid_seconds(value)}


def test_file(node):
    return node.split("::", 1)[0]


def check_nodes(expected, actual):
    for nodes in (expected, actual):
        if not isinstance(nodes, list) or not all(
            isinstance(node, str) and node.strip() and test_file(node) for node in nodes
        ):
            raise ValueError("Expected a list of pytest node IDs")
    expected, actual = Counter(expected), Counter(actual)
    duplicates = [node for node, count in actual.items() if count > 1]
    if not expected or expected != actual or duplicates:
        raise ValueError(
            f"Missing: {list(expected - actual)[:5]}, extra: {list(actual - expected)[:5]}, "
            f"duplicates: {duplicates[:5]}"
        )


def build_plan(nodes, times, shards, database_files):
    check_nodes(nodes, nodes)
    if not 1 <= shards <= 256:
        raise ValueError("Expected 1 to 256 pytest shards")
    files = defaultdict(list)
    for node in nodes:
        files[test_file(node)].append(node)
    rates = [times[path] / len(items) for path, items in files.items() if path in times]
    rate = statistics.median(rates) if rates else 1.0
    weights = {path: times.get(path, rate * len(items)) for path, items in files.items()}

    # Longest processing time first. Keep pytest's discovery order inside each shard.
    loads = [0.0] * min(shards, len(files))
    remaining = len(database_files.intersection(files))
    if remaining < len(loads):
        raise ValueError("Not enough database test files for the requested shards")
    needs_db = set(range(len(loads)))
    assigned = {}
    for path in sorted(files, key=lambda p: (-weights[p], p)):
        # Reserve the last database files for shards that still need one.
        candidates = range(len(loads))
        if path in database_files:
            if remaining == len(needs_db):
                candidates = sorted(needs_db)
            remaining -= 1
        index = min(candidates, key=loads.__getitem__)
        if path in database_files:
            needs_db.discard(index)
        assigned[path] = index
        loads[index] += weights[path]
    plan = [[] for _ in loads]
    for path, items in files.items():
        plan[assigned[path]].extend(items)
    for index, items in enumerate(plan):
        print(f"Shard {index}: {len(items)} tests, estimated weight {loads[index]:.2f}")
    return plan


def paths(nodes):
    return list(dict.fromkeys(map(test_file, nodes)))


def collect(files=()):
    # A fresh pytest process per collection avoids sharing Django and plugin state.
    with TemporaryDirectory() as tmp:
        output = Path(tmp) / "nodes.json"
        subprocess.run(
            [sys.executable, "-m", "scripts.ci_pytest", "collect", str(output), *files],
            check=True,
        )
        return json.loads(output.read_text())


def make_plan(shards, history):
    discovery = collect()
    nodes = discovery["nodes"]
    times = read_times(SEED)
    recent = read_times(history)
    times.update(recent)
    print(f"Timing history: {len(recent)} recent files, {len(times)} including seed")
    plan = build_plan(nodes, times, shards, set(discovery["database_files"]))
    for expected in plan:
        shard = collect(paths(expected))
        check_nodes(expected, shard["nodes"])
        if not shard["database_files"]:
            raise ValueError("Shard has no database tests")
    check_nodes(nodes, [node for shard in plan for node in shard])
    print(f"Verified {len(nodes)} unique tests in {len(plan)} shards")
    return plan


def validate_plan(plan):
    if not isinstance(plan, list) or not plan:
        raise ValueError("Invalid pytest manifest")
    seen = set()
    for nodes in plan:
        if not isinstance(nodes, list) or not nodes:
            raise ValueError("Invalid shard in pytest manifest")
        check_nodes(nodes, nodes)
        files = paths(nodes)
        if seen.intersection(files):
            raise ValueError("Invalid manifest with repeated files across shards")
        seen.update(files)


def verify(plan, directory):
    """Only reports from the planned shards can contribute timing history."""
    validate_plan(plan)
    reports = {p.name for p in directory.glob("pytest-shard-*")}
    if reports != {f"pytest-shard-{i}" for i in range(len(plan))}:
        raise ValueError(f"Unexpected set of shard artifacts: {sorted(reports)}")
    times = {}
    for index, nodes in enumerate(plan):
        folder = directory / f"pytest-shard-{index}"
        report = json.loads((folder / "results.json").read_text())
        if not isinstance(report, dict) or set(report) != {"nodes", "seconds"}:
            raise ValueError(f"Invalid results for shard {index}")
        check_nodes(nodes, report["nodes"])
        durations = report["seconds"]
        if (
            not isinstance(durations, dict)
            or set(durations) != set(paths(nodes))
            or not all(valid_seconds(value) for value in durations.values())
        ):
            raise ValueError(f"Invalid timing in shard {index}")
        times.update(durations)
    print(f"Verified execution of {sum(map(len, plan))} tests across {len(times)} files")
    return times


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    discover = commands.add_parser("collect")
    discover.add_argument("output", type=Path)
    discover.add_argument("files", nargs="*")
    planner = commands.add_parser("plan")
    planner.add_argument("--shards", type=int, default=8)
    planner.add_argument("--history", type=Path)
    planner.add_argument("--output", type=Path)
    runner = commands.add_parser("run")
    runner.add_argument("plan", type=Path)
    runner.add_argument("index", type=int)
    runner.add_argument("directory", type=Path)
    verifier = commands.add_parser("verify")
    verifier.add_argument("plan", type=Path)
    verifier.add_argument("directory", type=Path)
    verifier.add_argument("output", type=Path)
    args = parser.parse_args()
    # Never let a caller's pytest filters silently narrow discovery or execution.
    os.environ.pop("PYTEST_ADDOPTS", None)
    if args.command == "collect":
        from scripts.ci_reports import collect_tests

        collect_tests(args.files, args.output)
    elif args.command == "plan":
        plan = make_plan(args.shards, args.history)
        if args.output:
            args.output.write_text(json.dumps(plan))
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as output:
                print(f"shards={json.dumps(list(range(len(plan))))}", file=output)
    elif args.command == "run":
        from scripts.ci_reports import run_tests

        plan = json.loads(args.plan.read_text())
        validate_plan(plan)
        if not 0 <= args.index < len(plan):
            parser.error("Unknown shard")
        run_tests(plan[args.index], args.directory)
    else:
        result = verify(json.loads(args.plan.read_text()), args.directory)
        args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + "\n")


if __name__ == "__main__":
    main()
