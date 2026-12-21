# accumulator example

Two running accumulators in a shared Python extension module — `AccF32`
(single-precision float) and `AccCf64` (double-precision complex) — built with
just-makeit from scratch.

An accumulator is the simplest stateful DSP primitive: push samples in, read
the running total out, reset when done.  This example is intentionally
straightforward so you can focus on the jm workflow rather than on the
algorithm.

| Type     | C type          | Python dtype        | Precision  |
| -------- | --------------- | ------------------- | ---------- |
| `AccF32` | `float`         | `np.float32`        | 32-bit     |
| `AccCf64`| `double _Complex`| `np.complex128`     | 128-bit    |

Both live in a shared `accumulator` subpackage:

```python
from my_acc.accumulator import AccF32, AccCf64
```

## TL;DR — see it work first

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
just-makeit example accumulator
# accumulator: all checks passed
```

## Prerequisites

On Linux, macOS and WSL, with jrx, the recommended way
([getting jrx](https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit),
just-runit 0.19.0 or newer):

```sh
jrx just-makeit:install
```

Run in a project's root, it installs into that project's `.venv`; anywhere else, if `jm` is not found in a new shell, run `jrx update-path` once.

Or with the curl installer, sourced, which also activates the venv
in this shell:

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
```

Pass a path to put the venv somewhere else:

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh) -- ~/my-venv
```

Or with `pip`, which installs just-makeit and then the build toolchain
and a venv, printing the line that activates it:

```sh
pip install just-makeit && just-makeit install-deps
```

On Windows, from PowerShell (see
[Building on Windows](../windows.md)):

```powershell
irm https://just-buildit.github.io/just-makeit/install.ps1 | iex
```
