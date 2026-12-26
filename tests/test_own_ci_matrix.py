"""jm's OWN CI matrix: what it declares, and what each run owes.

Not the matrix `jm ci` generates for a scaffolded project -- that is
`test_ci.py`. This is `.github/workflows/ci.yml` in this repo, which had no
gate at all.

It gained one because the matrix gained an `exclude`. Narrowing which OS runs
a Python version is a legitimate cost decision; **removing a version from the
matrix entirely while `requires-python` still promises it** is a silent lie,
and an `exclude` block is one line away from doing exactly that. The two
declarations -- `pyproject.toml`'s floor and this matrix -- have to agree in
both directions, and nothing was holding them.

gh-2125 made what a run owes depend on the event. The macOS legs bounded PR
throughput (5 of the pool's 20 runners, ~100 of a run's ~340 job-minutes), so
a PR ran macOS at its oldest and newest Python only. The legs it trims are
not left to the nightly, which gates no release: the push that lands the PR
runs exactly those, so `CI passed` on a `main` commit -- what `release.yml`
reads -- still certifies every leg on that tree. The matrix is therefore
declared once, as the JSON `MATRIX` of the toolchain job's `legs` step, and
`scripts/ci-test-legs.py` (`make ci-test-legs`) keeps each run's legs. This
file runs that script for every event the workflow sees, and holds the
workflow to running what it says.

gh-2179 promoted 3.15 when it went final, and the pre-release leg's expiry
step named three more places that list the supported Pythons: the
`pyproject.toml` classifiers and `artifact.yml`'s two pre-publish smoke
matrices. gh-2626 made the classifiers the ONLY list: the planner fills
every matrix from them, and a workflow names a Python by its place among
them (`oldest`, `middle`, `newest`, `next`), never a list of numbers. The
tests here hold the planner to the classifiers, refuse a job that names
more than one Python, and hold the example builds to the newest Python.

Every parser below RAISES rather than returning empty. A parser that quietly
finds nothing makes every assertion in the file vacuously true, which is how a
gate ends up passing for months over a thing it stopped being able to see.

gh-2832: every PR lands through a train (`make train`), which cancels the
PR's own run and tests the combined tree once. So a plain PR runs only the
`PR_OS` (Linux) legs of every planned job, a `train/*` PR runs everything,
and the push that lands a tree runs what a plain PR skipped.
`TestATrainRunsWhatLands` pins each run's legs.

GATE: every Python in jm's CI matrix runs on macOS in a run that gates a
      release (a PR, or the push that lands it), all but at most the
      requires-python floor; a plain PR runs no macOS or Windows leg, arm
      Linux at its oldest and newest only, and ubuntu-latest at those and
      the middle Python; a `train/*` PR runs every leg.
"""

from __future__ import annotations

import doctest
import importlib.util
import json
import re
from pathlib import Path
from typing import NamedTuple

import pytest
import yaml
from _pyfloor import python_floor

ROOT = Path(__file__).parent.parent
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
PLANNER = ROOT / "scripts" / "ci-test-legs.py"
RUNNER = ROOT / "scripts" / "ci-runner.py"
ARTIFACT_YML = ROOT / ".github" / "workflows" / "artifact.yml"
WORKFLOWS = ROOT / ".github" / "workflows"
PYPROJECT = ROOT / "pyproject.toml"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


LEGS = _load("ci_test_legs", PLANNER)
#: The org standard's runner picker, vendored (just-buildit.github.io#203).
PICK = _load("ci_runner", RUNNER)

#: Every run that owes the whole matrix: a push its PR did not test
#: (``changes.yml`` writes ``tested=false``, or nothing when it exits before
#: asking), the nightly, a dispatch.
FULL_RUNS = [
    ("push", "false"),
    ("push", ""),
    ("schedule", ""),
    ("workflow_dispatch", ""),
]

#: A plain PR's head ref, and a train's (scripts/train.py names it).
PLAIN_REF = "fix/gh-1-a-fix"
TRAIN_REF = "train/2812-2815"


def _jobs() -> dict:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8")).get("jobs") or {}


def _legs_step() -> dict:
    """The toolchain job's `legs` step: the matrix's one declaration."""
    steps = [
        s
        for s in (_jobs().get("toolchain") or {}).get("steps", [])
        if s.get("id") == "legs"
    ]
    if len(steps) != 1:
        raise AssertionError(
            f"found {len(steps)} `legs` steps in {CI_YML}'s toolchain job, "
            "not one -- the matrix declaration moved, so every assertion in "
            "this file would have been vacuous"
        )
    return steps[0]


def _declared() -> dict:
    """The matrix the `legs` step runs: its MATRIX, on the classifiers'
    Pythons, as the planner fills it in (gh-2626)."""
    env = _legs_step().get("env") or {}
    try:
        raw = json.loads(env["MATRIX"])
    except (KeyError, ValueError) as exc:
        raise AssertionError(
            f"the `legs` step has no JSON MATRIX ({exc!r})"
        ) from exc
    return LEGS.resolve(raw, LEGS.pythons())


def _trim() -> "list[str]":
    """The OSes a PR runs at their oldest and newest Python only."""
    return str((_legs_step().get("env") or {}).get("TRIM", "")).split()


def _middle() -> "list[str]":
    """The trimmed OSes whose PR legs also keep the middle Python."""
    return str((_legs_step().get("env") or {}).get("MIDDLE", "")).split()


def _axes() -> tuple[list[str], list[str]]:
    """The `os` and `python-version` axis lists, as declared."""
    m = _declared()
    missing = {"os", "python-version"} - set(m)
    if missing:
        raise AssertionError(
            f"could not find the {sorted(missing)} matrix axis in {CI_YML} -- "
            "the declaration's shape moved, so every assertion in this file "
            "would have been vacuous"
        )
    return [str(o) for o in m["os"]], [str(p) for p in m["python-version"]]


def _excludes() -> set[tuple[str, str]]:
    """The `(os, python-version)` pairs the matrix excludes. May be empty --
    unlike the axes, an absent `exclude` is a legitimate state, so this is
    the one parser allowed to return nothing."""
    return {
        (str(e.get("os")), str(e.get("python-version")))
        for e in _declared().get("exclude", [])
    }


def _key(v: str) -> tuple[int, ...]:
    return tuple(int(p) for p in v.split("."))


def _pr_os() -> "list[str]":
    """The OSes a plain PR runs at all (gh-2832)."""
    found = str((_legs_step().get("env") or {}).get("PR_OS", "")).split()
    assert found, "the `legs` step names no PR_OS"
    return found


def _owed(event: str, tested: str, head_ref: str = PLAIN_REF) -> "list[dict]":
    """What the planner keeps for a run on *event*, from the step's own
    declaration -- the inputs the workflow hands it."""
    return LEGS.owed(
        _declared(), _trim(), _middle(), event, tested, head_ref, _pr_os()
    )


def _test_legs(
    event: str, tested: str, head_ref: str = PLAIN_REF
) -> "list[dict]":
    """The `test` legs the planner prints: the owed ones, each holding its
    budget and split into its shards (gh-2949)."""
    legs = LEGS.with_budgets(_owed(event, tested, head_ref), _declared())
    return LEGS.sharded(LEGS.budgeted(legs))


def _pairs(legs: "list[dict]") -> "set[tuple[str, str]]":
    return {(str(x["os"]), str(x["python-version"])) for x in legs}


def _full() -> "set[tuple[str, str]]":
    """Every leg the declaration names, worked out here rather than by the
    planner: the axes' product, less the excludes, plus the includes."""
    oses, pys = _axes()
    m = _declared()
    out = {
        (o, p)
        for o in oses
        for p in pys
        if not any(
            e.get("os", o) == o and str(e.get("python-version", p)) == p
            for e in m.get("exclude", [])
        )
    }
    # An include naming no Python (an OS's budget and shards, gh-2949)
    # merges into that OS's legs and adds none.
    return out | {
        (i["os"], str(i["python-version"]))
        for i in m.get("include", [])
        if "python-version" in i
    }


def _released(pairs: "set[tuple[str, str]]", os_: str) -> "set[str]":
    """*os_*'s Pythons among *pairs*, less any pre-release include."""
    pre = {
        str(i["python-version"])
        for i in _declared().get("include", [])
        if i.get("prerelease")
    }
    return {p for o, p in pairs if o == os_ and p not in pre}


def test_the_matrix_floor_is_the_declared_floor() -> None:
    """`requires-python` promises a version; the matrix has to test it.

    Both directions. Raising the floor without dropping the leg leaves CI
    testing an interpreter the package refuses to install on; dropping the leg
    without raising the floor ships an untested promise.
    """
    _, pys = _axes()
    floor = python_floor()
    assert _key(min(pys, key=_key)) == floor, (
        f'`requires-python = ">={".".join(map(str, floor))}"` but the CI '
        f"matrix's oldest Python is {min(pys, key=_key)}"
    )


def test_every_supported_python_is_tested_on_some_os() -> None:
    """The gate the `exclude` block exists under.

    Narrowing a version to fewer OSes is a cost decision and allowed. Removing
    it from every OS is not -- that is an untested promise, and one more
    `exclude:` entry is all it takes.
    """
    oses, pys = _axes()
    excl = _excludes()
    orphaned = [p for p in pys if all((o, p) in excl for o in oses)]
    assert not orphaned, (
        f"these Python versions are excluded on EVERY os, so nothing tests "
        f"them: {orphaned}. Either restore a leg or raise `requires-python`."
    )


def test_every_os_still_runs_something() -> None:
    """The same argument along the other axis."""
    oses, pys = _axes()
    excl = _excludes()
    orphaned = [o for o in oses if all((o, p) in excl for p in pys)]
    assert not orphaned, f"these OSes run no leg at all: {orphaned}"


