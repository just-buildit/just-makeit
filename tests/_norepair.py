"""Turn off the wheel's repair step in a project jm scaffolded.

`jm build` ends in a wheel, and just-buildit repairs it (auditwheel /
delvewheel). On Linux that needs ``patchelf``, which a CI image may not
have, so a test whose subject is the build and not the wheel dies there.
The one place a test says so.
"""

from __future__ import annotations

from pathlib import Path

#: The line of the scaffold's ``[tool.just-buildit]`` the key goes under.
_ANCHOR = 'command = "make just-build"\n'

#: The key itself. `tests/test_gh1931_shared_test_helpers.py` reads this one
#: spelling to refuse any other test that writes it.
OFF = "repair = false"


def no_repair(project: Path) -> None:
    """Set ``repair = false`` in *project*'s ``pyproject.toml``.

    Asserts the scaffold still holds exactly one line to put it under, so a
    template that moves fails the caller rather than leaving repair on.
    """
    pyproject = project / "pyproject.toml"
    body = pyproject.read_text(encoding="utf-8")
    assert body.count(_ANCHOR) == 1, "scaffold's [tool.just-buildit] changed"
    pyproject.write_text(
        body.replace(_ANCHOR, f"{_ANCHOR}{OFF}\n"), encoding="utf-8"
    )
