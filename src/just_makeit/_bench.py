"""_bench.py — build and run C + Python benchmarks; save dated snapshots.

Workflow
--------
1. Build the project (cmake) so the C bench binaries and the Python
   extension are both current.
2. C side: run every ``bench_<comp>_core`` binary, collect its benchmark
   entries, and merge them into one pytest-benchmark-schema report.
3. Python side: run pytest-benchmark over ``src/`` and load its report.
4. Trim raw per-iteration arrays (``stats.data`` / ``stats.runtimes``)
   from both reports.  pytest-benchmark records every individual timing
   sample; left in, a single run bloats the JSON by orders of magnitude
   (100+ MB).  Only the summary statistics are kept.
5. Write dated snapshots to ``benchmarks/history/``::

       <tag>.json     Python benchmarks
       <tag>-c.json   C benchmarks

   where ``<tag>`` is a UTC timestamp (overridable with ``--tag``).
   Snapshots are immutable and meant to be committed, so perf history
   lives in git.
6. Pretty-print a stats table per side, with a Δ column versus the most
   recent earlier snapshot.
"""

from __future__ import annotations

from . import _pins
from . import _incpath as INC
from . import _testrun
from . import _textio

import contextlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from . import _config as C
from . import _hollow
from . import _links as LK
from . import _modplatforms


# ── build helpers ─────────────────────────────────────────────────────────────


def _require(exe: str) -> str:
    path = shutil.which(exe)
    if not path:
        print(f"error: '{exe}' not found on PATH.", file=sys.stderr)
        sys.exit(1)
    return path


def _project_python(root: Path) -> str:
    """Return the interpreter for the project's own virtualenv.

    Python benchmarks import the project's built extension and need its
    dependencies (numpy, pytest-benchmark), which live in the project's
    ``.venv`` — not in just-makeit's isolated tool environment, which is
    what ``sys.executable`` points at when jm is run as an installed
    tool.  Falls back to ``sys.executable`` when no project venv exists.
    """
    for rel in ("bin/python", "bin/python3", "Scripts/python.exe"):
        cand = root / ".venv" / rel
        if cand.is_file():
            return str(cand)
    return sys.executable


def _ensure_built(root: Path, build_dir: Path, python: str) -> None:
    """Configure (if needed) and build the project with cmake.

    Configures against *python* so the compiled extension is ABI-matched
    to the interpreter the Python benchmarks will run under.

    Not timed (gh-1687). A cold build of a real project took 603 s on a
    Cortex-A53-class board, just over the 600 s these calls used to carry, and
    a build that is slow has not failed. Bounding a job's wall clock is the
    CI job's business (`timeout-minutes:`) -- the precedent `jm-run-tests`
    set for the same 600 s literal. The benchmark RUNS keep a budget, because
    there a timeout costs one benchmark and the run carries on; see
    `C.bench_timeout`.
    """
    cmake = _require("cmake")
    if not (build_dir / "CMakeCache.txt").exists():
        cfg = [
            cmake,
            "-B",
            str(build_dir),
            "-S",
            str(root),
            "-DCMAKE_BUILD_TYPE=Release",
            f"-DPython3_EXECUTABLE={python}",
            "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON",
        ]
        if subprocess.run(cfg, cwd=str(root)).returncode != 0:
            sys.exit(1)
    nproc = os.cpu_count() or 4
    build = [cmake, "--build", str(build_dir), "--parallel", str(nproc)]
    if subprocess.run(build, cwd=str(root)).returncode != 0:
        sys.exit(1)


