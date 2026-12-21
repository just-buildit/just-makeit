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

---

## 1. Scaffold a streamable blockwise producer

```sh
just-makeit new stream_blockwise_demo
cd stream_blockwise_demo

# The object: finite state (total samples, current position), no step().
just-makeit object drainer \
    --arg-type void \
    --return-type "float _Complex" \
    --mutable \
    --streamable \
    --variable-output \
    --state total:int32_t:20 \
    --state pos:int32_t:0
```

The flags that matter:

| Flag                  | Effect                                                                                               |
| --------------------- | ---------------------------------------------------------------------------------------------------- |
| `--variable-output`   | Add a `run(n) -> array` method whose output length is decided at call time (the blockwise producer). |
| `--streamable`        | Generate `stream()` / `__iter__`. With a `variable_output` method present, it drives that method.    |
| `--mutable`           | `run()` advances `pos` in place as the source drains.                                                |
| `--state total:int32_t:20` | Total samples this source will ever emit.                                                       |
| `--state pos:int32_t:0`    | How many have been emitted so far.                                                              |

`--variable-output` makes the object a generator: each `run(n)` allocates a
NumPy-owned array, lets the kernel fill it, and returns it trimmed to the count
produced. `--streamable` notices the `variable_output` method and picks it as the
stream producer (it wins over the built-in `steps`), so `stream()` calls `run`
block by block and stops the moment it returns an empty block.

---

## 2. Implement the producer

A `--variable-output` method generates two stubs in
`native/src/drainer/drainer_core.c`: `stream_blockwise_demo_drainer_run_max_out()` (the upper bound
on output size) and `stream_blockwise_demo_drainer_run()` (the producer itself). Fill them in.

The bound — one call can at most return the whole remaining source:

```c
/* Implement in native/src/drainer/drainer_core.c — replace the generated stub.
 *
 * Worst-case output for one call: the whole remaining source, independent of
 * the requested count n. The binding uses this to size the NumPy array it
 * allocates for each call.
 */
size_t
stream_blockwise_demo_drainer_run_max_out (
    stream_blockwise_demo_drainer_state_t *state, size_t n)
{
  (void)n;
  return (size_t)state->total;
}
```

The producer — emit up to `n` samples, advance `pos`, and return the count:

```c
/* Implement in native/src/drainer/drainer_core.c — replace the generated stub.
 *
 * Emit up to n of the remaining samples as an ascending complex ramp, advance
 * pos, and return the count. The empty return once drained (pos == total) is
 * what makes stream() terminate.
 */
size_t
stream_blockwise_demo_drainer_run (
    stream_blockwise_demo_drainer_state_t *state, size_t n,
    float _Complex *out)
{
  int32_t avail = state->total - state->pos;
  if (avail < 0)
    avail = 0;
  size_t k = (size_t)avail < n ? (size_t)avail : n;
  for (size_t i = 0; i < k; i++)
    out[i] = (float _Complex) (float)(state->pos + (int32_t)i);
  state->pos += (int32_t)k;
  return k;
}
```

That is all the C. The NumPy-owned array each `run()` returns and the
`stream()` / `__iter__` iterator are generated around these two functions.
(Both are spliced into the build and run by the example's test, so what you
read here is exactly what compiles.)

One more edit gives the generated class a real docstring instead of the
generic `Drainer component.` fallback. In the sacred
`native/inc/stream_blockwise_demo/drainer/drainer_core.h`, replace the
scaffold's `@brief Create a drainer instance.` above
`stream_blockwise_demo_drainer_create()` with your own sentence, then
re-derive the stub from it:

```sh
just-makeit apply      # drainer.pyi's class docstring now reads your @brief
```

---

## 3. Build and stream from Python

```sh
make              # build; the .so lands in src/stream_blockwise_demo/
pip install -e .  # editable install: points Python at src/ (compiles nothing)
```

Now drive the generated iterator:

```python
"""Drive the generated stream() / __iter__ on the finite drainer."""

import numpy as np

from stream_blockwise_demo import Drainer

# stream(8) over total=20 yields blocks of 8, 8, 4, then stops on the empty
# (drained) block. Every block is an independent NumPy-owned array, so they
# can be collected directly -- no copy needed.
d = Drainer(total=20, pos=0)
collected = list(d.stream(8))
print("drained in blocks:", [b.shape[0] for b in collected])
assert [b.shape for b in collected] == [(8,), (8,), (4,)]
assert collected[0].dtype == np.complex64
assert np.array_equal(
    np.concatenate(collected).real, np.arange(20, dtype=np.float32)
)

# count caps the iteration no matter how much source is left.
d = Drainer(total=20, pos=0)
first = next(d.stream(8, count=1))
print("count=1 -> one block of", first.shape[0])
assert first.shape == (8,)

# on_block(b) fires after each consumed block (post-yield).
d = Drainer(total=20, pos=0)
sizes: list[int] = []
for _ in d.stream(8, on_block=lambda b: sizes.append(len(b))):
    pass
print("on_block sizes:", sizes)
assert sizes == [8, 8, 4]

# iter(drainer) uses the default block (1024 >= the 20 remaining), so the whole
# source comes back as one block, then drains.
d = Drainer(total=20, pos=0)
blocks = [b.copy() for b in d]
print("__iter__ blocks:", [b.shape[0] for b in blocks])
assert len(blocks) == 1 and blocks[0].shape == (20,)

print("stream_blockwise demo: OK")
```

What the one `--streamable` flag bought you:

- **`stream(block, *, count=None, on_block=None)`** — yields `NDArray` blocks
  from `run(block)` until it returns an empty block (drained), or until `count`
  blocks have been yielded.
- **`on_block(block)`** — runs *after* each block is yielded and consumed; the
  seam for pacing, back-pressure, or progress.
- **`__iter__`** — `for blk in drainer:` uses the default block size.

### Blocks are independent

A `variable_output` producer allocates a NumPy-owned array per call, so every
block a stream yields owns its own memory. Collecting them needs no copy:

```python
chunks = list(drainer.stream(8))   # safe: each block is independent
whole = np.concatenate(chunks)
```

!!! note "This used to require a copy"

    Earlier versions returned a view into a buffer the object reused, so
    blocks aliased each other and `list(...)` silently gave you the last block
    N times. That reuse was removed in gh-604 — see [Array memory
    ownership](../memory-ownership.md).

`on_block` fires *after* the yield, so a pacing hook can account for the
consumer's time. A *source* producer (`steps`) behaves the same — see the
`stream_source` example.
