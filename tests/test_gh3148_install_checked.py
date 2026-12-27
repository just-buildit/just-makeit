"""gh-3148: the installers install the just-makeit they were told to.

``JM_VERSION`` names a release and ``JM_SHA256`` the wheel it must be;
anything else is refused with the venv left as it was. And where Python has
no ensurepip, both installers piped ``get-pip.py`` into python, whatever that
site served: they now run one pip wheel, checked against a SHA-256.

Every case RUNS install.sh offline. The index is a directory of wheels made
here (``PIP_FIND_LINKS``), and pip for the bootstrap is a stand-in made here,
since a Python may bundle none. install.ps1's half is in ``tests/install-ps1.windows.ps1``.

GATE: a wheel with another hash is refused and the venv keeps what it had;
      the named one installs, and a second run finds it current; a pip that
      is not the expected file is not run; and the two installers carry the
      same copy of that code.
GATE: Python imports nothing from the folder an installer is run in.
GATE: a release attaches both installers, which is what gives each a
      SHA-256 on its GitHub page.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest
from _installers import INSTALL_DEPS, INSTALL_SH, ROOT, functions

INSTALL_PS1 = ROOT / "install.ps1"

BASH = shutil.which("bash")
posix = pytest.mark.skipif(
    not BASH or sys.platform == "win32", reason="install.sh is POSIX bash"
)


def _wheel(where: Path, name: str, version: str) -> str:
    """Write a wheel holding ``name.__version__``; its SHA-256."""
    path = where / f"{name}-{version}-py3-none-any.whl"
    info = f"{name}-{version}.dist-info"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{name}/__init__.py", f"__version__ = {version!r}\n")
        z.writestr(
            f"{info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        z.writestr(
            f"{info}/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        z.writestr(f"{info}/RECORD", "")
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def install(tmp_path):
    """``install(**env)`` runs install.sh; ``.sums`` are the wheels' hashes."""
    index = tmp_path / "index"
    index.mkdir()
    _wheel(index, "numpy", "1.0.0")
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    for tool in ("cmake", "cc", "pkg-config", "patchelf"):
        (stubs / tool).write_text(
            "#!/bin/sh\necho cmake version 3.99.0\n", encoding="utf-8"
        )
        (stubs / tool).chmod(0o755)
    venv = tmp_path / "venv"
    # Every run starts in somebody else's project, whose files Python would
    # import first: modules that vouch for any hash, and a just-makeit that
    # claims to be the wheel asked for.
    here = tmp_path / "project"
    here.mkdir()
    ran = tmp_path / "ran"
    for name in ("hashlib", "json", "pathlib", "numpy", "venv", "pip"):
        (here / f"{name}.py").write_text(
            f"open({str(ran)!r}, 'a').write({name!r})\nraise SystemExit(0)\n",
            encoding="utf-8",
        )

    def run(**env):
        info = here / "just_makeit-1.0.0.dist-info"
        info.mkdir(exist_ok=True)
        (info / "METADATA").write_text(
            "Metadata-Version: 2.1\nName: just-makeit\nVersion: 1.0.0\n",
            encoding="utf-8",
        )
        digest = env.get("JM_SHA256", "").lower()
        (info / "direct_url.json").write_text(
            json.dumps({"archive_info": {"hash": f"sha256={digest}"}}),
            encoding="utf-8",
        )
        res = subprocess.run(
            [BASH, str(INSTALL_SH), str(venv)],
            cwd=here,
            env={
                "HOME": str(tmp_path),
                "PATH": f"{stubs}:/usr/bin:/bin",
                "PYTHON": sys.executable,
                "PIP_NO_INDEX": "1",
                "PIP_FIND_LINKS": str(index),
                "TERM": "dumb",
                **env,
            },
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
        assert not ran.exists(), f"ran {ran.read_text(encoding='utf-8')}.py"
        return res

    run.sums = {v: _wheel(index, "just_makeit", v) for v in ("1.0.0", "2.0.0")}
    run.venv = venv
    return run


def _current(res) -> bool:
    """Did install.sh find just-makeit itself, not a tool, current?"""
    line = [x for x in res.stdout.splitlines() if " just-makeit " in x][0]
    return "already installed" in line


def _installed(venv: Path) -> str:
    code = (
        "from importlib.metadata import version as v; print(v('just-makeit'))"
    )
    return subprocess.run(
        [str(venv / "bin" / "python"), "-c", code],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@posix
def test_only_the_named_wheel_is_installed(install):
    good = {"JM_VERSION": "1.0.0", "JM_SHA256": install.sums["1.0.0"].upper()}
    res = install(**good)
    assert res.returncode == 0, res.stdout + res.stderr
    assert _installed(install.venv) == "1.0.0"

    # Refused: the hash of another release, and the venv is not touched.
    mark = install.venv / "mark"
    mark.touch()
    res = install(JM_VERSION="2.0.0", JM_SHA256=install.sums["1.0.0"])
    assert res.returncode != 0
    assert "is not the file JM_SHA256 names" in res.stderr
    assert _installed(install.venv) == "1.0.0"
    assert mark.exists()

    # The same request again finds it current; another version replaces it.
    assert _current(install(**good))
    assert mark.exists()
    assert install(JM_VERSION="v2.0.0").returncode == 0
    assert _installed(install.venv) == "2.0.0"
    # A release that is not there changes nothing either.
    res = install(JM_VERSION="9.9.9")
    assert res.returncode != 0
    assert _installed(install.venv) == "2.0.0"
    # The same version, but no record that it was that wheel: not current.
    res = install(JM_VERSION="2.0.0", JM_SHA256=install.sums["2.0.0"])
    assert "SHA-256 of just_makeit-2.0.0" in res.stdout


@posix
def test_an_upgrade_in_place_is_not_the_wheel_the_hash_named(install):
    only = {"JM_SHA256": install.sums["2.0.0"]}
    assert install(**only).returncode == 0
    assert _current(install(**only))
    index = install.venv.parent / "index"
    _wheel(index, "just_makeit", "3.0.0")
    subprocess.run(
        [str(install.venv / "bin" / "pip"), "install", "-qU", "--no-index"]
        + ["--find-links", str(index), "just-makeit"],
        check=True,
    )
    res = install(JM_VERSION="2.0.0", **only)
    assert res.returncode == 0, res.stderr
    assert _installed(install.venv) == "2.0.0"
    # With the hash alone, 3.0.0 is not taken for the wheel it names.
    subprocess.run(
        [str(install.venv / "bin" / "pip"), "install", "-qU", "--no-index"]
        + ["--find-links", str(index), "just-makeit"],
        check=True,
    )
    assert not _current(install(**only))


@posix
@pytest.mark.parametrize(
    "env, says",
    [
        ({"JM_VERSION": "../x"}, "is not a version"),
        ({"JM_VERSION": "1.0.0 numpy"}, "is not a version"),
        ({"JM_SHA256": "abc"}, "is not a SHA-256"),
        ({"JM_SHA256": ""}, "JM_SHA256 is empty"),
    ],
)
def test_what_is_not_a_version_or_a_hash_is_refused(install, env, says):
    res = install(**env)
    assert res.returncode != 0
    assert says in res.stderr
    assert not install.venv.exists()


NAMES = ("_bootstrap_pip", "_jm_sha256_is")
CONSTANTS = ("_JM_PIP_URL=", "_JM_PIP_SHA256=")


def _constants(script: Path) -> "list[str]":
    lines = script.read_text(encoding="utf-8").splitlines()
    return [x for x in lines if x.startswith(CONSTANTS)]


def test_both_installers_carry_the_same_copy():
    a, b = functions(INSTALL_SH), functions(INSTALL_DEPS)
    for name in NAMES:
        assert a[name] == b[name]
    assert len(_constants(INSTALL_SH)) == len(CONSTANTS)
    assert _constants(INSTALL_SH) == _constants(INSTALL_DEPS)
    for script in (INSTALL_SH, INSTALL_DEPS):
        assert "bootstrap.pypa.io" not in script.read_text(encoding="utf-8")


SH_CALL = r"""(python|PYTHON|\$py|\$1)\}?" +(-|"\$\{whl)"""
PS_CALL = r"""@\('-[cmI]'|@pyArgs -|^ +(-I )?-m pip"""


@pytest.mark.parametrize(
    "script, call",
    [(INSTALL_SH, SH_CALL), (INSTALL_DEPS, SH_CALL), (INSTALL_PS1, PS_CALL)],
)
def test_no_python_call_imports_from_the_current_folder(script, call):
    text = script.read_text(encoding="utf-8")
    calls = [x for x in text.splitlines() if re.search(call, x)]
    assert len(calls) > 5
    assert not [x for x in calls if "-I" not in x]


@posix
@pytest.mark.parametrize("good", [True, False])
def test_pip_is_run_only_when_it_is_the_expected_file(tmp_path, good):
    wheel = tmp_path / "pip-0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as z:
        z.writestr(
            "pip/__main__.py",
            "import pathlib, sys\n"
            "to = pathlib.Path(sys.executable).parent / 'pip'\n"
            "to.write_text(' '.join(sys.argv[1:]), encoding='utf-8')\n",
        )
    venv = tmp_path / "venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True
    )
    curl = tmp_path / "curl"
    curl.write_text(f'#!/bin/sh\ncp "{wheel}" "$3"\n', encoding="utf-8")
    curl.chmod(0o755)
    digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
    fns = functions(INSTALL_SH)
    code = "\n".join(
        [
            "set -euo pipefail",
            'die() { echo "$*" >&2; exit 1; }',
            f"_JM_PIP_URL=https://example.com/{wheel.name}",
            f"_JM_PIP_SHA256={digest if good else '0' * 64}",
            *(fns[n] for n in NAMES),
            f'_bootstrap_pip "{venv}/bin/python"',
        ]
    )
    res = subprocess.run(
        [BASH, "-c", code],
        env={**os.environ, "PATH": f"{tmp_path}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert (res.returncode == 0) is good, res.stderr
    ran = venv / "bin" / "pip"
    assert ran.exists() is good
    if good:
        assert ran.read_text(encoding="utf-8").startswith("install ")
    if not good:
        assert "it was not run" in res.stderr


def test_a_release_attaches_both_installers():
    text = (ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )
    assert 'gh release create "${RELEASE_TAG}" install.sh install.ps1' in text