def _build_bench_target(
    root: Path, build_dir: Path, comp: str, fatal: bool = True
) -> bool:
    """Build the ``bench_<comp>_core`` target (project already configured).

    ``fatal`` is False for a name gh-1023 DISCOVERED rather than read from the
    manifest. Discovery reads build files as text, so it is a heuristic: a
    commented-out `add_executable` still names its target. A guess must not be
    able to abort a run whose declared components are all fine, so a failure
    there is a skip. A manifest component keeps the hard exit — its target not
    building is a real breakage. Not timed, for the reason `_ensure_built`
    gives.

    Returns True when the target built.
    """
    cmake = _require("cmake")
    target = f"bench_{comp}_core"
    nproc = os.cpu_count() or 4
    cmd = [
        cmake,
        "--build",
        str(build_dir),
        "--target",
        target,
        "--parallel",
        str(nproc),
    ]
    r = subprocess.run(
        cmd,
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        if not fatal:
            print(
                f"  skip       bench_{comp}_core (discovered, but the target"
                " did not build)",
                file=sys.stderr,
            )
            return False
        # Surface the error verbosely so the user knows what went wrong.
        print(r.stderr, file=sys.stderr)
        sys.exit(r.returncode)
    return True


def _find_bench_binary(build_dir: Path, comp: str) -> Path | None:
    """Return the bench binary path, searching common cmake output spots.

    cmake places the binary in different locations depending on the
    generator and whether it was invoked from a sub-CMakeLists.txt;
    check the canonical spots first, then fall back to a recursive scan.
    """
    stem = f"bench_{comp}_core"
    candidates = [
        build_dir / stem,
        build_dir / f"{stem}.exe",
        build_dir / "Release" / stem,
        build_dir / "Release" / f"{stem}.exe",
        # The build tree mirrors the source tree; the build directory sits
        # inside the project, so it names the project too. A build directory
        # outside it names no manifest, so this is the flat place, and the
        # scan below finds a nested one.
        build_dir / INC.src_dir(comp, build_dir) / stem,
        build_dir / INC.src_dir(comp, build_dir) / f"{stem}.exe",
    ]
    for p in candidates:
        if p.is_file():
            return p
    for p in LK.rglob(
        build_dir, stem, why=LK.needs("the benchmark binary the build made")
    ):
        if p.is_file():
            return p
    return None


# ── environment metadata ──────────────────────────────────────────────────────


def _machine_info() -> dict:
    """Host description, mirroring the pytest-benchmark ``machine_info`` key."""
    info: dict = {
        "node": platform.node(),
        "system": platform.system(),
        "release": platform.release(),
        "machine": platform.machine(),
        "cpu": {"count": os.cpu_count()},
    }
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("model name"):
                    info["cpu"]["brand_raw"] = line.split(":", 1)[1].strip()
                    break
    except OSError:
        pass
    return info


def _commit_info() -> dict:
    """Current git commit / branch / dirty flag, or {} outside a repo."""

    def _git(*args: str) -> str:
        return (
            subprocess.check_output(
                ["git", *args],
                stderr=subprocess.DEVNULL,
                timeout=600,
            )
            .decode()
            .strip()
        )

    try:
        return {
            "id": _git("rev-parse", "HEAD"),
            "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
            "dirty": bool(_git("status", "--porcelain")),
        }
    except (OSError, subprocess.CalledProcessError):
        return {}


# ── trim ──────────────────────────────────────────────────────────────────────


def _trim(report: dict) -> dict:
    """Drop raw per-iteration arrays from a pytest-benchmark-schema report.

    ``stats.data`` (and the older ``stats.runtimes``) hold every timing
    sample; they dominate the file size and carry no information the
    summary statistics do not.  Mutates and returns *report*.
    """
    for b in report.get("benchmarks", []):
        stats = b.get("stats")
        if isinstance(stats, dict):
            stats.pop("data", None)
            stats.pop("runtimes", None)
    return report


# ── run: C ─────────────────────────────────────────────────────────────────────


def _collect_c(
    root: Path,
    build_dir: Path,
    comps: list[str],
    optional: "frozenset[str]" = frozenset(),
    timeout: "float | None" = C.DEFAULT_BENCH_TIMEOUT,
    timed_out: "list[str] | None" = None,
    failed: "list[str] | None" = None,
) -> dict | None:
    """Build + run each component's bench binary; return one merged report.

    Each binary writes ``bench_<comp>_core.json`` to its working
    directory (see jm_bench.h).  Entry names are prefixed with the
    component so a merged history table is unambiguous.  Returns None
    when no component produced any benchmark.

    A binary that outlives *timeout* seconds (``None``: no limit) costs
    that binary and nothing else (gh-1687). It is killed, reported as
    ``timeout``, appended to *timed_out* for the caller to fail on, and the
    loop moves to the next component. Before this the ``TimeoutExpired``
    escaped and took every result already collected down with it, so one
    slow kernel on a slow board left ``benchmarks/history/`` empty. Its own
    partial sections are lost with it: `jm_bench_write_json` writes once, at
    the end of ``main``.

    A binary that fails costs that binary the same way (gh-2189): it is
    reported as ``failed`` with its exit status and its stderr, appended to
    *failed* for the caller to fail on, and the loop moves on. Failing is a
    non-zero exit, or an exit 0 with no JSON, or with a JSON that does not
    parse. Before this the exit status was never read and a missing JSON was
    skipped without a word, so a bench that crashed, or one that refused to
    write a short set, was simply absent from a run that exited 0. A JSON a
    failed binary did write is not read: the binary said its run is not
    good. A target that built but whose binary cannot be found is a failure
    too, for the same reason: it was skipped without a word.

    A binary's stderr is captured so a failure can quote it, and is passed
    on to ours after every run, so a run that did not fail shows what it
    always showed.

    A binary that ran and recorded nothing is reported as ``silent``, read
    from the JSON it wrote rather than predicted from its source (gh-1691):
    the artifact is the one place where whether it measured anything is a
    fact rather than an inference.
    """
    benchmarks: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        tmpd = Path(tmp)
        for comp in comps:
            if not _build_bench_target(
                root, build_dir, comp, fatal=comp not in optional
            ):
                continue
            binary = _find_bench_binary(build_dir, comp)
            if binary is None:
                # The target built, so this is not a bad guess to skip: the
                # benchmark exists and jm cannot run it.
                _report_failed(
                    f"bench_{comp}_core (no binary found)",
                    [
                        f"the target built, but no bench_{comp}_core is"
                        f" under {build_dir}"
                    ],
                    failed,
                )
                continue
            print(f"  run        bench_{comp}_core", flush=True)
            jf = tmpd / f"bench_{comp}_core.json"
            ef = tmpd / f"bench_{comp}_core.stderr"
            rc: "int | None"
            try:
                with open(ef, "wb") as err:
                    rc = subprocess.run(
                        [str(binary.resolve())],
                        cwd=tmp,
                        timeout=timeout,
                        stderr=err,
                    ).returncode
            except subprocess.TimeoutExpired:
                rc = None
            stderr = ef.read_text(encoding="utf-8", errors="replace")
            ef.unlink()
            if rc is None:
                sys.stderr.write(stderr)
                print(
                    f"  timeout    bench_{comp}_core (over {timeout:g} s;"
                    " skipped, the other benchmarks still run)",
                    file=sys.stderr,
                    flush=True,
                )
                if timed_out is not None:
                    timed_out.append(f"bench_{comp}_core")
                # A killed binary wrote nothing whole; never read a fragment.
                if jf.exists():
                    jf.unlink()
                continue
            data: dict = {}
            why: "str | None" = None
            if rc != 0:
                why = _exit_status(rc)
            elif not jf.exists():
                why = "exit 0, wrote no JSON"
            else:
                try:
                    data = json.loads(jf.read_text(encoding="utf-8"))
                except json.JSONDecodeError:
                    why = "exit 0, its JSON does not parse"
            if jf.exists():
                jf.unlink()
            if why is not None:
                quoted = stderr.rstrip("\n").splitlines()
                _report_failed(
                    f"bench_{comp}_core ({why})",
                    quoted or ["(nothing on stderr)"],
                    failed,
                )
                continue
            sys.stderr.write(stderr)
            sys.stderr.flush()
            if not data.get("benchmarks"):
                print(
                    f"  silent     bench_{comp}_core (ran, and recorded no"
                    " measurement)",
                    flush=True,
                )
            for entry in data.get("benchmarks", []):
                entry["name"] = f"{comp}::{entry.get('name', '')}"
                benchmarks.append(entry)

    if not benchmarks:
        return None
    return {
        "datetime": datetime.now(timezone.utc).isoformat(),
        "machine_info": _machine_info(),
        "commit_info": _commit_info(),
        "benchmarks": benchmarks,
    }


def _exit_status(rc: int) -> str:
    """``exit N``, or ``signal N`` for a process a signal ended.

    Negative on POSIX: the process died of a signal (a crash or an abort),
    which no exit code was ever written for.
    """
    return f"signal {-rc}" if rc < 0 else f"exit {rc}"


def _report_failed(
    run: str, detail: list[str], failed: "list[str] | None"
) -> None:
    """Name a benchmark run that failed, say why, and record it (gh-2189).

    *run* is ``bench_<comp>_core (<why>)`` or ``pytest <target> (<why>)``,
    which is also what *failed* carries and what the snapshot and the closing
    summary name. *detail* is printed indented under it, so it reads as that
    run's, not as jm's: a binary's stderr, or where the rest is to be found.
    """
    print(
        f"  failed     {run}; the other benchmarks still run",
        file=sys.stderr,
    )
    for line in detail:
        print(f"    {line}", file=sys.stderr)
    sys.stderr.flush()
    if failed is not None:
        failed.append(run)


# ── run: Python ────────────────────────────────────────────────────────────────


def child_pytest_env() -> dict:
    """The environment for a pytest we spawn, with xdist's markers removed.

    An xdist worker exports ``PYTEST_XDIST_WORKER`` and friends, and a
    subprocess inherits them. pytest-benchmark reads that as "I am running
    parallelised", auto-applies ``--benchmark-disable``, and then refuses the
    ``--benchmark-only`` we passed:

        ERROR: Can't have both --benchmark-only and --benchmark-disable

    So `jm bench` fails for no reason other than *who called it* — running it
    from a test suite that happens to be parallel is enough. The inner pytest
    is a separate run over a different project; the outer run's worker identity
    is not information about it. `PYTEST_ADDOPTS` goes too, for the same
    reason: flags meant for jm's suite should not reach a user's.
    """
    env = dict(os.environ)
    for key in list(env):
        if key.startswith("PYTEST_XDIST_") or key == "PYTEST_ADDOPTS":
            del env[key]
    return env


def _has_pytest_benchmark(python: str) -> bool:
    return (
        subprocess.run(
            [python, "-c", "import pytest_benchmark"],
            capture_output=True,
            timeout=600,
        ).returncode
        == 0
    )


# gh-1915. pytest's own default collects only `test_*.py`, so the `bench_*.py`
# a generated project writes was never run and `jm bench` reported no Python
# benchmarks. These are doppler's `python_files`, the set a bench file needs.
# Passed on the command line, so the run does not depend on the project's own
# pyproject carrying them (and overrides one that sets others).
_PYTHON_BENCH_FILES = "python_files=test_*.py bench_*.py"

#: The name the listing loads `_BENCH_ONLY_PLUGIN` under (``-p <name>``).
_BENCH_ONLY_NAME = "jm_bench_only"

#: gh-3044. A pytest plugin, as source: keep a collected test only if the
#: ``benchmark`` fixture is in its fixture closure. ``fixturenames`` is that
#: closure, so a test reaching ``benchmark`` through a fixture of its own (or
#: a conftest's) is kept, and it is the test pytest-benchmark's
#: ``--benchmark-only`` would run. Source rather than a module of this
#: package because the interpreter that runs it is the PROJECT's, which need
#: not have just-makeit installed; it imports nothing but what pytest passes.
_BENCH_ONLY_PLUGIN = """\
def pytest_collection_modifyitems(config, items):
    keep = [i for i in items if "benchmark" in getattr(i, "fixturenames", ())]
    if len(keep) != len(items):
        drop = [i for i in items if i not in keep]
        config.hook.pytest_deselected(items=drop)
        items[:] = keep
"""


def _bench_only_listing(
    root: Path, python: str, target: str, timeout: "float | None"
) -> "_testrun.Outcome":
    """List the benchmarks pytest collects under *target* (gh-3044).

    ``pytest <target> --collect-only -q`` with `_BENCH_ONLY_PLUGIN` loaded,
    so the listing holds only tests that use the ``benchmark`` fixture. The
    plugin is written to a temporary directory put first on the child's
    ``PYTHONPATH`` and loaded by name with ``-p``: pytest asks the project's
    own interpreter which tests are benchmarks, and nothing is guessed from a
    file's name or its text.

    Before this, every ``test_*.py`` the pattern matched was listed and each
    got its own ``--benchmark-only`` run that selected nothing. On doppler
    that was 417 of 523 launches a pass, 142 s of 885 s.

    A ``TimeoutExpired`` propagates, as `_testrun.pytest` lets it.
    """
    with tempfile.TemporaryDirectory(prefix="jm-bench-only-") as plug:
        _textio.write_text(
            Path(plug, _BENCH_ONLY_NAME + ".py"), _BENCH_ONLY_PLUGIN
        )
        env = child_pytest_env()
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (plug, env.get("PYTHONPATH", "")) if p
        )
        # gh-1950: nothing collected is a project with no Python benchmarks,
        # which a project that ships only C benchmarks legitimately is.
        return _testrun.pytest(
            [python, "-m"],
            [
                target,
                "--collect-only",
                "-q",
                "-p",
                _BENCH_ONLY_NAME,
                "-o",
                _PYTHON_BENCH_FILES,
            ],
            empty_passes=True,
            cwd=str(root),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )


