# Stream blockwise example

A **blockwise** producer pulls a block of samples per call and returns however
many it had — a short or empty block once the source runs dry. The classic
shape is a `--variable-output` method: `run(n) -> array`. Mark the object
`--streamable` and just-makeit drives that method with a Pythonic iterator that
**stops on its own when the source drains**, so instead of:

```python
while len(block := decoder.run(4096)):
    consume(block)
```

you write:

```python
for block in decoder.stream(4096):
    consume(block)
```

This example builds a finite "drainer" — a source of exactly `total` complex
samples that empties as you pull it — marks it streamable, and shows the drain,
`count`, `on_block`, and `__iter__`, and why collecting the blocks needs no
copy.

## TL;DR — see it work first

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
just-makeit example stream_blockwise
# stream_blockwise: PASSED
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
