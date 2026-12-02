"""Console script entry points for bundled shell utilities."""

import os
import sys
from importlib.resources import as_file, files
from pathlib import Path

from . import _links as LK


def _run_sh(name: str) -> None:
    pkg = files("just_makeit.scripts")
    with as_file(pkg / name) as path:
        os.execlp("bash", "bash", str(path), *sys.argv[1:])


def _refuse_outside(check) -> None:
    """Run *check*, and end with one ``error:`` line if it refuses: these
    entry points are not run by `_cli.main`, which would print it."""
    try:
        check()
    except (LK.OutsideProject, LK.Unlistable) as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)


def _venv_named(argv: "list[str]") -> "str | None":
    """The venv ``install-deps.sh`` would create for *argv* in the working
    directory, if it is one this directory holds: the script's order (the
    path argument, ``JM_VENV``, a project's ``.venv``). None with
    ``--check``, which creates nothing, and for the per-user venv.

    >>> _venv_named(["--check", "v"]) is None, _venv_named(["v"])
    (True, 'v')
    """
    if "--check" in argv:
        return None
    named = [a for a in argv if a not in ("-h", "--help", "--")]
    venv = (named[-1] if named else "") or os.environ.get("JM_VENV", "")
    if venv:
        return venv
    if _holds("pyproject.toml", "just-makeit.toml"):
        return ".venv"
    return None


def _holds(*names: str) -> bool:
    """Whether the working directory holds one of the files *names*."""
    return any(
        LK.is_file(
            Path.cwd() / n,
            LK.check("whether a path _holds asks about is there"),
        )
        for n in names
    )


def install_deps() -> None:
    # gh-2947: `python -m venv --clear` empties what a linked venv leads to.
    venv = _venv_named(sys.argv[1:])
    # A project is what the script itself calls one; elsewhere a path the
    # user gives goes through the user's own links.
    if venv is not None and _holds("pyproject.toml", "just-makeit.toml"):
        _refuse_outside(
            lambda: LK.refuse_venv(
                Path.cwd() / venv, "`python -m venv --clear` would empty it"
            )
        )
    _run_sh("install-deps.sh")


def docker_e2e() -> None:
    _run_sh("docker-e2e.sh")


def run_tests() -> None:
    """Run pytest in an isolated environment. Extra args pass through.

    ``pytest-xdist`` is installed but **not enabled**: this is a shipped entry
    point, so a caller's suite may not be parallel-safe and jm cannot know.
    Making the plugin available lets the caller decide — jm's own CI runs
    ``jm-run-tests -n auto --dist load``, which is a ~3x saving on a suite that
    was measured at 299s serial and 106s parallel.

    There is deliberately **no timeout**. There used to be one at 600s, against
    a macOS/3.9 leg measured at 464s — 1.3x of headroom on a shipped runner
    whose whole job is running an arbitrary suite. Worse, exceeding it raised
    ``TimeoutExpired`` mid-run, so the failure arrived as a traceback with no
    pytest summary and no indication of which test was executing. A CI job
    should bound its own wall-clock (`timeout-minutes:`); a test runner
    capping the tests is a truncation dressed as a failure.
    """
    from . import _testrun

    # gh-2947: pytest writes caches where it runs.
    if _holds("just-makeit.toml"):
        _refuse_outside(lambda: LK.refuse_toolchain(Path.cwd()))
    # gh-2642: a run that collects nothing is not a pass.
    run = _testrun.pytest(
        [
            "uv",
            "run",
            "--no-project",
            "--with",
            "pytest",
            "--with",
            "pytest-xdist",
            "--with",
            "numpy",
            "--with",
            "just-buildit",
            "--with",
            "tomlkit",
        ],
        ["-v", *sys.argv[1:]],
        empty_passes=False,
    )
    sys.exit(0 if run.passed else run.proc.returncode or 1)