def _python_bench_files(
    root: Path,
    python: str,
    timeout: "float | None" = None,
    *,
    exact: bool = False,
) -> "list[str] | None":
    """Return the modules under ``src/`` that hold a benchmark, in order.

    gh-1841. The list is asked of pytest (``--collect-only``), not guessed
    from file names: pytest decides what it collects, so it says what runs.
    Each file is returned once, in the order pytest first reached it.

    gh-3044. Only a file with at least one test using the ``benchmark``
    fixture is returned (`_bench_only_listing`); a plain test file is not
    launched at all.

    gh-2135. The listing imports every file, so one slow import would hold it
    past any budget. Bounded by *timeout*; when it runs out, the files are the
    ones jm's own ``python_files`` pattern names, each of which then gets its
    own budgeted run. A file that is not a benchmark produces no JSON and is
    skipped, so on this path alone the plain test files are launched again;
    only the cost changes, not the result.

    gh-3047. ``exact=True`` is for a caller that must know whether a named file
    holds a benchmark: over its budget the listing returns None, not the
    pattern guess above, because the guess is not a benchmark answer.
    """
    try:
        listing = _bench_only_listing(root, python, "src/", timeout)
    except subprocess.TimeoutExpired:
        if exact:
            return None
        print(
            "  listing    pytest --collect-only src/ ran over its budget; "
            "running each bench_/test_ file under its own",
            file=sys.stderr,
            flush=True,
        )
        # The same patterns pytest is told to use, read from the one place they
        # are declared, so this fallback cannot disagree with the listing.
        names = _PYTHON_BENCH_FILES.split("=", 1)[1].split()
        found = sorted(
            p
            for pat in names
            for p in LK.rglob(
                (root / "src"),
                pat,
                why=LK.needs("the Python benchmarks to run"),
            )
        )
        return [p.relative_to(root).as_posix() for p in found]
    # Any failing exit means a file did not collect (an import or syntax
    # error), and the listing above holds only the files that did. Returning
    # it would drop that file's results with no error; the failure is the
    # precedent a manifest component's failed build sets: name it and stop.
    r = listing.proc
    if not listing.passed:
        broken = sorted(set(_COLLECT_ERROR_RE.findall(r.stdout + r.stderr)))
        names = ", ".join(broken) or "a file under src/"
        print(
            f"error: pytest could not collect {names}; jm bench would drop "
            "its results, so it stops here.",
            file=sys.stderr,
        )
        sys.stderr.write(r.stdout + r.stderr)
        sys.exit(1)
    files: list[str] = []
    for line in r.stdout.splitlines():
        # A collected item is `path::name`; the summary lines have no `::`.
        path, sep, _ = line.partition("::")
        if sep and path not in files:
            files.append(path)
    return files


#: The file a collection error names: pytest prints ``ERROR <path>.py`` or
#: ``ERROR collecting <path>.py`` for each file it could not import.
_COLLECT_ERROR_RE = re.compile(r"^ERROR (?:collecting )?(\S+\.py)", re.M)


def _file_nodes(
    root: Path, python: str, path: str, timeout: "float | None"
) -> "list[str] | None":
    """The benchmark node ids pytest collects in one file (gh-2135).

    Asked of pytest for the same reason the file list is (`_python_bench_files`):
    pytest decides what a benchmark is, so this names what a per-benchmark run
    would run. A node id is ``path::name``, and a parametrised case keeps its
    brackets, so each id is one benchmark.

    The collection imports the file, so a file whose import is slow times out
    here too. It is bounded by the same *timeout* as the runs, because an
    unbounded collect would hang where the run it replaces would not; None is
    returned when it does not finish in time.
    """
    try:
        # The ids are read off the listing; a file with none lists none.
        r = _bench_only_listing(root, python, path, timeout).proc
    except subprocess.TimeoutExpired:
        return None
    return [
        line.strip()
        for line in r.stdout.splitlines()
        if line.strip().startswith(path + "::")
    ]


def _run_python(
    root: Path,
    python: str,
    timeout: "float | None" = C.DEFAULT_BENCH_TIMEOUT,
    timed_out: "list[str] | None" = None,
    failed: "list[str] | None" = None,
    files: "list[str] | None" = None,
) -> dict | None:
    """Run pytest-benchmark over each benchmark file; return one report.

    Returns None when the pytest-benchmark plugin or any benchmark is
    absent -- a project may legitimately ship only C benchmarks.

    gh-1841. pytest-benchmark writes its JSON once, at the end of a session,
    so one session for the whole tree meant one slow benchmark's timeout
    discarded every Python result of the run. Each file is its own pytest run
    under its own *timeout* (``None``: no limit).

    gh-2135. A file past its budget used to lose every benchmark in it, the
    fast ones too, since pytest-benchmark writes its JSON once per run. Now a
    file that times out is listed, then run again one benchmark at a time, each
    under the same budget. The fast ones keep their results; a slow one is named
    in *timed_out* as ``pytest <node id>``, the C side's convention with the
    benchmark rather than the file. A file that cannot be listed, because its
    collection timed out or failed, is named as ``pytest <file>``.

    The cost of a file that times out is one budget for the file, then one
    budget for each of its k slow benchmarks: 1 + k budgets, plus one more when
    the listing itself runs out. The common path is unchanged: one run per file,
    and the extra work only where the first run timed out.

    *files* (the file filter, just-makeit#3047): the benchmark files to run,
    as `_named_files` returned them, one repo-relative path each. None lists
    every file that holds a benchmark, as before; a list runs exactly those
    files and skips the listing, so an empty list runs none.

    gh-2189. A run that fails -- a benchmark that raised or whose test failed,
    or a run that broke -- is named in *failed*, as the C side names a failed
    binary, and its JSON is not read. See `_run_one`.
    """
    if not _has_pytest_benchmark(python):
        print(
            "  Python benchmarks: pytest-benchmark not installed "
            "in the project venv "
            f"(pip install {_pins.PYTEST_SHELL} pytest-benchmark)."
        )
        return None
    merged: dict | None = None
    paths = (
        _python_bench_files(root, python, timeout) if files is None else files
    )
    for path in paths:
        data = _run_one(
            root, python, [path], timeout, timed_out=None, failed=failed
        )
        if data is _TIMED_OUT:
            print(
                f"  timeout    pytest --benchmark-only {path} (over"
                f" {timeout:g} s); running its benchmarks one at a time",
                file=sys.stderr,
                flush=True,
            )
            nodes = _file_nodes(root, python, path, timeout)
            if not nodes:
                # No benchmark could be listed: the collection timed out or
                # failed. The file's timeout is then the only record of it, so
                # it is named, as the file-level run always was.
                print(
                    f"  timeout    pytest --benchmark-only {path} (no"
                    " benchmarks could be listed in its budget)",
                    file=sys.stderr,
                    flush=True,
                )
                if timed_out is not None:
                    timed_out.append(f"pytest {path}")
                continue
            data = None
            for node in nodes:
                one = _run_one(
                    root, python, [node], timeout, timed_out, failed=failed
                )
                if one is _TIMED_OUT or one is None:
                    continue
                if data is None:
                    data = one
                else:
                    data.setdefault("benchmarks", []).extend(
                        one.get("benchmarks", [])
                    )
        if data is None or data is _TIMED_OUT:
            continue
        if merged is None:
            merged = data
        else:
            merged.setdefault("benchmarks", []).extend(
                data.get("benchmarks", [])
            )
    if merged is not None:
        _qualify_python_names(merged)
    return merged


