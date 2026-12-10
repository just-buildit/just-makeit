"""gh-3047: the file filter as a user types it, through the CLI and `run()`.

The unit tests in test_gh3047_bench_file_filter.py call the helpers directly,
so a caller that deleted the CLI's `.py` branch, the `--c-only` refusal, the
C-side switch-off, the refusal before launch, or the `--check` hand-off would
leave them green. This file drives ``just-makeit bench`` through
`_cli.main` (via the in-process `run_cli`, as test_gh1687 does) with the build,
the C side and the pytest launches stubbed, so each claim the docstrings make
is checked where a user meets it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from just_makeit import _bench as B  # noqa: E402
from just_makeit import _config as C  # noqa: E402
from _jmrun import run_cli  # noqa: E402

FILE = "src/pkg/tests/bench_speed.py"
OTHER = "src/pkg/tests/bench_other.py"
PLAIN = "src/pkg/tests/test_plain.py"
BENCH = "def test_speed(benchmark):\n    benchmark(lambda: 1)\n"


class Log:
    """What the stubbed build, C side and pytest launches were asked to do."""

    def __init__(self):
        self.builds = 0
        self.c_calls: list[list[str]] = []
        self.launches: list[list[str]] = []
        self.listing = [FILE, OTHER]


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project with one C component and two benchmark files, all stubbed."""
    root = tmp_path / "proj"
    tests = root / "src" / "pkg" / "tests"
    tests.mkdir(parents=True)
    (tests / "bench_speed.py").write_text(BENCH, encoding="utf-8")
    (tests / "bench_other.py").write_text(BENCH, encoding="utf-8")
    (tests / "test_plain.py").write_text("def test_p():\n    pass\n", "utf-8")
    (root / C.FILENAME).write_text(
        '[project]\nname = "proj"\nversion = "0.1.0"\n\n'
        '[fast]\narg_type = "float"\n',
        encoding="utf-8",
    )
    log = Log()

    def build(*a, **k):
        log.builds += 1

    def collect_c(root_, bdir, comps, **k):
        log.c_calls.append(list(comps))
        return None

    def run_one(root_, python, targets, timeout, timed_out, failed=None):
        log.launches.append(list(targets))
        return None

    def listing(root_, python, timeout=None, *, exact=False):
        return list(log.listing)

    monkeypatch.setattr(B, "_ensure_built", build)
    monkeypatch.setattr(B, "_collect_c", collect_c)
    monkeypatch.setattr(B, "_run_one", run_one)
    monkeypatch.setattr(B, "_python_bench_files", listing)
    monkeypatch.setattr(B, "_has_pytest_benchmark", lambda py: True)
    monkeypatch.setattr(B, "_project_python", lambda _r: sys.executable)
    monkeypatch.setattr(B, "_commit_info", lambda: {})
    monkeypatch.setattr(B, "_tag", lambda: "t")
    return root, log


def test_a_py_argument_names_a_file_not_a_component(project):
    root, log = project
    r = run_cli("bench", FILE, cwd=str(root))
    assert r.returncode == 0, r.stderr
    assert log.launches == [[FILE]]
    assert log.c_calls == []


def test_c_only_with_a_file_is_refused(project):
    root, log = project
    r = run_cli("bench", "--c-only", FILE, cwd=str(root))
    assert r.returncode == 1
    assert "--c-only" in r.stderr
    assert log.launches == []


def test_a_file_alone_leaves_the_c_side_off(project):
    root, log = project
    r = run_cli("bench", FILE, cwd=str(root))
    assert r.returncode == 0, r.stderr
    assert log.c_calls == []


def test_a_file_with_a_component_runs_both_sides(project):
    root, log = project
    r = run_cli("bench", "fast", FILE, cwd=str(root))
    assert r.returncode == 0, r.stderr
    assert log.c_calls == [["fast"]]
    assert log.launches == [[FILE]]


def test_an_unbenched_file_is_refused_after_the_build_and_before_a_launch(
    project,
):
    root, log = project
    log.listing = [OTHER]
    r = run_cli("bench", FILE, cwd=str(root))
    assert r.returncode == 1
    assert f"{FILE} holds no benchmark" in r.stderr
    assert log.builds == 1
    assert log.launches == []


def test_check_mode_runs_only_the_named_file(project):
    root, log = project
    r = run_cli("bench", "--check", FILE, cwd=str(root))
    assert log.launches == [[FILE]], r.stderr
