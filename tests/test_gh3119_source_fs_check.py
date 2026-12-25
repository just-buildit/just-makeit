"""``[module.X.source] fs_check_fn``: a source whose own ``fs`` contradicts
its segment's can be refused (gh-3119).

The source struct has no ``fs``, so the array a composer is built from held
only the segment's rate, and a source given another was rendered at the
segment's in silence. No project function was called with both.

Decisions:

1. A key beside ``check_fn``, not an argument more on it: ``check_fn``
   validates a source alone, on faces where there is no segment yet.
2. ``const char *fn(const <source struct> *, double fs, double segment_fs)``;
   ``fs`` is the STORED rate, so a source whose ``fs_get_fn`` answers with a
   rate nobody gave is not refused for it.
3. Called where the Composer turns its segments into structs, the one place
   both rates are in hand, so a later ``seg.fs = ...`` or ``src.fs = ...`` is
   covered as the constructor is.
4. A rate jm filled in is not one somebody gave: the source an inline
   ``Segment`` builds, or a composer's read-back, follows its segment's
   ``fs`` until the source's own ``fs`` is assigned.
5. Undeclared, every generated file is byte for byte what it was.

GATE: compiled under -Werror, with a check that names both rates: a
contradiction is refused by the constructor, after either assignment, in any
segment and at any index; the unset default, an agreeing rate and an
``ofdm`` source (whose ``.fs`` READS as its bandwidth) are not; a refused
re-``__init__`` leaves the live composer playing.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

from just_makeit import _composer
from just_makeit import _config as C
from just_makeit import _csym
from just_makeit import _keys
from just_makeit._report import Refusal

sys.path.insert(0, str(Path(__file__).parent))
import test_gh2710_composer_field_get_fn as base  # noqa: E402
import test_gh2717_segment_flat_get_fn as flat  # noqa: E402
import test_gh2747_source_fs_get_fn as g2747  # noqa: E402


def _module(key: bool = True) -> dict:
    """gh-2747's composer: an ``ofdm`` source reads its bandwidth as its
    ``fs`` while storing the default."""
    m = g2747._module()
    if key:
        m["source"]["fs_check_fn"] = "win_src_fs_why"
    return m


_cfg = g2747._cfg


class TestTheKey:
    def test_recognised_and_written_back(self) -> None:
        cfg = _cfg(_module())
        assert _keys.unknown_keys(cfg) == []
        assert 'fs_check_fn = "win_src_fs_why"' in C._dump(cfg)
        assert _composer.fs_check_fn_errors(cfg) == []

    def test_an_author_named_key(self) -> None:
        """jm derives no part of the name (gh-1694)."""
        assert "fs_check_fn" in _csym.AUTHOR_NAMED_KEYS
        assert "win_src_fs_why" in _composer.seam_fns(_cfg(_module()), "win")

    def test_declared_in_the_bridge(self) -> None:
        h = _composer.render_bridge_h(_cfg(_module()), "win")
        assert (
            "const char *win_src_fs_why(const wsrc_t *, double, double);" in h
        )

    def test_the_only_seam_still_gets_a_bridge(self) -> None:
        m = _module()
        del m["source"]["fs_get_fn"]
        for where in ("source", "segment"):
            for f in m[where]["fields"]:
                f.pop("get_fn", None)
        assert _composer.seam_fns(_cfg(m), "win") == ["win_src_fs_why"]
        assert "win_bridge.h" in _composer.render_ext(_cfg(m), "win")


class TestRefusedAtLoad:
    @pytest.mark.parametrize(
        ("mutate", "says"),
        [
            (lambda m: m["source"].update(fs_check_fn=3), "it is a string"),
            (
                lambda m: m["segment"].update(fs_check_fn="w"),
                "found at [module.win.segment]",
            ),
            (
                lambda m: m["segment"].update(
                    fields=[
                        f for f in m["segment"]["fields"] if f["name"] != "fs"
                    ]
                ),
                "declares no `fs` field",
            ),
        ],
        ids=["not a name", "on the segment", "no segment fs"],
    )
    def test_named(self, mutate, says: str, tmp_path: Path) -> None:
        m = _module()
        mutate(m)
        (tmp_path / "just-makeit.toml").write_text(
            C._dump(_cfg(m)), encoding="utf-8"
        )
        with pytest.raises(Refusal, match=re.escape(says)):
            C.load(tmp_path)
        assert len(_composer.fs_check_fn_errors(_cfg(m))) == 1


def test_undeclared_renders_nothing() -> None:
    with_, without = _cfg(_module()), _cfg(_module(key=False))
    ext = _composer.render_ext(without, "win")
    assert "fs_why" not in ext and "gh-3119" not in ext
    assert "fs_why" not in _composer.render_bridge_h(without, "win")
    assert "_jm_fs_follows" not in ext
    comp = _composer.render_composer_type(with_, "win")
    assert comp.count("win_src_fs_why(") == 1
    assert any(
        "win_src_fs_why" in ln
        for ln in _composer.type_doc_lines(with_, "win")["Win"]
    )


# -- the compiled proof ------------------------------------------------------

#: 1e6 is the source type's default, read as unset -- doppler's rule.
_RESOLVE = (
    "#include <stdio.h>\n"
    + g2747._RESOLVE
    + """
