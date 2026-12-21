# Async stream source example

This is the [`stream_source`](stream_source.md) example turned
asynchronous. A **source** generates samples from internal state; `--streamable`
already gives it a Pythonic `for blk in obj.stream(...)`. Adding
`--async-stream` *also* makes it work under `asyncio`:

```python
async for block in osc.stream(256):
    await sink.write(block)
```

`__anext__` runs each producer step in the running event loop's **default
executor**, so a `nogil` producer lets the loop keep serving other tasks while
the kernel computes — and on a drained source it raises `StopAsyncIteration`.
It is opt-in: a plain `--streamable` object stays sync-only.

This example builds the same free-running ramp oscillator, marks it
`--async-stream`, and drives it with `async for` (over `stream(...)` and over
the object itself), with the sync forms still available on the same type.

## TL;DR — see it work first

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
just-makeit example stream_source_async
# stream_source_async: PASSED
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
