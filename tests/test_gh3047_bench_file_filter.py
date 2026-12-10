"""gh-3047: ``jm bench <file.py>`` runs only the benchmark files named.

The Python side of ``jm bench`` was all or nothing: a consumer that wanted one
file's rows ran the whole pass. A ``.py`` argument now names a file. The run
launches exactly those files (the launch log is the ``_run_one`` targets, as
gh-3044's listing is read), and a name that does not exist, or a file with no
benchmark in it, exits 1 naming it, before anything runs. Names are resolved
to the listing's own spelling, so one file named two ways runs once.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

from just_makeit import _bench

PLAIN = "def test_plain():\n    assert True\n"
BENCH = "def test_speed(benchmark):\n    benchmark(lambda: 1)\n"
CONFTEST = (
    "import pytest\n\n\n@pytest.fixture\ndef benchmark():\n"
    "    return lambda f: f()\n"
)


@pytest.fixture
def project(tmp_path):
    tests = tmp_path / "src" / "pkg" / "tests"
    tests.mkdir(parents=True)
    (tests / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    (tests / "test_plain.py").write_text(PLAIN, encoding="utf-8")
    (tests / "bench_speed.py").write_text(BENCH, encoding="utf-8")
    (tests / "bench_other.py").write_text(BENCH, encoding="utf-8")
    return tmp_path


@pytest.fixture
def listing(monkeypatch):
    """Answer the one listing of ``src/`` with the files that hold a benchmark.

    ``answer["files"]`` may be set to None to stand for a listing over its
    budget. Each call is recorded as ``(timeout, exact)``.
    """
    calls: list[tuple] = []
    answer = {
        "files": [
            "src/pkg/tests/bench_speed.py",
            "src/pkg/tests/bench_other.py",
        ]
    }

    def fake(root, python, timeout=None, *, exact=False):
        calls.append((timeout, exact))
        return answer["files"]

    monkeypatch.setattr(_bench, "_python_bench_files", fake)
    return calls, answer


@pytest.fixture
def launches(monkeypatch):
    """Record each pytest-benchmark launch; the listing must not run."""
    log: list[list[str]] = []

    def fake_run_one(root, python, targets, timeout, timed_out, failed=None):
        log.append(list(targets))
        return None

    def no_listing(*args, **kwargs):
        raise AssertionError("a named run must not list every file")

    monkeypatch.setattr(_bench, "_has_pytest_benchmark", lambda py: True)
    monkeypatch.setattr(_bench, "_run_one", fake_run_one)
    monkeypatch.setattr(_bench, "_python_bench_files", no_listing)
    return log


def test_a_named_file_is_the_only_launch(project, launches):
    _bench._run_python(
        project,
        sys.executable,
        files=["src/pkg/tests/bench_speed.py"],
    )
    assert launches == [["src/pkg/tests/bench_speed.py"]]


def test_an_empty_file_list_launches_nothing(project, launches):
    _bench._run_python(project, sys.executable, files=[])
    assert launches == []


def test_an_unknown_file_exits_naming_it(project, capsys):
    with pytest.raises(SystemExit) as exc:
        _bench._named_files(project, ["src/pkg/tests/bench_nope.py"])
    assert exc.value.code == 1
    assert "bench_nope.py" in capsys.readouterr().err


def test_a_file_outside_the_project_exits_naming_it(project, capsys):
    with pytest.raises(SystemExit) as exc:
        _bench._named_files(project, ["../elsewhere/bench_x.py"])
    assert exc.value.code == 1
    assert "outside the project" in capsys.readouterr().err


def test_the_same_file_spelled_three_ways_is_one_file(project):
    """Relative, ``./``-prefixed and absolute resolve to the listing's form.

    The doppler groups file gives repo-relative paths, so that is the form a
    caller spells; the other two are what a shell or an editor hands over.
    """
    absolute = project / "src" / "pkg" / "tests" / "bench_speed.py"
    spelled = [
        "src/pkg/tests/bench_speed.py",
        "./src/pkg/tests/bench_speed.py",
        str(absolute),
    ]
    assert _bench._named_files(project, spelled) == [
        "src/pkg/tests/bench_speed.py"
    ]


def test_a_file_named_twice_runs_once(project, launches):
    named = _bench._named_files(
        project,
        ["src/pkg/tests/bench_speed.py", "src/pkg/tests/bench_speed.py"],
    )
    _bench._run_python(project, sys.executable, files=named)
    assert launches == [["src/pkg/tests/bench_speed.py"]]


def test_a_file_with_no_benchmark_exits_naming_it(project, listing, capsys):
    with pytest.raises(SystemExit) as exc:
        _bench._refuse_unbenched(
            project,
            sys.executable,
            ["src/pkg/tests/test_plain.py"],
            None,
        )
    assert exc.value.code == 1
    assert "test_plain.py holds no benchmark" in capsys.readouterr().err


def test_a_benched_file_passes_the_check(project, listing):
    # Returns None on success; a refusal would have raised SystemExit.
    assert (
        _bench._refuse_unbenched(
            project,
            sys.executable,
            ["src/pkg/tests/bench_speed.py"],
            None,
        )
        is None
    )


def test_one_listing_checks_every_named_file(project, listing):
    calls, _ = listing
    _bench._refuse_unbenched(
        project,
        sys.executable,
        ["src/pkg/tests/bench_speed.py", "src/pkg/tests/bench_other.py"],
        None,
    )
    assert calls == [(None, True)]


def test_a_listing_over_budget_refuses_every_file(project, listing, capsys):
    _, answer = listing
    answer["files"] = None
    with pytest.raises(SystemExit) as exc:
        _bench._refuse_unbenched(
            project,
            sys.executable,
            ["src/pkg/tests/bench_speed.py"],
            None,
        )
    assert exc.value.code == 1
    assert "cannot be checked for a benchmark" in capsys.readouterr().err


def test_an_exact_listing_over_budget_is_none(project, monkeypatch):
    """The real primitive, not the stub: exact=True refuses to guess.

    The default listing falls back to the pattern-matched files when it runs
    over budget; the file filter must not take that guess as a benchmark
    answer, so exact=True returns None instead.
    """

    def over_budget(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd="pytest", timeout=1)

    monkeypatch.setattr(_bench, "_bench_only_listing", over_budget)
    exact = _bench._python_bench_files(project, sys.executable, 1, exact=True)
    assert exact is None
    guess = _bench._python_bench_files(project, sys.executable, 1)
    assert "src/pkg/tests/bench_speed.py" in guess
