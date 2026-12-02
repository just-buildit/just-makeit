# running_stats example

Welford's online algorithm — streaming mean and variance over any sequence of
real-valued samples.  Useful anywhere you need live statistics without storing
the full dataset: monitoring, data pipelines, scientific computing, control loops.

Follow along to scaffold, implement, build, and use it yourself.

## TL;DR — see it work first

```sh
. <(curl -fsSL https://just-buildit.github.io/just-makeit/install.sh)
just-makeit example running_stats
# running_stats: PASSED
```

## Prerequisites

With jbx, the recommended way on every platform
([getting jbx](https://just-buildit.github.io/just-bashit/just-runit/#getting-just-runit)):

```sh
jbx just-makeit:install
```

Run in a project's root, it installs into that project's `.venv`; anywhere else, if `jm` is not found in a new shell, run `jbx update-path` once.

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

On Windows, from PowerShell without jbx (see
[Building on Windows](../windows.md)):

```powershell
irm https://just-buildit.github.io/just-makeit/install.ps1 | iex
```

---

## 1. Scaffold

```sh
just-makeit new my_stats \
    --object running_stats \
    --state "n:int32_t:0" \
    --state "mean:double:0.0" \
    --state "m2:double:0.0"
```

Three state variables — all zero by default, so `RunningStats()` needs no arguments:

| Name   | Type      | Role                                |
| ------ | --------- | ----------------------------------- |
| `n`    | `int32_t` | Sample count                        |
| `mean` | `double`  | Running mean (Welford)              |
| `m2`   | `double`  | Sum of squared deviations (Welford) |

Variance = `m2 / n` (population variance; `m2 / (n - 1)` is the sample
variance).

---

## 2. Implement

Open `native/inc/my_stats/running_stats/running_stats_core.h` and replace the stub.
The algorithm mutates state, so the signature changes from `const` to mutable.
The real part of the input is the sample value; the return packs `mean` into
the real part and population variance into the imaginary part:

```c
// before
static inline float _Complex my_stats_running_stats_step (
    const my_stats_running_stats_state_t *state, float _Complex x)
{
  (void)state; /* TODO: implement using state variables */
  return (float _Complex)x;
}
```

```c
// base — Welford's online algorithm (mean + variance only)
// Input:  real part = new sample (imaginary part ignored)
// Output: real = current mean, imag = population variance (m2 / n)
static inline float _Complex my_stats_running_stats_step (
    my_stats_running_stats_state_t *state, float _Complex x)
{
  double sample = (double)crealf (x);
  state->n++;
  double delta = sample - state->mean;
  state->mean += delta / (double)state->n;
  double delta2 = sample - state->mean;
  state->m2 += delta * delta2;
  double var = (state->n > 0) ? state->m2 / (double)state->n : 0.0;
  return (float)state->mean + (float)var * I;
}
```

---

## 3. Build and test

```sh
make
make test
```

---

## 4. Try it from Python

```sh
pip install -e .
```

```python
import numpy as np
from my_stats import RunningStats

# All defaults are 0 — no arguments needed
s = RunningStats()

# Classic Welford test dataset: mean=5, variance=4
data = np.array([2, 4, 4, 4, 5, 5, 7, 9], dtype=np.complex64)
for x in data:
    y = s.step(x)

print(f"n:        {s.get_n()}")  # 8
print(f"mean:     {s.get_mean():.4f}")  # 5.0000
print(f"variance: {y.imag:.4f}")  # 4.0000  (packed into imag of last step)

# reset and try a single-pass block via steps()
s.reset()
y_all = s.steps(data)
print(f"final mean from steps(): {y_all[-1].real:.4f}")  # 5.0000
print(f"final var  from steps(): {y_all[-1].imag:.4f}")  # 4.0000
```

---

## 5. Try it from C

After `make`, the combined shared library is at `build/libmy_stats.so`.

```c
// demo.c
#include "my_stats/running_stats/running_stats_core.h"
#include <complex.h>
#include <stdio.h>

int
main (void)
{
  my_stats_running_stats_state_t *s
      = my_stats_running_stats_create (0, 0.0, 0.0);

  float data[] = { 2, 4, 4, 4, 5, 5, 7, 9 };
  float _Complex y;
  for (int i = 0; i < 8; i++)
    y = my_stats_running_stats_step (s, data[i] + 0.0f * I);

  printf ("n:        %d\n", my_stats_running_stats_get_n (s)); /* 8     */
  printf ("mean:     %.4f\n",
          my_stats_running_stats_get_mean (s));    /* 5.0000 */
  printf ("variance: %.4f\n", (double)cimagf (y)); /* 4.0000 */

  my_stats_running_stats_reset (s);
  printf ("after reset: n=%d mean=%.1f\n", my_stats_running_stats_get_n (s),
          my_stats_running_stats_get_mean (s)); /* n=0 mean=0.0 */

  my_stats_running_stats_destroy (s);
  return 0;
}
```

```sh
gcc -O2 -std=c99 -Inative/inc demo.c \
    -Lbuild -lmy_stats -Wl,-rpath,build \
    -lm -o demo && ./demo
```

---

## 6. Add more state

Track the min and max alongside the running statistics:

```sh
just-makeit add --force --state "min_val:double:0.0" --state "max_val:double:0.0"
make test
```

State is *structural*: `add` rewrites the `my_stats_running_stats_state_t` struct and
the `create()` / `reset()` lifecycle, so it rebuilds the object from the
manifest and merges the change into your sources: your
`my_stats_running_stats_step()` stays as you wrote it, and `create()` /
`reset()` take the new fields. `add` asks before it rebuilds; `--force`
skips the prompt. Now extend the algorithm to use the new `min_val` /
`max_val` fields, by re-running the implement step with the full version:

```c
// after — Welford's online algorithm + running min/max
// Input:  real part = new sample (imaginary part ignored)
// Output: real = current mean, imag = population variance (m2 / n)
// State:  min_val / max_val track the smallest / largest sample seen so far.
static inline float _Complex my_stats_running_stats_step (
    my_stats_running_stats_state_t *state, float _Complex x)
{
  double sample = (double)crealf (x);
  state->n++;
  double delta = sample - state->mean;
  state->mean += delta / (double)state->n;
  double delta2 = sample - state->mean;
  state->m2 += delta * delta2;
  if (state->n == 1 || sample < state->min_val)
    state->min_val = sample;
  if (state->n == 1 || sample > state->max_val)
    state->max_val = sample;
  double var = (state->n > 0) ? state->m2 / (double)state->n : 0.0;
  return (float)state->mean + (float)var * I;
}
```

---

## 7. Give the Python class a real docstring

The header is the single source of truth for docs, so replacing the scaffold's
boilerplate `@brief` on `my_stats_running_stats_create()` with a one-line description
turns the generated `.pyi` class summary from the generic
`"RunningStats component."` into a sentence that says what the object does:

```python
"""Enrich the sacred ``running_stats_core.h`` header with a real Doxygen
``@brief`` so the generated ``.pyi`` class docstring reads as a sentence.

The header is the single source of truth for documentation: ``jm`` parses the
``/** ... */`` comment on ``my_stats_running_stats_create()`` and turns its ``@brief``
into the summary line of the Python class docstring. Straight off the scaffold
that summary is the generic ``"RunningStats component."``; replacing the
boilerplate ``@brief`` with a one-line description of what the object *does*
gives the class a proper summary. A follow-up ``jm apply`` re-derives the
``.pyi`` from the edited header.

This is a *light* enrichment: ``running_stats`` exposes only auto-generated
state accessors (``get_mean`` / ``get_min_val`` / ...), no hand-written named
method, so there is nothing to hang a runnable ``@code`` doctest on — the class
summary is the whole win.

Usage, from the project root (STEPS is this example's .steps/ directory
inside the installed just-makeit; the README shows how to set it):
    python3 "$STEPS/07_doxygen.py"
"""

from __future__ import annotations

import pathlib
import re

from just_makeit import _csym  # gh-1591: the derived symbol stem
import sys

OBJ = "running_stats"
# One-line summary of the object, dropped in as create()'s @brief. jm lifts it
# verbatim into the `.pyi` class docstring's summary line.
CREATE_BRIEF = (
    "Streaming mean, variance, and running min/max via Welford's "
    "online algorithm."
)


def _enrich() -> None:
    header = pathlib.Path("native/inc/my_stats") / OBJ / f"{OBJ}_core.h"
    text = header.read_text(encoding="utf-8")

    # Replace jm's trivial scaffold brief on <obj>_create with a real one. The
    # scaffold block carries boilerplate @param/@return/@note; collapsing it to
    # a bare @brief keeps the enrichment to the class summary alone (the
    # Parameters section of the .pyi still derives from the state fields).
    scaffold_re = re.compile(
        rf"/\*\*\n \* @brief Create a {OBJ} instance\..*?"
        rf"(?={_csym.stem(header, OBJ)}_state_t \*{_csym.stem(header, OBJ)}_create)",
        re.DOTALL,
    )
    new_create = f"/**\n * @brief {CREATE_BRIEF}\n */\n"
    text, n = scaffold_re.subn(new_create, text, count=1)
    if n != 1:
        print(
            f"ERROR: {OBJ} create() scaffold brief not found", file=sys.stderr
        )
        sys.exit(1)

    header.write_text(text, encoding="utf-8")
    print(f"enriched {header}")


if __name__ == "__main__":
    _enrich()
```

The script ships with just-makeit, in this example's `.steps/` directory.
Run it from the project root by that path; `jm apply` then re-derives the
`.pyi` from the edited header:

```sh
STEPS="$(python3 -c 'import just_makeit, pathlib; print(pathlib.Path(just_makeit.__file__).parent / "examples/running_stats/.steps")')"
python3 "$STEPS/07_doxygen.py"
just-makeit apply
```
