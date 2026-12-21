"""gh-3104: jm's CI installs the runner with the runner's own installer.

``ci.yml`` and ``artifact.yml`` each downloaded the runner script from a URL
they spelled themselves, ``https://just-buildit.github.io/just-runit``. When
the runner's repository took that name, its documentation site took that
address. The download still succeeded, so a web page was saved as ``jbx``,
and every leg that installs live failed on ``<!doctype html>``.

``get-jb.sh`` knows where the script is served, and it is what a user runs,
so it is the one way in. The walk is gh-1792's: every tracked file that can
run a command, comments dropped, continuations joined.

GATE: no workflow, makefile or shipped script downloads the runner script
      itself; the runner comes from its installer, get-jb.sh.
"""

from __future__ import annotations

import re

from test_gh1792_apt_timeouts import ROOT, _files, _segments

#: A download whose URL ends in the runner's own name. ``.../just-runit/``
#: is the documentation site, and ``just-runit.tar.gz`` a pinned release.
_BY_HAND = re.compile(
    r"\b(?:curl|wget)\b.*(?:github\.io|\$\{?\w+\}?)(?:/\S*)?/just-runit"
    r"(?:\.ps1)?(?=[\"'\s]|$)"
)
_INSTALLER = re.compile(r"\bcurl\b.*/get-jb\.sh\b")


def _matching(pattern: "re.Pattern[str]") -> "list[tuple[str, str]]":
    return [
        (rel, seg)
        for rel in _files()
        for seg in _segments((ROOT / rel).read_text(encoding="utf-8"))
        if pattern.search(seg)
    ]


def test_nothing_downloads_the_runner_by_hand():
    assert _matching(_BY_HAND) == []


def test_the_walk_sees_the_installer_where_it_is_used():
    # An empty walk is not a pass.
    assert {rel for rel, _ in _matching(_INSTALLER)} >= {
        ".github/workflows/artifact.yml",
        "local.mk",
    }


def test_the_pattern_reads_the_lines_that_broke():
    broke = 'curl -fsSL "${_JBS}/just-runit" -o "$HOME/.local/bin/just-runit"'
    assert _BY_HAND.search(broke)
    assert _BY_HAND.search(
        "curl -fsSL https://just-buildit.github.io/jbs/just-runit -o x"
    )
    assert not _BY_HAND.search(
        "curl -fsSL https://just-buildit.github.io/get-jb.sh"
    )
