import json
import os
import sys
from types import SimpleNamespace

import pytest

from scripts import ci_pytest
from scripts.ci_pytest import build_plan, check_nodes, paths, read_times, verify
from scripts.ci_reports import Reports

A = "tests/a.py::test_one"
B = "tests/b.py::test_two"
C = "tests/a.py::test_param[x::y]"
D = "tests/renamed.py::test_new"


def test_lpt_keeps_files_together_and_preserves_discovery_order():
    nodes = [A, B, C, D]
    weights = {"tests/b.py": 12, "tests/a.py": 7, "tests/renamed.py": 3}
    assert build_plan(nodes, weights, 2, set(weights)) == [[B], [A, C, D]]
    assert paths([A, C, D]) == ["tests/a.py", "tests/renamed.py"]


def test_missing_history_uses_counts_and_never_creates_empty_shards():
    assert build_plan([A, B, C, D], {}, 2, set(paths([A, B, D]))) == [[A, C], [B, D]]
    assert build_plan([A, B, C], {}, 6, set(paths([A, B]))) == [[A, C], [B]]
    assert build_plan([B, A], {}, 2, set(paths([B, A]))) == [[A], [B]]


def test_recent_times_override_seed_and_new_files_use_median_per_test(tmp_path, monkeypatch):
    seed = tmp_path / "seed"
    seed.write_text(json.dumps({"tests/a.py": 1, "tests/b.py": 6}))
    recent = tmp_path / "times"
    recent.write_text(json.dumps({"tests/a.py": 20, "gone.py": 1000}))
    monkeypatch.setattr(ci_pytest, "SEED", seed)
    nodes = [A, B, C, D]
    monkeypatch.setattr(
        ci_pytest,
        "collect",
        lambda files=(): {
            "nodes": [n for n in nodes if not files or n.split("::")[0] in files],
            "database_files": files or paths(nodes),
        },
    )
    # Median of 10 and 6 gives the new file weight 8, ahead of b.
    assert ci_pytest.make_plan(3, recent) == [[A, C], [D], [B]]
    assert ci_pytest.make_plan(2, recent) == [[A, C], [B, D]]
    assert ci_pytest.make_plan(2, None) == [[B], [A, C, D]]


def test_corrupt_or_absent_history_is_optional(tmp_path):
    path = tmp_path / "timing"
    assert read_times(path) == {}
    for raw in ("", "[]", "null", "{"):
        path.write_text(raw)
        assert read_times(path) == {}
    path.write_text('{"a":-1,"b":NaN,"c":true,"d":"100","e":3.2,"f":1e999,"g":0}')
    assert read_times(path) == {"e": 3.2}


@pytest.mark.parametrize("count", [0, -1, 257])
def test_reject_invalid_runner_count(count):
    with pytest.raises(ValueError):
        build_plan([A], {}, count, set())


@pytest.mark.parametrize("nodes", [[], [A, A]])
def test_reject_bad_discovery(nodes):
    with pytest.raises(ValueError):
        build_plan(nodes, {}, 1, set())


@pytest.mark.parametrize("actual", [[A], [A, C, B], [A, A], [A, B]])
def test_shard_must_execute_the_exact_planned_node_ids(actual):
    with pytest.raises(ValueError):
        check_nodes([A, C], actual)


def test_capture_counts_calls_and_setup_skips_once_and_omits_database_creation():
    reports = Reports([A, C])
    reports.database_setup = 12
    for node, phase, seconds, skipped in [
        (A, "setup", 13, False),
        (A, "call", 3, False),
        (A, "teardown", 2, False),
        (C, "setup", 0.5, True),
        (C, "teardown", 0, False),
    ]:
        reports.pytest_runtest_logreport(
            SimpleNamespace(nodeid=node, when=phase, duration=seconds, skipped=skipped)
        )
    assert reports.finished == [A, C]
    assert reports.seconds == {"tests/a.py": 6.5}
    with pytest.raises(ValueError, match="Missing"):
        reports.pytest_collection_finish(SimpleNamespace(items=[SimpleNamespace(nodeid=A)]))