const char *
win_src_fs_why (const wsrc_t *src, double fs, double segment_fs)
{
  static _Thread_local char why[96];
  (void)src;
  if (fs == 1e6 || fs == segment_fs)
    return NULL;
  snprintf (why, sizeof why, "source fs %g is not its segment's %g", fs,
            segment_fs);
  return why;
}
"""
)

_DRIVER = """\
import gc, sys
sys.path.insert(0, "src")
from winp.win.win import Src, Seg, Win


def refused(make, *rates):
    try:
        make()
    except ValueError as e:
        want = "source fs %g is not its segment's %g" % rates
        assert str(e) == want, (str(e), want)
    else:
        raise AssertionError(("not refused", rates))


# 1. The issue: a source's own rate against its segment's.
bad = Seg.sum(Src(bw=5e6, fs=2e6), fs=4e6)
refused(lambda: Win([bad]), 2e6, 4e6)
refused(lambda: Win(bad), 2e6, 4e6)

# 2. Unset, agreeing, and no sources are not contradictions.
Win([Seg.sum(Src(bw=5e6), fs=4e6)])
Win([Seg.sum(Src(bw=5e6, fs=4e6), fs=4e6)])
Win([Seg(bw=5e6, fs=4e6)])
none = Seg.sum(Src(bw=5e6), fs=4e6)
none.sources.clear()
Win([none])

# 3. The STORED fs is what is checked: an ofdm source reads as its
#    bandwidth, a rate nobody gave.
o = Src(bw=20e6, ofdm=1)
assert o.fs == 20e6
Win([Seg.sum(o, fs=4e6)])

# 4. Either rate assigned later is covered.
src = Src(bw=5e6, fs=4e6)
seg = Seg.sum(src, fs=4e6)
Win([seg])
seg.fs = 8e6
refused(lambda: Win([seg]), 4e6, 8e6)
src.fs = 8e6
Win([seg])
src.fs = 2e6
refused(lambda: Win([seg]), 2e6, 8e6)

# 5. Any segment, any index: what was built before it is freed.
ok = Seg.sum(Src(bw=5e6), Src(bw=6e6), fs=4e6)
late = Seg.sum(Src(bw=5e6), Src(bw=6e6), Src(bw=7e6, fs=3e6), fs=4e6)
for _ in range(200):
    refused(lambda: Win([ok, ok, late, ok]), 3e6, 4e6)
gc.collect()

# 6. A refused re-__init__ leaves the live composer as it was.
w = Win([ok])
before = w.to_json()
refused(lambda: w.__init__([bad]), 2e6, 4e6)
assert w.to_json() == before

# 7. A rate jm filled in follows the segment. Inline, then only seg.fs
#    changed: it builds, and the composer's own copy has the new rate.
seg = Seg(bw=5e6, fs=4e6)
for rate in (8e6, 3e6):
    seg.fs = rate
    w = Win([seg])
    assert w.segments[0].fs == rate, w.segments[0].fs
# ...in another segment too, since nobody gave it a rate,
Win([Seg.sum(seg.sources[0], fs=9e6)])
# ...until somebody does: by its setter, or by its constructor.
seg.sources[0].fs = 7e6
refused(lambda: Win([seg]), 7e6, 3e6)
seg = Seg(bw=5e6, fs=4e6)
seg.sources[0].__init__(bw=5e6, fs=7e6)
refused(lambda: Win([seg]), 7e6, 4e6)

# 8. The Composer's read-back is the same: jm set those rates.
back = Win([ok]).segments
Win(back)
back[0].fs = 8e6
Win(back)

# 9. An agreeing source the caller made does NOT follow: one source can sit
#    in two segments, and its rate was given.
shared = Src(bw=5e6, fs=4e6)
one, two = Seg.sum(shared, fs=4e6), Seg.sum(shared, fs=4e6)
Win([one, two])
two.fs = 8e6
refused(lambda: Win([one, two]), 4e6, 8e6)
assert shared.fs == 4e6
print("GH3119 OK")
"""


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    if base._NO_TOOLCHAIN:
        pytest.skip("no cmake / C compiler")
    return flat.build(
        tmp_path_factory.mktemp("gh3119"),
        _module(),
        header=g2747._HEADER,
        resolve=_RESOLVE,
    )


@pytest.mark.slow
@pytest.mark.skipif(base._NO_TOOLCHAIN, reason="no cmake / C compiler")
def test_a_contradiction_is_refused(project: Path) -> None:
    driver = project / "drive_gh3119.py"
    driver.write_text(_DRIVER, encoding="utf-8")
    r = subprocess.run(
        [sys.executable, str(driver)],
        cwd=project,
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and "GH3119 OK" in r.stdout, r.stdout + r.stderr
