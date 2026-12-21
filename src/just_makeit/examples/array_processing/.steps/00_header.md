# Array processing example

Every object just-makeit generates can process a block of samples in one call.
This example walks through the main ways the CLI exposes that capability, from
the free `steps()` that comes with every object to `--variable-output` batch
methods with multiple output streams.

Along the way, each section explains **who owns the memory**, **when it is
allocated**, and **what the Python caller can safely do with the returned array**.

Five patterns, five sections, then a sixth on documenting them. `--out-type`
and `--borrow` are covered in [Array memory ownership](../memory-ownership.md).

| #   | Pattern                                   | Output allocation                                                | Who owns it              |
| --- | ----------------------------------------- | ---------------------------------------------------------------- | ------------------------ |
| 1   | Auto-generated `steps()`                  | Per call (or zero if `out=` supplied)                            | Caller (numpy)           |
| 2   | `method` scalar stub + `method --batch`   | Per call (or zero if `out=` supplied)                            | Caller (numpy)           |
| 3   | `method --variable-output`                | Per call, sized by `_max_out(n_in)` (or zero if `out=` supplied) | Caller (numpy)           |
| 4   | `method --variable-output --multi-output` | Per call, one array per stream                                   | Caller (tuple of arrays) |
| 5   | `--arg-type type[]` (buffer primary arg)  | Caller supplies input buffer                                     | Caller (input)           |

All five patterns share a common rule: **inline `float[N]` state arrays in the
C struct require no heap allocation** — they are part of the struct itself.
Heap allocation only appears when the output size is not fixed at compile time.

## TL;DR — see it work first

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
just-makeit example array_processing
# array_processing: PASSED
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