def test_an_exclude_names_a_real_cell() -> None:
    """An `exclude` for a pair the axes cannot produce is dead config -- it
    silently does nothing, and reads as coverage having been deliberately
    dropped when it never was."""
    oses, pys = _axes()
    bogus = [
        (o, p)
        for (o, p) in sorted(_excludes())
        if o not in oses or p not in pys
    ]
    assert not bogus, f"exclude names a cell not in the matrix: {bogus}"


def _released_pys() -> "set[str]":
    """Every Python the matrix tests as a RELEASE, on any OS."""
    return {p for o in _axes()[0] for p in _released(_full(), o)}


def _classifiers() -> "set[str]":
    """The `Programming Language :: Python :: 3.N` classifiers jm ships."""
    found = set(
        re.findall(
            r'"Programming Language :: Python :: (3\.\d+)"',
            PYPROJECT.read_text(encoding="utf-8"),
        )
    )
    if not found:
        raise AssertionError(
            f"no `Programming Language :: Python :: 3.N` classifier in "
            f"{PYPROJECT} -- the gate below would compare against nothing"
        )
    return found


def _artifact_pys() -> "dict[str, list[str]]":
    """Each artifact.yml smoke job's FULL Pythons, by job.

    ci.yml calls the workflow `quick` on a PR, and `release.yml` calls it
    full before it publishes, so the full legs are what the wheel PyPI
    gets was tried on. Both come from the `legs` job (gh-2626); this holds
    each job to reading its output.
    """
    jobs = yaml.safe_load(ARTIFACT_YML.read_text(encoding="utf-8"))["jobs"]
    win = " ".join(str(jobs["smoke-windows"]["strategy"]["matrix"]).split())
    assert win == (
        "${{ fromJSON(inputs.quick && needs.legs.outputs.windows_quick"
        " || needs.legs.outputs.windows) }}"
    ), win
    legs = _artifact_legs()
    return {
        "smoke": _artifact_pythons(_artifact_matrix(False)),
        "smoke-windows": _artifact_pythons(legs["windows"]),
    }


def test_the_planner_reads_the_classifiers(
    capsys: pytest.CaptureFixture,
) -> None:
    """gh-2626: the planner's Pythons are the classifiers, read here by an
    independent parser, and `make ci-pythons` prints exactly them."""
    want = sorted(_classifiers(), key=_key)
    assert LEGS.pythons() == want
    assert LEGS.main(["pythons"]) == 0
    assert capsys.readouterr().out.split() == want


def test_a_matrix_listing_its_own_pythons_is_refused() -> None:
    """A second list of the supported Pythons is what drifts from the
    first, so the planner refuses a matrix that brings one."""
    with pytest.raises(ValueError, match="classifiers alone"):
        LEGS.resolve({"os": ["x"], "python-version": ["3.9"]}, ["3.9"])


def test_the_classifiers_are_the_released_matrix() -> None:
    """gh-2179: what PyPI says jm supports is what CI tests.

    Both directions. A classifier the matrix does not run is an untested
    promise; a released Python the matrix runs with no classifier is the
    half-done promotion the pre-release leg's expiry step asks for.
    """
    shipped, tested = _classifiers(), _released_pys()
    assert shipped == tested, (
        f"pyproject classifiers name {sorted(shipped - tested, key=_key)} "
        f"that no released matrix leg runs, and the matrix runs "
        f"{sorted(tested - shipped, key=_key)} that no classifier names"
    )


def test_the_prepublish_artifact_runs_the_released_pythons() -> None:
    """gh-2179: the wheel is smoke-tested on what the matrix promises.

    `smoke` (POSIX) runs every released Python; `smoke-windows` runs the
    bounds and the middle, so it must hold both bounds. A promotion that
    moved only ci.yml would publish a wheel never installed on the new
    Python.
    """
    lists, want = _artifact_pys(), _released_pys()
    edges = {min(want, key=_key), max(want, key=_key)}
    assert set(lists) == {"smoke", "smoke-windows"}, sorted(lists)
    assert set(lists["smoke"]) == want, (lists["smoke"], sorted(want))
    win = set(lists["smoke-windows"])
    assert edges <= win <= want, (sorted(win), sorted(edges))