def _named_files(root: Path, files: list[str]) -> list[str]:
    """Check each named benchmark file and return it as a repo-relative path.

    gh-3047. The file filter: ``jm bench src/x/bench_y.py`` runs that file and
    no other. A name may be relative to the project root, ``./``-prefixed, or
    absolute; each is turned into the repo-relative posix path that pytest's
    listing prints, so one file named two ways is one file. A name that is not
    a file under *root* exits 1 naming it, before anything builds. Duplicates
    are dropped in first-named order, so a file named twice runs once.

    Whether a file holds a benchmark is answered after the build, by
    `_refuse_unbenched`, because pytest's collection imports the project's
    extension and cannot run before it.
    """
    named: list[str] = []
    for f in files:
        path = Path(f)
        path = path if path.is_absolute() else root / path
        # gh-2947: a linked file is named where the project has it.
        rel = LK.name_in(path, root)
        if rel is None:
            print(
                f"error: {f} is outside the project ({root.resolve()})",
                file=sys.stderr,
            )
            sys.exit(1)
        if not LK.is_file(path, LK.needs("a benchmark file it was given")):
            print(f"error: no such benchmark file: {f}", file=sys.stderr)
            sys.exit(1)
        if rel not in named:
            named.append(rel)
    return named


def _refuse_unbenched(
    root: Path, python: str, files: list[str], timeout: "float | None"
) -> None:
    """Exit 1 naming each named file that holds no benchmark (#3047).

    One listing answers for every named file: `_python_bench_files` already
    asks pytest which files hold a benchmark, so the names are checked against
    that answer and no file is collected on its own. A file with no benchmark
    would launch a run that selects nothing and reads as an empty pass, so it
    is refused, as an unknown name is. A listing over its budget refuses the
    whole run: a run that could not be checked is not the run that was asked
    for.

    Cost: the one collection of ``src/`` that a default ``jm bench`` pays
    before its runs, paid once however many files are named.
    """
    known = _python_bench_files(root, python, timeout, exact=True)
    if known is None:
        print(
            "error: pytest --collect-only src/ ran over its budget, so the "
            "named files cannot be checked for a benchmark",
            file=sys.stderr,
        )
        sys.exit(1)
    empty = [f for f in files if f not in known]
    for f in empty:
        print(
            f"error: {f} holds no benchmark (no test in it uses the benchmark "
            "fixture)",
            file=sys.stderr,
        )
    if empty:
        sys.exit(1)


#: Returned by `_run_one` when the budget ran out, so a caller can tell it
#: from a run that produced no benchmarks (None).
_TIMED_OUT = object()


