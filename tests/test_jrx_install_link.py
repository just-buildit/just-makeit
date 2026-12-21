"""Every mention of jrx links to the one place that says how to install it.

jrx is just-runit's command, so how to install it is just-runit's
to document: its "Getting just-runit" section is the single source, and jm's
docs link there instead of carrying their own copy. A reader who meets
``jrx install-deps -g dev`` -- in jm's README, or in the README jm writes
into every project it scaffolds -- is one click from installing it, and a
change to the installer is made once, upstream.

Three rules, over every Markdown file jm ships or publishes (found, not
listed, so a new page is covered the day it is added):

1. A file that mentions ``jrx`` links ``JRX_INSTALL``.
2. No file carries its own install recipe (``get-jb.sh``): the recipe is the
   source's to state, and a copy is what drifts.
3. No file tells a reader to run ``jbx``, jrx's deprecated name (gh-3104).
   The only mention is the one that says how to move off it: jrx exists
   from just-runit 0.19.0, so each page with a jrx command says so.

The frozen ``stale_project`` tree is a 0.33.14 project's output, kept
verbatim on purpose, and the changelogs are history; neither is read.

GATE: every jrx mention in jm's docs links the one jrx install section, and
      none runs its deprecated name, jbx.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
#: The one place that says how to install jrx: just-runit's own page.
JRX_INSTALL = (
    "https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit"
)
#: Markdown jm publishes: the docs site, the README, the templates every
#: scaffolded project gets, and the bundled examples (and their .steps).
SCANNED = (
    [ROOT / "README.md"]
    + sorted((ROOT / "docs").rglob("*.md"))
    + sorted((ROOT / "src" / "just_makeit" / "templates").rglob("*.md"))
    + sorted((ROOT / "src" / "just_makeit" / "examples").rglob("*.md"))
)
#: Kept verbatim on purpose (see the module docstring).
_STALE = ROOT / "src" / "just_makeit" / "examples" / "stale_project"
FROZEN = (_STALE / "tree", _STALE / "tree2")  # gh-2109: both freezes

_JRX = re.compile(r"(?<![\w/.-])jrx(?![\w-])")


def _files() -> "list[Path]":
    return [p for p in SCANNED if not set(FROZEN) & set(p.parents)]


def test_the_scan_sees_the_known_mentions():
    """Armed: the two pages that tell a user to run jrx are in the scan."""
    seen = {p for p in _files() if _JRX.search(p.read_text(encoding="utf-8"))}
    for must in (
        ROOT / "README.md",
        ROOT / "src" / "just_makeit" / "templates" / "doc" / "README.md",
    ):
        assert must in seen, f"{must.relative_to(ROOT)} no longer mentions jrx"


def test_every_jrx_mention_links_the_install_section():
    bare = [
        str(p.relative_to(ROOT))
        for p in _files()
        if _JRX.search(text := p.read_text(encoding="utf-8"))
        and f"]({JRX_INSTALL})" not in text
    ]
    assert not bare, (
        "these mention jrx without linking how to install it; add a "
        f"Markdown link to {JRX_INSTALL} where jrx first appears:\n  "
        + "\n  ".join(bare)
    )


def test_no_page_carries_its_own_jrx_install_recipe():
    copies = [
        str(p.relative_to(ROOT))
        for p in _files()
        if "get-jb.sh" in p.read_text(encoding="utf-8")
    ]
    assert not copies, (
        "these spell out how to install jrx; link "
        f"{JRX_INSTALL} instead, which is where that recipe lives:\n  "
        + "\n  ".join(copies)
    )


#: The deprecated name, and the pages that say how to move off it.
_OLD = re.compile(r"(?<![\w/.-])jbx(?![\w-])")
UPGRADE_PAGES = (
    ROOT / "README.md",
    ROOT / "docs" / "index.md",
    ROOT / "docs" / "windows.md",
    ROOT / "src" / "just_makeit" / "templates" / "doc" / "README.md",
)


def test_no_page_runs_the_deprecated_name():
    # An upgrade note names it alone, as `jbx`; a command has an argument.
    runs = [
        f"{p.relative_to(ROOT)}: {line.strip()}"
        for p in _files()
        for line in p.read_text(encoding="utf-8").splitlines()
        if _OLD.search(line.replace("`jbx`", ""))
    ]
    assert not runs, "jbx is deprecated; write jrx:\n  " + "\n  ".join(runs)


def test_every_page_that_runs_jrx_states_the_runner_floor():
    bare = [
        str(p.relative_to(ROOT))
        for p in _files()
        if re.search(r"^ *jrx \S", text := p.read_text(encoding="utf-8"), re.M)
        and "0.19.0 or newer" not in text
    ]
    assert not bare, "these run jrx without its floor:\n  " + "\n  ".join(bare)


def test_the_pages_read_first_say_how_to_move_off_the_old_name():
    for page in UPGRADE_PAGES:
        assert "`jbx`" in page.read_text(encoding="utf-8"), page
