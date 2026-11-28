"""gh-2810: Gate A records what FAILS ``status --check``, not what prints.

Gate A (``_downstream_gates.findings``) wrote the headings of a failing
``jm status --check`` into an example's ratchet. An advisory heading, one
the exit code does not carry (SILENT, EXAMPLE, ...), was therefore recorded
only while some other heading failed; fixing that one made ``--check`` exit
0, the advisory line stop being recorded, and the shrink rule ask the
author to delete a line for a warning ``status`` still printed.

``_status.ADVISORY_SECTIONS`` names those headings, and Gate A leaves them
out, so the ratchet is the same before and after the failing one is fixed.
"""

from __future__ import annotations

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


def _status_check(root: Path):
    return run_cli("status", "--check", cwd=root / "p")


def _recorded(root: Path) -> "set[str]":
    return {f for f in G.findings(root) if "\tstatus --check\t" in f}


def test_the_silent_heading_prints_without_failing(root: Path) -> None:
    """The premise: SILENT is printed and the exit is 0."""
    st = _status_check(root)
    assert st.returncode == 0, st.stdout
    assert "SILENT" in G._SECTION.findall(st.stdout), st.stdout


def test_an_advisory_heading_is_not_recorded_beside_a_failing_one(
    root: Path,
) -> None:
    (root / "p" / "src" / "p" / "tlm.pyi").write_text(
        "# edited\n", encoding="utf-8"
    )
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


def test_failing_sections_drops_every_advisory_heading() -> None:
    text = "".join(
        f"{name} (1) — x\n" for name in sorted(_status.ADVISORY_SECTIONS)
    )
    assert G.failing_sections(text) == []
    assert G.failing_sections(text + "STALE (2) — y\n") == ["STALE"]


def test_an_unlisted_heading_is_still_recorded() -> None:
    """The default is the safe reading: a heading nobody classified is
    taken to carry the exit."""
    assert G.failing_sections("SOMETHING NEW (1) — z\n") == ["SOMETHING NEW"]


def test_every_advisory_name_is_a_heading_status_prints() -> None:
    """A renamed heading must not leave a dead name here, which would
    record it again without a word."""
    src = Path(_status.__file__).read_text(encoding="utf-8")
    for name in sorted(_status.ADVISORY_SECTIONS):
        # The printed form (`f"NAME ({n}) -- ..."`), so the name's own
        # entry in the set does not vouch for itself.
        assert re.search(rf'f"{re.escape(name)} \(\{{', src), name