class TestWhatEachRunOwes:
    """gh-2125: the legs each event's run keeps, from the real declaration."""

    @pytest.mark.parametrize("event, tested", FULL_RUNS)
    def test_a_full_run_owes_every_leg(self, event: str, tested: str) -> None:
        legs = _owed(event, tested)
        assert _pairs(legs) == _full() and len(legs) == len(_full()), (
            f"a {event} run (tested={tested!r}) must run the whole matrix; "
            f"it would skip {sorted(_full() - _pairs(legs))}"
        )

    def test_trim_names_an_os_the_matrix_runs(self) -> None:
        """A TRIM no leg has trims nothing, and every test below that loops
        over it would pass over an empty loop."""
        oses, _ = _axes()
        assert _trim(), "the `legs` step trims no OS"
        assert set(_trim()) <= set(oses), (_trim(), oses)

    def test_a_pr_runs_each_trimmed_os_at_its_edges(self) -> None:
        """The oldest and newest released Python, derived from the matrix,
        so promoting a Python or raising the floor moves them by itself."""
        pr, full = _pairs(_owed("pull_request", "")), _full()
        for os_ in _trim():
            if os_ not in _pr_os():
                assert not _released(pr, os_), (os_, sorted(pr))
                continue
            have = _released(full, os_)
            want = {min(have, key=_key), max(have, key=_key)}
            if os_ in _middle():
                want.add(sorted(have, key=_key)[len(have) // 2])
            assert _released(pr, os_) == want, (os_, sorted(pr))
        kept = {(o, p) for o, p in full if o not in _trim() and o in _pr_os()}
        assert kept <= pr, f"a PR skips {sorted(kept - pr)}"
        assert pr <= full

    def test_the_pr_legs_are_exactly_the_trimmed_set(self) -> None:
        """gh-2125 + the Linux trim: the PR's legs, written out. Adding a
        leg to the PR set (a wider TRIM edge, a MIDDLE os) fails here until
        this table is changed on purpose, with the reason in the PR. The
        Pythons are the classifiers' places, read by this file's own
        parser, so promoting one moves the table by itself (gh-2626)."""
        pys = sorted(_classifiers(), key=_key)
        floor, newest = pys[0], pys[-1]
        middle = pys[len(pys) // 2]
        assert _pairs(_owed("pull_request", "")) == {
            ("ubuntu-latest", floor),
            ("ubuntu-latest", middle),
            ("ubuntu-latest", newest),
            ("ubuntu-24.04-arm", floor),
            ("ubuntu-24.04-arm", newest),
        }
        assert len(_owed("pull_request", "")) == 5

    def test_middle_is_a_trimmed_os(self) -> None:
        """A MIDDLE os that is not trimmed would do nothing, silently."""
        assert _middle() and set(_middle()) <= set(_trim())

    def test_a_tested_push_owes_exactly_what_its_pr_trimmed(self) -> None:
        """The PR and the push that lands it partition the matrix: no leg
        twice, none never. A tested push owing less is gh-2125's trap -- the
        trimmed Pythons tested only by the nightly, which gates no release."""
        pr = _owed("pull_request", "")
        landed = _owed("push", "true")
        assert not _pairs(pr) & _pairs(landed), "a leg runs twice"
        assert _pairs(pr) | _pairs(landed) == _full(), (
            f"no release-gating run tests "
            f"{sorted(_full() - _pairs(pr) - _pairs(landed))}"
        )
        assert len(pr) + len(landed) == len(_full())

    def test_every_python_runs_on_macos_before_a_release(self) -> None:
        """The issue's own gate: each Python in the matrix runs on every
        trimmed OS in a run whose `CI passed` gates a release -- a PR plus
        the push that lands it, or an untested push alone.

        The one exception allowed is the requires-python floor, and only by
        an `exclude`: on macOS that is 3.9, whose interpreter there is
        Apple's own build (see the `legs` step). At MOST the floor, so the
        exception lapses when the floor moves, and no other narrowing of a
        trimmed OS passes.
        """
        _, pys = _axes()
        floor = ".".join(map(str, python_floor()))
        paths = {
            "a PR, then the push that lands it": _pairs(
                _owed("pull_request", "") + _owed("push", "true")
            ),
            "an untested push": _pairs(_owed("push", "false")),
        }
        for os_ in _trim():
            for path, pairs in paths.items():
                missing = set(pys) - {floor} - _released(pairs, os_)
                assert not missing, (
                    f"{os_} never runs {sorted(missing, key=_key)} before a "
                    f"release on {path}"
                )


#: A GitHub `if:` built only from these runs here as Python. Anything
#: else -- a function call, another context -- fails the match, so the
#: evaluator below cannot quietly mis-read an expression it does not know.
_IF_TOKEN = re.compile(
    r"\s+|\(|\)|&&|\|\||==|!=|'[^']*'|needs\.[\w-]+\.outputs\.[\w-]+"
)


def _runs(job: str, outputs: "dict[str, str]") -> bool:
    """Evaluate *job*'s `if:` with these `needs.*.outputs` (default '')."""
    expr = " ".join(str(_jobs()[job]["if"]).split())
    assert not _IF_TOKEN.sub("", expr), f"{job}: unknown syntax in {expr!r}"
    py = expr.replace("&&", " and ").replace("||", " or ")
    py = re.sub(
        r"needs\.([\w-]+)\.outputs\.([\w-]+)",
        lambda m: repr(outputs.get(f"{m.group(1)}.{m.group(2)}", "")),
        py,
    )
    return bool(eval(py, {"__builtins__": {}}, {}))


class TestTheWorkflowRunsWhatThePlannerSays:
    """The planner is only the answer if the workflow asks it, uses what it
    says, and runs the job on the push that owes the trimmed legs."""

    def test_the_test_job_reads_the_planners_matrix(self) -> None:
        jobs = _jobs()
        step = _legs_step()
        assert jobs["test"]["strategy"]["matrix"] == (
            "${{ fromJSON(needs.toolchain.outputs.matrix) }}"
        )
        assert jobs["toolchain"]["outputs"]["matrix"] == (
            "${{ steps.runners.outputs.matrix }}"
        )
        assert step["run"] == 'make -s ci-test-legs >> "$GITHUB_OUTPUT"'
        assert _runners_step()["env"]["LEGS"] == (
            "${{ steps.legs.outputs.matrix }}"
        )
        assert step["env"]["EVENT"] == "${{ github.event_name }}"
        assert step["env"]["TESTED"] == "${{ needs.changes.outputs.tested }}"

    @pytest.mark.parametrize(
        "outputs, runs",
        [
            ({"changes.src": "true", "changes.code": "true"}, True),
            ({"changes.src": "true", "changes.code": "false"}, False),
            ({"changes.src": "false", "changes.tested": "true"}, True),
            ({"changes.src": "false", "changes.tested": "false"}, False),
        ],
        ids=["code", "docs-only", "tested-push", "bump"],
    )
    def test_the_legs_run_when_a_run_owes_them(
        self, outputs: "dict[str, str]", runs: bool
    ) -> None:
        """The toolchain job (which plans) and the test job (which runs)
        both run on a tested push, and neither on a bump or docs-only diff."""
        planned = dict(outputs, **{"toolchain.matrix": '{"include": [1]}'})
        assert _runs("toolchain", outputs) is runs
        assert _runs("test", planned) is runs

    def test_nothing_owed_skips_rather_than_fails(self) -> None:
        """GitHub refuses an empty matrix outright, so `matrix=` must skip."""
        owes = {"changes.src": "false", "changes.tested": "true"}
        assert _runs("test", dict(owes, **{"toolchain.matrix": ""})) is False

    def test_ci_passed_counts_the_owed_legs(self) -> None:
        """Under src=false the aggregator skips the RESULTS loop, so the
        legs a tested push owes reach it by name. Executed in
        test_ci_passed_aggregator.py; this holds the wiring."""
        env = _jobs()["ci-passed"]["env"]
        owed = env.get("OWED", "")
        for job in ("toolchain", "test"):
            assert f"needs.{job}.result" in owed, (job, owed)


def _test_steps() -> "list[dict]":
    return _jobs()["test"]["steps"]


def _test_step(name: str) -> dict:
    (step,) = [x for x in _test_steps() if x.get("name") == name]
    return step


class TestEachLegHasOneBudget:
    """gh-2949: a leg's budget is its `timeout`, declared once per OS in the
    `legs` MATRIX; the job's `timeout-minutes` and the margin step read that
    one value, and an OS's shards partition the suite."""

    def test_the_job_and_the_margin_read_the_declared_budget(self) -> None:
        assert _jobs()["test"]["timeout-minutes"] == "${{ matrix.timeout }}"
        margin = _test_step("The leg is inside its budget")
        assert margin["env"]["LEG_BUDGET"] == "${{ matrix.timeout }}"
        assert margin["run"] == "make -s ci-leg-margin"
        assert margin["if"] == "always()"

    def test_the_clock_starts_at_the_first_step(self) -> None:
        first = _test_steps()[0]
        assert first["name"] == "Start the leg's clock", first
        assert "LEG_START=$(date +%s)" in first["run"], first["run"]
        assert "$GITHUB_ENV" in first["run"], first["run"]

    @pytest.mark.parametrize("event, tested", FULL_RUNS)
    def test_every_leg_carries_a_budget_github_honours(
        self, event: str, tested: str
    ) -> None:
        legs = _test_legs(event, tested)
        assert legs
        for leg in legs:
            assert isinstance(leg["timeout"], int), leg
            assert 0 < leg["timeout"] <= 360, leg

    def test_a_leg_without_a_budget_is_refused(self) -> None:
        for leg in ({"os": "x"}, {"os": "x", "timeout": "45"},
                    {"os": "x", "timeout": 0}):  # fmt: skip
            with pytest.raises(ValueError, match="has no budget"):
                LEGS.budgeted([leg])

    def test_a_leg_an_include_appends_gets_its_os_budget(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """The pre-release `next` leg is appended by its own include, which
        GitHub's merge rule leaves without the OS's budget entry; the
        planner gives it the budget rather than refusing the run."""
        decl = json.loads(str(_legs_step()["env"]["MATRIX"]))
        decl["include"].append(
            {"os": "ubuntu-latest", "python-version": "next",
             "prerelease": True}
        )  # fmt: skip
        env = dict(_legs_step()["env"], MATRIX=json.dumps(decl))
        for name, value in dict(env, EVENT="schedule", TESTED="").items():
            monkeypatch.setenv(name, str(value))
        assert LEGS.main([]) == 0
        line = capsys.readouterr().out.splitlines()[0]
        legs = json.loads(line[len("matrix=") :])["include"]
        pre = [x for x in legs if x.get("prerelease")]
        budget = [
            i for i in decl["include"]
            if i["os"] == "ubuntu-latest" and "timeout" in i
        ][0]  # fmt: skip
        assert len(pre) == budget["shards"], pre
        assert all(x["timeout"] == budget["timeout"] for x in pre), pre

    @pytest.mark.parametrize("n", [0, -1, True, "2"])
    def test_a_shard_count_below_one_is_refused(self, n) -> None:
        with pytest.raises(ValueError, match="a whole number from 1 up"):
            LEGS.sharded([{"os": "x", "shards": n}])

    def test_the_shards_of_a_leg_partition_it(self) -> None:
        """Each owed leg is one job, or N jobs holding shards 1..N of N."""
        by_pair: "dict[tuple[str, str], list]" = {}
        for leg in _test_legs("workflow_dispatch", ""):
            pair = (leg["os"], str(leg["python-version"]))
            by_pair.setdefault(pair, []).append(leg.get("shard"))
        assert set(by_pair) == _full()
        sharded = 0
        for pair, shards in by_pair.items():
            if shards == [None]:
                continue
            n = len(shards)
            assert sorted(shards) == [f"{k}/{n}" for k in range(1, n + 1)], (
                pair,
                shards,
            )
            sharded += 1
        assert sharded, "no leg is sharded: the split this file holds is gone"

    def test_a_legs_own_shards_override_its_os(self) -> None:
        """The verb_gate_full leg declares its own `shards`, after its OS's
        entry: a later include overrides an earlier one, so the order is
        what makes the leg's count win."""
        decl = _declared()["include"]
        (own,) = [i for i in decl if i.get("verb_gate_full")]
        assert "shards" in own, own
        legs = [
            x for x in _test_legs("workflow_dispatch", "")
            if x.get("verb_gate_full")
        ]  # fmt: skip
        assert len(legs) == own["shards"], legs
        os_entry = [
            i for i in decl if i["os"] == own["os"] and "timeout" in i
        ][0]  # fmt: skip
        assert own["shards"] != os_entry.get("shards", 1)

    def test_the_suite_step_runs_its_shard(self) -> None:
        suite = [x for x in _test_steps() if x.get("id") == "suite"][0]
        assert suite["run"] == "make test"
        assert suite["env"]["TEST_SHARD"] == "${{ matrix.shard || '' }}"

    @pytest.mark.parametrize(
        "shard, selects, goldens",
        [("", None, True), ("1/2", "1/2", True), ("2/2", "2/2", False)],
        ids=["whole", "first", "second"],
    )
    def test_make_test_runs_the_shard_and_the_goldens_once(
        self, shard: str, selects: "str | None", goldens: bool
    ) -> None:
        """Shard K/N reaches the suite; the goldens run in exactly one leg
        of a sharded pair, and in every unsharded one."""
        import subprocess

        cmd = subprocess.run(
            ["make", "-n", "test", f"TEST_SHARD={shard}"],
            cwd=CI_YML.parents[2],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        got = re.findall(r"--jm-shard=(\S+)", cmd)
        assert got == ([selects] if selects else []), got
        assert ('-k "stale_project"' in cmd) is goldens, cmd[-2000:]


class TestTheParsersAreArmed:
    """A scan that finds nothing must be proven able to find something."""

    def test_the_axes_are_actually_read(self) -> None:
        oses, pys = _axes()
        assert "ubuntu-latest" in oses
        assert pys == sorted(_classifiers(), key=_key) and len(pys) > 1

    def test_the_exclude_parser_sees_the_live_one(self) -> None:
        """Pinned to the real entry: if the exclude is removed this fails, and
        the coverage tests above would otherwise go quietly vacuous the moment
        the block's shape changed."""
        assert ("macos-latest", "3.9") in _excludes()

    def test_a_moved_declaration_raises_rather_than_passing(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """The vacuity guard itself. Point the parser at a file with no matrix
        and it must raise, not return empty and let every test above pass."""
        empty = tmp_path / "ci.yml"
        empty.write_text("name: CI\njobs: {}\n", encoding="utf-8")
        monkeypatch.setattr("test_own_ci_matrix.CI_YML", empty)
        with pytest.raises(AssertionError, match="declaration moved"):
            _axes()

    def test_the_planners_examples_run(self) -> None:
        result = doctest.testmod(LEGS)
        assert result.attempted and not result.failed, result

    @pytest.mark.parametrize("event", ["pull_request", "push", "schedule"])
    def test_the_planner_prints_what_it_keeps(
        self,
        event: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """`main` -- what `make ci-test-legs` runs -- hands GitHub exactly
        the legs `owed` keeps, and an empty value when there are none."""
        env = _legs_step()["env"]
        tested = "true" if event == "push" else ""
        for name, value in dict(env, EVENT=event, TESTED=tested).items():
            monkeypatch.setenv(name, str(value))
        assert LEGS.main([]) == 0
        line = capsys.readouterr().out.splitlines()[0]
        assert line.startswith("matrix=")
        got = json.loads(line[len("matrix=") :])["include"]
        assert got == _test_legs(event, tested) and got

        # Nothing trimmed and every OS on a PR: a tested push owes nothing.
        monkeypatch.setenv("TRIM", "")
        monkeypatch.setenv("PR_OS", " ".join(_axes()[0]))
        monkeypatch.setenv("EVENT", "push")
        monkeypatch.setenv("TESTED", "true")
        LEGS.main([])
        assert capsys.readouterr().out.splitlines()[0] == "matrix="


# ---------------------------------------------------------------------------
# just-buildit.github.io#203: which runner each macOS leg gets.


def _step(job: dict, sid: str, where: str) -> dict:
    steps = [s for s in job.get("steps") or [] if s.get("id") == sid]
    assert len(steps) == 1, f"{where} has no single `{sid}` step"
    return steps[0]


def _runners_step() -> dict:
    """The toolchain job's `runners` step: `make ci-runner`."""
    return _step(_jobs()["toolchain"], "runners", "ci.yml's toolchain job")


def _artifact_plan(sid: str) -> dict:
    jobs = yaml.safe_load(ARTIFACT_YML.read_text(encoding="utf-8"))["jobs"]
    return _step(jobs["plan"], sid, "artifact.yml's plan job")


def _artifact_legs() -> "dict[str, dict]":
    """What artifact.yml's `legs` job prints, by output name: each
    LEGS_<NAME> of its step, through the planner, in include form."""
    jobs = yaml.safe_load(ARTIFACT_YML.read_text(encoding="utf-8"))["jobs"]
    step = _step(jobs["legs"], "legs", "artifact.yml's legs job")
    assert step["run"] == 'make -s ci-test-legs >> "$GITHUB_OUTPUT"'
    out = {
        k[len("LEGS_") :].lower(): {
            "include": LEGS.expand(LEGS.resolve(json.loads(v), LEGS.pythons()))
        }
        for k, v in (step.get("env") or {}).items()
        if k.startswith("LEGS_")
    }
    assert {"smoke", "quick", "windows", "windows_quick"} <= set(out), out
    for name in out:
        assert jobs["legs"]["outputs"][name] == (
            "${{ steps.legs.outputs.%s }}" % name
        )
    return out


def _artifact_matrix(quick: bool) -> dict:
    """artifact.yml's smoke legs, in include form, for one value of the
    `quick` input: the `runners` step's LEGS, `quick && .. || ..`, each
    side one of the `legs` job's outputs."""
    expr = " ".join(str(_artifact_plan("runners")["env"]["LEGS"]).split())
    assert expr == (
        "${{ inputs.quick && needs.legs.outputs.quick"
        " || needs.legs.outputs.smoke }}"
    ), expr
    return _artifact_legs()["quick" if quick else "smoke"]


def _artifact_pythons(matrix: dict) -> "list[str]":
    """The Pythons an include-form smoke matrix runs, first-seen order."""
    out: "list[str]" = []
    for leg in matrix["include"]:
        if leg["python-version"] not in out:
            out.append(leg["python-version"])
    return out


def _plan(
    step: dict,
    event: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
    fetch=None,
    runners: "dict | None" = None,
    **env: str,
) -> "dict[str, list[dict]]":
    """What a `legs` step and its `runners` step hand GitHub: `make
    ci-test-legs`, then, with EXAMPLES when the runners step declares it,
    `make ci-runner` -- both in-process."""
    for name, value in (step.get("env") or {}).items():
        if not str(value).startswith("${{"):
            monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("EVENT", event)
    monkeypatch.setenv("TESTED", "")
    assert LEGS.main([]) == 0
    lines = capsys.readouterr().out.splitlines()
    # What the runners step hands `make ci-runner`: the outputs its env
    # reads from the `legs` step (`LEGS`, and `EXAMPLES` when it has it).
    reads = {str(v): k for k, v in ((runners or {}).get("env") or {}).items()}
    names = {"matrix"} | {
        n for n in ("examples",) if "${{ steps.legs.outputs.%s }}" % n in reads
    }
    out, _ = PICK.pick(
        [x for x in lines if x.split("=", 1)[0] in names],
        ("runs_on", "os"),
        {
            "GITHUB_EVENT_NAME": event,
            "GITHUB_REPOSITORY": "just-buildit/just-makeit",
            **env,
        },
        fetch,
    )
    plan = {}
    for line in out:
        name, _, value = line.partition("=")
        plan[name] = json.loads(value)["include"]
    return plan


MAC = ["self-hosted", "macOS", "ARM64"]


def _one_idle_mac(path: str) -> dict:
    """The org runner API with one idle self-hosted Mac, for `pick`."""
    if "/actions/runs" in path:
        return {"workflow_runs": []}
    if "/runner-groups?" in path:
        return {
            "runner_groups": [
                {
                    "id": 1,
                    "visibility": "all",
                    "allows_public_repositories": True,
                }
            ]
        }
    return {
        "runners": [
            {
                "status": "online",
                "busy": False,
                "runner_group_id": 1,
                "labels": [{"name": x} for x in MAC],
            }
        ]
    }


class TestEachMacosLegsRunner:
    """Every macOS leg that can use the org's own Mac asks `make ci-runner`
    for its runner; the rest are named, with their reason."""

    #: Jobs that stay on a stock hosted runner on purpose: they test
    #: installing onto one, which a prepared VM would not.
    STOCK = {"install-deps-smoke", "consumer-smoke"}

    def _macos_jobs(self) -> "dict[tuple[str, str], dict]":
        out = {}
        for path in (CI_YML, ARTIFACT_YML):
            text = yaml.safe_load(path.read_text(encoding="utf-8"))
            for name, job in text["jobs"].items():
                # gh-2832: a planned job's legs are the `legs` step's.
                planned = re.search(
                    r"needs\.toolchain\.outputs\.(\w+)",
                    str((job.get("strategy") or {}).get("matrix", "")),
                )
                legs = (
                    json.dumps(_ci_legs(planned.group(1)))
                    if planned
                    and path == CI_YML
                    and planned.group(1) not in ("matrix", "examples")
                    else ""
                )
                if (
                    "macos" in json.dumps(job.get("strategy") or {})
                    or ("macos" in str(job.get("runs-on")))
                    or "macos" in legs
                    or name in ("test", "examples", "smoke")
                ):
                    out[(path.name, name)] = job
        return out

    def test_the_jobs_read_runs_on_from_ci_runner(self) -> None:
        jobs = self._macos_jobs()
        routed = {k for k, j in jobs.items() if k[1] not in self.STOCK}
        assert routed == {
            ("ci.yml", "test"),
            ("ci.yml", "examples"),
            ("artifact.yml", "smoke"),
        }, sorted(routed)
        for key in routed:
            assert jobs[key]["runs-on"] == "${{ matrix.runs_on }}", key
        assert {k[1] for k in jobs} >= self.STOCK

    def test_the_stock_jobs_stay_hosted(self) -> None:
        """gh-2832 planned them, and self-hosted-check accepts a planned
        `runs-on` only from `make ci-runner`; their step passes no opt-in,
        so ci-runner gives every leg its own `os`."""
        jobs = _jobs()
        step = _step(jobs["toolchain"], "stock", "the toolchain job")
        assert "make -s ci-runner" in step["run"], step["run"]
        assert not any("SELF_HOSTED" in k for k in step.get("env") or {})
        for name in self.STOCK:
            out = name.replace("-", "_")
            assert jobs[name]["runs-on"] == "${{ matrix.runs_on }}", name
            assert jobs["toolchain"]["outputs"][out] == (
                "${{ steps.stock.outputs.%s }}" % out
            ), name
            assert step["env"][out.upper()] == (
                "${{ steps.legs.outputs.%s }}" % out
            ), name

    def test_the_steps_pass_the_opt_in_and_the_token(self) -> None:
        for step, own in (
            (_runners_step(), CI_YML),
            (_artifact_plan("runners"), ARTIFACT_YML),
        ):
            # A runner group restricted to selected workflows is matched
            # against the file whose jobs the plan feeds: its own.
            want = f"CI_RUNNER_WORKFLOW=.github/workflows/{own.name}"
            assert want in step["run"], step["run"]
            env = step["env"]
            assert env["JB_SELF_HOSTED_MACOS"] == (
                "${{ vars.JB_SELF_HOSTED_MACOS }}"
            )
            assert env["JB_RUNNER_READ_TOKEN"] == (
                "${{ secrets.JB_RUNNER_READ_TOKEN }}"
            )
            assert env["GITHUB_TOKEN"] == "${{ github.token }}"
            assert "make -s ci-runner" in step["run"]
        # One call shares the Macs out over both jobs, the test legs first.
        run = _runners_step()["run"]
        assert run.index('"$LEGS"') < run.index('"$EXAMPLES"'), run

    def test_the_token_reaches_ci_runner_alone(self) -> None:
        """The planner steps never see a token; each planning job reads
        only what it needs."""
        art = yaml.safe_load(ARTIFACT_YML.read_text(encoding="utf-8"))
        step = _legs_step()
        env = " ".join(str(v) for v in (step.get("env") or {}).values())
        assert "secrets." not in env and "github.token" not in env
        assert "ci-runner" not in step["run"]
        # artifact.yml is reached by workflow_call and workflow_run, where
        # canonical's self-hosted-check allows only a plain checkout before
        # `make ci-runner`: so no planner step there at all.
        plan = art["jobs"]["plan"]["steps"]
        assert [x.get("uses", x.get("id")) for x in plan] == [
            plan[0]["uses"],
            "runners",
        ] and plan[0]["uses"].startswith("actions/checkout@")
        for job in (_jobs()["toolchain"], art["jobs"]["plan"]):
            assert job["permissions"] == {
                "contents": "read",
                "actions": "read",
            }

    def test_release_hands_artifact_the_token(self) -> None:
        rel = yaml.safe_load(
            (ROOT / ".github" / "workflows" / "release.yml").read_text(
                encoding="utf-8"
            )
        )
        assert rel["jobs"]["artifact-smoke"]["secrets"] == {
            "JB_RUNNER_READ_TOKEN": "${{ secrets.JB_RUNNER_READ_TOKEN }}"
        }

    @pytest.mark.parametrize("event", ["pull_request", "push", "schedule"])
    def test_without_a_token_every_leg_stays_hosted(
        self,
        event: str,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture,
    ) -> None:
        """The default until the owner opts in, and any repo or fork PR
        without the secret: each leg's runner is its own `os`."""
        plan = _plan(
            _legs_step(),
            event,
            monkeypatch,
            capsys,
            runners=_runners_step(),
            JB_SELF_HOSTED_MACOS="true",
        )
        assert set(plan) == {"matrix", "examples"}
        legs = plan["matrix"] + plan["examples"]
        assert legs and all(x["runs_on"] == x["os"] for x in legs)
        assert plan["matrix"] == [
            dict(x, runs_on=x["os"]) for x in _test_legs(event, "")
        ]

    def test_an_idle_mac_goes_to_a_test_leg_first(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """One idle Mac, nothing queued anywhere, a push's plan: the Mac's
        legs are where the vendored picker's finish-time rule puts them
        (just-buildit.github.io#265), not just the first one.

        The plan's own legs fill the hosted queue as they are placed, in
        hosted legs (a Mac leg costs ``leg_time`` 0.5; 5 hosted slots):

        * test leg 1: Mac 0.5, hosted 1 -- the Mac;
        * 2 to 6: Mac 1.0, hosted ``ceil((h + 1) / 5)`` = 1 for h = 0..4
          -- a tie, so hosted;
        * 7 and 8: Mac 1.0 then 1.5, hosted 2 -- the Mac;
        * 9 to 13: Mac 2.0, hosted 2 for h = 5..9 -- a tie, so hosted;
        * 14 and 15: Mac 2.0 then 2.5, hosted 3 -- the Mac;
        * 16 to 18, then the examples leg: Mac 3.0, hosted 3 for
          h = 10..13 -- a tie, so hosted. ``max_backlog`` (3.2) is never
          what decides.

        Idle-only, as the picker was before #265, gave it the first leg
        alone.
        """
        plan = _plan(
            _legs_step(),
            "push",
            monkeypatch,
            capsys,
            _one_idle_mac,
            runners=_runners_step(),
            JB_SELF_HOSTED_MACOS="true",
            JB_RUNNER_READ_TOKEN="t",
            GITHUB_TOKEN="g",
        )
        macs = [
            (job, x["runs_on"] == MAC)
            for job in ("matrix", "examples")
            for x in plan[job]
            if x["os"] == "macos-latest"
        ]
        # The derivation above is for this plan's shape: six macOS Pythons
        # in three shards each (gh-2949), then one macOS examples leg. A
        # matrix change re-derives it.
        assert [job for job, _ in macs] == ["matrix"] * 18 + ["examples"]
        on_mac = [n for n, (_, mac) in enumerate(macs, start=1) if mac]
        assert on_mac == [1, 7, 8, 14, 15]

    @pytest.mark.parametrize("quick", [True, False])
    def test_the_smoke_plan_is_the_matrix_it_replaced(
        self, quick: bool
    ) -> None:
        """Same legs as the static matrix it replaced: quick is one Linux
        leg, at the middle Python; full is every os on every Python (a
        complete grid, so a promotion cannot reach one os only), the Linux
        floor leg on ubuntu-24.04 (setup-python has no 3.9 for Ubuntu
        26.04). The Pythons are the classifiers, read by this file."""
        pys = sorted(_classifiers(), key=_key)
        m = _artifact_matrix(quick)
        out, _ = PICK.pick(
            ["matrix=" + json.dumps(m)],
            ("runs_on", "os"),
            {"GITHUB_EVENT_NAME": "push", "GITHUB_REPOSITORY": "o/r"},
        )
        legs = json.loads(out[0].partition("=")[2])["include"]
        got = [(x["os"], x["python-version"], x["runs_on"]) for x in legs]
        if quick:
            middle = pys[len(pys) // 2]
            assert got == [("ubuntu-latest", middle, "ubuntu-latest")]
            return
        oses = sorted({x["os"] for x in legs})
        assert oses == ["macos-latest", "ubuntu-latest"]
        want = {
            (
                os_,
                py,
                "ubuntu-24.04"
                if (os_, py) == ("ubuntu-latest", pys[0])
                else os_,
            )
            for os_ in oses
            for py in pys
        }
        assert set(got) == want and len(got) == len(want)


# ---------------------------------------------------------------------------
# gh-2626: the Pythons are the classifiers alone, and the example builds
# compile against the newest of them.

#: A Python version as CI spells one: `3.N`, with an optional patch
#: (`3.12.4`), free-threaded `t`, and pre-release suffix (`3.15.0-alpha.1`,
#: `3.15rc2`).
_PY_VERSION = r"3\.\d{1,2}(?:\.\d+)?t?(?:-?(?:alpha|beta|rc|dev|a|b)[\w.]*)?"

#: Any version standing alone, so `v10.3.3`, `ubuntu-24.04` and `@v7.0.1`
#: are not read as one: the reading of a value whose KEY names Python
#: (`python-version: 3.12.4`).
_PY_LITERAL = re.compile(rf"(?<![\w.])({_PY_VERSION})(?![\w.])")

#: A bare `3.N`, no patch or suffix, anywhere: a value whose key does not
#: name Python still names one this way (a matrix cell, a condition), while
#: `3.16.3` there is another tool's version (consumer-smoke's cmake).
_PY_BARE = re.compile(r"(?<![\w.])3\.\d{1,2}(?![\w.])")

#: Any version right after a word that names Python -- `python3.12`,
#: `uv python install 3.12`, `--python 3.12`, `PYTHON_VERSION=3.12`,
#: `FROM python:3.12-slim`, `matrix.python-version == '3.12.4'`,
#: `"python-version": "3.15.0-alpha.1"`. The only reading of shell (a
#: `run:` script, a Dockerfile line), which spells versions of other things
#: too (`cmake_minimum_required(VERSION 3.16)`).
_PY_IN_SHELL = re.compile(
    r"(?i)(?:\bpy[\w-]*|--python)(?:\s+(?:install|pin|find))?"
    r"[\s'\"]*(?:==|[:=@])?[\s'\"]*"
    rf"({_PY_VERSION})(?![\w.])"
)


def _value_pythons(key: object, text: str) -> "list[str]":
    """The Pythons a YAML value spells: every version when its *key* names
    Python, else a bare `3.N` or a version right after a Python word."""
    if isinstance(key, str) and "python" in key.lower():
        return _PY_LITERAL.findall(text)
    spans = {}
    for rx in (_PY_IN_SHELL, _PY_BARE):
        for m in rx.finditer(text):
            g = m.lastindex or 0
            spans[m.span(g)] = m.group(g)
    return [v for _, v in sorted(spans.items())]


#: The CI files that can name a Python: every workflow or action under
#: `.github` (`.yml` and `.yaml`), and every Dockerfile under `docker/`.
_CI_YAML = [
    p
    for p in sorted((ROOT / ".github").rglob("*"))
    if p.suffix in (".yml", ".yaml")
]
_DOCKERFILES = sorted((ROOT / "docker").glob("*Dockerfile*"))


def _python_literals(
    node: object, path: "tuple" = ()
) -> "list[tuple[tuple, str]]":
    """Every Python *node* (a parsed YAML document, or any part of one)
    spells as a number, with the key path it sits at.

    A `run:` value is shell and is read with `_PY_IN_SHELL`; every other
    value with :func:`_value_pythons`. An unquoted `3.12` parses as a float, so a
    number counts too. Comments are gone once the YAML is loaded.
    """
    if isinstance(node, dict):
        out = []
        for k, v in node.items():
            if k == "run" and isinstance(v, str):
                out += [(path + (k,), p) for p in _PY_IN_SHELL.findall(v)]
            else:
                out += _python_literals(v, path + (k,))
        return out
    if isinstance(node, list):
        return [
            hit
            for i, v in enumerate(node)
            for hit in _python_literals(v, path + (i,))
        ]
    if isinstance(node, (str, float)):
        key = path[-1] if path else None
        return [(path, p) for p in _value_pythons(key, str(node))]
    return []


def _named_pythons(node: object) -> "set[str]":
    """The distinct Pythons :func:`_python_literals` finds in *node*."""
    return {p for _, p in _python_literals(node)}


def _dockerfile_pythons(path: Path) -> "list[tuple[str, str]]":
    """Each (instruction, Python) a Dockerfile spells, comments aside."""
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("#") or not line.strip():
            continue
        word = line.split()[0]
        out += [(word, p) for p in _PY_IN_SHELL.findall(line)]
    return out


def _workflow_jobs() -> "dict[tuple[str, str], dict]":
    """Every job of every workflow, by (file, job)."""
    out = {}
    for path in sorted(WORKFLOWS.glob("*.y*ml")):
        doc = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        for name, job in (doc.get("jobs") or {}).items():
            out[(path.name, name)] = job
    if not out:
        raise AssertionError(f"no workflow job under {WORKFLOWS}")
    return out


#: The setup actions whose `python-version` input may name one Python.
_SETUP = ("astral-sh/setup-uv@", "actions/setup-python@")

#: Every Python CI may spell as a number, and why. Anywhere else a Python
#: is the classifiers' (`make ci-test-legs`, by place: `oldest`, `middle`,
#: `newest`, `next`), or a leg is singled out by a key the plan gives it
#: (`verb_gate_full`, `shrink`). Three kinds, nothing else:
#:
#: * PIN -- a setup action's `python-version` in a job that runs a TOOL,
#:   not jm's support: one interpreter to run it on, which moving to a new
#:   Python changes nothing about. Keyed (file, job, version).
#: * the `exclude` cell below, which is about ONE interpreter build.
#: * `_IMAGES`: a container image's base, which is one interpreter too.
_PINS = {
    ("ci.yml", "install-deps-smoke", "3.12"): "jm-install-deps on one "
    "interpreter; the matrix covers the Pythons",
    ("ci.yml", "coverage-shard", "3.14"): "coverage's numbers are taken on "
    "one interpreter, so shards and the gate agree",
    ("ci.yml", "coverage", "3.14"): "the coverage gate, the shards' Python",
    ("ci.yml", "lint", "3.12"): ">=3.10 for mdformat; lint runs once",
    ("ci.yml", "bench", "3.12"): "one interpreter, so timings compare",
    ("ci.yml", "consumer-smoke", "3.12"): "the generated projects' floor "
    "it installs against",
    ("ci.yml", "try-it-windows", "3.12"): "the page's three lines; "
    "examples-windows covers the Pythons",
    ("ci.yml", "wheel", "3.11"): "builds the pure wheel, as release.yml's "
    "`build` does",
    ("ci.yml", "docs", "3.12"): "the docs toolchain, run once",
    ("docs.yml", "build", "3.12"): "the docs toolchain, run once",
    ("release.yml", "build", "3.11"): "builds the pure wheel PyPI gets",
    ("release.yml", "smoke", "3.12"): "the release's install smoke, one "
    "interpreter; artifact.yml runs every declared Python",
}

#: The one Python spelled in a matrix: macOS 3.9 is Apple's own
#: /usr/bin/python3 (3.9.6), unoptimised and 2.2x its siblings, so the leg
#: is excluded (see the toolchain `legs` step). It is a fact about that
#: build, not about the floor, so it is not `oldest`;
#: `test_an_exclude_names_a_real_cell` retires it once 3.9 is dropped.
_EXCLUDE = ("ci.yml", "toolchain", "3.9")

#: Container images built on a Python base, keyed (file, instruction,
#: version).
_IMAGES = {
    ("Dockerfile.examples-linux", "FROM", "3.12"): "the Codespaces example "
    "sandbox (docker.yml) is one interpreter a person types into, not a "
    "support claim; the Linux test and examples legs cover the Pythons",
}


def _stray_pythons() -> "tuple[list[str], set]":
    """Each Python literal in CI outside the exceptions, and the
    exceptions used: every key of every workflow and action document --
    `on:` inputs, top-level `env:`, every job -- `run:` text included,
    and every Dockerfile."""
    stray, used = [], set()
    if not _CI_YAML or not _DOCKERFILES:
        raise AssertionError("no CI file found to scan")
    for doc_path in _CI_YAML:
        f = doc_path.name
        doc = yaml.safe_load(doc_path.read_text(encoding="utf-8")) or {}
        for path, py in _python_literals(doc):
            job = path[1] if path[:1] == ("jobs",) and len(path) > 1 else ""
            body = (doc.get("jobs") or {}).get(job) or {}
            rest = path[2:]
            step = (
                body["steps"][rest[1]]
                if rest[:1] == ("steps",) and len(rest) > 1
                else {}
            )
            pin = (
                rest[2:] == ("with", "python-version")
                and str(step.get("uses", "")).startswith(_SETUP)
                and (f, job, py) in _PINS
            )
            cell = (
                (f, job, py) == _EXCLUDE
                and rest[2:] == ("env", "MATRIX")
                and {"os": "macos-latest", "python-version": py}
                in json.loads(step["env"]["MATRIX"]).get("exclude", [])
            )
            if pin or cell:
                used.add((f, job, py))
            else:
                where = ".".join(str(p) for p in path)
                stray.append(f"{f}:{where} = {py}")
    for doc_path in _DOCKERFILES:
        for word, py in _dockerfile_pythons(doc_path):
            key = (doc_path.name, word, py)
            if key in _IMAGES:
                used.add(key)
            else:
                stray.append(f"{doc_path.name}:{word} = {py}")
    return stray, used


def test_no_ci_file_spells_a_python_but_its_exceptions() -> None:
    """The rule (gh-2626): the supported Pythons are the pyproject
    classifiers, and CI spells a Python as a number ONLY where `_PINS`,
    `_EXCLUDE` or `_IMAGES` says why. A list of them drifts from the
    classifiers; so does a single one in a leg's condition -- the verb
    gate's `matrix.python-version == '3.12'` stopped matching the leg a
    PR runs the moment a promotion moved the middle. Registration-free
    over every workflow and action document and every Dockerfile; the
    exceptions are listed, and one nothing uses any more fails too."""
    stray, used = _stray_pythons()
    assert not stray, (
        "these name a Python by number; name it by its place (`oldest`, "
        "`middle`, `newest`, `next`) or mark the leg with a key the plan "
        f"gives it: {stray}"
    )
    unused = (set(_PINS) | {_EXCLUDE} | set(_IMAGES)) - used
    assert not unused, f"exceptions nothing uses; delete them: {unused}"


def test_the_python_scan_is_armed(tmp_path: Path) -> None:
    """It sees a pin, a list in each shape a workflow could write one, a
    lone Python in a condition, a patch or pre-release, one in shell next
    to a word naming Python, one outside `jobs`, and one in a Dockerfile
    -- and no other version in shell or an action's own."""
    assert any(_named_pythons(j) for j in _workflow_jobs().values())
    for shape in (
        {"strategy": {"matrix": {"python-version": ["3.9", "3.15"]}}},
        {
            "env": {
                "M": '{"include": [{"python-version": "3.9"}, '
                '{"python-version": "3.15"}]}'
            }
        },
        {
            "strategy": {
                "matrix": {
                    "include": [
                        {"python-version": 3.12},
                        {"python-version": "3.15"},
                    ]
                }
            }
        },
    ):
        assert len(_named_pythons(shape)) == 2, shape
    cond = {
        "steps": [{"env": {"X": "${{ matrix.python-version == '3.12' }}"}}]
    }
    assert _python_literals(cond) == [(("steps", 0, "env", "X"), "3.12")]
    for value in ("3.12.4", "3.15.0-alpha.1", "3.15rc2", "3.14t"):
        assert _named_pythons({"with": {"python-version": value}}) == {value}
    shell = (
        "uv sync --python 3.12; uv python install 3.13.1; python3.14 -V; "
        "PYTHON_VERSION=3.11 x; cmake_minimum_required(VERSION 3.16)"
    )
    assert _named_pythons({"run": shell}) == {"3.12", "3.13.1", "3.14", "3.11"}
    top = {
        True: {"workflow_dispatch": {"inputs": {"py": {"default": "3.12"}}}}
    }
    assert _named_pythons(top) == {"3.12"}
    assert _named_pythons({"env": {"PY": "3.12"}}) == {"3.12"}
    assert not _named_pythons(
        {"uses": "a/b@v10.3.3", "runs-on": "ubuntu-24.04", "cmake": "3.16.3"}
    )
    assert _named_pythons(
        {"env": {"M": '{"python-version": "3.15.0-alpha.1"}'}}
    ) == {"3.15.0-alpha.1"}
    assert _named_pythons({"if": "matrix.python-version == '3.12.4'"}) == {
        "3.12.4"
    }
    df = tmp_path / "Dockerfile"
    df.write_text(
        "# FROM python:3.11\nFROM python:3.12-slim-trixie\n"
        "RUN cmake --version 3.16\n",
        encoding="utf-8",
    )
    assert _dockerfile_pythons(df) == [("FROM", "3.12")]


def _ci_legs(name: str) -> "list[dict]":
    """The `legs` step's LEGS_<NAME>, as the planner resolves it."""
    env = _legs_step().get("env") or {}
    key = f"LEGS_{name.upper()}"
    assert key in env, f"the `legs` step plans no {key}"
    return LEGS.expand(LEGS.resolve(json.loads(env[key]), LEGS.pythons()))


class TestTheExamplesBuildOnTheNewestPython:
    """gh-2626: the jobs that build the bundled examples -- generated
    projects whose C extensions compile against Python's C API -- ran 3.12
    alone, so no generated extension was ever compiled against the newest
    Python jm declares. Each now runs it too, derived from the classifiers,
    so a promotion reaches the examples with no edit to the workflow."""

    #: Each examples job, and the toolchain output it reads its legs from.
    JOBS = {"examples": "examples", "examples-windows": "examples_windows"}

    def test_linux_and_windows_build_at_the_newest(self) -> None:
        newest = max(_classifiers(), key=_key)
        assert ("ubuntu-latest", newest) in _pairs(_ci_legs("examples"))
        assert ("windows-latest", newest) in _pairs(
            _ci_legs("examples_windows")
        )

    def test_every_os_keeps_its_middle_leg(self) -> None:
        """The legs the examples ran before gh-2626, at the middle
        Python (3.12 then), are all still there."""
        pys = sorted(_classifiers(), key=_key)
        middle = pys[len(pys) // 2]
        posix = {"ubuntu-latest", "macos-latest", "ubuntu-24.04-arm"}
        for name, oses in (
            ("examples", posix),
            ("examples_windows", {"windows-latest"}),
        ):
            assert {(o, middle) for o in oses} <= _pairs(_ci_legs(name))

    def test_every_leg_is_a_declared_python(self) -> None:
        for name in self.JOBS.values():
            pys = {p for _, p in _pairs(_ci_legs(name))}
            assert pys <= _classifiers(), (name, sorted(pys, key=_key))

    def test_gate_a_shrinks_on_one_leg(self) -> None:
        """Gate A's ratchet may only shrink where it was recorded: one
        ubuntu-latest leg, not every Python on it."""
        marked = [x for x in _ci_legs("examples") if x.get("shrink")]
        assert len(marked) == 1 and marked[0]["os"] == "ubuntu-latest"
        steps = [
            s
            for s in _jobs()["examples"]["steps"]
            if "CI_FULL" in (s.get("env") or {})
        ]
        assert len(steps) == 1
        # gh-2174: the step sets the switch; the Makefile exports the variable.
        assert (
            steps[0]["env"]["CI_FULL"] == "${{ matrix.shrink && '1' || '' }}"
        )

    def test_the_planner_prints_them(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
    ) -> None:
        """What `make ci-test-legs` prints is what the tests above read."""
        for name, value in (_legs_step().get("env") or {}).items():
            monkeypatch.setenv(name, str(value))
        # A full run: a plain PR keeps only the PR_OS legs (gh-2832).
        monkeypatch.setenv("EVENT", "schedule")
        assert LEGS.main([]) == 0
        lines = dict(
            x.split("=", 1) for x in capsys.readouterr().out.splitlines()
        )
        for out in self.JOBS.values():
            assert json.loads(lines[out])["include"] == _ci_legs(out)

    def test_each_job_runs_its_planned_legs(self) -> None:
        jobs = _jobs()
        tool = jobs["toolchain"]["outputs"]
        assert tool["examples"] == "${{ steps.runners.outputs.examples }}"
        assert _runners_step()["env"]["EXAMPLES"] == (
            "${{ steps.legs.outputs.examples }}"
        )
        assert tool["examples_windows"] == (
            "${{ steps.legs.outputs.examples_windows }}"
        )
        for job, out in self.JOBS.items():
            body = jobs[job]
            assert "toolchain" in body["needs"], job
            assert body["strategy"]["matrix"] == (
                "${{ fromJSON(needs.toolchain.outputs.%s) }}" % out
            ), job
            pins = [
                s["with"]["python-version"]
                for s in body["steps"]
                if str(s.get("uses", "")).startswith("astral-sh/setup-uv@")
            ]
            assert pins == ["${{ matrix.python-version }}"], (job, pins)
            assert job in jobs["ci-passed"]["needs"], job


def _lock() -> dict:
    from just_makeit import _config as C

    with open(ROOT / "uv.lock", "rb") as fh:
        return C.tomllib.load(fh)


#: The macOS the `macos-latest` legs run: a wheel built for a newer one
#: (`macosx_27_0_arm64`) does not load there. From the runner's own log
#: ("Image: macos-26-arm64", OS 26.7.2, run 43112631880, 2026-11-11); a
#: test cannot read the runner, so it is this one named value. Raise it
#: when the image moves.
_MACOS_RUNNER = (26, 0)


class _Platform(NamedTuple):
    """A platform CI installs jm's dev environment on: the wheel platform
    tags that install there, and the marker values it evaluates with."""

    #: A wheel platform tag (one of a `.`-joined set) that installs here.
    tag: "re.Pattern[str]"
    #: The PEP 508 marker variables that differ by platform.
    env: "dict[str, str]"


#: Every platform a CI leg syncs the dev environment on: the `test` legs
#: (ubuntu-latest, ubuntu-24.04-arm, macos-latest) and the newest-Python
#: example legs (ubuntu-latest, windows-latest). macOS is here because
#: watchdog 6.0.0 has no macOS cp315 wheel, which only the macOS `test`
#: leg found.
_WHEEL_PLATFORMS = {
    "win_amd64": _Platform(
        re.compile(r"win_amd64"),
        {
            "sys_platform": "win32",
            "platform_system": "Windows",
            "os_name": "nt",
            "platform_machine": "AMD64",
        },
    ),
    "manylinux_x86_64": _Platform(
        re.compile(r"manylinux\w*_x86_64"),
        {
            "sys_platform": "linux",
            "platform_system": "Linux",
            "os_name": "posix",
            "platform_machine": "x86_64",
        },
    ),
    "manylinux_aarch64": _Platform(
        re.compile(r"manylinux\w*_aarch64"),
        {
            "sys_platform": "linux",
            "platform_system": "Linux",
            "os_name": "posix",
            "platform_machine": "aarch64",
        },
    ),
    "macosx_arm64": _Platform(
        re.compile(r"macosx_(\d+)_(\d+)_(?:arm64|universal2)"),
        {
            "sys_platform": "darwin",
            "platform_system": "Darwin",
            "os_name": "posix",
            "platform_machine": "arm64",
        },
    ),
}


def _marker_env(py: str, plat: str) -> dict:
    return {
        "python_version": py,
        "python_full_version": f"{py}.0",
        "implementation_name": "cpython",
        "platform_python_implementation": "CPython",
        **_WHEEL_PLATFORMS[plat].env,
    }


def _holds(marker: "str | None", env: dict) -> bool:
    from packaging.markers import Marker

    return marker is None or Marker(marker).evaluate(env)


def _platform_ok(plat: str, tag: str) -> bool:
    """Whether a wheel's platform *tag* loads on *plat*."""
    m = _WHEEL_PLATFORMS[plat].tag.fullmatch(tag)
    if not m:
        return False
    built = tuple(int(g) for g in m.groups())
    return not built or built <= _MACOS_RUNNER


def _fits(wheel: str, py: str, plat: str) -> bool:
    """Whether *wheel* installs on CPython *py* on *plat* (`3.15`, and a
    `_WHEEL_PLATFORMS` key): a platform tag of *plat* (on macOS, built for
    no newer a macOS than `_MACOS_RUNNER`), then its own `cpXY`, an `abi3`
    built for an older one, or no ABI at all. Free-threaded (`cp315t`)
    builds are not the default."""
    pys, abi, platform = wheel[: -len(".whl")].split("-")[-3:]
    xy = py.replace(".", "")
    if platform != "any" and not any(
        _platform_ok(plat, t) for t in platform.split(".")
    ):
        return False
    if abi == "none":
        return any(t in ("py3", f"cp{xy}") for t in pys.split("."))
    if abi.startswith("abi3"):
        return any(
            t.startswith("cp") and int(t[2:]) <= int(xy)
            for t in pys.split(".")
        )
    return abi == f"cp{xy}"


def _compiled() -> "set[str]":
    """Every locked package some version of which ships compiled code: a
    wheel that is not `-none-any` (a platform wheel, even a `py3-none-`
    binary such as ruff's). Derived from uv.lock, never listed."""
    return {
        p["name"]
        for p in _lock()["package"]
        for w in p.get("wheels", [])
        if not w["url"].endswith("-none-any.whl")
    }


def _wanted(name: str, env: dict) -> bool:
    """Whether anything in uv.lock installs *name* under *env*: some edge
    into it -- a dependency, an optional or a dev group -- whose marker
    holds there. One level only; a parent's own marker is its edge's."""
    for p in _lock()["package"]:
        edges = list(p.get("dependencies", []))
        for group in ("optional-dependencies", "dev-dependencies"):
            for deps in (p.get(group) or {}).values():
                edges += deps
        for e in edges:
            if e["name"] == name and _holds(e.get("marker"), env):
                return True
    return False


#: Locked versions with no wheel for a declared Python, built from their
#: sdist there: each a REAL gap, keyed by the version so a re-lock or a
#: new wheel retires it (the test refuses a stale entry).
_NO_WHEEL_YET = {
    ("pyyaml", "6.0.3", "3.15"): "PyYAML publishes no cp315 wheel yet "
    "(6.0.3 is its latest, 2026-11-11); its sdist builds without a "
    "compiler, falling back to pure Python (gh-2637)",
}


def _wheel_gaps() -> "tuple[list[str], set]":
    """Each (package, version, Python, platform) uv.lock would build from
    an sdist, and the `_NO_WHEEL_YET` entries that explained one."""
    gaps, used = [], set()
    pys = sorted(_classifiers(), key=_key)
    compiled = _compiled()
    for p in _lock()["package"]:
        if p["name"] not in compiled:
            continue
        wheels = [w["url"].rsplit("/", 1)[-1] for w in p.get("wheels", [])]
        for py in pys:
            for plat in _WHEEL_PLATFORMS:
                env = _marker_env(py, plat)
                if not _wanted(p["name"], env) or not any(
                    _holds(m, env)
                    for m in p.get("resolution-markers") or [None]
                ):
                    continue
                if any(_fits(w, py, plat) for w in wheels):
                    continue
                key = (p["name"], p["version"], py)
                if key in _NO_WHEEL_YET:
                    used.add(key)
                else:
                    gaps.append(f"{p['name']} {p['version']} cp{py} {plat}")
    return gaps, used


def test_every_compiled_dependency_installs_from_a_wheel() -> None:
    """gh-2626: every locked package that ships compiled code has a wheel
    for every classifier Python on every platform a CI leg syncs the dev
    environment on (`_WHEEL_PLATFORMS`). numpy 2.5.1 had none for 3.15,
    so uv built its sdist: on Windows meson died on Git's GNU link.exe,
    elsewhere it passed slowly on gcc. Derived from uv.lock -- the
    packages, their versions per Python, the markers that install them."""
    gaps, used = _wheel_gaps()
    assert not gaps, (
        f"uv.lock would build these from source: {gaps}. Re-lock to a "
        "version with the wheel (`uv lock --upgrade-package <name>`), or, "
        "if none exists yet, add it to _NO_WHEEL_YET with its issue"
    )
    stale = set(_NO_WHEEL_YET) - used
    assert not stale, f"_NO_WHEEL_YET entries now covered; delete: {stale}"


def test_a_compiled_dependency_is_never_built_from_source() -> None:
    """The refusal, in the project's config: every compiled package but
    the `_NO_WHEEL_YET` ones is `no-build-package`, so the next new Python
    without a wheel fails at install, naming it, not in a compiler. Not
    `no-build = true`: PyYAML still needs its sdist on 3.15."""
    from just_makeit import _config as C

    with open(PYPROJECT, "rb") as fh:
        uv = C.tomllib.load(fh).get("tool", {}).get("uv", {})
    sdist_ok = {name for name, _, _ in _NO_WHEEL_YET}
    assert set(uv.get("no-build-package", [])) == _compiled() - sdist_ok, uv


def test_the_wheel_matcher_is_armed() -> None:
    """`_fits` on the wheel shapes uv.lock carries."""
    win, lin, arm, mac = (
        "win_amd64",
        "manylinux_x86_64",
        "manylinux_aarch64",
        "macosx_arm64",
    )
    assert _fits("numpy-2.5.4-cp315-cp315-win_amd64.whl", "3.15", win)
    assert not _fits("numpy-2.5.1-cp314-cp314-win_amd64.whl", "3.15", win)
    assert not _fits("numpy-2.5.4-cp315-cp315t-win_amd64.whl", "3.15", win)
    assert _fits("z-1-cp310-abi3-manylinux_2_17_x86_64.whl", "3.15", lin)
    assert not _fits("z-1-cp310-abi3-manylinux_2_17_x86_64.whl", "3.15", arm)
    assert _fits(
        "y-1-cp315-cp315-manylinux2014_aarch64.manylinux_2_17_aarch64.whl",
        "3.15",
        arm,
    )
    assert not _fits("z-1-cp310-abi3-win_amd64.whl", "3.9", win)
    assert _fits("ruff-1-py3-none-win_amd64.whl", "3.15", win)
    assert not _fits("ruff-1-py3-none-win_amd64.whl", "3.15", lin)
    assert _fits("w-1-cp313-cp313-macosx_11_0_arm64.whl", "3.13", mac)
    assert _fits("w-1-cp313-cp313-macosx_10_13_universal2.whl", "3.13", mac)
    assert not _fits("w-1-cp313-cp313-macosx_10_13_x86_64.whl", "3.13", mac)
    assert not _fits("w-1-cp313-cp313-macosx_99_0_arm64.whl", "3.13", mac)
    assert _fits("mypy-2.3.0-py3-none-any.whl", "3.15", lin)
    assert "numpy" in _compiled() and "packaging" not in _compiled()


# ---------------------------------------------------------------------------
# gh-2832: every PR lands through a train, so a plain PR runs the cheap legs.


def _planned(
    event: str,
    tested: str,
    head_ref: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> "dict[str, list[dict]]":
    """Every output `make ci-test-legs` prints for this run, decoded: the
    `legs` step's own env, with the event's values in place of its
    expressions."""
    for name, value in (_legs_step().get("env") or {}).items():
        if not str(value).startswith("${{"):
            monkeypatch.setenv(name, str(value))
    monkeypatch.setenv("EVENT", event)
    monkeypatch.setenv("TESTED", tested)
    monkeypatch.setenv("HEAD_REF", head_ref)
    assert LEGS.main([]) == 0
    out = {}
    for line in capsys.readouterr().out.splitlines():
        name, _, value = line.partition("=")
        out[name] = (
            value if name == "scope"
            else json.loads(value)["include"] if value else []
        )  # fmt: skip
    return out


#: Every run kind, and the scope the planner gives it.
RUNS = {
    "plain PR": ("pull_request", "", PLAIN_REF, "pr"),
    "train PR": ("pull_request", "", TRAIN_REF, "full"),
    "push to main": ("push", "false", "", "full"),
    "tested push": ("push", "true", "", "tested"),
    "schedule": ("schedule", "", "", "full"),
    "dispatch": ("workflow_dispatch", "", "", "full"),
}


class TestATrainRunsWhatLands:
    """gh-2832: the owner's decision, per run kind, from the real `legs`
    step -- a plain PR the Linux legs only, a `train/*` PR, a push the PR
    did not test, the nightly and a dispatch everything, and a tested push
    what a plain PR skipped."""

    def _named(self) -> "list[str]":
        env = _legs_step().get("env") or {}
        names = [
            k[len("LEGS_") :].lower() for k in env if k.startswith("LEGS_")
        ]
        assert {"install_deps_smoke", "consumer_smoke"} <= set(names), names
        return names

    @pytest.mark.parametrize("kind", list(RUNS))
    def test_each_run_is_planned_as_its_kind(
        self, kind: str, monkeypatch, capsys
    ) -> None:
        event, tested, ref, want = RUNS[kind]
        plan = _planned(event, tested, ref, monkeypatch, capsys)
        assert plan["scope"] == want, (kind, plan["scope"])
        full = {n: _ci_legs(n) for n in self._named()}
        if want == "full":
            assert _pairs(plan["matrix"]) == _full(), kind
            for n, legs in full.items():
                assert plan[n] == legs, (kind, n)

    def test_a_plain_pr_runs_no_leg_off_linux(
        self, monkeypatch, capsys
    ) -> None:
        plan = _planned("pull_request", "", PLAIN_REF, monkeypatch, capsys)
        for name, legs in plan.items():
            if name == "scope":
                continue
            off = [x for x in legs if x.get("os") not in _pr_os()]
            assert not off, (name, off)
        assert plan["matrix"], "a plain PR runs no test leg at all"
        assert plan["install_deps_smoke"] and plan["consumer_smoke"]
        assert not plan["examples_windows"]

    def test_a_train_pr_is_not_a_plain_pr(self, monkeypatch, capsys) -> None:
        """The issue's sabotage: a planner that reads a `train/*` PR as a
        plain one runs a train without macOS or Windows -- the run that
        lands it."""
        train = _planned("pull_request", "", TRAIN_REF, monkeypatch, capsys)
        assert {o for o, _ in _pairs(train["matrix"])} >= {"macos-latest"}
        assert train["examples_windows"], "a train skips Windows examples"
        for n in self._named():
            assert train[n] == _ci_legs(n), n

    def test_a_tested_push_owes_what_a_plain_pr_skipped(
        self, monkeypatch, capsys
    ) -> None:
        """The superset (gh-2832 fork 3): partition per planned job, so a
        plain PR plus the push that lands it is every leg, none twice."""
        pr = _planned("pull_request", "", PLAIN_REF, monkeypatch, capsys)
        landed = _planned("push", "true", "", monkeypatch, capsys)
        assert _pairs(pr["matrix"]) | _pairs(landed["matrix"]) == _full()
        assert not _pairs(pr["matrix"]) & _pairs(landed["matrix"])
        for n in self._named():
            both = pr[n] + landed[n]
            assert sorted(map(json.dumps, both)) == sorted(
                map(json.dumps, _ci_legs(n))
            ), n

    def test_the_step_hands_the_planner_the_head_ref(self) -> None:
        env = _legs_step()["env"]
        assert env["HEAD_REF"] == "${{ github.head_ref }}"
        assert set(_pr_os()) <= set(_axes()[0])
        assert not any("macos" in o or "windows" in o for o in _pr_os())

    @pytest.mark.parametrize(
        "job, out",
        [
            ("examples", "examples"),
            ("examples-windows", "examples_windows"),
            ("install-deps-smoke", "install_deps_smoke"),
            ("consumer-smoke", "consumer_smoke"),
        ],
    )
    def test_a_planned_job_runs_on_a_tested_push_and_skips_empty(
        self, job: str, out: str
    ) -> None:
        tested = {"changes.src": "false", "changes.tested": "true"}
        plain = {"changes.src": "true", "changes.code": "true"}
        some = {f"toolchain.{out}": '{"include": [1]}'}
        assert _runs(job, dict(tested, **some)) is True, job
        assert _runs(job, dict(plain, **some)) is True, job
        assert _runs(job, dict(plain, **{f"toolchain.{out}": ""})) is False
        assert _jobs()[job]["strategy"]["matrix"] == (
            "${{ fromJSON(needs.toolchain.outputs.%s) }}" % out
        )
        assert _jobs()["toolchain"]["outputs"].get(out), out

    def test_the_artifact_smoke_runs_the_scope_its_run_owes(self) -> None:
        """A plain PR the Linux leg, a tested push the Windows one, any
        other run both; artifact.yml gates each job on `only`."""
        job = _jobs()["artifact-smoke"]
        only = " ".join(str(job["with"]["only"]).split())
        assert "scope == 'pr' && 'linux'" in only, only
        assert "scope == 'tested' && 'windows'" in only, only
        art = yaml.safe_load(ARTIFACT_YML.read_text(encoding="utf-8"))
        assert "inputs.only != 'windows'" in art["jobs"]["smoke"]["if"]
        assert "inputs.only != 'linux'" in art["jobs"]["smoke-windows"]["if"]
        assert _runs(
            "wheel", {"changes.src": "false", "changes.tested": "true"}
        )
