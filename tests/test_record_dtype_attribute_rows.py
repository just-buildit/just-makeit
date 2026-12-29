"""Rows of a ``record_dtype`` array read with a dot: ``rows[0].n``.

The dtype jm builds has ``numpy.record`` as its row type, so a field reads
as ``row.n`` as well as ``row["n"]``. Built and called, because only a
running numpy settles what a dtype does:

* both spellings read the same value, through the kernel's own layout
  (a padded struct);
* the array is still a plain ``ndarray``, and its dtype equals the same
  fields without ``numpy.record``, in both directions;
* the input direction takes both kinds and still refuses other fields;
* a field named like an attribute a numpy scalar has is read with
  brackets, as the docs say.

And a project an earlier jm generated gets it from `jm apply`.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from _jmrun import run_cli

_SRC = str(Path(__file__).resolve().parent.parent / "src")

_CALL = """
import numpy as np
from demo.link import Tlm
t = Tlm()
rows = t.read(3)
plain = np.dtype({"names": rows.dtype.names,
                  "formats": [rows.dtype[n] for n in rows.dtype.names],
                  "offsets": [rows.dtype.fields[n][1]
                              for n in rows.dtype.names],
                  "itemsize": rows.dtype.itemsize})
assert plain.type is np.void and rows.dtype.type is np.record
assert type(rows) is np.ndarray
assert plain == rows.dtype and rows.dtype == plain
assert rows.dtype.itemsize == 16, rows.dtype
assert [r.at for r in rows] == [r["at"] for r in rows] == [10, 11, 12]
assert rows["at"].tolist() == [10, 11, 12]
assert rows["flags"].tolist() == [7, 7, 7]
assert rows[0]["flags"] == 7 and rows[0].flags is not rows[0]["flags"]
assert not isinstance(rows[0].flags, np.integer)
assert t.push(rows) == 33
assert t.push(rows.astype(plain)) == 33
try:
    t.push(np.zeros(3, dtype=[("other", "<u8")]))
except TypeError:
    print("ok")
"""


def _jm(root: Path, *args: str) -> str:
    r = run_cli(*args, cwd=root)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    _jm(tmp_path, "new", "demo", "--no-c-prefix")
    root = tmp_path / "demo"
    _jm(root, "module", "link")
    _jm(root, "object", "tlm", "--module", "link")
    _jm(
        root,
        *("record", "tlm", "rec_t"),
        *("--field", "flags:uint8_t", "--field", "at:uint64_t"),
    )
    _jm(
        root,
        *("method", "tlm", "read", "--module", "link", "--arg-type", "void"),
        *("--variable-output", "--record-dtype", "rec_t"),
    )
    _jm(
        root,
        *("method", "tlm", "push", "--module", "link"),
        *("--arg-type", "rec_t[]", "--return-type", "uint64_t"),
    )
    return root


def _sub(path: Path, old: str, new: str) -> None:
    text = path.read_text(encoding="utf-8")
    assert text.count(old) == 1, f"{old!r} in {path}:\n{text}"
    path.write_text(text.replace(old, new), encoding="utf-8")


@pytest.mark.skipif(not shutil.which("cmake"), reason="needs a C toolchain")
def test_both_spellings_read_the_same_field(proj: Path) -> None:
    _sub(
        next(proj.rglob("tlm_core.h")),
        "/**\n * @brief Tlm state.",
        "typedef struct {\n    uint8_t flags;\n    uint64_t at;\n} rec_t;\n\n"
        "/**\n * @brief Tlm state.",
    )
    core = next(proj.rglob("tlm_core.c"))
    _sub(
        core,
        "    (void)state; (void)n;\n    return 0; /* placeholder */",
        "    (void)state;\n    return n;",
    )
    _sub(
        core,
        "    (void)state;\n    (void)n;\n    (void)out;\n"
        "    return 0; /* placeholder */",
        "    (void)state;\n"
        "    for (size_t i = 0; i < n; i++)\n"
        "        out[i] = (rec_t){ .flags = 7, .at = 10 + i };\n"
        "    return n;",
    )
    _sub(
        core,
        "    (void)state; (void)x; (void)x_len;\n    return (uint64_t)0U;",
        "    (void)state;\n    uint64_t sum = 0;\n"
        "    for (size_t i = 0; i < x_len; i++) sum += x[i].at;\n"
        "    return sum;",
    )
    env = {**os.environ, "PYTHONPATH": _SRC}
    built = subprocess.run(
        [
            sys.executable,
            "-c",
            "from pathlib import Path; from just_makeit import _build;"
            "r=Path('.').resolve(); _build._ensure_built(r, r / 'build')",
        ],
        cwd=proj,
        env=env,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert built.returncode == 0, built.stdout + built.stderr
    r = subprocess.run(
        [sys.executable, "-c", _CALL],
        cwd=proj,
        env={**os.environ, "PYTHONPATH": str(proj / "src")},
        capture_output=True,
        text=True,
    )
    assert (r.returncode, r.stdout) == (0, "ok\n"), r.stdout + r.stderr


def test_apply_brings_it_to_a_fragment_an_earlier_jm_wrote(
    proj: Path,
) -> None:
    ext = next(proj.rglob("link_ext_tlm.c"))
    now = ext.read_text(encoding="utf-8")
    # One builder for each method that speaks the record: `read` and `push`.
    new = "PyArray_DescrConverter(pair, &out)"
    assert now.count(new) == 2
    old = now.replace(new, "PyArray_DescrConverter(spec, &out)")
    ext.write_text(old, encoding="utf-8")
    out = _jm(proj, "apply")
    assert "record dtype Tlm_read_get_dtype" in out, out
    assert ext.read_text(encoding="utf-8") == now
