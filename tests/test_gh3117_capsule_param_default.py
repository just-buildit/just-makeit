"""gh-3117 -- a method capsule param with a `default` is optional everywhere.

The binding parsed such a param after the `|`, so the call without it ran,
while the `.pyi` typed it `t: object | None` with no default: a type checker
refused a call that works. Two writers build that signature -- `_stubs` for a
module's `.pyi`, `_context._methods._stub_params` for a standalone object's --
and each handled the capsule before it looked at the default. Both now ask
`doc_default`, which also puts the default on the `Parameters` line.

`required = true` beside a `default` is refused at load: the omitted argument
reaches the unwrap as `None`, which `required` refuses.
"""

from __future__ import annotations

import re

import pytest
from test_gh2360_mandatory_capsule_param import (
    _VARIANTS,
    _cfg,
    _ext,
    _ok,
    _project,
    _pyi,
    required_errors,
)


@pytest.fixture(scope="module", params=_VARIANTS)
def defaulted(request, tmp_path_factory):
    """gh-2360's project, with `default` on `attach`'s capsule param."""
    variant = request.param
    root = tmp_path_factory.mktemp(f"defaulted-{variant}")
    proj = _project(root, variant, required=False)
    frag = proj / "objects" / "pool.toml"
    text = frag.read_text(encoding="utf-8")
    assert text.count("retain = true") == 1, text
    frag.write_text(
        text.replace("retain = true", 'retain = true, default = "None"'),
        encoding="utf-8",
    )
    # A module fragment is the author's once written, so render it afresh.
    for ext in (proj / "native/src/dsp").glob("dsp_ext_pool*.c"):
        ext.unlink()
    _ok("apply", cwd=proj)
    return variant, proj


def test_the_stub_is_optional_where_the_binding_is(defaulted):
    variant, proj = defaulted
    n = 2 if variant == "view" else 1  # the object's method and the view's
    ext = "".join(
        p.read_text(encoding="utf-8")
        for p in (proj / "native/src").rglob("*_ext*.c")
    )
    assert ext.count('"|O"') == n, ext
    pyi = _pyi(proj, variant)
    want = "def attach(self, t: object | None = None) -> None:"
    assert pyi.count(want) == n, pyi


def test_the_docstrings_name_the_default(defaulted):
    variant, proj = defaulted
    rel = "src/p/pool.pyi" if variant == "standalone" else "src/p/dsp/dsp.pyi"
    pyi = (proj / rel).read_text(encoding="utf-8")
    line = "t : object | None, default None"
    assert re.search(rf"^ +{re.escape(line)}\n", pyi, re.M), pyi
    assert f'"{line}\\n"' in _ext(proj, variant)


def test_required_beside_a_default_is_refused():
    (msg,) = required_errors(
        _cfg({"name": "t", "capsule": "x.t", "required": True, "default": "0"})
    )
    assert "drop one of the two" in msg
