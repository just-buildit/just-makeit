"""gh-2949: a CI test leg past 75% of its budget fails, naming its CPU.

Train #2946 lost two legs to `timeout-minutes` with every test passing: a
cancelled leg reads as a red ``CI passed`` naming nothing. ci.yml's `test`
job now ends with ``make ci-leg-margin`` (scripts/ci-leg-margin.py), which
fails the leg while there is still room -- past :data:`MARGIN` of the
budget the job's ``timeout-minutes`` reads -- and says which CPU it ran
on, since the CPU a runner draws is most of the variance.
``tests/test_own_ci_matrix.py`` holds the wiring (the step reads the one
declared budget); this holds what the step decides.

GATE: a leg at or under 75% of its budget passes and says so; one minute
      past fails, with a message naming the leg, the CPU, the share used
      and the fix; ``make ci-leg-margin`` exits non-zero on such a leg.
"""

from __future__ import annotations

import doctest
import importlib.util
import os
import re
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "ci-leg-margin.py"


def _load():
    spec = importlib.util.spec_from_file_location("ci_leg_margin", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


M = _load()


def test_the_scripts_examples_run():
    failed, tried = doctest.testmod(M, optionflags=doctest.ELLIPSIS)
    assert tried and not failed


def test_the_margin_is_three_quarters():
    assert M.MARGIN == 0.75


@pytest.mark.parametrize(
    "minutes, code",
    [(0, 0), (37.5, 0), (38.5, 1), (60, 1)],
    ids=["start", "at-the-margin", "past-it", "past-the-budget"],
)
def test_the_line_is_the_margin(minutes, code):
    got, text = M.verdict(minutes * 60, 50, "leg", "CPU X (4 CPUs)")
    assert got == code, text


def test_a_failure_names_the_leg_the_cpu_and_the_fix():
    code, text = M.verdict(45 * 60, 50, "macos 3.11 2/2", "Apple M1 (3 CPUs)")
    assert code == 1
    for part in ("macos 3.11 2/2", "Apple M1 (3 CPUs)", "90%", "50 min",
                 "cut its cost or shard"):  # fmt: skip
        assert part in text, (part, text)


def test_the_cpu_is_named():
    """Whatever the platform, a model and a count, never empty."""
    got = M.cpu()
    assert got.endswith(f"({os.cpu_count()} CPUs)") and got[0] != "(", got


def _make(
    elapsed_min: float, **override: "str | None"
) -> subprocess.CompletedProcess:
    env = dict(
        os.environ,
        LEG_START=str(int(time.time() - elapsed_min * 60)),
        LEG_BUDGET="50",
        LEG="local 3.12 1/2",
    )
    env.update(override)
    for name in [k for k, v in env.items() if v is None]:
        del env[name]
    return subprocess.run(
        ["make", "-s", "ci-leg-margin"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )


def _check_used(stdout: str, prefix: str, least: float, began: float) -> None:
    """The line reports *least* minutes, plus at most what the run took.

    The script reads the clock after the test does, so on a slow runner the
    leg is honestly a few seconds older by then (gh-3182). *began* is
    ``time.monotonic()`` before the run: it bounds how much older. One second
    more is `LEG_START`'s truncation, and 0.05 min the message's rounding.
    """
    m = re.match(
        re.escape(prefix) + r"local 3\.12 1/2 used (\d+\.\d) of its 50 min ",
        stdout,
    )
    assert m, stdout
    most = least + (time.monotonic() - began + 1) / 60 + 0.05
    assert least <= float(m[1]) <= most, (most, stdout)


def test_the_target_passes_a_leg_inside_its_budget():
    began = time.monotonic()
    r = _make(10)
    assert r.returncode == 0, r.stdout + r.stderr
    _check_used(r.stdout, "", 10, began)


def test_the_target_fails_a_leg_past_the_margin():
    began = time.monotonic()
    r = _make(40)
    assert r.returncode != 0, r.stdout + r.stderr
    _check_used(r.stdout, "::error::", 40, began)


@pytest.mark.parametrize(
    "override, names",
    [
        ({"LEG_START": None}, "LEG_START"),
        ({"LEG_BUDGET": None}, "LEG_BUDGET"),
        ({"LEG_BUDGET": ""}, "LEG_BUDGET"),
        ({"LEG_BUDGET": "0"}, "LEG_BUDGET"),
        ({"LEG_START": None, "LEG_BUDGET": None}, "LEG_START and LEG_BUDGET"),
    ],
    ids=["no-clock", "no-budget", "empty-budget", "zero-budget", "neither"],
)
def test_a_leg_with_no_clock_or_budget_fails_and_says_which(override, names):
    """No margin to report is not a pass: the clock step or the leg's
    `timeout` is missing, and the step names which."""
    r = _make(1, **override)
    assert r.returncode != 0, r.stdout + r.stderr
    assert r.stdout.startswith("::error::local 3.12 1/2: "), r.stdout
    assert f"{names} not set" in r.stdout, r.stdout
