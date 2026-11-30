"""gh-3010: mypy reads every stub over a cross-module ``object`` reference.

The mypy face of ``test_gh3010_stub_names.py``, over the same project. Split
out because it needs mypy, a dev group tool, so it runs on the
PROJECT_ENV_TESTS path (Makefile); mypy is imported unconditionally, so an
absent one fails loudly.
"""

from __future__ import annotations

import sys
from pathlib import Path

from mypy import api as mypy_api

sys.path.insert(0, str(Path(__file__).parent))

from test_gh3010_stub_names import PKG, build  # noqa: E402


def test_every_stub_type_checks(tmp_path: Path, monkeypatch):
    src = build(tmp_path) / "src"
    stubs = sorted(str(p) for p in (src / PKG).rglob("*.pyi"))
    assert len(stubs) >= 10, stubs
    monkeypatch.setenv("MYPYPATH", str(src))
    out, err, status = mypy_api.run(
        [
            "--no-incremental",
            "--cache-dir",
            str(tmp_path / ".mypy_cache"),
            "--explicit-package-bases",
            *stubs,
        ]
    )
    # Armed: mypy read the files; a usage error prints neither line.
    assert "Success" in out or "Found" in out, out + err
    assert status == 0, out + err
