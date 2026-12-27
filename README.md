<h1 id="__skip" align="center">
  <img src="https://raw.githubusercontent.com/just-buildit/just-makeit/main/docs/assets/logo-wordmark.png" alt="just-makeit" width="540">
</h1>

<!-- docs/index.md includes what is between the marks -->

<!-- --8<-- [start:badges] -->

<div align="center" markdown>

[![CI](https://github.com/just-buildit/just-makeit/actions/workflows/ci.yml/badge.svg)](https://github.com/just-buildit/just-makeit/actions/workflows/ci.yml)
[![Docs](https://github.com/just-buildit/just-makeit/actions/workflows/docs.yml/badge.svg)](https://github.com/just-buildit/just-makeit/actions/workflows/docs.yml)
[![codecov](https://codecov.io/gh/just-buildit/just-makeit/graph/badge.svg?token=29J7ACUITR)](https://codecov.io/gh/just-buildit/just-makeit)
[![PyPI](https://img.shields.io/pypi/v/just-makeit?logo=pypi&logoColor=white)](https://pypi.org/project/just-makeit/)
[![Python](https://img.shields.io/pypi/pyversions/just-makeit?logo=python&logoColor=white)](https://pypi.org/project/just-makeit/)
[![C99](https://img.shields.io/badge/C-99-informational?logo=c&logoColor=white)](https://just-buildit.github.io/just-makeit/c-library/)
[![C++11](https://img.shields.io/badge/C%2B%2B-11-informational?logo=cplusplus&logoColor=white)](https://just-buildit.github.io/just-makeit/c-library/)
[![MSVC ABI](https://img.shields.io/badge/MSVC_ABI-clang--cl-informational?logo=windows&logoColor=white)](https://just-buildit.github.io/just-makeit/windows/)
[![jrx](https://img.shields.io/badge/-jrx-1a3050?labelColor=0d1b2a&logo=data:image/svg+xml;base64,PHN2ZyB4bWxucz0iaHR0cDovL3d3dy53My5vcmcvMjAwMC9zdmciIHZpZXdCb3g9IjE0IDQ0IDE0MCAxMTIiPjxwYXRoIGQ9Ik0zMCA2MiBMODYgMTAwIEwzMCAxMzgiIGZpbGw9Im5vbmUiIHN0cm9rZT0iI2Y1OWUwYiIgc3Ryb2tlLXdpZHRoPSIxOCIgc3Ryb2tlLWxpbmVjYXA9InNxdWFyZSIgc3Ryb2tlLWxpbmVqb2luPSJtaXRlciIvPjxyZWN0IHg9IjEwNCIgeT0iMTI5IiB3aWR0aD0iNDAiIGhlaWdodD0iMTgiIGZpbGw9IiNmZmZmZmYiLz48L3N2Zz4K)](https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit)

</div>

<!-- --8<-- [end:badges] -->

Getting an algorithm right is paramount. Yet it's rarely the bottleneck.
Turning it into shippable code — a tested C library, a Python binding, a build
system, packaging, and a public C API that Rust or C++ can also link — is the
tedious, exacting work that repeats on every project.

`just-makeit new` scaffolds the whole thing in one command: core C library, thin
Python binding, CMake build system, and full test coverage — all passing before
you write a single line of your algorithm.

______________________________________________________________________

## Quickstart

**On Linux, macOS and WSL: jrx**, the recommended way. Without jrx yet,
[getting jrx](https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit) is one line first.
It needs just-runit 0.19.0 or newer: if you have only the older `jbx`, that
same line upgrades it.

```sh
jrx just-makeit:install
```

Run in a project's root, it installs into that project's `.venv`; anywhere else, if `jm` is not found in a new shell, run `jrx update-path` once.

A project's root is a directory holding `pyproject.toml` or
`just-makeit.toml`; there `jm` lives in the project's own venv, on your
`PATH` whenever that venv is, and jrx puts it on this shell's `PATH` at once.
Anywhere else jm goes into a per-user venv that survives a reboot, and on
Linux and macOS `install.sh` (below) links `jm` and jm's other commands into
`~/.local/bin`, beside jrx, saying so if that directory is not on your
`PATH`. On native Windows, use the PowerShell line below: jrx there does not
run jm's installer.

**Other ways.** `install-deps` installs cmake, a C compiler, pkg-config and,
on Linux, patchelf through your system package manager (only when one of
them is missing), then numpy and just-makeit into a Python venv, chosen by
the same rule (or pass your own path). Run
`just-makeit install-deps --help` for the full reference.

**curl (auto-installs dependencies, creates and activates venv):**

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh) [-- path]
```

Append `--check` to report what would change without installing anything, or
`--force` to reinstall just-makeit even when it is current.

**pip:**

```sh
pip install just-makeit && just-makeit install-deps [path]
```

**uv:**

```sh
uv tool install just-makeit && just-makeit install-deps [path]
```

**Windows PowerShell:**

```powershell
irm https://just-buildit.github.io/just-makeit/install.ps1 | iex
```

It installs jm into its own venv and puts it on this window's `PATH`; the
compiler is Visual Studio's clang-cl. See
[Building on Windows](https://just-buildit.github.io/just-makeit/windows/).

**Read the installer and check its SHA-256 first:**

<!-- --8<-- [start:check-installer] -->

Each [release on GitHub](https://github.com/just-buildit/just-makeit/releases/latest)
has the installers under Assets, with the SHA-256 of each beside it. On Linux
and macOS:

```sh
curl -fsSLO https://github.com/just-buildit/just-makeit/releases/latest/download/install.sh
less install.sh
sha256sum install.sh   # compare with the release page; macOS: shasum -a 256
. ./install.sh
```

On Windows:

```powershell
irm https://github.com/just-buildit/just-makeit/releases/latest/download/install.ps1 -OutFile install.ps1
notepad install.ps1
(Get-FileHash install.ps1).Hash   # compare with the release page
Get-Content -Raw install.ps1 | iex
```

To choose the just-makeit it installs, set `JM_VERSION` to a release and
`JM_SHA256` to the hash [PyPI](https://pypi.org/project/just-makeit/#files)
lists for its wheel. Anything else is refused. The hash is of just-makeit only;
what it depends on, such as numpy, comes from PyPI as usual.

<!-- --8<-- [end:check-installer] -->

**Docker (no install needed):**

```sh
docker run --rm -it ghcr.io/just-buildit/jm-examples-linux:latest
```

______________________________________________________________________

## Quick examples

**Simple standalone extension.** The same lines work on Linux, macOS and
Windows, with [uv](https://docs.astral.sh/uv/getting-started/installation/),
CMake and a C compiler, and nothing else to install:

<!-- docs/windows.md includes what is between the marks -->

<!-- --8<-- [start:try-it] -->

```sh
uvx just-makeit new my_project --object engine --state gain:double:1.0
cd my_project
uvx --with numpy just-makeit test
```

<!-- --8<-- [end:try-it] -->

With just-makeit installed, the shortest way on each platform:

- **Linux and macOS:**

    ```sh
    just-makeit new my_project --object engine --state gain:double:1.0
    cd my_project && make && make test
    ```

- **Windows:** see [Building on Windows](https://just-buildit.github.io/just-makeit/windows/),
    which also has the line that installs the compiler.

**Module subpackage — multiple types in one `.so`:**

```sh
just-makeit new my_filters --module filter
cd my_filters
just-makeit object fir    --module filter \
    --state "coeffs:float[16]" --state "delay:float _Complex[16]" --state "gain:float:1.0"
just-makeit object biquad --module filter \
    --arg-type float --return-type float \
    --state "b0:double:1.0" --state "b1:double:0.0" --state "a1:double:0.0"
make && make test
```

```python
from my_filters.filter import Fir, Biquad   # one .so, one import
```

______________________________________________________________________

## What you get

```
my_project/
├── native/
│   ├── inc/my_project/engine/engine_core.h   # public C API + inline step()
│   ├── src/engine/
│   │   ├── engine_core.c          # block processor + lifecycle
│   │   └── engine_ext.c           # thin Python binding
│   └── tests/test_engine_core.c   # CTest
├── src/my_project/
│   ├── engine.pyi                 # type stub
│   └── tests/test_engine.py       # pytest / unittest
├── cmake/my_project.pc.in         # pkg-config template
├── CMakeLists.txt
├── Makefile
├── just-makeit.toml
├── objects/engine.toml            # engine's manifest fragment
└── bootstrap.toml            # tool + system-dep manifest (jrx install-deps)
```

`bootstrap.toml` lists the system packages a build needs, per package manager.
[jrx](https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit)
installs them: `jrx install-deps -g dev` picks your OS's package manager.

______________________________________________________________________

## C API

```c
my_project_engine_state_t *my_project_engine_create(double gain);
void my_project_engine_destroy(my_project_engine_state_t *state);
void my_project_engine_reset(my_project_engine_state_t *state);

static inline float _Complex
my_project_engine_step(const my_project_engine_state_t *state,
                       float _Complex x);

void my_project_engine_steps(my_project_engine_state_t *state,
                             const float _Complex *input,
                             float _Complex *output, size_t n);

double my_project_engine_get_gain(const my_project_engine_state_t *state);
void my_project_engine_set_gain(my_project_engine_state_t *state, double val);
```

Every C symbol jm derives carries `[project] c_prefix`, which `jm new` sets to
the project name; `jm new --no-c-prefix` gives bare `engine_create`.

## Python API

```python
from my_project import Engine
import numpy as np

obj = Engine(gain=2.0)

y = obj.step(1.0 + 0.5j)

x = np.ones(1024, dtype=np.complex64)
y = obj.steps(x)          # allocates output ndarray
obj.steps(x, out=y)       # zero-copy

obj.set_gain(0.5)
obj.reset()

with Engine() as e:
    y = e.steps(x)
```

______________________________________________________________________

## Requirements

- Python 3.9+
- CMake ≥ 3.16
- A C99 compiler (GCC or Clang; on Windows, clang-cl — not MSVC's `cl.exe`)
- NumPy (runtime, for generated projects)

______________________________________________________________________

**[Full documentation →](https://just-buildit.github.io/just-makeit/)**

## Authors

Matthew T. Hunter, Ph.D. and Claude Code et al. (AI Assistance)
