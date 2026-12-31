"""gh-3186: a handle whose ``__init__`` never succeeded refuses every use.

``PyType_GenericNew`` zero-fills the struct, so ``closed`` was 0 over a NULL
handle; methods test only ``closed``, and passed the NULL to C.

GATE: compiled, a handle with every method and getter shape of
``test_handle_build``, made by ``__new__`` alone, answers every use as a
closed one does -- ``RuntimeError``, but for a value kept in the wrapper;
``close()`` and the dealloc are no-ops, and a later ``__init__`` opens it.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from test_handle_build import _CC, _build_ring_so

pytestmark = pytest.mark.skipif(_CC is None, reason="no C compiler available")

#: Run apart: before the fix the first call here ends the interpreter.
_PROBE = """
import importlib.util, json, sys
import numpy as np

spec = importlib.util.spec_from_file_location(sys.argv[1], sys.argv[2])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
cls = getattr(mod, sys.argv[3])

def uses(h):
    x = np.ones(4, np.float32)
    out = {}
    for name in dir(cls):
        if name.startswith("__") or name == "close":
            continue
        got = []
        for args in ((), (4,), (x,), (x, 1.0), (x, x.copy()),
                     (x, x.copy(), 1.0, 1.0)):
            try:
                a = getattr(h, name)
                got.append("ran" if not callable(a) else repr(a(*args)))
            except Exception as e:
                got.append(f"{type(e).__name__}: {e}")
        out[name] = got
    return out

fresh = cls.__new__(cls)
shut = cls(8)
shut.close()
res = {"fresh": uses(fresh), "closed": uses(shut)}
fresh.close()
fresh.__init__(8)
fresh.push(np.ones(3, np.float32))
res["after"] = len(fresh.pop(3))
print(json.dumps(res))
"""


def test_every_use_is_refused(tmp_path: Path) -> None:
    ring = _build_ring_so(tmp_path)
    mod = ring if hasattr(ring, "__file__") else sys.modules[ring.__module__]
    names = [
        n for n, o in vars(mod).items()
        if isinstance(o, type) and hasattr(o, "pop")
    ]  # fmt: skip
    assert len(names) == 1, names
    r = subprocess.run(
        [sys.executable, "-c", _PROBE, mod.__name__, mod.__file__, names[0]],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    res = json.loads(r.stdout)
    assert res["after"] == 3
    closed = f"RuntimeError: {names[0]} is closed"
    assert res["fresh"] == res["closed"]
    assert sum(closed in got for got in res["fresh"].values()) > 5, res