def save_report(root, index, nodes, seconds):
    directory = root / f"pytest-shard-{index}"
    directory.mkdir(exist_ok=True)
    (directory / "results.json").write_text(json.dumps({"nodes": nodes, "seconds": seconds}))


def test_verify_rejects_missing_extra_or_swapped_results(tmp_path):
    plan = [[A, C], [B]]
    save_report(tmp_path, 0, [C, A], {"tests/a.py": 2})
    with pytest.raises(ValueError, match="artifacts"):
        verify(plan, tmp_path)
    save_report(tmp_path, 1, [B], {"tests/b.py": 4})
    assert verify(plan, tmp_path) == {"tests/a.py": 2, "tests/b.py": 4}
    with pytest.raises(ValueError, match="Missing"):
        verify(plan[::-1], tmp_path)
    save_report(tmp_path, 2, [D], {"tests/renamed.py": 1})
    with pytest.raises(ValueError, match="artifacts"):
        verify(plan, tmp_path)


@pytest.mark.parametrize("seconds", [{}, {"a": 1}, {"tests/a.py": -1}, {"tests/a.py": True}])
def test_verify_rejects_invalid_file_reports(tmp_path, seconds):
    save_report(tmp_path, 0, [A], seconds)
    with pytest.raises(ValueError):
        verify([[A]], tmp_path)


def test_verify_rejects_splitting_a_file_across_shards(tmp_path):
    for index, node in enumerate([A, C]):
        save_report(tmp_path, index, [node], {"tests/a.py": 2})
    with pytest.raises(ValueError, match="repeated files"):
        verify([[A], [C]], tmp_path)


@pytest.mark.parametrize("shards", [6, 8])
def test_reserve_database_files_even_when_non_database_file_dominates(shards):
    database = {f"tests/db{i}.py" for i in range(shards + 1)}
    nodes = [A, C, *(f"{path}::test_db" for path in sorted(database))]
    weights = dict.fromkeys(database, 1)
    weights["tests/a.py"] = 900
    plan = build_plan(nodes, weights, shards, database)
    assert len(plan) == shards
    assert all(database.intersection(paths(shard)) for shard in plan)
    check_nodes(nodes, [node for shard in plan for node in shard])
    with pytest.raises(ValueError, match="database"):
        build_plan(nodes, weights, shards, set(sorted(database)[: shards - 1]))


@pytest.mark.parametrize("bad", [None, {}, [A], [[A], []], [[1]], [[A], [A]], [[A], [C]]])
def test_invalid_manifest_rejected_before_reading_reports(tmp_path, bad):
    with pytest.raises(ValueError, match="manifest|node|duplicates|repeated"):
        verify(bad, tmp_path)


@pytest.mark.parametrize("nodes", [{A: 1}, A, [None], [1], [[]], [""]])
def test_report_must_contain_list_of_node_ids(tmp_path, nodes):
    save_report(tmp_path, 0, nodes, {"tests/a.py": 1})
    with pytest.raises(ValueError, match="node"):
        verify([[A]], tmp_path)


@pytest.mark.parametrize(
    "seconds", [None, ["tests/a.py"], {"tests/a.py": float("inf")}, {"tests/a.py": 86401}]
)
def test_reject_bad_timing_structure_or_range(tmp_path, seconds):
    save_report(tmp_path, 0, [A], seconds)
    with pytest.raises(ValueError, match="timing"):
        verify([[A]], tmp_path)


def test_cli_ignores_inherited_pytest_filters(monkeypatch, tmp_path):
    from scripts import ci_reports

    def probe(*args):
        assert "PYTEST_ADDOPTS" not in os.environ

    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([[A]]))
    monkeypatch.setattr(ci_reports, "collect_tests", probe)
    monkeypatch.setattr(ci_reports, "run_tests", probe)
    for args in (["collect", str(tmp_path / "ids")], ["run", str(plan), "0", str(tmp_path)]):
        monkeypatch.setenv("PYTEST_ADDOPTS", "--ignore=tests/test_store_orders.py")
        monkeypatch.setattr(sys, "argv", ["ci_pytest", *args])
        ci_pytest.main()