def _run_one(
    root: Path,
    python: str,
    targets: list[str],
    timeout: "float | None",
    timed_out: "list[str] | None",
    failed: "list[str] | None" = None,
):
    """One pytest-benchmark run over *targets*; its report, None, or _TIMED_OUT.

    A run that exceeds *timeout* appends each target to *timed_out* and returns
    _TIMED_OUT. The file-level call passes None, so a file that is then retried
    one benchmark at a time is not named before its benchmarks have been tried.

    gh-2189. pytest's exit status is read. 0 is every benchmark passed and 5
    is nothing collected (gh-1950's "no Python benchmarks"); anything else is
    a benchmark that raised, a test that failed after its benchmark ran, or a
    run that broke. That run is reported as ``failed`` and appended to
    *failed*, and None is returned without reading its JSON: pytest-benchmark
    keeps the timing of a test that failed after its benchmark ran, so a
    failed run's JSON can hold a number for code whose test says it is
    wrong. pytest's own report, printed above it, names the test.
    """
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "py.json"
        args = [
            *targets,
            "--benchmark-only",
            f"--benchmark-json={report}",
            "-q",
            "-o",
            _PYTHON_BENCH_FILES,
        ]
        print(
            f"  run        pytest --benchmark-only {' '.join(targets)}",
            flush=True,
        )
        try:
            # gh-1950: nothing collected is no Python benchmark, not a
            # failure; the missing JSON below says so.
            run = _testrun.pytest(
                [python, "-m"],
                args,
                empty_passes=True,
                cwd=str(root),
                timeout=timeout,
                env=child_pytest_env(),
            )
        except subprocess.TimeoutExpired:
            if timed_out is not None:
                for target in targets:
                    print(
                        f"  timeout    pytest --benchmark-only {target} (over"
                        f" {timeout:g} s; no results for it)",
                        file=sys.stderr,
                        flush=True,
                    )
                    timed_out.append(f"pytest {target}")
            return _TIMED_OUT
        if not run.passed:
            rc = run.proc.returncode
            _report_failed(
                f"pytest {' '.join(targets)} ({_exit_status(rc)})",
                ["pytest's own report, above, names what failed"],
                failed,
            )
            return None
        # No JSON, or an empty one => these targets collected no benchmark.
        if not report.exists():
            return None
        try:
            return json.loads(report.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            return None


def _qualify_python_names(data: dict) -> None:
    """Prefix each Python benchmark's ``name`` with its bench file's stem.

    pytest-benchmark's bare ``name`` (e.g. ``test_bench_steps_64k``) repeats
    across ``bench_*.py`` files project-wide -- several projects' hand-written
    benchmarks reuse the same test name per component (``test_bench_step``,
    ``test_bench_steps_64k``, ...). ``_bench_key`` already prefers the unique
    ``fullname`` for baseline<->current matching (gh-141 follow-up), but
    ``_display_table`` prints the bare ``name`` and keys its previous-run
    lookup on it too -- both silently collide across components. Mirrors the
    C side's own ``f"{comp}::{entry_name}"`` prefixing in ``_collect_c`` so
    both sides read the same way in a merged table."""
    for entry in data.get("benchmarks", []):
        fullname = entry.get("fullname", "")
        file_part = fullname.split("::", 1)[0] if "::" in fullname else ""
        if file_part:
            entry["name"] = f"{Path(file_part).stem}::{entry.get('name', '')}"


# ── history (dated snapshots) ──────────────────────────────────────────────────


def extensions(root: Path) -> "list[Path]":
    """Each extension module the generated build of *root* makes, as its
    path up to the first dot, from what the templates name it by (gh-2947).

    In the package for a standalone object, and in
    `C.module_package_resolved` for a module. The ``make`` backend builds no
    module, a platform-restricted one is built on its platforms, and a
    ``no_generate`` one has an author's CMakeLists, whose outputs jm does not
    know.
    """
    cfg = C.load(root)
    here = {"darwin": "macos", "win32": "windows"}.get(sys.platform, "linux")
    package = root / "src" / C.project_name(cfg)
    built = [
        package / obj
        for obj in C.components(cfg)
        if C.component_module(cfg, obj) is None
    ]
    if C.build_system(cfg) != "make":
        built += [
            package
            / C.module_package_resolved(cfg, m)
            / C.module_paths(m).leaf
            for m in C.modules(cfg)
            if not C.is_no_generate_module(cfg, m)
            and here in (_modplatforms.module_platforms(cfg, m) or (here,))
        ]
    return built


def build_writes(root: Path, tests: bool = False) -> "list[Path]":
    """What a build of *root* writes in its source tree: for
    `_links.ready_toolchain` to refuse where a link takes it outside.

    The directory of each extension; and an extension file that is there
    with nothing in it, or a link to nowhere. GNU ld unlinks its output
    first, so a link to a file with content is replaced -- but not an empty
    or missing one, which it writes through the link. The file counts for
    any Python: the one an existing build tree was configured for is the one
    written. With *tests*, also the C test programs, which the ``make``
    backend links in the project's root.
    """
    built = extensions(root)
    files = []
    for directory in {b.parent for b in built}:
        names = {b.name for b in built if b.parent == directory}
        for base, _, found in LK.walk(
            directory,
            why=LK.needs("the extension files a build writes"),
            prune=lambda n, names=names: (
                n.split(".")[0] not in names or not n.endswith((".so", ".pyd"))
            ),
        ):
            files += [base / n for n in found]
    if tests and C.build_system(C.load(root)) == "make":
        files += [root / f"test_{b.name}_core" for b in built]

    def has_content(path: Path) -> bool:
        try:
            return path.stat().st_size > 0
        except OSError:
            return False

    return sorted(
        {b.parent for b in built} | {f for f in files if not has_content(f)}
    )


def _history_dir(root: Path) -> Path:
    return root / "benchmarks" / "history"


def _tag() -> str:
    """Default snapshot tag: a sortable UTC timestamp."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _snapshot_path(hdir: Path, tag: str, is_c: bool) -> Path:
    return hdir / (f"{tag}-c.json" if is_c else f"{tag}.json")


def _prev_snapshot(hdir: Path, tag: str, is_c: bool) -> dict | None:
    """Load the most recent snapshot older than *tag*, or None.

    Tags are timestamps, so lexicographic order is chronological; with a
    custom non-timestamp ``--tag`` the comparison degrades gracefully to
    "any earlier-sorting snapshot".
    """
    if not hdir.is_dir():
        return None
    suffix = "-c.json" if is_c else ".json"
    cands: list[Path] = []
    for f in LK.files(
        hdir, f"*{suffix}", why=LK.needs("the last benchmark snapshot")
    ):
        if not is_c and f.name.endswith("-c.json"):
            continue  # Python glob also matches the C snapshots.
        if f.name[: -len(suffix)] < tag:
            cands.append(f)
    if not cands:
        return None
    latest = max(cands, key=lambda p: p.name)
    try:
        return json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _save_snapshot(
    root: Path, hdir: Path, tag: str, report: dict, is_c: bool
) -> None:
    hdir.mkdir(parents=True, exist_ok=True)
    path = _snapshot_path(hdir, tag, is_c)
    _textio.write_text(path, json.dumps(report, indent=2))
    print(f"  saved      {path.relative_to(root).as_posix()}")


# ── regression gate (gh-141) ───────────────────────────────────────────────────

# Benchmarks whose baseline mean is below this are too jitter-prone on shared
# CI runners to gate on; they are compared and reported but never fail.
_BENCH_NOISE_FLOOR_SEC = 5e-7  # 500 ns


def _baseline_snapshot(
    hdir: Path, is_c: bool, tag: "str | None" = None
) -> "dict | None":
    """Load a baseline snapshot for `--check`: the named *tag* if given, else
    the most recent committed snapshot (latest by sortable timestamp name)."""
    if not hdir.is_dir():
        return None
    if tag is not None:
        p = _snapshot_path(hdir, tag, is_c)
        candidates = [p] if p.is_file() else []
    else:
        suffix = "-c.json" if is_c else ".json"
        candidates = [
            f
            for f in LK.files(
                hdir,
                f"*{suffix}",
                why=LK.needs("the baseline benchmark snapshot"),
            )
            if is_c or not f.name.endswith("-c.json")
        ]
    if not candidates:
        return None
    latest = max(candidates, key=lambda p: p.name)
    try:
        return json.loads(latest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _bench_key(b: dict) -> str:
    """Stable identity for a benchmark entry, for baseline↔current matching.

    pytest-benchmark entries carry a unique ``fullname``
    (``file.py::test[param]``); the bare ``name`` repeats across modules
    (e.g. several ``test_bench_execute_64k`` from different ``bench_*.py``).
    Keying on ``name`` alone collides them and compares unrelated benchmarks
    (gh-141 follow-up). The C side has no ``fullname`` and its ``name``
    (``comp::method``) is already unique, so fall back to it."""
    return b.get("fullname") or b["name"]


def _bench_metric(b: dict) -> float:
    """Wall-time used for regression comparison: the **min** sample.

    pytest-benchmark's `min` is the most stable cross-run statistic (best-case
    timing, least perturbed by scheduler jitter / noisy neighbours), so it is
    the right basis for regression detection — `mean` is far noisier on shared
    CI runners. Falls back to `mean` when `min` is absent."""
    s = b["stats"]
    return s["min"] if "min" in s else s["mean"]


def _compare_reports(
    current: "dict | None",
    baseline: "dict | None",
    threshold: float,
    floor_sec: float = _BENCH_NOISE_FLOOR_SEC,
    allow: "set[str] | None" = None,
) -> list[dict]:
    """Per-benchmark regression comparison (pure; no I/O).

    Compares each benchmark's mean wall-time against the baseline. A higher
    mean is slower; ``delta_pct`` > ``threshold*100`` is a regression. Returns
    one record per benchmark in the **union** of the baseline and the current
    run, with ``status`` in:
      - ``regressed``    slower than baseline by more than the threshold
      - ``ok``           within threshold
      - ``new``          no baseline entry for this name
      - ``missing``      in the baseline, absent from this run — gh-1029
      - ``allowed``      name in *allow* — reported, never fails
      - ``below_floor``  baseline mean < ``floor_sec`` — too noisy to gate

    The union is the fix, and the reason is that the old "one record per
    **current** benchmark" made the gate's coverage a function of whatever
    this run happened to produce — so shrinking that set always looked like
    success. A benchmark that vanished could not be ``regressed``, could not
    be ``new``, and emitted no record at all; it simply stopped being
    compared. Every path to that is silent by construction: `_collect_c`
    skips past a binary it cannot find, past one that writes no JSON, and
    past one whose JSON does not parse; gh-1023 added a deliberate
    ``skip`` for a discovered target that does not build; and renaming a
    kernel retires the old name and reports the new one as ``new``, which
    never fails.

    ``missing`` **fails** the gate, like ``regressed``. That is the decision
    the issue leaves open, and it is settled the way this repo settles it: a
    gate that passes on nothing is indistinguishable from a gate passing, and
    a disappearing kernel is exactly the change `--check` exists to catch. A
    deliberate deletion is a deliberate act and can carry ``--allow``, which
    already exists and needs no new flag — the same escape a deliberately
    slower benchmark uses.

    ``missing`` is not subject to *floor_sec*. The noise floor answers "is
    this timing trustworthy?", and an absent benchmark has no timing to
    distrust — a fast kernel disappearing loses exactly as much coverage as a
    slow one.
    """
    allow = allow or set()
    # One pass, two maps: the metric to compare against, and the display name
    # a `missing` record needs to say what vanished. Built together rather
    # than in two comprehensions so they cannot come to disagree about which
    # entry a key refers to.
    base: dict[str, float] = {}
    base_names: dict[str, str] = {}
    for b in (baseline or {}).get("benchmarks", []):
        base[_bench_key(b)] = _bench_metric(b)
        base_names[_bench_key(b)] = b["name"]
    seen: set[str] = set()
    out: list[dict] = []
    for b in (current or {}).get("benchmarks", []):
        key = _bench_key(b)
        seen.add(key)
        name = b["name"]
        cur = _bench_metric(b)
        if key not in base:
            out.append(
                {
                    "name": name,
                    "id": key,
                    "baseline_ns": None,
                    "current_ns": cur * 1e9,
                    "delta_pct": None,
                    "status": "new",
                }
            )
            continue
        bm = base[key]
        delta = (cur - bm) / bm if bm else 0.0
        if name in allow or key in allow:
            status = "allowed"
        elif bm < floor_sec:
            status = "below_floor"
        elif delta > threshold:
            status = "regressed"
        else:
            status = "ok"
        out.append(
            {
                "name": name,
                "id": key,
                "baseline_ns": bm * 1e9,
                "current_ns": cur * 1e9,
                "delta_pct": delta * 100.0,
                "status": status,
            }
        )
    # gh-1029: the baseline half of the union. Appended after the current
    # rows and sorted, so the output is deterministic regardless of the order
    # either snapshot happens to list its benchmarks in.
    for key in sorted(set(base) - seen):
        name = base_names[key]
        out.append(
            {
                "name": name,
                "id": key,
                "baseline_ns": base[key] * 1e9,
                "current_ns": None,
                "delta_pct": None,
                "status": (
                    "allowed" if name in allow or key in allow else "missing"
                ),
            }
        )
    return out


# ── formatting helpers ────────────────────────────────────────────────────────


def _pick_unit(values: list[float]) -> str:
    mn = min(values) if values else 1e-6
    if mn >= 1.0:
        return "s"
    if mn >= 1e-3:
        return "ms"
    if mn >= 1e-6:
        return "μs"
    return "ns"


def _fmt_time(sec: float, unit: str) -> str:
    if unit == "ns":
        return f"{sec * 1e9:.1f} ns"
    if unit == "μs":
        return f"{sec * 1e6:.1f} μs"
    if unit == "ms":
        return f"{sec * 1e3:.1f} ms"
    return f"{sec:.4f} s"


def _fmt_ops(ops: float, rate: str) -> str:
    """*ops* per second with an SI prefix on the row's own *rate* label.

    gh-2282: the label was always ``Sa/s``, whatever the row counted. It is
    now the row's -- ``rate_unit`` from the JSON, which ``jm_bench.h`` names
    in one place (``jm_bench_rate_label``) for any unit a benchmark passes,
    jm's or the project's own -- so no unit is spelled here.

    >>> _fmt_ops(2.5e9, "Sa/s")
    '2.50 GSa/s'
    >>> _fmt_ops(3e6, "calls/s")
    '3 Mcalls/s'
    """
    if ops >= 1e9:
        return f"{ops / 1e9:.2f} G{rate}"
    if ops >= 1e6:
        return f"{ops / 1e6:,.0f} M{rate}"
    return f"{ops / 1e3:,.0f} k{rate}"


#: The time statistics the table shows, in column order.
_TIME_KEYS = ("min", "max", "mean", "stddev", "median")


def _row_basis(b: dict, *, c_side: bool) -> tuple[str, dict, str]:
    """What one row's times are per, those times, and its rate label.

    gh-2282. A row from a ``jm_bench.h`` that knows its unit states it in
    ``extra_info`` (``unit``, ``rate_unit``) and carries each time per unit
    (``stats.<key>_per_unit``); the table shows those. Anything else is read
    by what its producer guarantees and no more:

    * a pytest-benchmark row's stats are already per call of the
      benchmarked function, and its ``ops`` is calls per second;
    * a C row from an older ``jm_bench.h`` -- or one of zero iterations,
      whose per-unit times are null -- times a ROUND of a count it never
      named, so its times are per round and its rate is a bare ``ops/s``.

    Returns
    -------
    tuple[str, dict, str]
        ``(per, times, rate)``: the word for what one time covers, the
        ``_TIME_KEYS`` times in seconds, and the throughput label.

    Examples
    --------
    >>> _row_basis({"stats": {"min": 2.0, "max": 2.0, "mean": 2.0,
    ...     "stddev": 0.0, "median": 2.0}}, c_side=True)[0::2]
    ('round', 'ops/s')
    """
    s = b["stats"]
    info = b.get("extra_info") or {}
    unit, rate = info.get("unit"), info.get("rate_unit")
    per_unit = {k: s.get(f"{k}_per_unit") for k in _TIME_KEYS}
    if unit and rate and None not in per_unit.values():
        return unit, per_unit, rate
    times = {k: s[k] for k in _TIME_KEYS}
    return ("round", times, "ops/s") if c_side else ("call", times, "calls/s")


# ── table display ─────────────────────────────────────────────────────────────


def _display_table(
    label: str, data: dict, prev: dict | None, *, c_side: bool
) -> None:
    """Print one report's rows: times per the row's unit, and throughput.

    *c_side* says whose JSON *data* is, which decides what a row that
    names no unit is per (:func:`_row_basis`). The ``Per`` column says what
    each row's times cover -- a sample, a call, a frame, or a round.
    """
    benches = data.get("benchmarks", [])
    if not benches:
        print(f"\n  {label}: no benchmarks recorded.")
        return

    bases = [_row_basis(b, c_side=c_side) for b in benches]
    # Choose a consistent time unit from the fastest min.
    unit = _pick_unit([times["min"] for _, times, _ in bases])

    # Previous ops keyed by benchmark name, for the Δ column.
    prev_ops: dict[str, float] = {}
    if prev:
        for b in prev.get("benchmarks", []):
            prev_ops[b["name"]] = b["stats"]["ops"]

    rows: list[dict[str, str]] = []
    for b, (per, times, rate) in zip(benches, bases):
        s = b["stats"]
        row: dict[str, str] = {
            "name": b["name"],
            "per": per,
            **{k: _fmt_time(times[k], unit) for k in _TIME_KEYS},
            "ops": _fmt_ops(s["ops"], rate),
        }
        if b["name"] in prev_ops and prev_ops[b["name"]]:
            delta = (s["ops"] - prev_ops[b["name"]]) / prev_ops[b["name"]]
            row["delta"] = f"{delta * 100.0:+.1f}%"
        rows.append(row)

    has_delta = any("delta" in r for r in rows)
    headers = [
        "Name",
        "Per",
        "Min",
        "Max",
        "Mean",
        "StdDev",
        "Median",
        "Throughput",
    ]
    keys = ["name", "per", *_TIME_KEYS, "ops"]
    if has_delta:
        headers.append("Δ vs prev")
        keys.append("delta")

    widths = [len(h) for h in headers]
    for r in rows:
        for i, k in enumerate(keys):
            widths[i] = max(widths[i], len(r.get(k, "")))

    sep = "  "
    hline = sep.join(h.ljust(widths[i]) for i, h in enumerate(headers))
    rule = "─" * len(hline)

    mi = data.get("machine_info", {})
    sys_str, node_str = mi.get("system", ""), mi.get("node", "")
    info = f"  ({sys_str} / {node_str})" if sys_str and node_str else ""

    print(f"\n=== {label}{info} ===")
    print(f"  {hline}")
    print(f"  {rule}")
    for r in rows:
        print(
            "  "
            + sep.join(
                r.get(k, "").ljust(widths[i]) for i, k in enumerate(keys)
            )
        )
    print()


# ── public entry point ────────────────────────────────────────────────────────


def runnable_comps(root: Path, cfg: dict) -> tuple[list[str], list[str], bool]:
    """The benchmarks this tree can run: manifest components, plus what builds.

    gh-1023. `C.components(cfg)` is the manifest's top-level tables — the
    objects — and it was both the enumeration and the validator's whitelist.
    A benchmark for anything else was therefore unreachable twice over: never
    run by a bare `jm bench`, and rejected by name if asked for. The concrete
    case is a `[project] c_deps` directory, whose `CMakeLists.txt` is
    hand-written (jm emits only the `add_subdirectory` line), so a bench
    target inside it genuinely builds and is genuinely undiscoverable.

    Discovery is by scan, reusing `_hollow.built_stems` — the complement of
    the gh-806 orphan detector, sharing its scanner. A manifest key was the
    other option and is the worse one here: a benchmark is already not
    manifest-owned, the Python half of `jm bench` already discovers by pytest
    collection rather than by declaration, and a list you must remember to
    append to fails the same silent way the bug does.

    Returns
    -------
    tuple
        ``(runnable, extra, globbed)`` — every runnable name (components
        first, in manifest order, then the discovered ones sorted); the
        discovered ones alone, for the caller to name; and whether the scan
        stood down on a wildcard build file. One helper rather than two, so
        the set jm RUNS and the set it ACCEPTS cannot come apart — them being
        one expression is what made this bug two bugs.
    """
    all_comps = list(C.components(cfg))
    # gh-1034: a module that declares free functions now gets a jm-GENERATED
    # benchmark and target, so it belongs in the run set by declaration —
    # not by being rediscovered in the scan below. The scan would find it
    # (jm wrote the target), and relying on that would couple a thing jm
    # generates to the discovery of things it does not, which is exactly the
    # coupling gh-1034 narrows away.
    for mod in C.modules(cfg):
        if not C.module_functions(cfg, mod):
            continue
        cname = C.module_paths(mod).cname
        if cname not in all_comps:
            all_comps.append(cname)
    built = _hollow.built_stems(root, "bench")
    globbed = built is None
    extra = [b for b in sorted(built or set()) if b not in all_comps]
    return all_comps + extra, extra, globbed


@contextlib.contextmanager
def _status_to_stderr(enabled: bool):
    """Send what is written to stdout inside the block to stderr instead.

    gh-1833. ``jm bench --check --json`` owns stdout for its one JSON
    document, but the build's progress lines, cmake's own output and each
    benchmark binary's banner all reached the same stream first, so the
    document did not parse. There are two writers, so two redirects:

    * Python's ``print`` writes through ``sys.stdout``, which is pointed at
      ``sys.stderr`` for the block;
    * a child process inherits file descriptor 1 and writes to it directly,
      so fd 1 is pointed at fd 2 for the block and restored after.

    Does nothing when *enabled* is False, so an ordinary run is untouched.
    """
    if not enabled:
        yield
        return
    sys.stdout.flush()
    saved = os.dup(1)
    os.dup2(2, 1)
    try:
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        sys.stdout.flush()
        os.dup2(saved, 1)
        os.close(saved)


def run(
    root: Path,
    components: list[str] | None = None,
    build_dir: Path | None = None,
    tag: str | None = None,
    do_c: bool = True,
    do_python: bool = True,
    check: bool = False,
    threshold: float = 0.10,
    baseline: str | None = None,
    as_json: bool = False,
    allow: tuple[str, ...] = (),
    timeout: float | None = None,
    files: list[str] | None = None,
) -> None:
    """Build, benchmark, and snapshot the project at *root*.

    Parameters
    ----------
    root : Path
        Project root (must contain just-makeit.toml).
    components : list[str] or None
        C components to bench.  None → all standalone components.
    build_dir : Path or None
        cmake build directory.  None → ``root / "build"``.
    tag : str or None
        Snapshot tag.  None → a UTC timestamp.
    do_c, do_python : bool
        Select which benchmark sides to run.
    check : bool
        Regression-gate mode (gh-141): compare against a baseline snapshot and
        exit non-zero on regression, instead of saving a new snapshot.
    threshold : float
        Fractional slowdown that counts as a regression (0.10 = 10%).
    baseline : str or None
        Baseline snapshot tag.  None → the most recent committed snapshot.
    as_json : bool
        In check mode, emit the comparison as JSON.
    allow : tuple[str, ...]
        Benchmark names exempt from the gate (reported, never fail).
    timeout : float or None
        ``--timeout``: seconds one benchmark run may take, for this run
        only (``0``: no limit). None → ``[project.bench] timeout``, else
        600 s; `C.bench_timeout` decides. A run past it costs that one
        benchmark: the rest are still run and saved, and the command exits
        1 naming it (gh-1687).
    files : list[str] or None
        The file filter (just-makeit#3047): benchmark files, as paths under
        *root*, to run instead of every file that holds a benchmark. A file
        names the Python side, so the C side runs only when components are
        named too; `--c-only` with a file is refused. An unknown file, or one
        that holds no benchmark, exits 1 before anything is run.
    """
    cfg = C.load(root)
    if not cfg:
        print("error: no just-makeit.toml found.", file=sys.stderr)
        sys.exit(1)
    # gh-2947: cmake, pytest and the benchmarks are processes of their own.
    LK.ready_toolchain(
        root,
        writes=(
            *build_writes(root),
            root / (build_dir or "build"),
            *(() if check else (_history_dir(root),)),
        ),
        uses=(build_dir or "build",),
    )
    # Resolved before anything builds, so a malformed budget is refused in
    # the first second rather than after a twenty-minute build.
    budget = C.bench_timeout(cfg, timeout)
    timed_out: list[str] = []
    failed: list[str] = []

    runnable, extra, globbed = runnable_comps(root, cfg)
    if globbed:
        # A wildcard build file: "is this compiled?" is unanswerable by
        # reading, so the scan stood down and only the manifest is covered.
        # Said out loud, because running fewer benchmarks than the tree holds
        # is the failure being fixed.
        print(
            "  note       a build file globs its sources, so only manifest"
            " components are discovered",
            file=sys.stderr,
        )
    if components:
        unknown = [c for c in components if c not in runnable]
        if unknown:
            print(
                f"error: unknown component(s): {', '.join(unknown)}",
                file=sys.stderr,
            )
            sys.exit(1)
        target_comps = list(components)
        # A name the user TYPED is not a guess. `optional` exists so a
        # heuristic cannot abort a run nobody asked it to affect; it must not
        # also downgrade a breakage in the thing that was asked for. Left
        # unconditional, `jm bench --check util` on a `util` whose target
        # stopped building skipped it, and `_compare_reports` yielded one
        # record per CURRENT benchmark — so the baseline's `util::*` entries
        # simply vanished from the comparison and the gate exited green.
        #
        # gh-1029 has since made a vanished benchmark a `missing` record that
        # FAILS, so that second half no longer holds. This line stays: the
        # two fixes answer different questions and both are wanted. Skipping
        # what the user typed would now fail loudly instead of silently, and
        # "the thing you asked about was skipped" is a better message than
        # "a benchmark went missing".
        extra = []
    else:
        target_comps = list(runnable)
        if extra:
            # Name them. A snapshot that silently omits a benchmark looks
            # exactly like one that includes it, which is how four of
            # doppler's went unnoticed for the life of the files.
            with _status_to_stderr(as_json and check):
                print(f"  extra      {', '.join(extra)}", flush=True)

    bdir = build_dir or (root / "build")
    tag = tag or _tag()
    hdir = _history_dir(root)
    python = _project_python(root)
    if files:
        if not do_python:
            print(
                "error: a benchmark file names the Python side, so "
                "--c-only cannot be combined with it",
                file=sys.stderr,
            )
            sys.exit(1)
        files = _named_files(root, files)
        if not components:
            do_c = False

    # One build covers the C bench binaries and the Python extension. Its
    # output is progress, not the result, when the result is the JSON.
    with _status_to_stderr(as_json and check):
        print("  build      project", flush=True)
        _ensure_built(root, bdir, python)
    if files:
        _refuse_unbenched(root, python, files, budget)

    if check:
        _run_check(
            root,
            bdir,
            target_comps,
            python,
            do_c,
            do_python,
            hdir,
            threshold,
            baseline,
            as_json,
            set(allow),
            frozenset(extra),
            budget,
            files,
        )
        return

    if do_c:
        creport = _collect_c(
            root,
            bdir,
            target_comps,
            optional=frozenset(extra),
            timeout=budget,
            timed_out=timed_out,
            failed=failed,
        )
        if creport:
            _trim(creport)
            if timed_out:
                # The snapshot is committed and outlives this terminal, so it
                # says itself that it is partial: a later reader comparing
                # against it should not have to guess why a component is gone.
                creport["timed_out"] = list(timed_out)
            if failed:
                # gh-2189: the same marker, for a binary that failed.
                creport["failed"] = list(failed)
            prev = _prev_snapshot(hdir, tag, is_c=True)
            _save_snapshot(root, hdir, tag, creport, is_c=True)
            _display_table("C benchmarks", creport, prev, c_side=True)
        else:
            print("  C benchmarks: none found.")

    if do_python:
        py_timed: list[str] = []
        py_failed: list[str] = []
        preport = _run_python(
            root,
            python,
            timeout=budget,
            timed_out=py_timed,
            failed=py_failed,
            files=files,
        )
        timed_out.extend(py_timed)
        failed.extend(py_failed)
        if preport and preport.get("benchmarks"):
            _trim(preport)
            if py_timed:
                # gh-1841. The same marker the C snapshot carries: the
                # snapshot says it is partial and names what was skipped.
                preport["timed_out"] = list(py_timed)
            if py_failed:
                # gh-2189: and what failed.
                preport["failed"] = list(py_failed)
            prev = _prev_snapshot(hdir, tag, is_c=False)
            _save_snapshot(root, hdir, tag, preport, is_c=False)
            _display_table("Python benchmarks", preport, prev, c_side=False)
        else:
            print("  Python benchmarks: none found.")

    _fail_on_lost_runs(timed_out, failed, budget)


def _fail_on_lost_runs(
    timed_out: list[str], failed: list[str], budget: float | None
) -> None:
    """Exit 1 naming every benchmark run whose results this run lacks.

    Two causes, each with its own message because each has its own fix: a
    run that hit the budget (gh-1687), and a benchmark run that failed --
    a C bench binary or a pytest run (gh-2189). Both are said before the one
    exit, so a run with both names both.

    Called last, after everything that DID finish has been saved: the other
    benchmarks' numbers are kept, and the failure is still loud. Neither is
    a pass -- the run measured less than it was asked to.
    """
    if timed_out:
        print(
            f"TIMEOUT — {len(timed_out)} benchmark run(s) took longer than"
            f" {budget:g} s and were skipped: {', '.join(timed_out)}.\n"
            "  Raise the budget with `jm bench --timeout S` for one run, or"
            " `[project.bench] timeout = S`\n"
            "  in just-makeit.toml for every run (0 = no limit).",
            file=sys.stderr,
        )
    if failed:
        print(
            f"FAILED — {len(failed)} benchmark run(s) failed, so their"
            f" results are not in this run: {', '.join(failed)}.\n"
            "  Each is reported above, under `failed`.",
            file=sys.stderr,
        )
    if timed_out or failed:
        sys.exit(1)


def _run_check(
    root: Path,
    bdir: Path,
    target_comps: list[str],
    python: str,
    do_c: bool,
    do_python: bool,
    hdir: Path,
    threshold: float,
    baseline: str | None,
    as_json: bool,
    allow: set[str],
    optional: "frozenset[str]" = frozenset(),
    budget: float | None = C.DEFAULT_BENCH_TIMEOUT,
    files: list[str] | None = None,
) -> None:
    """Compare current benchmarks against a baseline snapshot and exit
    non-zero on regression. Does not save a snapshot (a gate is not a record).

    A benchmark run past *budget* fails the gate too, after the comparison
    of everything that did finish is printed: its baseline entries are
    already ``missing`` (gh-1029), and `_fail_on_lost_runs` says why. A
    benchmark run that failed (gh-2189) fails it the same way, and the JSON
    document names it under ``failed``.
    """
    timed_out: list[str] = []
    failed: list[str] = []
    sides: list[tuple[str, dict | None, dict | None]] = []
    # gh-1833. The benchmarks' own output is progress; the JSON document
    # printed below is the result, so it is the only thing left on stdout.
    with _status_to_stderr(as_json):
        if do_c:
            cur = _collect_c(
                root,
                bdir,
                target_comps,
                optional=optional,
                timeout=budget,
                timed_out=timed_out,
                failed=failed,
            )
            if cur:
                _trim(cur)
                sides.append(
                    ("C", cur, _baseline_snapshot(hdir, True, baseline))
                )
        if do_python:
            cur = _run_python(
                root,
                python,
                timeout=budget,
                timed_out=timed_out,
                failed=failed,
                files=files,
            )
            if cur and cur.get("benchmarks"):
                _trim(cur)
                sides.append(
                    ("Python", cur, _baseline_snapshot(hdir, False, baseline))
                )

    rows: list[dict] = []
    missing_baseline: list[str] = []
    for label, cur, base in sides:
        if base is None:
            missing_baseline.append(label)
            continue
        for r in _compare_reports(cur, base, threshold, allow=allow):
            r["side"] = label
            rows.append(r)

    if as_json:
        print(
            json.dumps(
                {
                    "threshold_pct": threshold * 100.0,
                    "baseline": baseline or "latest",
                    "missing_baseline": missing_baseline,
                    "timed_out": timed_out,
                    "failed": failed,
                    "results": rows,
                },
                indent=2,
            )
        )
    else:
        for label in missing_baseline:
            print(
                f"  {label}: no baseline snapshot found — run `jm bench` "
                "and commit it first; skipping gate."
            )
        regressed = [r for r in rows if r["status"] == "regressed"]
        # gh-1029: a benchmark the baseline has and this run does not.
        gone = [r for r in rows if r["status"] == "missing"]
        for r in rows:
            if r["status"] in ("regressed", "new", "missing"):
                d = (
                    f"{r['delta_pct']:+.1f}%"
                    if r["delta_pct"] is not None
                    else r["status"]
                )
                label = r.get("id") or r["name"]
                print(f"  [{r['status']}] {r['side']}:{label}  {d}")
        n = len(rows)
        if not regressed and not gone:
            print(
                f"OK — no regression > {threshold * 100:.0f}% "
                f"({n} benchmark(s) checked)."
            )
        else:
            if regressed:
                print(
                    f"REGRESSION — {len(regressed)} benchmark(s) slower than "
                    f"baseline by > {threshold * 100:.0f}%."
                )
            if gone:
                # Said separately from REGRESSION, because it is a different
                # thing to fix: nothing got slower, the harness got smaller.
                # The reader needs pointing at the build, not the code.
                print(
                    f"MISSING — {len(gone)} benchmark(s) in the baseline did"
                    " not run. A kernel that\n"
                    "  disappears from the harness is indistinguishable from"
                    " one that stayed fast,\n"
                    "  so this fails. Check the target still builds and still"
                    " records it (jm_bench_add_unit);\n"
                    "  if the benchmark was deleted on purpose, pass"
                    " --allow <name>."
                )

    _fail_on_lost_runs(timed_out, failed, budget)
    # gh-1029: `missing` fails alongside `regressed`. See `_compare_reports`
    # for why the gate treats a vanished benchmark as a failure rather than
    # as a note, and why `--allow` is the whole escape hatch it needs.
    if any(r["status"] in ("regressed", "missing") for r in rows):
        sys.exit(1)
