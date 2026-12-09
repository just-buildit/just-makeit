"""gh-3044: ``jm bench`` launches only the files that hold a benchmark.

The Python side listed every file ``python_files`` matched and gave each its
own ``pytest --benchmark-only`` run. A plain test file's run selected nothing
and cost an interpreter start. The listing now asks pytest which tests use the
``benchmark`` fixture, so the question is answered by the fixture closure and
not by a file's name or its text.
"""

from __future__ import annotations

import sys

import pytest

from just_makeit import _bench

PLAIN = "def test_plain():\n    assert True\n"
BENCH = "def test_speed(benchmark):\n    benchmark(lambda: 1)\n"
MIXED = PLAIN + "\n\n" + BENCH
# The benchmark fixture reached only through a fixture of the project's own:
# the file never names `benchmark`, so a search of its text would drop it.
#
# The project's conftest also DEFINES `benchmark`, so these tests need no
# pytest-benchmark in the suite's environment (it has none, and a skipped
# test is not a passed one): the listing asks only which tests name the
# fixture in their closure, which is true of a stand-in as of the plugin's.
CONFTEST = (
    "import pytest\n\n\n@pytest.fixture\ndef benchmark():\n"
    "    return lambda f: f()\n\n\n@pytest.fixture\ndef timer(benchmark):\n"
    "    return benchmark\n"
)
INDIRECT = "def test_indirect(timer):\n    timer(lambda: 1)\n"


@pytest.fixture
def project(tmp_path):
    tests = tmp_path / "src" / "pkg" / "tests"
    tests.mkdir(parents=True)
    (tests / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tests / "test_plain.py").write_text(PLAIN, encoding="utf-8")
    (tests / "bench_speed.py").write_text(BENCH, encoding="utf-8")
    (tests / "test_mixed.py").write_text(MIXED, encoding="utf-8")
    (tests / "test_indirect.py").write_text(INDIRECT, encoding="utf-8")
    return tmp_path


def test_only_files_with_a_benchmark_are_listed(project):
    files = _bench._python_bench_files(project, sys.executable)
    assert sorted(files) == [
        "src/pkg/tests/bench_speed.py",
        "src/pkg/tests/test_indirect.py",
        "src/pkg/tests/test_mixed.py",
    ]


def test_the_failing_case_without_the_plugin(project, monkeypatch):
    """The plugin is what removes the plain file: emptied, it is listed."""
    monkeypatch.setattr(_bench, "_BENCH_ONLY_PLUGIN", "")
    files = _bench._python_bench_files(project, sys.executable)
    assert "src/pkg/tests/test_plain.py" in files


def test_a_files_nodes_are_its_benchmarks(project):
    nodes = _bench._file_nodes(
        project, sys.executable, "src/pkg/tests/test_mixed.py", None
    )
    assert nodes == ["src/pkg/tests/test_mixed.py::test_speed"]


def test_a_project_of_plain_tests_lists_nothing(tmp_path):
    tests = tmp_path / "src" / "pkg" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_plain.py").write_text(PLAIN, encoding="utf-8")
    assert _bench._python_bench_files(tmp_path, sys.executable) == []
