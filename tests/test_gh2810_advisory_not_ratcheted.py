"""gh-2810: Gate A records what FAILS ``status --check``, not what prints.

Gate A (``_downstream_gates.findings``) wrote the headings of a failing
``jm status --check`` into an example's ratchet. An advisory heading, one
the exit code does not carry (SILENT, OUTDATED, ...), was therefore
recorded only while some other heading failed; fixing that one made
``--check`` exit 0, the advisory line stop being recorded, and the shrink
rule ask the author to delete a line for a warning ``status`` still printed.

Which headings carry the exit is NOT a second list: ``status`` sums its
exit code from one table (``gating_counts``), keyed by heading, and
``--json`` reports its nonzero rows as ``gating``. Gate A records a printed
heading only if it is there. The tests below measure that both ways -- a
planted finding per heading, asserting the exit and the row agree -- and
include a heading that gates under one setting and not another.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

import _downstream_gates as G
from _jmrun import run_cli
from just_makeit import _status


@pytest.fixture
def root(tmp_path: Path, monkeypatch) -> Path:
    """A project whose benchmark records nothing, so SILENT prints.

    ruff is stubbed out: this file is about the ``status`` rows of
    ``findings``, and `make test`'s environment has no ruff (the ruff rows
    are gh-1443's own tests, run where it is).
    """
    monkeypatch.setattr(G, "_ruff", lambda *a: "")
    assert run_cli("new", "p", "--no-c-prefix", cwd=tmp_path).returncode == 0
    proj = tmp_path / "p"
    r = run_cli(
        "object",
        "tlm",
        "--no-step",
        "--state",
        "gain:float:0.0f",
        cwd=proj,
    )
    assert r.returncode == 0, r.stderr
    r = run_cli(
        "method",
        "tlm",
        "read",
        "--arg-type",
        "void",
        "--return-type",
        "uint64_t",
        "--variable-output",
        cwd=proj,
    )
    assert r.returncode == 0, r.stderr
    return tmp_path


def _edit(path: Path, fn) -> None:
    path.write_text(fn(path.read_text(encoding="utf-8")), encoding="utf-8")


def _status_check(root: Path):
    return run_cli("status", "--check", cwd=root / "p")


def _gating(root: Path) -> "dict[str, int]":
    js = run_cli("status", "--check", "--json", cwd=root / "p")
    return json.loads(js.stdout)["gating"]


def _recorded(root: Path) -> "set[str]":
    return {f for f in G.findings(root) if "\tstatus --check\t" in f}


# -- measured, both ways: plant one finding, read the exit and the row ----


def _stale(p: Path) -> None:
    (p / "src" / "p" / "tlm.pyi").write_text("# edited\n", encoding="utf-8")


def _missing(p: Path) -> None:
    (p / "src" / "p" / "tlm.pyi").unlink()


def _version(p: Path) -> None:
    _edit(
        p / "pyproject.toml",
        lambda t: re.sub(r'(?m)^version = "[^"]+"', 'version = "9.9.9"', t, 1),
    )


def _allowed_stale(p: Path) -> None:
    _stale(p)
    _edit(
        p / "just-makeit.toml",
        lambda t: t.replace(
            "[project]", '[project]\nstatus_allow = ["src/p/tlm.pyi"]', 1
        ),
    )


def _outdated(p: Path) -> None:
    _edit(p / "Makefile", lambda t: t + "\n# edited\n")


def _unplanted(p: Path) -> None:
    """SILENT only: the fixture's own."""


#: (plant, headings that must print, the gating rows it must produce).
#: A heading that prints with no row is advisory; one with a row carries
#: the exit. STALE appears twice: the same finding gates, and with
#: `status_allow` does not -- the conditional case.
_PLANTS = {
    "silent-only": (_unplanted, {"SILENT"}, set()),
    "missing": (_missing, {"MISSING", "SILENT"}, {"MISSING"}),
    "stale": (_stale, {"STALE", "SILENT"}, {"STALE"}),
    "version": (_version, {"VERSION", "SILENT"}, {"VERSION"}),
    "outdated": (_outdated, {"OUTDATED", "SILENT"}, set()),
    "stale-but-allowed": (_allowed_stale, {"SILENT"}, set()),
}


@pytest.mark.parametrize("name", sorted(_PLANTS))
def test_the_exit_and_the_gating_row_agree(root: Path, name: str) -> None:
    plant, printed, gating = _PLANTS[name]
    plant(root / "p")
    st = _status_check(root)
    assert printed <= set(G._SECTION.findall(st.stdout)), st.stdout
    assert set(_gating(root)) == gating
    # The exit is exactly "some row is nonzero": one table is both.
    assert (st.returncode != 0) == bool(gating), (st.returncode, gating)
    # And Gate A records what the rows say, no more.
    assert G.failing_sections(st.stdout, _gating(root)) == sorted(gating)


def test_an_advisory_heading_is_not_recorded_beside_a_failing_one(
    root: Path,
) -> None:
    _stale(root / "p")
    st = _status_check(root)
    assert st.returncode != 0
    # Both print; only the one the exit carries is recorded.
    assert {"STALE", "SILENT"} <= set(G._SECTION.findall(st.stdout))
    assert _recorded(root) == {"p\tstatus --check\tSTALE"}


def test_the_ratchet_is_the_same_once_the_failing_heading_is_fixed(
    root: Path,
) -> None:
    pyi = root / "p" / "src" / "p" / "tlm.pyi"
    good = pyi.read_text(encoding="utf-8")
    pyi.write_text("# edited\n", encoding="utf-8")
    before = _recorded(root)
    pyi.write_text(good, encoding="utf-8")
    assert _status_check(root).returncode == 0
    after = _recorded(root)
    # Nothing recorded after is something that "no longer happens": every
    # line the first run held beyond STALE is absent from both.
    assert before - after == {"p\tstatus --check\tSTALE"}, (before, after)
    assert not any("SILENT" in f for f in before | after)


def test_failing_sections_keeps_only_headings_with_a_row() -> None:
    text = "SILENT (1) — a\nSTALE (2) — b\nSOMETHING NEW (1) — c\n"
    assert G.failing_sections(text, {"STALE": 2}) == ["STALE"]
    assert G.failing_sections(text, {}) == []


def test_every_table_key_is_a_heading_status_prints() -> None:
    """A renamed heading must not leave a dead key, which would stop
    Gate A recording its finding without a word."""
    src = Path(_status.__file__).read_text(encoding="utf-8")
    body = src.split("gating_counts = {", 1)[1].split("drift_count =", 1)[0]
    keys = re.findall(r'^        "([A-Z][A-Z -]+)":', body, re.M)
    assert len(keys) > 20, keys
    # STRICT EXAMPLES is printed as a sentence; MISSING / STALE / SUPERSEDED
    # / DROPPED print under the same word.
    for key in keys:
        if key == "STRICT EXAMPLES":
            continue
        assert re.search(rf'f"{re.escape(key)} \(\{{', src), key
