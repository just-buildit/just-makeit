#!/usr/bin/env python3
"""Fail a CI test leg that has used too much of its budget (gh-2949).

A leg's budget is its ``timeout`` in minutes, declared once per OS in
ci.yml's ``legs`` step ``MATRIX``; the ``test`` job's ``timeout-minutes``
reads the same value. When a leg reaches it GitHub cancels it, and a
cancelled leg with every test passing reads as a red ``CI passed`` that
names nothing -- train #2946 lost two legs that way. This runs as the
leg's last step and fails it first, while there is still room: past
:data:`MARGIN` of the budget, it says how far, on which CPU.

The CPU is in the message because it is the variance. On run 46251045230
the same suite took 26-40 min on an ubuntu-latest EPYC 9V45/9V74 and
41-51 min on a 7763, and 21 min on a 5-core macOS runner against 45-55 on
a 3-core one. Each budget holds the slowest measured leg under 60% of it,
so a leg past 75% is the suite growing, not a slow draw. The fix is to cut
the cost or shard the OS further; raising the budget is the last resort.

Inputs come through the environment:

``LEG_START``
    When the leg started, in seconds since the epoch (its first step).
``LEG_BUDGET``
    The leg's ``timeout``, in whole minutes.
``LEG``
    The leg's name, for the message.

Examples
--------
>>> verdict(10 * 60, 50, "linux 3.12 1/2", "EPYC (4 CPUs)")[0]
0
>>> code, text = verdict(40 * 60, 50, "linux 3.12 1/2", "EPYC (4 CPUs)")
>>> code
1
>>> print(text)  # doctest: +NORMALIZE_WHITESPACE
linux 3.12 1/2 used 40.0 of its 50 min budget (80%), past the 75% margin,
on EPYC (4 CPUs). The suite has grown toward this leg's timeout: cut its
cost or shard the OS further (gh-2949); raise the `timeout` in ci.yml's
`legs` MATRIX only as a last resort.
"""

from __future__ import annotations

import os
import platform
import subprocess
import sys
import time

#: The share of its budget a leg may use. Every budget is set so the slowest
#: leg measured is under 60% of it, which leaves this room for growth.
MARGIN = 0.75


def cpu() -> str:
    """The CPU model this runner drew, and how many CPUs it has.

    ``lscpu`` on Linux (it names an arm core, ``Neoverse-N2``, which
    ``/proc/cpuinfo`` does not; its vendor when the model is ``-``),
    ``sysctl`` on macOS, ``platform`` otherwise.
    """
    model = ""
    for cmd in (
        ["lscpu"],
        ["sysctl", "-n", "machdep.cpu.brand_string"],
    ):
        try:
            out = subprocess.run(
                cmd, capture_output=True, text=True, check=True
            ).stdout
        except (OSError, subprocess.CalledProcessError):
            continue
        if cmd[0] == "lscpu":
            # A virtual arm CPU may print "Model name: -"; then the vendor.
            fields = {
                k.strip(): v.strip()
                for k, _, v in (ln.partition(":") for ln in out.splitlines())
            }
            out = next(
                (
                    fields[k]
                    for k in ("Model name", "Vendor ID")
                    if fields.get(k, "-") != "-"
                ),
                "",
            )
        model = out.strip()
        if model:
            break
    model = model or platform.processor() or platform.machine()
    return f"{model} ({os.cpu_count()} CPUs)"


def verdict(
    elapsed_s: float, budget_min: int, leg: str, cpu_text: str
) -> "tuple[int, str]":
    """``(exit code, message)`` for a leg *elapsed_s* into *budget_min*."""
    used = elapsed_s / 60
    share = used / budget_min
    head = (
        f"{leg} used {used:.1f} of its {budget_min} min budget ({share:.0%})"
    )
    if share <= MARGIN:
        return 0, f"{head}, inside the {MARGIN:.0%} margin, on {cpu_text}."
    return 1, (
        f"{head}, past the {MARGIN:.0%} margin, on {cpu_text}. The suite "
        "has grown toward this leg's timeout: cut its cost or shard the OS "
        "further (gh-2949); raise the `timeout` in ci.yml's `legs` MATRIX "
        "only as a last resort."
    )


def _read(name: str) -> "int | None":
    """*name* from the environment as a whole number above zero, or None."""
    try:
        value = int(os.environ.get(name, ""))
    except ValueError:
        return None
    return value if value > 0 else None


def main() -> int:
    """Read the environment, print the verdict, exit with its code.

    A leg with no clock or no budget fails (exit 2): the step that set
    ``LEG_START`` did not run, or the leg has no ``timeout``, and either
    way there is no margin to report -- a pass would be a guess.
    """
    start, budget = _read("LEG_START"), _read("LEG_BUDGET")
    missing = [
        n
        for n, v in (("LEG_START", start), ("LEG_BUDGET", budget))
        if v is None
    ]
    if start is None or budget is None:
        print(
            f"::error::{os.environ.get('LEG', 'this leg')}: "
            f"{' and '.join(missing)} not set to a whole number above zero, "
            "so its margin cannot be measured: the clock step or the leg's "
            "`timeout` in ci.yml's `legs` MATRIX is missing (gh-2949)."
        )
        return 2
    code, text = verdict(
        time.time() - start, budget, os.environ.get("LEG", "this leg"), cpu()
    )
    print(text if code == 0 else f"::error::{text}")
    return code


if __name__ == "__main__":
    sys.exit(main())
