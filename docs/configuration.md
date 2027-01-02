# Configuration — just-makeit.toml

Every project scaffolded by `just-makeit new` contains a `just-makeit.toml`
file at the project root. It is the single source of truth for the project's
structure: what objects exist, what state they carry, what types and flags were
used, and how the build system is configured.

`just-makeit` reads this file before every `object`, `add`, `method`,
`property`, and `script` command — you never need to pass the project name or
repeat earlier choices on the command line.

______________________________________________________________________

## What is stored

| Category                                                          | Stored in TOML                                 |
| ----------------------------------------------------------------- | ---------------------------------------------- |
| Project name and version                                          | Yes                                            |
| Build system (`--build-system`)                                   | Yes                                            |
| Performance annotations (`--perf`)                                | Yes                                            |
| Test runner (`--pytest`, `--pytest-benchmark`)                    | Yes                                            |
| Objects and their state variables                                 | Yes                                            |
| `arg-type`, `return-type`, `--mutable`, `--no-state`, `--no-step` | Yes                                            |
| Constructor parameters (`--init-param`)                           | Yes                                            |
| Extra methods, properties, module-level functions                 | Yes                                            |
| Module subpackage structure                                       | Yes                                            |
| `--impl` / `--replace` lifted code                                | Only `jm object --impl create::` and `reset::` |

A lifted `--impl` body is spliced into the sacred source once and is **not**
written to the manifest, except the `create::` and `reset::` slots of
`jm object`, recorded as `create_impl` (gh-2959) and `reset_impl` (gh-2991).
To make another body re-stampable by `jm apply` / `jm regenerate`, declare it
there yourself: `impl` or `impl_file`, `destroy_impl` (or its `_file`), and
`replace` — see [lifecycle impl bodies](#component-lifecycle-impl-bodies).
Edits you make afterwards to the sacred `_core.c` are yours and live only in
source.

______________________________________________________________________

## Project layout and schema

After `just-makeit new my_project` followed by `just-makeit object engine`.
`just-makeit.toml` sits at the project root — every command reads it from
there, no flags required.

By default (the **fragment layout** — see [`jm new`](commands/scaffold.md)),
`just-makeit.toml` itself holds only `[project]` plus an `include` glob; each
object's and module's section lives in its own `objects/<name>.toml` /
`modules/<name>.toml` fragment instead of being inlined. The schema — every
key and table shown below — is identical either way; only which physical file
holds it changes. Pass `--no-fragments` to `jm new` to inline everything into
a single `just-makeit.toml`, as older projects (and the "combined schema" tab
below) do.

To read the manifest from a script, read the **merged** one, not the root
file: `just_makeit.load_manifest(root)` in Python, or
[`just-makeit manifest --json`](commands/build.md#just-makeit-manifest-json)
from anything else. Both return what every jm command works from, every
fragment included; a `tomllib` parse of `just-makeit.toml` alone sees no
object or module of a fragment-layout project.

=== "File tree"

    ```
    my_project/
    ├── just-makeit.toml
    ├── objects/
    │   └── engine.toml
    ├── CMakeLists.txt
    ├── CMakePresets.json
    ├── Makefile
    ├── pyproject.toml
    ├── bootstrap.toml
    ├── Doxyfile
    ├── zensical.toml
    ├── .clang-tidy
    ├── .gitattributes
    ├── .gitignore
    ├── README.md
    ├── benchmarks/
    │   └── history/
    │       └── .gitkeep
    ├── docs/
    │   ├── index.md
    │   └── api.md
    ├── cmake/
    │   ├── my_project-config.cmake.in
    │   └── my_project.pc.in
    ├── native/
    │   ├── inc/
    │   │   └── my_project/
    │   │       ├── my_project.h
    │   │       ├── clib_common.h
    │   │       ├── pyex_common.h
    │   │       └── engine/
    │   │           └── engine_core.h
    │   ├── src/
    │   │   ├── my_project_lib.c
    │   │   └── engine/
    │   │       ├── engine_core.c
    │   │       ├── engine_ext.c
    │   │       └── CMakeLists.txt
    │   ├── tests/
    │   │   ├── jm_test.h
    │   │   ├── test_engine_core.c
    │   │   └── test_engine_symbols.c
    │   └── benchmarks/
    │       ├── bench_engine_core.c
    │       └── jm_bench.h
    └── src/
        └── my_project/
            ├── __init__.py
            ├── engine.pyi
            ├── tests/
            │   ├── __init__.py
            │   └── test_engine.py
            └── benchmarks/
                ├── __init__.py
                └── bench_engine.py
    ```

=== "just-makeit.toml (fragment layout)"

    ```toml
    include = ["objects/*.toml", "modules/*.toml"]

    [project]
    name    = "my_project"
    version = "0.1.0"
    build   = "cmake"
    perf    = "false"
    pytest  = "false"
    pytest_benchmark = "false"
    schema     = "8"
    jm_version = "x.y.z"   # stamped by jm new / jm apply
    c_prefix   = "my_project"
    ```

=== "objects/engine.toml"

    ```toml
    # One section per object, named after the object.
    [engine]
    arg_type    = "float _Complex"
    return_type = "float _Complex"
    mutable     = "false"
    no_state    = "false"
    no_step     = "false"

    # One entry per --state declaration.
    [[engine.state]]
    name    = "gain"
    type    = "double"
    default = "1.0"

    # One entry per --init-param.
    [[engine.init_params]]
    name    = "order"
    type    = "int"
    default = "4"

    # One entry per --array-arg.
    [[engine.array_args]]
    name = "coeffs"
    type = "float32"

    # One entry per `just-makeit method`.
    [[engine.methods]]
    name        = "normalize"
    return_type = "void"
    params      = [{name = "scale", type = "double"}]

    # One entry per `just-makeit property`.
    [[engine.properties]]
    name     = "peak"
    type     = "double"
    writable = true
    field    = true
    ```

=== "combined schema (--no-fragments)"

    Everything above, inlined into one `just-makeit.toml` — this is what
    `jm new --no-fragments` produces, and what every fragment ultimately
    means regardless of which file it lives in:

    ```toml
    [project]
    name             = "my_project"
    version          = "0.1.0"
    build            = "cmake"
    perf             = "false"
    pytest           = "false"
    pytest_benchmark = "false"
    schema           = "8"
    jm_version       = "x.y.z"   # stamped by jm new / jm apply
    c_prefix         = "my_project"

    [engine]
    arg_type    = "float _Complex"
    return_type = "float _Complex"
    mutable     = "false"
    no_state    = "false"
    no_step     = "false"

    [[engine.state]]
    name    = "gain"
    type    = "double"
    default = "1.0"

    [[engine.init_params]]
    name    = "order"
    type    = "int"
    default = "4"

    [[engine.array_args]]
    name = "coeffs"
    type = "float32"

    [[engine.methods]]
    name        = "normalize"
    return_type = "void"
    params      = [{name = "scale", type = "double"}]

    [[engine.properties]]
    name     = "peak"
    type     = "double"
    writable = true
    field    = true

    # Module subpackage, named after the module.
    [module.filter]
    objects = ["fir", "biquad"]

    [[module.filter.functions]]
    name        = "design_lowpass"
    return_type = "void"
    doc         = "Compute FIR coefficients for a lowpass filter."
    params      = [{name = "cutoff", type = "double"}]

    [fir]
    arg_type    = "float _Complex"
    return_type = "float _Complex"
    mutable     = "false"
    no_state    = "false"
    no_step     = "false"

    [[fir.state]]
    name    = "coeffs"
    type    = "float[16]"
    default = "0.0f"
    ```

### The mirrored native layout — `[project] layout`

The tree above is the default, `flat` layout: every component's C test and
C benchmark sit directly in `native/tests/` and `native/benchmarks/`, found
by file-name prefix. Declare `layout = "mirrored"` and each one moves under
the directory its header has below `native/inc/<pkg>/` instead, so the C
tree reads one way everywhere:

```toml
[project]
name   = "my_project"
layout = "mirrored"   # or "nested", or "flat", the default
```

```
native/
├── inc/my_project/engine/engine_core.h
├── tests/
│   ├── jm_test.h                       # the harness stays at the root
│   └── engine/
│       ├── test_engine_core.c
│       └── test_engine_symbols.c
└── benchmarks/
    ├── jm_bench.h
    └── engine/bench_engine_core.c
```

The generated CMake and `make` rules name the new paths, and add
`native/tests` to the C test's include path so a nested test still finds
`jm_test.h`. A component's directory is the one its header has, so it is
the same in every place: under `mirrored` that is the component's own name,
whatever module it belongs to (an object of `[module."dsp.filters"]` keeps
`native/inc/my_project/fir/`, so its test is `native/tests/fir/`). A
function-bearing module's own test and benchmark go under its C name
(`native/tests/dsp_filters/`). Any other value is refused.

**`layout = "nested"`** moves that directory itself under the component's
module, so the C header tree and the Python package read as one path
(gh-2427). A module object's directory is `<module package>/<object>`, the
package being where the module's Python lives: the dotted id as a path, or
the module's declared `package`. The tests and benchmarks mirror it as
above:

```
native/
├── inc/my_project/
│   ├── amp/amp_core.h                      # a standalone component
│   └── rx/ss/burst/                        # [module."rx.ss.burst"]
│       ├── fir/fir_core.h
│       ├── gain/gain_core.h
│       └── rx_ss_burst/rx_ss_burst_core.h  # the module's own functions
├── src/
│   ├── amp/amp_core.c
│   └── rx/ss/burst/
│       ├── fir/fir_core.c                  # with its CMakeLists.txt
│       ├── gain/gain_core.c
│       └── rx_ss_burst/                    # the module's core, functions,
│           └── rx_ss_burst_ext.c           # and its binding
├── tests/rx/ss/burst/fir/test_fir_core.c
└── benchmarks/rx/ss/burst/fir/bench_fir_core.c
```

`from my_project.rx.ss.burst import Fir` is the class whose header is
`my_project/rx/ss/burst/fir/fir_core.h`. Every `#include` jm writes follows
the header -- the umbrella header, each binding, test and benchmark, a
`depends_on` object's include of its dependency, a composer's
`<cname>_bridge.h` and a `process_global` contract header, which sit beside
their core -- and so do the CMake include directories. A module's own
functions, and the object named for its C name that shares their core, sit
in the module's directory under that C name. The C follows too (gh-2459):
each component's `native/src/<dir>/` -- its `_core.c`, binding, CMakeLists
and every file beside them -- is at the same `<dir>`, and the root
`CMakeLists.txt` wires that path (`add_subdirectory(native/src/rx/ss/burst/fir)`).
The CMake targets keep their names. A `c_deps` directory and a
`no_generate` module's hand-written one are yours, and stay where they are.

**Switching an existing project** is a manifest edit and one command: set
the key, then run `jm apply`. It moves each `test_<c>_core.c`,
`test_<c>_symbols.c` and `bench_<c>_core.c` to its new place (your edits
come along: it is a move, not a re-render), re-renders the component
CMakeLists, and respells any path to a moved file in the root
`CMakeLists.txt`, a hand-owned component one, a component's
`<c>_extra.cmake` hook, or a `make` project's `Makefile`. A CMake target
of yours that builds a moved file is also given the directory the file
left, one `target_include_directories(... PRIVATE ${CMAKE_SOURCE_DIR}/native/tests)` line after it, so a header the test
shared that directory with (`jm_test.h`, or your own) still resolves, as
jm's own test target is given it. `jm status` lists each pending move
once, under `SUPERSEDED`, and counts it until `apply` makes it. Moving the files yourself first, to keep their history, works
the same: `apply` finds them already in place. `jm upgrade` makes the same
moves. A file left in both places is not touched; `jm status` names it
under `SUPERSEDED` until you merge your edits into the new one and delete
the old. Removing the key moves everything back.

Into or out of `nested`, a component's C moves too: every file directly in
its old `native/src/` directory, your own beside the core included, moves
to the new one, and the root `CMakeLists.txt` is rewired. When the old
directory holds another component's new one, only the files jm names after
the component move.

**Where a file was is jm's record, not a guess.** `jm apply` records what it
placed in the manifest -- `[project] applied_layout`, and under `nested`
each module's `applied_package` and the members it placed there,
`applied_objects` -- and computes every former place from
that record: a component's directories under the recorded layout and
package, against the current ones. Nothing in the tree is read to find one,
so a vendored directory shaped like jm's (`native/src/third_party/fir/`), or
an empty submodule directory you wire, is never moved or rewired, and a
component or module declared since the last `apply` has no former place.
The keys are jm's: leave them be. A flat project never carries them, and
returning to `flat` removes them. `jm script` does not replay them; the
rebuilt project's own `apply` writes them.

A project last applied by jm 0.119 or older has no record, and reads as
last applied flat: its headers, tests and benches are already where that jm
put them, and its C moves to the nested place on the first `apply` (`jm status` says the record is not written yet, under `RECORD`, without failing
`--check`). **Run `jm apply` once on this version before changing a layout
or a module's `package`**: until then jm has no record of the package your
files sit under, and moves nothing for the change.

**While files wait to move, run `jm apply` before anything else.** After
upgrading jm on such a project, or after changing `layout` or a module's
`package`, every mutating command except `jm apply` and `jm upgrade`
refuses with "files are waiting to move: run `jm apply` first" and leaves
the tree as it was: it would write where the new layout puts things,
beside files still at the old place.

Before anything moves, jm checks the record against the tree: the
component's CMakeLists at its recorded place must be the one jm renders
there, byte for byte (riders jm keeps, such as an `if(VAR)` wiring block,
allowed). If not -- a hand-edited or stale record, or a vendored directory
where the record points -- jm refuses, naming both places, and moves
nothing. **A CMakeLists rendered by an older jm fails that check too**, so
the first layout or `package` change after a jm upgrade that changed the
template is refused: restore the layout or package, run `jm apply` once on
this version, then change it again. The same holds for any other manifest
edit that changes a component's CMakeLists (a `depends_on`, say) made
before that first `apply`: undo it, run `jm apply` once, then redo it. The
refusal names whichever applies.

jm writes a component only into a place it can show is its own. A new place
-- where a component moves to, or where jm never put it -- must be empty, or
hold only files jm renders there for that component, byte for byte; a
`<c>_core.c` or `<c>_core.h` already sitting there is always someone
else's. So a vendored directory where a new component would go (under
`nested`, `native/src/<package>/` can be `third_party/` or `ext/`) is
refused and left as it is, whatever its files are named, and `jm object`
refuses one whose directories already hold files. A file jm has no record of
placing -- moved by hand, say -- stays where it is: `jm status` lists it
under `ADVICE`, and the refusal it causes names where it is and where the
manifest puts it. `jm apply --only` refuses while files are waiting to move:
moving is a whole-project step.

Into or out of `nested`, a header moves too, and every other file directly
in its directory comes along with it, so a header of yours beside the core
moves with the core. Every `#include` in the project's C that names a moved
header, and any manifest string naming one (a `header =`), is respelled to
its new place: the sacred `<c>_core.c` includes its own header, so without
it the project would not compile. Only a spelling that resolves to a moved
header is touched; an include that finds a different file beside its own
source is left as you wrote it. Move a component's header or C yourself, ahead
of `apply`, and its new place already holds its sacred core: `apply` refuses
that place rather than take it for its own, so let `apply` make the move. When the old directory holds another
component's new one (an object `fir` of `[module."fir.sub"]`, whose
`fir/` becomes `fir/sub/fir/`), only the headers jm names move, and a
header of yours stays where its include already finds it.

Two things `apply` cannot do for you. A `make` project's `Makefile` is
written once and then yours: `apply` respells its paths, but each C test
rule also needs `-Inative/tests`, and `jm status` reports the file
`OUTDATED` until you take jm's render (delete it and run `jm apply`) or
add the flag yourself; a rule of your own there gets no include flag
either. And `apply` moves and respells only the files jm generates: a C
source of your own in `native/tests/` stays where it is, under whatever
path your target gives it.

______________________________________________________________________

## Module dependencies & external libraries

`jm apply` regenerates each module's `CMakeLists.txt`, so dependency wiring must
be **declared in the manifest** — a hand-edited link line is clobbered on the
next apply. Five keys cover every case; none of them require post-apply
patching, and `jm status --check` stays clean with no allowlist.

| You need…                                                        | Key                                       | Scope          | Effect                                                                                                                                                                                                                                        |
| ---------------------------------------------------------------- | ----------------------------------------- | -------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| link an external/system library                                  | `extra_link_libs`                         | `[module.<m>]` | appended verbatim to `target_link_libraries`; **generator expressions allowed**                                                                                                                                                               |
| link a *sibling* module's core                                   | `extra_link_libs` (name the `<obj>_core`) | `[module.<m>]` | names the target on the link line                                                                                                                                                                                                             |
| call into another object's API (link **and** include its header) | `depends_on`                              | `[<object>]`   | links `<dep>_core` **and** injects `#include "<pkg>/<dep>/<dep>_core.h"` (gh-170)                                                                                                                                                             |
| add a hand-written **C support dir** other modules link          | `c_deps`                                  | `[project]`    | emits `add_subdirectory(native/src/<dir>)`; that dir's `CMakeLists.txt` is hand-owned (never regenerated)                                                                                                                                     |
| add a hand-written **Python extension module**                   | `no_generate`                             | `[module.<m>]` | emits the `add_subdirectory`, leaves the module's `_ext.c` / `.pyi` / CMake alone                                                                                                                                                             |
| keep a module's functions in **one TU**                          | `functions_in_core`                       | `[module.<m>]` | appends every function body to `<m>_core.c` (shared `static` helpers, one TU) instead of one `.c` per function; CMake lists only `<m>_core.c` (gh-247). Also `jm module <m> --functions-in-core` (at creation; afterwards edit the manifest). |

### `extra_link_libs` — external and sibling libraries

```toml
[module.source]
objects = ["nco", "lo", "awgn"]
# system libs and generator expressions are fine:
extra_link_libs = ["$<$<PLATFORM_ID:Linux>:mvec>", "${MY_STATIC_LIB}", "m"]

[module.wfm]
objects = ["waveform_engine"]
# link sibling cores from other modules by their <obj>_core target name:
extra_link_libs = ["source_core", "lfsr_core", "m"]
```

Set it from the CLI with `jm module <m> --extra-link-libs TARGET` (repeatable;
at creation, afterwards edit the manifest).

For a package, prefer its **imported target** (`doppler::doppler-static`,
`PkgConfig::FFTW3F`) over a path or a `${VAR}` holding one. A target carries
its include dirs and flags, and jm passes those on to consumers of your
installed library. A path carries neither, and it would put this machine's
layout into the installed package. See [When your library depends on another
package](c-library.md#when-your-library-depends-on-another-package).

#### A library only the C test needs

An entry may be a table, in the spelling
[`depends_on`](#depends_on-link-and-include-a-dependency) uses (gh-2955):

```toml
[async_receiver]
extra_link_libs = [
  "m",
  { name = "wfm_dsp_core", test_only = true },
]
```

`wfm_dsp_core` is linked into the component's C test and benchmark, and
nowhere else: not the core's PUBLIC line, the extension, `lib<pkg>`, or the
installed `.pc` and CMake config. It works on an object and on a plain
`[module.<m>]`. A module's entry reaches the module's own C test and
benchmark (a collocated object's are the same targets), not those of its
other objects, which declare their own. A module with neither functions nor a
collocated object has no C test of its own, so a `test_only` entry there
reaches nothing and jm warns, unless the module is `no_generate`, whose build
files are the author's. A `kind` module has no C test, so it takes names
only. The table takes `name`, `test_only` and `doc`; any other key is
refused.

For a library that is a jm component, use `depends_on`.

### `depends_on` — link *and* include a dependency

When an object actually *calls* another object's C API (not just links it), use
`depends_on` on the **object**, not the module. It links the dependency's core
**and** auto-includes its header, so opaque-typed fields compile:

```toml
[waveform_engine]
depends_on = ["source", "lfsr"]   # links source_core/lfsr_core + includes both headers
```

Prefer this over naming the cores in `extra_link_libs` whenever the dependency's
*types or functions* are referenced from your `_core.c`.

An entry may also be a table. `{ name = "source", link = true }` additionally
puts `source_core` on the consuming extension's own link line, which a
dependency whose functions you call needs (gh-225).
`{ name = "x", test_only = true }` links `x_core` into the component's C test
and benchmark only, so a sibling the test merely round-trips through never
ships in the artifact (gh-537). It stays the declaring component's alone: what
`x` itself depends on is test-only along with it, and a component that depends
on this one does not inherit `x` at all (gh-2318):

```toml
[waveform_engine]
depends_on = [
  { name = "source", link = true },
  { name = "writer", test_only = true },
]
```

A table takes `name`, `link`, `test_only` and `doc`. A row with
another key, with no `name`, or with a flag that is not `true` or `false` is
refused: read without it, the entry would ship. A `test_only` core is folded
into no library by the component that lists it, and `jm app` does not link it.

The include follows the link (gh-2954). jm tags each line it writes:

```c
#include "demo/source/source_core.h" /* jm:depends_on source */
```

When the entry goes `test_only`, or is removed, `jm apply` takes that line out
of the public `_core.h`. It removes only a line still reading exactly so,
naming that dependency's header in quotes: an include you wrote stays, and so
does a tagged one you added a note to, repointed or re-bracketed. A formatter may
move or respace the line; the tag travels with it. `jm status` lists what it
leaves behind as `UNLINKED INCLUDE`, which includes lines written before the
tag existed. Delete those by hand if the header does not need them.

### `c_deps` — hand-written C support directories

For a pure-C directory (object libraries, vendored code) that has **no** Python
binding but that modules link against:

```toml
[project]
c_deps = ["io", "vendor_dsp"]   # add_subdirectory(native/src/io), …
```

Each listed dir owns its `CMakeLists.txt` (define `add_library(<name>_core …)`,
tests, etc.); modules then link it via `extra_link_libs = ["io_core", …]`. CLI:
`jm new --c-dep DIR` (repeatable; at creation, and it writes the
`add_subdirectory` itself). Afterwards edit the manifest and run `jm apply`.

### `no_generate` — hand-written extension modules

For a module whose binding is written by hand (e.g. a free-function API over an
opaque capsule):

```toml
[module.io]
no_generate = "true"
no_generate_reason = "free-function API over an opaque capsule; a handle module (gh-306) would replace it"
```

`jm apply` emits the `add_subdirectory(native/src/io)` and otherwise leaves the
module untouched — `io_ext.c`, `io.pyi`, and its `CMakeLists.txt` are yours.
So are the files of every object it lists: a command that rebuilds an object
from the manifest (`jm regenerate`, `jm add --state`, `jm remove state`)
refuses one here, since `apply` would write none of it back (gh-2087). So
does every command that declares a member in it (`jm method`, `property`,
`warning`, `error`, `record`, `view`, `function`, `object --module`), since
the member would reach none of its files (gh-2116); `jm perf` skips its
objects. Change its C by hand.

`no_generate_reason` is required: `jm status --check` fails on an opt-out that
does not say why (gh-1313). Say which kind it is — a shape jm cannot express
(name the issue that would change that), or a module nobody has migrated yet.
Those want opposite treatment and look identical without a reason. A reason
left on a module that no longer opts out fails the check too; delete it.
Pair with [`reexports`](#modulename-keys) on a sibling module to fold its symbols
into a generated package `__init__.py`.

### Worked example: three interdependent modules + a C support dir

```toml
[project]
c_deps = ["io"]                    # hand-written native/src/io (io_core, …)

[module.source]
objects = ["source", "lfsr"]
extra_link_libs = ["doppler::doppler-static", "io_core", "m"]

[module.wfm]
objects = ["waveform_engine"]
extra_link_libs = ["source_core", "lfsr_core", "m"]
# …or, if waveform_engine calls source/lfsr APIs, drop those two libs and use:
#   [waveform_engine]
#   depends_on = ["source", "lfsr"]
```

This is the wiring doppler uses — `c_deps`, `extra_link_libs`, and
`depends_on` with `link = true` — fully declarative, idempotent across
`jm apply`.

______________________________________________________________________

## Complete CLI ↔ TOML mapping

Most TOML keys map to a CLI flag; rows whose CLI cell says *(manifest
only)* or *(TOML only)* have none yet. The standing design bar is that
no feature should require a TOML edit before it can be used.

Status legend: ✅ shipped · 🟡 shipped, CLI flag pending (TOML works
today).

> CLI and TOML are both first-class authoring paths. The CLI is the
> recommended way (presets, validators, errors); TOML editing is a
> fully supported alternative for power users or for knobs the CLI
> hasn't yet exposed. The 🟡 rows below are TOML-only today. That is
> an open CLI-parity gap, not a design choice; the goal is parity.

### `[project]` keys

| TOML key              | CLI flag                                  | Status       | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| --------------------- | ----------------------------------------- | ------------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                | `jm new <NAME>`                           | ✅           | Required positional.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `version`             | `jm config version X`                     | ✅           | Written by `jm new`; omit it to defer to `pyproject.toml` (see [below](#omitting-version-defers-to-pyprojecttoml)).                                                                                                                                                                                                                                                                                                                                                                                                  |
| `build`               | `jm new --build-system cmake\|make`       | ✅           |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `perf`                | `jm new --perf` / `jm perf`               | ✅           | Retrofit available via `jm perf`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `pytest`              | `jm new --pytest`                         | ✅           |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `pytest_benchmark`    | `jm new --pytest-benchmark`               | ✅           |                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `find_packages`       | `jm new --find-package NAME` (repeatable) | ✅ (0.13.23) | CMake `find_package(NAME REQUIRED)`; an entry may be `{ name, pkg_config }`, or `{ name, libs_private, cflags }` for a dependency with no `.pc`, for the installed `.pc` — see [c-library](c-library.md#when-your-library-depends-on-another-package).                                                                                                                                                                                                                                                               |
| `pkg_modules`         | `jm new --pkg-module NAME` (repeatable)   | ✅ (0.13.23) | pkg-config via `pkg_check_modules`; an entry may carry a version bound, `"zlib >= 1.2"`.                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `public_link_libs`    | (manifest only)                           | ✅           | Link flags a consumer of the installed headers needs (`["-lpthread"]`): on this project's executables and extensions, both combined libraries' PUBLIC link, the exported targets and the `.pc`'s `Libs:` — see [c-library](c-library.md#flags-your-headers-need-of-every-consumer).                                                                                                                                                                                                                                  |
| `public_defines`      | (manifest only)                           | ✅           | Definitions the installed headers need (`["_GNU_SOURCE"]`, no `-D`): on this project's own compile, both combined libraries' PUBLIC definitions, the exported targets and the `.pc`'s `Cflags:`.                                                                                                                                                                                                                                                                                                                     |
| `c_deps`              | `jm new --c-dep DIR` (repeatable)         | ✅ (0.13.23) | Vendored C subdir (no Python wrapper).                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `c_prefix`            | `jm new --c-prefix P` / `--no-c-prefix`   | ✅           | **Default for a new project: its package name.** Namespaces every C symbol jm derives (`fir_create` becomes `P_fir_create`, `FIR_CORE_H` becomes `P_FIR_CORE_H`), so two installed packages may share a component name; never an author-named symbol or macro, the Python names, or file names — see [c-library](c-library.md#two-packages-one-program).                                                                                                                                                             |
| `layout`              | (manifest only)                           | ✅ (gh-2423) | `"flat"` (default), `"mirrored"` or `"nested"` (gh-2427): where each component's generated C test and C benchmark sit, `native/tests/<dir>/` and `native/benchmarks/<dir>/` unless flat, `<dir>` being the directory its header has below `native/inc/<pkg>/` -- its own name, or under `nested` its module's path then its name, where its C (`native/src/<dir>/`) goes too (gh-2459). `jm apply` moves an existing project's files — see [the mirrored native layout](#the-mirrored-native-layout-project-layout). |
| `schema`              | (managed by `jm upgrade`)                 | ✅           | Migrated; no user-facing flag.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `jm_version`          | (managed)                                 | ✅           | Stamped by `jm new`; `jm apply` raises it to the running jm and never lowers it (gh-183).                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `c_style`             | `jm new --c-style clang-format`           | ✅ (0.36.0)  | Reformat generated C — see below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `bench.timeout`       | `jm bench --timeout S` (one run)          | ✅           | `[project.bench] timeout`: seconds one benchmark run may take before `jm bench` skips it, keeps the rest and exits 1. Default 600; `0` = no limit (gh-1687).                                                                                                                                                                                                                                                                                                                                                         |
| `bench.block_sizes`   | (manifest only)                           | ✅           | `[project.bench] block_sizes`: the block sizes the generated Python benchmarks run. Default `[1024, 65536]`; the C benchmark is unaffected.                                                                                                                                                                                                                                                                                                                                                                          |
| `c_format_command`    | (manifest only)                           | ✅ (0.43.3)  | Which formatter binary — see below.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `py_format_command`   | (manifest only)                           | ✅           | Formatter for the generated `.pyi` stubs — see [below](#generated-python-style-py_format_command).                                                                                                                                                                                                                                                                                                                                                                                                                   |
| `status_allow`        | `jm status --allow PATH` (one run)        | ✅           | Paths / globs `jm status` reports as `ALLOWED` instead of counting as drift, where the finding can be exempted at all — see [`status`](commands/build.md#just-makeit-status). A listed file that exists is the author's, whatever marker it carries: `jm apply` and every member verb leave it alone, printing `keep` (gh-441, gh-2843, gh-2906). Only the sacred `_core.h`/`_core.c` still take the declarations jm adds.                                                                                           |
| `umbrella_include`    | (manifest only)                           | ✅ (gh-3133) | Public headers jm did not generate, included in the umbrella header `<pkg>.h` after jm's own: `["stream/stream.h"]` -- see [c-library](c-library.md).                                                                                                                                                                                                                                                                                                                                                                |
| `strict_examples`     | `jm status --strict-examples` (one run)   | ✅ (gh-760)  | An authored `@code` line too wide for its stub fails `jm status --check` instead of being counted — see [below](#authored-code-examples-the-79-column-budget).                                                                                                                                                                                                                                                                                                                                                       |
| `libraries`           | (manifest only)                           | ✅ (gh-1600) | `[project.libraries.<name>]`: one more installed library built from the OBJECT libraries it names — see [c-library](c-library.md#more-than-one-library).                                                                                                                                                                                                                                                                                                                                                             |
| `composer_field_keys` | (manifest only)                           | ✅ (gh-1752) | Keys your OWN generator reads off a composer's `source.fields` / `segment.fields` rows (`["cli", "json", "metavar"]`). jm reads none of them, keeps them on a save, and stops warning that they have no effect -- on those rows only, so a misspelt jm key there still warns. A name jm itself reads on a field row (`doc`, `copy_fn`, ...) is refused — see [object-of-objects](object-of-objects.md#42-manifest-schema).                                                                                           |
| `method_keys`         | (manifest only)                           | ✅ (gh-3168) | Keys your OWN tools read off a method entry (`["caller_data"]`), on an object, a view, or a handle or capsule module. jm reads none of them, keeps them on a save, and stops warning that they have no effect -- on method entries only, so a misspelt key there still warns. A name jm itself reads on a method (`doc`, `nogil`, ...) is refused.                                                                                                                                                                   |
| `platforms`           | (none)                                    | retired      | No longer does anything (gh-1368): a `"windows"` entry prints a notice, and `jm apply` drops the old MinGW blocks. Delete the key. The module-level [`platforms`](#a-module-built-on-some-platforms-only) is a different, live key.                                                                                                                                                                                                                                                                                  |
| `include` (top level) | `jm new` (fragment layout)                | ✅           | Globs naming the fragment files merged into the manifest: `["objects/*.toml", "modules/*.toml"]`. Absent under `jm new --no-fragments`.                                                                                                                                                                                                                                                                                                                                                                              |

### Generated-C house style — `c_style` and `c_format_command`

jm emits its own canonical 4-space C. A project with a different committed
style otherwise sees permanent drift: jm regenerates the `*_ext.c` binding in
4-space, the project's formatter rewrites it to house style, and
`jm status --check` calls it stale forever.

```toml
[project]
c_style = "clang-format"
c_format_command = ["uvx", "clang-format==22.1.8"]
```

`c_style` decides **whether** to format; `c_format_command` decides **which
binary does it**, and the second is what makes the result reproducible. Left
unset it defaults to `["clang-format"]` — a bare `PATH` lookup, which is fine
on one machine and wrong across two: clang-format 21 and 22 format the same
input differently, so a project whose developers and CI resolve different
versions gets a drift gate that flips red on a tree nobody touched. Point it
at whatever already pins the version (a `uvx` version specifier, a pre-commit
mirror, an absolute path) and the committed bytes stop depending on the
machine.

!!! note "Turning it on in an existing project needs one `jm apply`"

    There is no `jm config` key for this — you add the lines above to
    `just-makeit.toml` by hand. Formatting happens after a command that
    changes the project, so declaring it changes nothing on its own: the
    committed `*_ext.c` is still 4-space while the tree `jm status` compares
    it against is now house-styled, and the next `jm status --check` reports
    it stale and exits 1 on a tree you did not touch.

    `jm apply` reconciles it, once, permanently. Nothing is lost — the binding
    is generated glue, not your code. Do it in the same commit as the manifest
    change so no one else meets the red gate.

!!! warning "The command must not depend on the working directory"

    jm formats its **temp scaffold** — the tree `jm status` compares against
    — from outside your project. A command that resolves a different binary
    depending on where it runs therefore formats the two compared sides with
    two different formatters, and no number of `jm apply` runs clears the
    resulting drift.

    `["uv", "run", "--group", "dev", "clang-format"]` is exactly this trap.
    Outside a project `uv` prints `warning: --group dev has no effect when used outside of a project` and falls back to whatever is on `PATH`.

    Prefer `uvx clang-format==<version>` or an absolute path. `jm status`
    checks for this and names it when there is drift to explain.

It is an **argv list, never a shell string** — splitting a string would have to
guess about quoting, and the first thing that goes here is a path that may
contain spaces. jm appends `-i --style=file --fallback-style=LLVM` and the file
list, so the committed `.clang-format` still decides the layout.

**A project that formats its C gets a `.clang-format`** (gh-960).
`--style=file` with no file falls back to LLVM silently, so declaring the
formatter and shipping no style file was a project asking for a layout nobody
had chosen. `jm apply` now writes jm's house style file when it is absent, and
`jm status` reports one that is behind jm's current render as `OUTDATED` — a
file it could never compare before, because the tree it compares against was
seeded from the project's own copy. It is create-only like the rest: yours to
edit, and `[project] status_allow` says so once.

Scope: only the CPython binding jm writes is reformatted — each `*_ext.c` and
the per-object `<module>_ext_<obj>.c` fragments (gh-917), never a hand-written
`*_ext_extra.c`. `*_core.c` and the splice-patched `native/inc/**` headers are
left to the project's own formatter — reformatting those breaks `jm apply`
convergence.

A missing binary is a soft failure: one warning, and the command still
succeeds with generated C in jm's default style. When `jm status` reports
drift on a `c_style` project it also prints the formatter's version, so
"stale in CI, clean locally" names its own cause.

### Authored `@code` examples — the 79-column budget

An `@code` block in a sacred header becomes the `Examples` section of the
generated docstring. jm strips the `*` comment decoration and re-indents the
line to sit inside the docstring, so **the line gets shorter than it looks**:

| where the docstring lands    | stub indent | your `@code` line may be |
| ---------------------------- | ----------- | ------------------------ |
| a method or property         | 8           | **71** columns           |
| a class docstring (`create`) | 4           | **75** columns           |
| a module-level function      | 4           | **75** columns           |

A line wrapped to the header's own 79 columns is 76 columns of content once
the three-column `*` decoration is stripped — which fits the header and
*overflows a method's stub by 5*. That is why `jm apply` reports the
concrete figure per site rather than a rule:

```
native/inc/my_project/cvt/cvt_core.h: my_project_cvt_step(): @code line will be 82 columns in the
  stub; wrap at <= 71.
    >>> c.step(2.0)                    # beyond +1.0 -> saturates to int16 max
```

**jm never rewrites the line.** A `>>>` is executable, and the overflow is
usually a trailing comment whose column you aligned deliberately. Three ways
to bring one back under budget, none of which changes what the example does:

1. **Trim the comment text**, keeping the `#` column. Most overflows are a few
    words of comment.
1. **Continue the statement** across a `...` continuation line — a doctest is one logical
    statement, so this is behaviour-preserving.
1. **Move the note above the example.** A doctest block runs prose, then the
    `>>>` code, then its output, then a blank line, then prose again — and the
    prose wraps freely, so a long aside reads better there anyway.

`jm status` prints the outstanding count, so a project sweeping them has a
burn-down number.

### Docstrings — `doc` is rendered as you write it

A `doc` on an object, a view, a method, a property, a module, a module
function, a state field, an init param, or a method or function param renders
**verbatim**, identically in the `.pyi` stub and in `help()` at runtime. So
does every `doc` a `handle`, `capsule` or `composer` module accepts: the
module itself, a method, a getter field, a create arg, a factory and its
params, a property, a composer source or segment field, a computed property,
an extra method, a serializer and a setting.

A handle getter's own `doc` documents the property only when the getter has
exactly one field. On a struct getter backing several properties it is
refused, because it documents none of them: put the text on each field's
`doc` instead.

```toml
doc = """
This is an example.
It has two lines.
"""
```

becomes exactly

```text
This is an example.
It has two lines.
```

jm does not reflow, join, flatten or truncate it, and it does not re-wrap a
long line: the layout is yours. The one normalisation is Python's own
docstring rule, [`inspect.cleandoc`](https://docs.python.org/3/library/inspect.html#inspect.cleandoc):
blank lines around the text go, and indentation common to every line but the
first is removed. So the text may start on the `"""` line, and an indented
TOML table's continuation lines lose their indent:

```toml
    doc = """What happens in this case?
        This is an example.
        It has two lines.
        """
```

renders the same three lines. A `doc` on a param or state field becomes that
parameter's entry under `Parameters`, and outranks the header's `@param`.

jm still generates the numpy sections — `Parameters`, `Returns`,
`Examples` — itself, so write prose in `doc`, not those headings: a `doc`
carrying one gets a second copy after it, which `jm status` reports as
`DOC`. For a full docstring with its own sections and doctests, write it as
Doxygen above the declaration in the component's `_core.h`.

The exception is a `doc` that is the member's whole docstring, with nothing
generated beside it. Write the whole numpy docstring, sections and doctests
included, in the `doc` of an
[`extra_methods`](#componentextra_methods-entries) row, which has no core
declaration to put Doxygen on. The same goes for an object's or a view's
property, a capsule's methods and properties, a handle's getters, and a
composer's serializers and computed properties. `status` does not report
these (gh-2059).

### Generated Python style — `py_format_command`

The Python twin of `c_format_command`. jm emits its own layout for the
generated `.pyi` stubs; a project that wants them in its own pinned style
hands jm the command:

```toml
[project]
py_format_command = ["uvx", "ruff==<version>", "format"]
```

Unset, nothing runs and output is byte-identical to before. There is no
separate on/off key — declaring the command *is* the opt-in.

**Why jm runs it rather than your pre-commit hook.** A `.pyi` is drift-gated:
`jm status --check` regenerates and compares byte-for-byte. A formatter run
outside jm therefore *creates* drift — your hook formats the file, jm
regenerates it unformatted, and no number of `apply` runs converges. Once jm
runs the formatter itself, it runs it on both the real tree and the throwaway
scaffold `apply` compares against, so the two sides are formatted by the same
command and compare equal.

That symmetry is also why jm's own emission does not need to match your
formatter: the *formatted* output is the fixed point, because formatters are
idempotent.

**Scope: `.pyi` stubs and the generated `test_*_invariants.py` tests
(gh-1432).** Both are jm's alone, rewritten whole. A package `__init__.py` is
deliberately excluded — `apply` *merges* those, so they carry hand-written
Python alongside the generated re-exports, and reformatting a hybrid file
rewrites your code. The same reasoning keeps `c_style` off `native/inc/**`.

As with `c_format_command`: an argv list, never a shell string; only `argv[0]`
is resolved on `PATH`, so `uvx …` works when the formatter itself is not on
`PATH`; and a missing binary is a soft failure — one warning, the command
still succeeds, and *neither* tree is formatted, so they still compare equal.

### `[<component>]` keys

| TOML key                                 | CLI flag                                          | Status       | Notes                                                                                                                                                                                                                                                                                                                                                   |
| ---------------------------------------- | ------------------------------------------------- | ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `arg_type`                               | `jm object --arg-type T`                          | ✅           |                                                                                                                                                                                                                                                                                                                                                         |
| `return_type`                            | `jm object --return-type T`                       | ✅           |                                                                                                                                                                                                                                                                                                                                                         |
| `mutable`                                | `jm object --mutable`                             | ✅           |                                                                                                                                                                                                                                                                                                                                                         |
| `no_state`                               | `jm object --no-state`                            | ✅           |                                                                                                                                                                                                                                                                                                                                                         |
| `no_step`                                | `jm object --no-step`                             | ✅           |                                                                                                                                                                                                                                                                                                                                                         |
| `no_reset`                               | `jm object --no-reset`                            | ✅           | Removes `reset()` entirely — binding, C function, `.pyi` entry, tests.                                                                                                                                                                                                                                                                                  |
| `class_name`                             | `jm object --class-name NAME`                     | ✅           |                                                                                                                                                                                                                                                                                                                                                         |
| `doc`                                    | (manifest only)                                   | ✅ (gh-1172) | The class docstring, rendered [as you write it](#docstrings-doc-is-rendered-as-you-write-it).                                                                                                                                                                                                                                                           |
| `opaque_state`                           | `jm object --opaque-state`                        | ✅ (gh-588)  | Forward-declares the state struct; its definition stays in `_core.c`.                                                                                                                                                                                                                                                                                   |
| `header_only`                            | `jm object --header-only`                         | ✅ (gh-1311) | The core is all `static inline` in `_core.h`; no `_core.c`, and the CMake core library is INTERFACE.                                                                                                                                                                                                                                                    |
| `serializable`                           | `jm object --serializable`                        | ✅           | `state_bytes()` / `get_state()` / `set_state()` over a C triplet in `_core.c`.                                                                                                                                                                                                                                                                          |
| `set_state_status_errors`                | `jm object --set-state-status-error S:Exc[:msg]`  | ✅ (gh-2470) | Which exception each status `<obj>_set_state` returns raises; any other non-zero status keeps `ValueError`. Needs `serializable`.                                                                                                                                                                                                                       |
| `exclusive`                              | `jm object --exclusive`                           | ✅ (gh-3073) | A `nogil` method refuses a second call on the same object while one is running (`RuntimeError`), instead of running its kernel twice at once.                                                                                                                                                                                                           |
| `streamable`                             | `jm object --streamable`                          | ✅           | `stream(block, *, count, on_block)` and `__iter__`.                                                                                                                                                                                                                                                                                                     |
| `stream_block_default`                   | `jm object --stream-block N`                      | ✅           | Default block for `__iter__` / `stream()`: a number, the name of a C constant, or `{constant = "MY_BLOCK", value = 65536}` (gh-3172): Python shows the number, and the build fails when the constant has another. Implies `streamable`.                                                                                                                 |
| `stream_flag`                            | (manifest only)                                   | ✅ (gh-3172) | `{name = "follow", method = "read_follow"}`: `stream(block, follow=True)` reads through that method instead of the first `variable_output` one.                                                                                                                                                                                                         |
| `stream_hooks`                           | (manifest only)                                   | ✅ (gh-3172) | `false` leaves `count` and `on_block` out of `stream()`.                                                                                                                                                                                                                                                                                                |
| `stream_doc`                             | (manifest only)                                   | ✅ (gh-3172) | The docstring `stream()` shows in `help()` and the stub, as written. Without it jm describes the parameters.                                                                                                                                                                                                                                            |
| `async_stream`                           | `jm object --async-stream`                        | ✅           | Adds `__aiter__` / `__anext__`; implies `streamable`.                                                                                                                                                                                                                                                                                                   |
| `step_delegates_to_steps`                | `jm object --step-delegates-to-steps`             | ✅ (gh-208)  | `step()` is a thin delegator to `steps()`.                                                                                                                                                                                                                                                                                                              |
| `create_fn`                              | `jm object --create-fn FN`                        | ✅           | The C constructor `tp_init` calls instead of `<pkg>_<comp>_create()`; same parameters.                                                                                                                                                                                                                                                                  |
| `array_args`                             | `jm object --array-arg name:dtype` (repeatable)   | ✅           | See [`[[<object>.array_args]]`](#objectarray_args).                                                                                                                                                                                                                                                                                                     |
| `create_error`, `create_error_message`   | `jm error <obj> --category EXC --message TEXT`    | ✅ (gh-482)  | Translate a `create()` failure into a Python exception.                                                                                                                                                                                                                                                                                                 |
| `create_why`                             | (manifest only)                                   | ✅ (gh-2552) | `create()` takes a trailing `const char **why`; a refusal raises `create_error` with that sentence — see [`create_why`](commands/extend.md#the-constructor-can-name-its-refusal-create_why).                                                                                                                                                            |
| `create_nogil`                           | (manifest only)                                   | ✅ (gh-3204) | `create()` runs with the GIL released, so one that waits does not stop other Python threads — see [`create_nogil`](commands/extend.md#a-constructor-that-waits-create_nogil).                                                                                                                                                                           |
| `create_errno`, `create_filename`        | (manifest only)                                   | ✅ (gh-3208) | A refused `create()`'s `OSError` carries `errno`, and the named `path` parameter as its filename — see [`create_errno`](commands/extend.md#a-constructor-that-fails-on-a-file-create_errno).                                                                                                                                                            |
| `warnings`                               | `jm warning <obj> --condition F --message TEXT`   | ✅ (gh-481)  | Post-construction `PyErr_WarnEx`.                                                                                                                                                                                                                                                                                                                       |
| `records`                                | `jm record <obj> <Struct> --field name:type`      | ✅ (gh-1405) | A C struct and its columns, named once for both directions.                                                                                                                                                                                                                                                                                             |
| `views`                                  | `jm view <obj> <Class> --module M --create-fn FN` | ✅ (gh-504)  | See [`[[<component>.views]]`](#componentviews-entries).                                                                                                                                                                                                                                                                                                 |
| `fragment`                               | `jm adopt <obj>`                                  | ✅ (gh-1448) | Who owns a module object's binding fragment — see [below](#who-owns-a-modules-binding-fragment).                                                                                                                                                                                                                                                        |
| `process_global`                         | (manifest only)                                   | ✅ (gh-1117) | One copy of a core's state across every extension module that links it — see [Shared process state](shared-state.md).                                                                                                                                                                                                                                   |
| `no_python_bench`                        | (manifest only)                                   | ✅ (gh-2316) | The object has no Python benchmark: `jm apply` does not scaffold `bench_<obj>.py` and `jm status` does not report it missing, but flags one still on disk. `jm regenerate <obj>` deletes it with the rest of the object's scaffold and does not bring it back. The C `bench_<obj>_core.c` is unaffected — a method's `bench = false` is the knob there. |
| `core_macro`, `core_args`, `core_header` | (manifest only)                                   | ✅ (gh-1310) | A template family's one C macro — see [`core_macro`](#one-c-family-core_macro).                                                                                                                                                                                                                                                                         |
| `init_groups`                            | (manifest only)                                   | ✅ (gh-999)  | Instantiate a `[[group]]` of init-params under a prefix — see [below](#group-and-objectinit_groups).                                                                                                                                                                                                                                                    |
| `destroy`                                | (manifest only)                                   | ✅ (gh-541)  | `[<obj>.destroy]`: the destructor's name, aliases, return and error — see [declarative scaffolding](declarative-scaffolding.md).                                                                                                                                                                                                                        |
| `extra_methods`                          | (manifest only)                                   | ✅ (gh-1997) | Rows for methods whose CPython function you write in the object's `_extra.c` — see [below](#componentextra_methods-entries).                                                                                                                                                                                                                            |
| `module`                                 | (manifest only)                                   | ✅           | In a fragment passed to `jm apply <fragment>`, the module the object joins.                                                                                                                                                                                                                                                                             |
| `impl`, `create_impl`, …                 | `--impl create::` / `reset::`                     | ✅           | Lifecycle bodies `jm apply` re-stamps — see [below](#component-lifecycle-impl-bodies).                                                                                                                                                                                                                                                                  |
| `depends_on`                             | (manifest only)                                   | ✅           | Objects this one calls into: names, or `{ name, link = true }` / `{ name, test_only = true }` tables — see [`depends_on`](#depends_on-link-and-include-a-dependency). Never set automatically.                                                                                                                                                          |
| `extra_link_libs`                        | (component scope: TOML only)                      | 🟡           | Per-module is `jm module --extra-link-libs`; per-component still TOML-only (rare case).                                                                                                                                                                                                                                                                 |
| `extra_include_dirs`                     | `jm object --extra-include-dirs DIR` (repeatable) | ✅ (0.13.23) |                                                                                                                                                                                                                                                                                                                                                         |

### `[[<component>.state]]` entries

| TOML field                            | CLI flag                                                | Status       |
| ------------------------------------- | ------------------------------------------------------- | ------------ |
| `name`, `type`, `default`             | `jm object --state name:type[:default]` (repeatable)    | ✅           |
| `name`, `type`, `opaque = true`       | (TOML only)                                             | 🟡           |
| `name`, `type`, `no_ctor = true`      | (TOML only)                                             | 🟡           |
| `name`, `type`, `controllable = true` | (TOML only)                                             | 🟡           |
| `str_hint = "<text>"` (array field)   | (TOML only; see [Array parameters](commands/extend.md)) | ✅ (gh-1761) |
| `doc = "<text>"`                      | (TOML only)                                             | ✅ (gh-1493) |

The three rare modifiers (`opaque`, `no_ctor`, `controllable`) currently
require editing `just-makeit.toml` directly. CLI flags are pending
(syntax under discussion: `--state name:type:opaque`,
`--state name:type:no-ctor`, `--state name:type:controllable`). Until
those land, hand-editing the manifest is the workaround.

`controllable = true` turns a state field into an optional per-call
override on `step()` / `steps()` — see
[Arguments — Default / optional arguments](arguments.md#default-optional-arguments)
for the full semantics.

### `[[<component>.init_params]]` entries

| TOML field                                                             | CLI flag                                                                     | Status                      |
| ---------------------------------------------------------------------- | ---------------------------------------------------------------------------- | --------------------------- |
| `name`, `type`, `default`                                              | `jm object --init-param name:type[:default]` (repeatable)                    | ✅                          |
| `optional = true` (+ `create_fn`; an array only, gh-2697)              | `jm object --init-param 'name:type[]:optional[:create_fn]'`                  | ✅ (syntax extension)       |
| `required = true` (a scalar with no default)                           | `jm object --init-param 'name:type:required'`                                | ✅ (gh-266)                 |
| `doc = "<text>"`                                                       | (TOML only)                                                                  | ✅                          |
| `type = "enum:<name>"` / `type = "string_enum:a,b"`                    | `jm object --init-param 'name:enum:<name>[:default]'` (or `string_enum:a,b`) | ✅ (gh-1489)                |
| `default_raw = "<C constant>"` (a default jm must not evaluate)        | (TOML only)                                                                  | ✅ (gh-1099)                |
| `default_raw = "<C expression>"` on a capsule or `object` param        | (TOML only)                                                                  | ✅ (gh-3159)                |
| `real_type`, `real_create_fn`                                          | (TOML only)                                                                  | 🟡                          |
| `capsule = "<name>"`, `header = "path/hdr.h"`                          | `jm object --init-param 'name:type:capsule:<name>[:<header>]'`               | ✅ (0.47.0)                 |
| `object = "<comp>[.<Class>]"` (derives `type`/`capsule`/`header`)      | `jm object --init-param 'name:object:<comp>[.<Class>][:optional]'`           | ✅ (gh-1224)                |
| `required = false` on a capsule param (nullable handle)                | `jm object --init-param 'name:type:capsule:<name>[:<header>]:optional'`      | ✅ (gh-805 §H)              |
| `derived = "<name>"` (name a 1-D array's length parameter)             | `jm object --init-param 'name:type[]:derived:<c-param>'`                     | ✅ (gh-900)                 |
| `derived = ["<n0>", "<n1>"]` (name a 2-D array's extents)              | (TOML only)                                                                  | ✅ (gh-1097)                |
| `c_type = "<typedef>"` (declare an integer param's C type)             | (TOML only)                                                                  | ✅ (gh-1096)                |
| `example_value = "<literal>"` (a value generated tests construct with) | (TOML only)                                                                  | ✅ (gh-1105)                |
| `str_hint = "<text>"` (an array refuses a `str`, with this appended)   | (TOML only; see [Array parameters](commands/extend.md))                      | ✅ (gh-1756)                |
| `rank = N` (refuse an array of any other rank)                         | (TOML only; see [Array parameters](commands/extend.md))                      | ✅ (gh-2004)                |
| `rank = [1, 2]` on a `T[][]` (a 1-D array is one row, `(1, n)`)        | (TOML only; see [Array parameters](commands/extend.md))                      | ✅ (gh-2537)                |
| `elements_per_sample = N` (`create()` gets the length in samples)      | (TOML only; see [Array parameters](commands/extend.md))                      | ✅ (gh-2004)                |
| compose with `[[state]]`                                               | `--init-param + --state` together                                            | ✅ (0.13.23) (gate dropped) |

#### `example_value` — constructing a required param in generated tests

jm seeds a generated smoke test and doctest with the type's **zero**. For a
constructor that *validates* — rejecting a zero rate, span or size — that is
the one value it refuses.

Whether yours does is a fact about C, and jm does not read your `_core.c`. So
the generated tests **ask** rather than assume (gh-1109): each makes the
zero-seeded call once, and skips only if it is rejected, carrying your
constructor's own message.

```
SKIPPED: required constructor parameter(s) capacity, slots have no default;
         seed valid arguments to enable this smoke test:
         my_project_allocator_create returned NULL
```

The decision is made when the test **runs**, not when it is written, which is
what makes it safe: adding validation to a `create()` whose tests were
generated before you did turns them into skips on the next run, never into
failures. Until you add it, jm's own scaffolded `create()` ignores the
parameter, so the suite runs and asserts.

A skip is still a suite that asserts nothing, and that is what `example_value`
is for — it gives jm something valid to build with:

```toml
[[allocator.init_params]]
name          = "capacity"
type          = "size_t"
required      = true
example_value = "1024"
```

It is **not a default.** The parameter stays required, the Python signature is
unchanged, and `Allocator()` is still a `TypeError` — which matters, because a
validating constructor is usually one you *want* to be mandatory. One
declaration feeds the generated pytest, the generated C smoke test and the
docstring examples, so both faces exercise the same construction.

It is also the only answer for the **docstring examples**, which have no
runtime probe available to them: a doctest is executable prose with nowhere to
put a fallback, so the `Examples` block stays suppressed until a value jm can
show is declared. The same is true of an init-param with no seed at all — a
`path`, a `bytes` blob, a `capsule` handle — where there is no call to attempt
and the generated tests skip unconditionally.

**Adding it later reaches the Python faces, not the C smoke.** The scaffolded
`tests/test_<comp>.py` and `benchmarks/bench_<comp>.py` are jm's while they
start `# jm:generated`, so the next `jm apply` rewrites them to construct with
the value; the `.pyi` and the runtime docstrings, which `apply` always
regenerates, pick it up as well. The C smoke test,
`native/tests/test_<comp>_core.c`, is yours from the moment it is written:
`apply` never rewrites it, so it keeps its zero-seeded call until you edit the
`create()` arguments yourself. Which files `apply` rewrites, and how one
becomes yours: [Who owns each file](workflows/edit-lifecycle.md#who-owns-each-file).

**One thing changes with it.** For an init-params constructor the generated
accessor test asserts the set/get **round-trip only**, not the value a field
holds after construction. jm generates the state-var constructor whole, so
there it knows the initial value and still asserts it; with init-params the
constructor is the author's, and any state it *derives* from its arguments
makes that assertion a guess. The reset test is the same guess one step later
-- `reset()` returns to the post-create state, which that constructor defines
-- so on both faces it only calls `reset()` (gh-1882), as it does for a
`reset_impl`.

#### A `default` is a literal; a constant is `default_raw`

`default` is rendered into four places — verbatim into the C local, and as
the same value spelled in Python into both `.pyi` writers and the generated
app's `argparse` flags — so it has to be a literal of the type declared beside
it, and one Python can spell ([Defaults](types.md#defaults)). jm refuses
anything else, naming the type and the value:

```toml
[[det.init_params]]
name    = "mode"
type    = "int"
default = "hann"        # error: not a valid `int` literal
```

A C **constant** is a real and common case, and it has its own key.
`default_raw` means "this is C, not a literal": the text goes into the C
unchanged and the Python side gets `...`, which is the honest answer for a
value jm cannot evaluate.

```toml
[[det.init_params]]
name        = "taps"
type        = "int"
default_raw = "DP_MAX_TAPS"
```

```c
int taps = DP_MAX_TAPS;
```

```python
def __init__(self, taps: int = ...) -> None: ...
```

The class docstring's `Parameters` entry, on the stub and on the runtime
`__doc__`, says what `...` is: `taps : int, default DP_MAX_TAPS` (gh-2703).

The refusal names `default_raw` in its message, so the remedy arrives with the
error. Before gh-1099 that key was read **only** for types carrying a parse
intermediate — it worked on a `size_t` and was silently dropped on an `int`,
which fell back to the type's zero.

`const char *` is exempt: its value *is* text. `bool` accepts `true`/`false`
(and `0`/`1`) and says so in its own words when it does not.

A **state** field's `default` is different: it may be a header constant
(`--state threshold:int:LVL_INFO`), because every state field is optional and
the C faces compile against it. Python cannot spell it, so the stub signature
says `threshold: int = ...`, generated construction calls leave it out (the
binding's default, the constant, applies), the reset test compares against
the value read back from a fresh object, and the docstring names the constant
(`threshold : int, default LVL_INFO`). A `bool` field is the same: any
default other than `true`/`false`/`0`/`1` (`--state on:bool:FLAG_ON`) is
treated as a constant.

#### Naming what the constructor declares

jm derives the `create()` prototype from `init_params`, and two parts of it
used to have no spelling. Both keys below change **only the declaration jm
injects into the sacred `_core.h`** — the Python face, the parse block and the
call are untouched, which is what makes them safe.

They matter because `jm status --check`'s CTOR comparison (gh-1076) is not
suppressible. A C signature the manifest could not describe was reported
forever, and `jm apply` "resolved" it by rewriting the author's header down to
jm's rendering.

**`c_type` — an enum typedef in the prototype.** A `string_enum:`/`enum:`
init-param renders `int`, because jm's type vocabulary has no enum typedef.
When the C really takes one, say so:

```toml
[[detector.init_params]]
name    = "noise_mode"
type    = "string_enum:mean,median,min,max"
default = "mean"
c_type  = "det_noise_mode_t"
```

```c
my_project_detector_state_t *my_project_detector_create(det_noise_mode_t noise_mode);
```

```python
Detector(noise_mode="median")   # unchanged
```

The binding still parses the choice string, validates it to an index and
passes an `int`; C converts at the call. That interchangeability is also the
limit, so it is enforced: `c_type` is accepted **only** on a parameter jm
declares as an integer. Over a `double` it would be a silent ABI mismatch that
still compiles, and jm refuses it by name.

**`derived` — naming an array's extents.** By default a 1-D array init-param
appends a trailing `<name>_len`, and a 2-D one (`type = "T[][]"`) appends
`<name>_dim0`, `<name>_dim1`. A string moves the 1-D length *before* the data
pointer and names it; a list names a 2-D array's extents in place:

```toml
[[corr2d.init_params]]
name    = "ref"
type    = "float _Complex[][]"
derived = ["ny", "nx"]
```

```c
my_project_corr2d_state_t *my_project_corr2d_create(const float _Complex *ref,
                              size_t ny, size_t nx, size_t dwell);
```

The Python face still takes one 2-D array, the binding still requires
`ndim == 2`, and it still passes both dimensions — only the declared names
change. The list must name **every** extent; a shorter one is refused, because
it would drop an extent from the declaration while the binding kept passing
it.

#### A capsule-typed init-param: constructing from a foreign handle

The constructor counterpart of the method params above — the object is built
*around* a pointer another module published. `header` injects the `#include`
that declares the foreign type into the sacred `_core.h`, because the type
appears in the `create()` prototype.

From the CLI a capsule init-param is **mandatory** unless you add `:optional`:
there is usually no object to build around a handle that is not there. In a
hand-written table it is **nullable unless `required = true`**. Leave
`required` out when `NULL` is a value that *means* something:

```toml
[[capture.init_params]]
name    = "clock"
type    = "dp_sample_clock_t *"
capsule = "doppler.clk"
header  = "clk.h"
# required omitted -> nullable
```

```python
Capture(clock)        # borrows the handle
Capture(None)         # C receives NULL -- "no time base stated"
```

`required = true` (what the CLI writes without `:optional`) rejects `None` up
front with a `TypeError` naming what to pass, rather than letting a `NULL`
reach `create()` and surfacing the failure a layer away from its cause.
Either way a wrong object — an `int`, say — gets a `TypeError` naming the
capsule, not the `AttributeError` from the internal `._capsule` lookup.

The stub annotates a nullable handle `object | None`, **without** a `= None`
default: the argument still has to be passed. Being *omittable* is a separate
axis, and a stub advertising a default the binding does not honour is the
gh-611 defect this project ships a checker for.

The generated `create()`'s Doxygen says `May be NULL (Python: None).` on a
nullable handle, so the contract is visible where the author writes the body
that has to honour it.

**`default_raw`: leaving the handle out means something C defines** (gh-3159).
Name the C expression that returns it, and the argument becomes omittable:

```toml
[[receiver.init_params]]
name        = "frame"
type        = "const frame_desc_t *"
capsule     = "proj.frame"
header      = "frame.h"               # declares standard_frame() too
default_raw = "standard_frame ()"
doc         = "The frame to look for. Left out: the standard's own frame."
```

```python
Receiver()            # C receives standard_frame ()
Receiver(None)        # C receives NULL -- "no frame"
Receiver(desc)        # borrows the handle
```

```python
def __init__(self, frame: object | None = ...) -> None: ...
```

- The expression is evaluated at each construction. jm never frees what it
    returns and keeps no reference to it, so it has to return a pointer that
    outlives the object: a `static` one, usually.
- It has to be declared in the object's core header, through `header` or an
    `#include` of your own, and its library linked (`depends_on`).
- The docstring's `Parameters` entry names the expression, with `doc` under
    it. The generated C smoke test constructs with the same expression.
- The argument keeps its declared place among the optional ones. One without
    `default_raw` is still required, and is placed ahead of them.
- It goes on an `object` parameter as well, and on a view's own
    `init_params`. `required = true` beside it is refused, and so is `default`.

#### `object`: naming another generated class instead of its capsule

When the pointer comes from **another jm-generated object**, say so directly
rather than restating the capsule string:

```toml
[[wfm_compose.init_params]]
name     = "frame"
object   = "frame.FrameDesc"   # <component>[.<ClassName>]
required = false
```

```sh
jm object seg --init-param 'frame:object:frame.FrameDesc'
jm object seg --init-param 'frame:object:frame.FrameDesc:optional'
```

`object` **resolves to the capsule form above** — it derives `type`
(`<pkg>_<comp>_state_t *`), `capsule` (read from the referenced component's own
capsule property) and `header`, so all three are omitted. The generated C is
byte-for-byte the capsule path; what changes is the declaration and the stub:

|                  | `capsule = "..."`    | `object = "frame.FrameDesc"`        |
| ---------------- | -------------------- | ----------------------------------- |
| the capsule name | written at both ends | read from the producer              |
| a typo           | fails at runtime     | refused at generation               |
| the `.pyi`       | `frame: object`      | `frame: FrameDesc`, with its import |

The name is **read, not derived**, because the producer already owns that
string; deriving a second one from the component id would be a second opinion
about it, and the two would drift the first time either changed. Declaring
`object` and `capsule` together is refused for the same reason.

A **view** is a legal target (`frame.FrameDesc` above is one), and resolves to
the same capsule — it is the same C core. Naming a component that publishes no
capsule is refused with the `jm property` line that would fix it.

A **`kind = "handle"` module is a legal target too** (gh-1227), and it is the
better-founded half of the feature. gh-794 exists precisely so a handle can
hand its pointer to another module, and a handle *declares* what that pointer
is:

```toml
[module.wfm_writer]
kind        = "handle"
backing     = "wfm_writer"
handle_type = "wfm_writer_t"        # the capsule lends a `wfm_writer_t *`
capsule     = "proj.wfm.writer"     # gh-794's module-level key
type_name   = "Writer"

[[seg.init_params]]
name   = "w"
object = "wfm_writer"               # -> wfm_writer_t *, from the declaration
```

Every slot is **read**: `handle_type` gives the C type (the generated struct
stores exactly `<handle_type> *h`, and the capsule lends it), `capsule` the
name, `header` the include, `type_name` the class. A handle generates one
class, so `wfm_writer.Writer` is accepted and any other suffix is refused. A
`capsule` module is still not a target.

A **`kind = "composer"` module is a legal target** (gh-2354) once it publishes a
capsule (`capsule = "<name>"` on the module table, gh-2346), read the same
way: the C type is `<backing stem>_state_t *` (the stem moves with a
`c_prefix` when `backing` names a jm component), `capsule` the name, `header`
the backing's core header, and the class is the composer type
(`oo.composer_type_name`, default `Composer`). A composer that publishes no
capsule is refused with the line that fixes it.

```toml
[[holder.init_params]]
name   = "scene"
object = "playlist"                 # -> playlist_state_t *, the composer's state
```

The consumer needs no `retain`: a constructor's borrowed pointer already holds
a strong reference to the Python owner (gh-790), so a closed composer's state
outlives the call. The generated `.pyi` imports the class from the file that
holds it (`from .playlist.playlist import Mix`), since a composer's package has
no `__init__.py` re-exporting it. Passing anything else is a `TypeError` naming
the capsule it wants.

The `type` is **read when the producer states it and inferred otherwise**.
Undeclared, it is `<pkg>_<comp>_state_t *`, which is right for a producer
publishing the default `self->handle`. A capsule property may instead carry an
`expr` reaching a member — and then the pointer is something no consumer can
name, so the producer says so with `capsule_type` (gh-1235):

```toml
[[frame.properties]]
name         = "_capsule"
type         = "capsule"
capsule      = "p.frame.desc"
expr         = "&self->handle->d"        # publishes a member...
capsule_type = "const wfm_frame_desc_t *"  # ...and this is what it IS
```

```sh
jm property frame _capsule --type capsule --capsule p.frame.desc \
    --expr '&self->handle->d' --capsule-type 'const wfm_frame_desc_t *'
```

It is deliberately **not** `ctype`, which on a property is a legacy synonym for
`type` — and a capsule property's `type` is already the word `capsule`, so
reusing it would be one key answering two questions.

An `expr`-publishing producer that declares no `capsule_type` is **refused**
rather than resolved to a type the capsule does not carry, naming both fixes:
declare it on the producer, or write the type out at the consumer the gh-790
way.

!!! note "This is sugar, not a new mechanism"

    Two generated objects could always be wired constructor-to-constructor:
    the binding accepts the producing object itself, not just its capsule, and
    has since gh-790. What was missing was a way to *say so* — and the
    ergonomics mattered, because nothing checked that the two ends named the
    same string.

    It resolves *to* a capsule deliberately. Type-checking the object and
    reading its `handle` straight out of the struct would need the producer's
    object layout inside a consumer `.so` compiled separately, and possibly by
    a different jm version — the ABI hazard the capsule exists to avoid.

### `[[<component>.methods]]` entries

| TOML field                             | CLI flag                                                                                                                                               | Status                         |
| -------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------ |
| `name`, `arg_type`, `return_type`      | `jm method <obj> <method> --arg-type T --return-type T`                                                                                                | ✅                             |
| `doc = "..."`                          | `jm method --doc "text"`                                                                                                                               | ✅                             |
| `fn = "SYMBOL"`                        | `jm method --fn SYMBOL`                                                                                                                                | ✅ (0.49.0)                    |
| `max_out_fn = "SYMBOL"`                | `jm method --max-out-fn SYMBOL` (the capacity function, when not the derived `<fn>_max_out`)                                                           | ✅ (gh-2680)                   |
| `max_out_args = ["ctrl"]`              | `jm method --max-out-arg ctrl` (repeatable; [what the bound is given](commands/extend.md#an-output-sized-by-more-than-its-input))                      | ✅ (gh-3171)                   |
| `params = [{name, type}]`              | `jm method --param name:type` (repeatable)                                                                                                             | ✅                             |
| `params … {out = true}` (or `mutable`) | `jm method --out-param name:T[]` (writable, repeatable)                                                                                                | ✅                             |
| `params … {str_hint = "..."}`          | (TOML only) an array refuses a `str`, with this appended                                                                                               | ✅ (gh-1756)                   |
| `params … {rank = N}`                  | (TOML only) an array of any other rank is refused                                                                                                      | ✅ (gh-805)                    |
| `params … {elements_per_sample = N}`   | (TOML only) the kernel's counts are in samples of N elements                                                                                           | ✅ (gh-1996)                   |
| `varargs = true`                       | `jm method --varargs`                                                                                                                                  | ✅                             |
| `extra_args = [{name, type}]`          | `jm method --extra-arg name:type` (alias for `params`)                                                                                                 | ✅ (0.14.2)                    |
| `variable_output = true`               | `jm method --variable-output`                                                                                                                          | ✅                             |
| `pass_capacity = true`                 | `jm method --pass-capacity`                                                                                                                            | ✅ (0.14.4)                    |
| `exact_max_out = true`                 | `jm method --exact-max-out`                                                                                                                            | ✅ (0.55.0)                    |
| `short_out = true`                     | `jm method --short-out`                                                                                                                                | ✅ (gh-2230)                   |
| `count_default = "EXPR"`               | `jm method --count-default EXPR`                                                                                                                       | ✅ (0.34.0)                    |
| `count_name = "NAME"`                  | `jm method --count-name NAME`                                                                                                                          | ✅ (gh-1074)                   |
| `no_count = true`                      | `jm method --no-count`                                                                                                                                 | ✅ (gh-2233)                   |
| `out_cols = "EXPR"`                    | `jm method --out-cols EXPR`                                                                                                                            | ✅ (gh-2115)                   |
| `nogil = true`                         | `jm method --nogil`                                                                                                                                    | ✅ (0.15.2)                    |
| `max_out = N` (sibling stub)           | `jm method --max-out N`                                                                                                                                | ✅ (0.13.23)                   |
| `multi_output = ["T", ...]`            | `jm method --multi-output T` (repeatable)                                                                                                              | ✅                             |
| `out_type = "T"`                       | `jm method --out-type T`                                                                                                                               | ✅                             |
| `out_divisor = N`                      | `jm method --out-divisor N`                                                                                                                            | ✅                             |
| `batch = true`                         | `jm method --batch`                                                                                                                                    | ✅                             |
| `bench = false`                        | `jm method --no-bench`                                                                                                                                 | ✅                             |
| `result_fields = [{name, type, doc?}]` | `jm method --result-field name:type[:doc]` (repeatable)                                                                                                | ✅ (0.13.23)                   |
| `single = true`                        | `jm method --single`                                                                                                                                   | ✅ (0.19.6)                    |
| `record_name = "..."`                  | `jm method --record-name NAME` (with `--single`)                                                                                                       | ✅ (0.19.8)                    |
| `record_module = "..."`                | `jm method --record-module MOD` (with `--single`)                                                                                                      | ✅ (0.19.14)                   |
| `record_doc = "..."`                   | `jm method --record-doc "text"` (with `--single`)                                                                                                      | ✅ (0.41.0)                    |
| `record_dtype = "STRUCT"`              | `jm method --record-dtype STRUCT` (with `--variable-output`)                                                                                           | ✅ (0.47.0)                    |
| `max_results = N`                      | (TOML only; default 64. A header-declared `<name>_max_out` sizes it instead, gh-2184)                                                                  | 🟡                             |
| `consumed_fn = "SYMBOL"`               | `jm method --consumed-fn SYMBOL` (the input a call left: a list of records offers it again, a `variable_output` method raises `RuntimeError`, gh-3175) | ✅ (gh-2204)                   |
| `consumed_exact = false`               | `jm method --consumed-inexact` (the error says `some of`: a chain has no true count)                                                                   | ✅ (gh-3175)                   |
| `none_on_empty = true`                 | `jm method --none-on-empty` (an empty result is `None`)                                                                                                | ✅ (gh-1418)                   |
| `error_on_empty = true`                | `jm method --error-on-empty` (an empty result raises)                                                                                                  | ✅ (gh-1159)                   |
| `count_type = "int64_t"`               | `jm method --count-type T` (a signed count; with `error_negative`, `< 0` raises)                                                                       | ✅ (gh-2012)                   |
| `error_sentinel = "SIZE_MAX"`          | `jm method --error-sentinel EXPR` (a `size_t` count's refusal value raises)                                                                            | ✅ (gh-2012)                   |
| `short_count = true`                   | `jm method --short-count` (a `size_t` count below the array input's length raises)                                                                     | ✅ (gh-3207)                   |
| `error_errno = true`                   | `jm method --error-errno` (the `OSError` carries the call's `errno`)                                                                                   | ✅ (gh-3208)                   |
| `error_filename = "path"`              | `jm method --error-filename NAME` (the constructor's path, as its filename)                                                                            | ✅ (gh-3208)                   |
| `why_fn = "…"`                         | `jm method --why-fn SYMBOL` (the C function asked for the sentence after a failure)                                                                    | ✅ (gh-3208)                   |
| `status_return = true`                 | `jm method --status-return` (the `int` is status only)                                                                                                 | ✅ (gh-823)                    |
| `why = true`                           | `jm method --why` (a refusal raises the sentence a trailing `const char **why` names)                                                                  | ✅ (gh-2574)                   |
| `status_out = true`                    | `jm method --status-out` (a refused count's `int *status` picks a `status_errors` row)                                                                 | ✅ (gh-2584)                   |
| `borrow = true`                        | `jm method --borrow` (a zero-copy view of state memory)                                                                                                | ✅ (gh-1312)                   |
| `borrow_count = "PARAM"`               | `jm method --borrow-count PARAM`                                                                                                                       | ✅ (gh-1312)                   |
| `borrow_writeable = true`              | `jm method --borrow-writeable`                                                                                                                         | ✅ (gh-1312)                   |
| `status_fn = "SYMBOL"`                 | `jm method --status-fn SYMBOL` (why a borrow returned NULL)                                                                                            | ✅ (gh-1418)                   |
| `status_errors = [{...}]`              | `jm method --status-error STATUS:Exc[:msg]` (with `--status-fn`, `--status-return` or `--status-out`; repeatable)                                      | ✅ (gh-1418, gh-2470, gh-2584) |
| `releases = ["..."]`                   | `jm method --releases NAME[,NAME…]`                                                                                                                    | ✅ (gh-1426)                   |
| `release_count = "PARAM"`              | `jm method --release-count PARAM`                                                                                                                      | ✅ (gh-1426)                   |
| `strict = true`                        | `jm method --strict` (refuse, never cast, an array input)                                                                                              | ✅ (gh-1426)                   |
| `error_negative = true`                | `jm method --error-negative`                                                                                                                           | ✅ (0.49.0)                    |
| `error = "EXC"`                        | `jm method --error EXC`                                                                                                                                | ✅ (0.49.0)                    |
| `error_message = "..."`                | `jm method --error-message TEXT`                                                                                                                       | ✅ (0.49.0)                    |
| `py_return_type = "..."`               | `jm method --py-return-type STR`                                                                                                                       | ✅                             |
| `manual_stub = true`                   | `jm method --manual-stub` (binding hand-written in `_ext_<obj>_extra.c`; `.pyi` stub kept verbatim)                                                    | ✅ (gh-428)                    |
| `codec = "..."`                        | (TOML only) variant codec applied to the result                                                                                                        | 🟡                             |
| `sink_fn = "SYMBOL"`                   | (TOML only) C sink the method feeds instead of returning                                                                                               | 🟡                             |
| `impl = "..."` body                    | (manifest only; `jm method --impl` lifts once and records nothing)                                                                                     | ✅                             |
| `impl_file`, `replace`                 | (manifest only; `--impl` / `--replace` record nothing)                                                                                                 | ✅                             |

### `[[<component>.properties]]` entries

| TOML field                                                                      | CLI flag                                                                                          | Status      |
| ------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------- | ----------- |
| `name`, `type`                                                                  | `jm property <obj> <prop> --type T`                                                               | ✅          |
| `writable = true`                                                               | `jm property --writable`                                                                          | ✅          |
| `field = true`                                                                  | `jm property --field`                                                                             | ✅          |
| `error`, `error_message`                                                        | `jm property --writable --error EXC` / `--error-message TEXT` (a setter that refuses, gh-2182)    | ✅          |
| `getter_status = true`                                                          | `jm property --getter-status` (a getter that can fail, gh-2538)                                   | ✅          |
| `getter_error`, `getter_error_message`                                          | `jm property --getter-error EXC` / `--getter-error-message TEXT` (a writable one's read, gh-2543) | ✅          |
| `buf_field`, `len_field`, `valid_field`, `expr`                                 | `jm property --buf-field` / `--len-field` / `--valid-field` / `--expr`                            | ✅ (0.30.2) |
| `doc = "..."`                                                                   | `jm property --doc "text"`                                                                        | ✅          |
| `enum = "<name>"`                                                               | `jm property --enum NAME` (decode through a top-level `[[enum]]`)                                 | ✅          |
| `value_type`, `count_fn`, `key_fn`, `value_fn`                                  | `jm property --type dict\|list\|tuple --value-type T` / `--count-fn` / `--key-fn` / `--value-fn`  | ✅          |
| `capsule = "<name>"`, `capsule_type = "T *"`                                    | `jm property --type capsule --capsule NAME` / `--capsule-type T`                                  | ✅          |
| `codec`, `entry_fn`, `entry_type`, `type_field` / `count_field` / `value_field` | (TOML only) see [Variant codecs](#variant-codecs-codecname)                                       | 🟡          |

### `[[<component>.extra_methods]]` entries

A method jm cannot express is written by hand, as a CPython function in the
object's `_extra.c` — `native/src/<comp>/<comp>_ext_extra.c` for a standalone
object, `native/src/<cname>/<cname>_ext_<comp>_extra.c` in a module — a file
jm includes and never modifies. A row here is what makes it reachable: jm
renders its `PyMethodDef` entry into the object's method table, a prototype
above the table, the `#include` of the file and the `.pyi` member. It is the
composer's [`extra_methods`](object-of-objects.md) key, for an ordinary object
(gh-1997).

```toml
[[fft.extra_methods]]
name    = "execute_ci16"                 # the Python method name
fn      = "FFTObj_execute_ci16"          # the C function you write
flags   = "METH_VARARGS"                 # default METH_NOARGS
args    = "iq: NDArray[np.int16]"        # raw Python, for the .pyi
returns = "NDArray[np.complex64]"        # raw Python; default None
doc     = "FFT of interleaved int16 I/Q."
```

| TOML field                                      | CLI flag    | Status       |
| ----------------------------------------------- | ----------- | ------------ |
| `name`, `fn`, `flags`, `args`, `returns`, `doc` | (TOML only) | ✅ (gh-1997) |

The `doc` is the method's whole docstring on both faces, the `.pyi` member
and the runtime `__doc__`, and jm generates nothing beside it. So it can be
a full numpy docstring with `Parameters`, `Returns` and an `Examples`
doctest (gh-2059). A `doc` that ends in an example gets a blank line before
the stub's closing quotes, so a text-mode `.pyi` doctest ends the example
there (gh-2176).

Write the function with exactly the signature its `flags` imply, `self`
included as a `PyObject *` (cast it to the object's struct inside):
`METH_NOARGS`, `METH_O` and `METH_VARARGS` take
`(PyObject *self, PyObject *arg)`, `METH_KEYWORDS` adds a `PyObject *kwds`,
and `METH_FASTCALL` rows get CPython's fastcall signature. jm declares it with
that signature above the table, so a different one does not compile. A
declared row always includes the file, so it can be written before or after
the `apply` that declares it; if it is missing, the build fails naming it.

In a module the prototypes go in the aggregator, before the object's
fragment, so a row works whether the fragment is sacred or `generated` — which
is what lets a hand-written method survive [`jm adopt`](#who-owns-a-modules-binding-fragment):
move the function into the `_extra.c`, declare its row, and the fragment's
table loses nothing on the flip. The core functions it calls stay
link-checked: the object's `native/tests/test_<obj>_symbols.c` is read from
the hook as well as the binding (gh-2175).

The rows follow the generated ones in the table, in the order declared. `apply`
refuses a row whose `name` a member jm generates already holds (`reset`, a
property, `__enter__`, …) or a `[[<component>.methods]]` entry declares, two
rows of one name, one `fn` given two different `flags`, an `fn` the object's
`_core.h` declares (a core function, not a CPython method), and an `fn` the
binding jm generates already declares — a wrapper such as `Solo_reset`, a
type's `Solo_dealloc` or `SoloType`, read off jm's own render of the
`_ext.c` (in a module, of every fragment it includes), since the row's
prototype would conflict with it (gh-2005). A
`manual_stub` method of the same name may stand beside the row: the row's stub
replaces its placeholder, and a stub you wrote by hand stays yours. A view
does not inherit the rows — each function is written against the parent's
struct. `jm script` names the rows in a NOTE, since no flag spells them.

### `[[<component>.views]]` entries

| TOML field                             | CLI flag                                                      | Status       |
| -------------------------------------- | ------------------------------------------------------------- | ------------ |
| `class_name`, `create_fn`              | `jm view <obj> <Class> --module <mod> --create-fn <fn>`       | ✅ (0.31)    |
| `module`                               | `jm view --module <mod>` naming another object module         | ✅ (gh-2516) |
| `create_core`                          | `jm view --create-core <object>`: the core owning `create_fn` | ✅ (gh-2681) |
| `doc = "..."`                          | `jm view --doc "text"`                                        | ✅ (0.31)    |
| `init_params = [{name, type, ...}]`    | `jm view --init-param name:type[:default]` (repeatable)       | ✅ (0.31)    |
| `exclude_properties = ["..."]`         | `jm view --exclude-property name` (repeatable)                | ✅ (0.31)    |
| `exclude_methods = ["..."]`            | `jm view --exclude-method name` (repeatable)                  | ✅ (0.31)    |
| `properties = [{...}]`                 | `jm property <obj> <prop> --view <Class>`                     | ✅ (0.32)    |
| `methods = [{...}]`                    | `jm method <obj> <meth> --view <Class>`                       | ✅ (0.32)    |
| `warnings = [{...}]`                   | `jm warning <obj> --view <Class>`                             | ✅ (0.33)    |
| `create_error`, `create_error_message` | `jm error <obj> --view <Class> --category EXC --message TEXT` | ✅ (gh-580)  |
| `create_why`                           | (manifest only)                                               | ✅ (gh-2552) |
| `create_nogil`                         | (manifest only)                                               | ✅ (gh-3204) |
| `create_errno`, `create_filename`      | (manifest only)                                               | ✅ (gh-3208) |
| `init_post_parse = "..."`              | (manifest only)                                               | ✅ (gh-2401) |

### `[<component>]` lifecycle impl bodies

| TOML field                                     | CLI flag                    | Status       |
| ---------------------------------------------- | --------------------------- | ------------ |
| `impl = "..."` (step body)                     | (manifest only)             | ✅           |
| `impl_file = "path::funcname"` / `"path::N:M"` | (manifest only)             | ✅ (0.14)    |
| `create_impl = "..."` / `create_impl_file`     | `jm object --impl create::` | ✅ (0.13.23) |
| `reset_impl = "..."` / `reset_impl_file`       | `jm object --impl reset::`  | ✅ (0.13.23) |
| `destroy_impl = "..."` / `destroy_impl_file`   | (manifest only)             | ✅ (0.13.23) |
| `replace = { "old" = "new" }`                  | (manifest only)             | ✅           |
| `init_post_parse = "..."`                      | (TOML only)                 | 🟡           |

`jm apply` and `jm regenerate` re-stamp these bodies from the manifest. Each
`_impl` and its `_impl_file` are mutually exclusive, and `replace` applies to
the `impl` / `impl_file` body only.

With `create_impl` (or its `_file`), jm does not know what a field holds after
construction, so the class Examples read no state back and the generated
accessor tests assert no initial value (gh-2959).

`jm object --impl` is a different thing: a one-shot lift at scaffold time that
splices a body into the generated source (`--impl file::funcname`,
`--impl create::file::funcname` and the other slot prefixes,
`--replace old::new`). Its `--impl file::N:M` form lifts source lines `N..M`
(inclusive, 1-based) instead of a named function body; it composes with the
slot prefixes (`create::file::N:M`) and out-of-bounds ranges error cleanly.

The `create::` and `reset::` slots are recorded in the manifest, as an inline
`create_impl` (gh-2959) and `reset_impl` (gh-2991) holding the lifted body
after `--replace`; the other forms record nothing. Each refuses an empty
body, and one holding a
[placeholder](porting-guide.md#inline-impl-placeholder) such as
`{component}`, since neither would replay as it was lifted. A recorded body
replaces every assignment jm would write, so a state field added later with
`jm add` is assigned only once the body assigns it. `--impl reset::` with
`--no-reset` is refused: there is no `reset()` to hold the body (gh-2991).

### `[module.<name>]` keys

| TOML key                              | CLI flag                                          | Status       |
| ------------------------------------- | ------------------------------------------------- | ------------ |
| `objects` (list)                      | (auto-populated by `jm object --module <mod>`)    | ✅           |
| `extra_link_libs`                     | `jm module --extra-link-libs TARGET` (repeatable) | ✅ (0.13.23) |
| `extra_include_dirs`                  | `jm module --extra-include-dirs DIR` (repeatable) | ✅ (0.13.23) |
| `extra_types`                         | `jm module --extra-types NAME` (repeatable)       | ✅ (0.13.23) |
| `module_init_fn = "f"`                | (TOML only)                                       | ✅ (gh-3174) |
| `functions_in_core = "true"`          | `jm module --functions-in-core`                   | ✅ (gh-247)  |
| `doc = "..."`                         | `jm module --doc STR`                             | ✅           |
| `no_generate = "true"`                | (TOML only)                                       | 🟡           |
| `no_generate_reason = "..."`          | (TOML only)                                       | 🟡           |
| `functions`                           | (auto-populated by `jm function --module <mod>`)  | ✅           |
| `reexports = { sub = ["name", ...] }` | (TOML only)                                       | 🟡 (0.15.1)  |
| `platforms = ["linux", "macos"]`      | (TOML only)                                       | 🟡           |
| `package = "<dir>"`                   | `jm module --package DIR`                         | ✅ (gh-2064) |

`reexports` folds names from a *sibling* extension (typically a `no_generate`
module whose binding/`.pyi` are hand-written) into this module's generated
`__init__.py` — both the import block and `__all__` — so the re-export glue
regenerates from the manifest instead of being a hand-edit `jm apply` would
clobber. Output is single-line, matching the rest of the package.

`package` (gh-523) puts the module's Python in a sibling package's directory
instead of one named after the module — `package = "io"` lands a `reader`
module in `src/<pkg>/io/`, beside the classes already there. That package's `__init__.py`
re-exports the module's classes, so they import from `<pkg>.<package>`, and
everything jm writes that names one follows it (gh-2054): the `.pyi` and
runtime doctests, `test_<obj>.py` and the element contract beside it, an
`object` reference's `.pyi` import, and the `pep723` and `console` apps. The
extension keeps its own name inside it (`<pkg>/<package>/<module>.so`), and
so do its C symbols and `native/src/`. Under `layout = "nested"` the C
headers follow `package` too (gh-2427): each member's header, test and
benchmark sit at `<package>/<object>/`, and so does its C
(`native/src/<package>/<object>/`, gh-2459); changing `package` on an
existing module is a move `jm apply` makes, with the includes naming the
moved headers respelled.
Declare it with `jm module <name> --package <dir>`: set in the manifest after
the module exists, the key leaves what `jm module` wrote in the module's own
directory behind (gh-2081). The value is a directory below `src/<pkg>/`: one
or more `/`-separated segments, each an ASCII identifier (`io`, `dsp/io`), or
`"."` for the package itself. Anything else (`../evil`, `a b`, `1x`,
`Other-Pkg`, or the dotted `a.b`) is refused before anything is written, on
the flag and when the manifest loads.

#### A module built on some platforms only

`platforms` (gh-1463) names the platforms a module's extension is built on,
from `linux`, `macos` and `windows`. Use it when the module sits on a core
that only exists on some platforms — a POSIX-only library whose CMake target
you define under `if(NOT WIN32)` yourself:

```toml
[module.stream_sink]
kind = "handle"
package = "wfm"
extra_link_libs = ["$<TARGET_OBJECTS:stream_core_obj>"]
platforms = ["linux", "macos"]
```

It applies to every module kind and changes two generated files:

- the module's `CMakeLists.txt` builds its extension under
    `if(BUILD_PYTHON AND (<platform test>))` instead of `if(BUILD_PYTHON)`, so
    elsewhere nothing references the missing target;
- wherever the module's names are imported into an `__init__.py` — its own,
    or another module's `reexports` — the import and the names' `__all__`
    entry move into a block that runs only on those platforms. Elsewhere the
    names are **absent**, and the rest of the package imports normally.

A platform jm does not know is refused when the manifest loads, rather than
quietly dropped from the build. Listing all three is the same as leaving the
key out. The key scopes the Python extension only: a plain module's C cores
still compile everywhere, and your own `<module>_extra.cmake` runs after the
guard, so guard anything platform-specific in it yourself.

### `[[module.<name>.functions]]` entries

| TOML field                                    | CLI flag                                                                           | Status       |
| --------------------------------------------- | ---------------------------------------------------------------------------------- | ------------ |
| `name`, `return_type`, `doc`                  | `jm function <fn> --module <mod> --return-type T --doc STR`                        | ✅           |
| `params = [{name, type, out?}]`               | `jm function --param name:T` + `--out-param name:T[]`                              | ✅ (0.13.22) |
| `params … {mutable = true}`                   | (synonym for `out` — writable array param)                                         | ✅ (0.15.3)  |
| `params … {type = "int", out = true}`         | `jm function --out-param name:T` — a scalar output, returned to Python             | ✅ (gh-2683) |
| `params … {str_hint = "..."}`                 | (TOML only) an array refuses a `str`, with this appended                           | ✅ (gh-1756) |
| `params … {rank = N}`                         | (TOML only) an array of any other rank is refused                                  | ✅ (gh-805)  |
| `params … {elements_per_sample = N}`          | (TOML only) the C counts samples of N elements                                     | ✅ (gh-805)  |
| `inline = true`                               | `jm function --inline`                                                             | ✅           |
| `out_type = "T"`                              | `jm function --out-type T`                                                         | ✅ (0.13.23) |
| `out_type = "T[n]"`                           | `jm function --out-type 'T[n]'`                                                    | ✅ (gh-1888) |
| `variable_output = true`, `out_size = "EXPR"` | `jm function --variable-output --out-type T --out-size EXPR`                       | ✅ (gh-335)  |
| `out_type = "str"`                            | (TOML only)                                                                        | 🟡 (0.71.2)  |
| `check_return = true`                         | `jm function --check-return`                                                       | ✅ (gh-363)  |
| `why = true`                                  | `jm function --why` (with `--check-return`)                                        | ✅ (gh-1706) |
| `status_errors = [{...}]`                     | `jm function --status-error STATUS:Exc[:msg]` (with `--check-return`; repeatable)  | ✅ (gh-1614) |
| `result_fields = [{name, type}]`              | `jm function --result-field name:type` (repeatable)                                | ✅ (0.13.23) |
| `result_fields`, `out_size = "EXPR"`          | `jm function --result-field name:type --out-size EXPR`                             | ✅ (gh-2205) |
| `single = true`, `result_fields`              | `jm function --single --result-field name:type[:doc]` — one record by value        | ✅ (gh-2755) |
| `record_name`, `record_module`, `record_doc`  | `jm function --record-name` / `--record-module` / `--record-doc` (with `--single`) | ✅ (gh-2755) |
| `max_results`                                 | (TOML only)                                                                        | 🟡           |
| `max_results_param`                           | (TOML only)                                                                        | 🟡           |
| `impl = "..."` body                           | (manifest only; `jm function --impl` lifts once and records nothing)               | ✅           |
| `impl_file`, `replace`                        | (manifest only; `--impl` / `--replace` record nothing)                             | ✅           |

#### A function that returns a string

`out_type = "str"` is the one `out_type` that is not an array of a C scalar
(gh-1180). On a `variable_output` function it makes jm allocate the buffer,
call C, and hand back a Python `str` — the caller allocates nothing:

```toml
[[module.cvt.functions]]
name           = "bin_to_hex"
return_type    = "size_t"      # the number of characters written
variable_output = true
out_type       = "str"
out_size       = "bits_len * 2"   # the capacity, as C over the args

[[module.cvt.functions.params]]
name = "bits"
type = "uint8_t[]"
```

```c
/* in project my_project: the C symbol carries the c_prefix */
size_t my_project_bin_to_hex(const uint8_t *bits, size_t bits_len, char *out);
```

```python
bin_to_hex(np.array([0x1a, 0xcf, 0xfc, 0x1d], np.uint8))   # '1acffc1d'
```

`str` names the **Python** shape; the C you implement takes a `char *`. The
integer return is required and jm refuses without one — a `void` function
cannot say how much it wrote, and hunting for a NUL the callee may never have
written is a read past the end waiting to happen. `char` is deliberately not a
supported scalar type: `char[]` in a param position is refused with a message
naming `uint8_t[]` for a byte buffer and this key for text.

#### A function that returns scalar outputs

A **scalar** param with `out = true` is an output the C function writes
(gh-2683). The prototype takes `T *name`, Python does not pass it, and the
binding hands back its value: the value itself for one out param, a tuple in
declared order for several. A lookup that returns a pair, and refuses a key it
has no row for:

```toml
[[module.wlan.functions]]
name         = "rate_from_mbps"
return_type  = "int"
check_return = true
status_errors = [{ status = "MY_NO_RATE", error = "ValueError", message = "no rate" }]
params = [
    { name = "mbps",   type = "int" },
    { name = "n_bpsc", type = "int", out = true, doc = "Bits per subcarrier." },
    { name = "code",   type = "int", out = true, doc = "Coding rate code." },
]
```

```c
/* MY_NO_RATE is your header's constant for "no row for this rate" */
int my_project_rate_from_mbps(int mbps, int *n_bpsc, int *code);
```

```python
rate_from_mbps(54)    # (6, 3)
rate_from_mbps(7)     # ValueError: no rate
```

The stub says so (`def rate_from_mbps(mbps: int) -> tuple[int, int]`), and
its `Returns` section lists each out param with its `doc`. The binding zeroes
each out before the call and returns it after, so a kernel that writes none
returns zeros.

The C return has to go somewhere other than the result, so a scalar out is
accepted on a `void` function, or with `check_return = true` -- whose `int`
status raises (through `status_errors` and `why` as usual) before the outs
are returned. Any other return is refused at load, and so is an out that is
not a plain integer, real or complex scalar (an enum, `path`, `bytes`, a
capsule, a string), one with a `default`, and one on a function that also
allocates an `out_type` / `result_fields` / `variable_output` result. A
scalar out on a **method** is refused at load: only a module function has the
binding yet (gh-2685). An array `out` param keeps its meaning, the caller's
buffer to fill, and the two kinds may be mixed.

#### A function that returns one record

`single = true` with `result_fields` makes a function return ONE named
record (gh-2755), the shape a [`--single` method](commands/extend.md#record-shapes)
returns. The C function returns the `return_type` struct by value, and Python
gets a `PyStructSequence`: unpackable like a tuple, each field also reachable
by name.

```toml
[[module.ccsds.functions]]
name          = "scene"
return_type   = "my_scene_t"
single        = true
record_name   = "Scene"
result_fields = [
    { name = "chip_rate", type = "double" },
    { name = "ratio",     type = "double" },
]
params = [{ name = "fc", type = "double" }, { name = "spc", type = "double" }]
```

```c
/* my_scene_t is yours: declare it in the module header, above the
 * prototype jm writes there. */
typedef struct { double chip_rate; double ratio; } my_scene_t;
my_scene_t my_project_scene(double fc, double spc);
```

```python
from my_project.ccsds import Scene, scene

r = scene(1e6, 4.0)   # my_project.ccsds.Scene(chip_rate=250000.0, ratio=8.0)
r.chip_rate           # 250000.0
isinstance(r, Scene)  # True
```

The module creates the type at import and publishes it under `record_name`
(derived from `return_type` when omitted: `my_scene_t` is `MyScene`), the
package re-exports it, and the stub declares the record class and annotates
the function `-> Scene`. A method and a function returning the same record
name and fields share one type. `record_doc` documents the type and
`record_module` overrides its `__module__`, as on a method; a field with no
`doc` reads the `///<` member doc on that field of the struct in the module
header. Refused at load, naming the key: `single` with no `result_fields`,
`record_name` / `record_module` / `record_doc` without `single`, and a key a
by-value record never reads (`check_return`, `why`, `status_errors`,
`out_type`, `variable_output`, `out_size`, `max_results`,
`max_results_param`). `jm function --single --record-name NAME` writes the
same row.

#### One record class shared by several modules

When two modules return the same C struct, let one module define the record
and name that module in the others (gh-3157), on a method or a function:

```toml
# module ber defines RateInterval
[[meter.methods]]
name          = "ber"
single        = true
return_type   = "rate_t"
record_name   = "RateInterval"
result_fields = [
  { name = "p_hat", type = "double" },
  { name = "errors", type = "size_t" },
]

# module wfm returns ber's class
[[reader.methods]]
name          = "fer"
single        = true
return_type   = "rate_t"
record_name   = "RateInterval"
record_module = "my_pkg.ber"
result_fields = [
  { name = "p_hat", type = "double" },
  { name = "errors", type = "size_t" },
]
```

`isinstance(reader.fer(), my_pkg.ber.RateInterval)` is then true, and
`my_pkg.wfm.RateInterval` is the same class. `record_module` is the path the
defining module's classes are imported from, so a module's `package` counts.
Declare the columns once with [`[[<obj>.records]]`](commands/extend.md#record-shapes) and
neither row needs `result_fields`.

- Importing `my_pkg.wfm` imports the extension of `my_pkg.ber`.
- Fields that differ between the two are refused, as are two modules that
    take records from each other: neither could be imported first.
- A `record_module` that names no module of the project defining the record
    sets the type's `__module__` and nothing else.

### Counts

Read the column above rather than a number here: this section used to state
counts, and they had drifted to 11 🟡 and ~66 ✅ while the table said 16 and 91.

- **✅ on main**: every common path (Phase 2 stack shipped in 0.13.23)
- **🟡 CLI flag pending**: rare modifiers (`opaque`, `no_ctor`, `controllable`, `init_post_parse`, `real_type`/`real_create_fn` init-param details, `no_generate` module, `max_results` / `max_results_param`). These are foot-guns to close: TOML is the persistence layer, not the user interface.

Phase 2 acceptance bar — "every TOML field has a 'Reachable via CLI' column ✓" — is met for the common path. The remaining 🟡 rows are open CLI-parity gaps, not by-design exceptions.

______________________________________________________________________

## Schema reference

The manifest's root -- and an included fragment's -- holds only tables:
the reserved sections (`[project]`, `[module.<name>]`, `[[enum]]`,
`[codec.<name>]`, `[[app]]`, `[[group]]`, `[template.<name>]`), the
`include` list, and
one `[<object>]` table per component. Any other top-level key -- a bare
`record_name = "..."` above the first table, or a `[[widget]]` array of
tables -- declares nothing, and every command refuses it, naming the key
(gh-2974). Put the key in the table it belongs to.

### `[project]`

| Key                | Type                             | Default                          | Set by                                             |
| ------------------ | -------------------------------- | -------------------------------- | -------------------------------------------------- |
| `name`             | string                           | —                                | `just-makeit new <name>`                           |
| `version`          | string                           | `pyproject.toml`, else `"0.1.0"` | `just-makeit new` / `just-makeit config version X` |
| `build`            | `"cmake"` or `"make"`            | `"cmake"`                        | `--build-system make`                              |
| `perf`             | `"true"` or `"false"`            | `"false"`                        | `--perf`                                           |
| `pytest`           | `"true"` or `"false"`            | `"false"`                        | `--pytest`                                         |
| `pytest_benchmark` | `"true"` or `"false"`            | `"false"`                        | `--pytest-benchmark`                               |
| `c_prefix`         | C identifier                     | the package name (`jm new`)      | `--c-prefix P` / `--no-c-prefix`                   |
| `layout`           | `"flat"`/`"mirrored"`/`"nested"` | `"flat"`                         | manifest only                                      |
| `schema`           | string                           | the current schema               | `jm new`; migrated by `jm upgrade`                 |
| `jm_version`       | string                           | the running jm                   | `jm new`; raised by `jm apply`                     |

The full key list, with the CLI flag for each, is the
[Complete CLI ↔ TOML mapping](#complete-cli-toml-mapping) above.

#### Names beginning `Py` are CPython's

`Python.h` owns every C name beginning `Py` or `_Py`, so jm refuses a name it
would derive one from: a project, `c_prefix`, object, view, module, module
function, handle or composer type, or composer `backing`. An object `py_list`
is the class `PyList`, whose C struct `PyListObject` is CPython's own. The
test is on the C name, so `Python` and `Pyramid` (`Py` and then a lowercase
letter) are fine, and so is `py_gain` as a method or a state field. A name you
write yourself (`fn`, `create_fn`, a record's struct) is not checked.

The refusal ends with the key or table to change. A manifest already holding
such a name is refused by every command, `jm remove` included, so make that
edit by hand.

#### Omitting `version` defers to `pyproject.toml`

`version` is the one `[project]` key you may delete. Leave it out and jm reads
`[project] version` from `pyproject.toml` instead of declaring a version of its
own:

```toml
# just-makeit.toml
[project]
name = "my_project"
# no version -- pyproject.toml is authoritative
```

The manifest then stops being a version carrier. That matters because a release
has to bump every file that holds a copy, and `just-makeit.toml` was one a human
had to remember; deleting it also makes the `VERSION` drift finding
*unrepresentable* for `pyproject.toml` rather than merely detected, since the
file jm reads the version **from** cannot disagree with it.

Three things this deliberately does not do:

- **A declared version still wins.** An existing manifest is untouched, and
    `pyproject.toml` is not consulted at all. This is opt-in by deletion.
- **jm never writes the resolved version back.** It is resolved when the
    manifest is read and dropped again when it is written, so a mutating command
    like `just-makeit object` cannot silently restore the key you removed.
- **`jm_version` is unaffected.** It pins the *tool*, not the project, and stays
    a literal.

If the manifest omits `version` and `pyproject.toml` supplies none either, the
default is still `"0.1.0"`.

The other copies (`CMakeLists.txt`, the `Doxyfile`, `native/src/<pkg>_lib.c`,
`bootstrap.toml`) are create-only and still carry their own literal, so they are
still checked -- see [`status`](commands/build.md#just-makeit-status).
`just-makeit config version X` writes `X` into `pyproject.toml` and each of
them, and leaves the manifest without a version (gh-2069).

### `[<object>]`

One section per standalone object or module-member object. The section name
is whatever you passed to `just-makeit object <name>`.

| Key           | Type                     | Default                                                       | Set by          |
| ------------- | ------------------------ | ------------------------------------------------------------- | --------------- |
| `arg_type`    | string                   | `"float _Complex"`                                            | `--arg-type`    |
| `return_type` | string                   | as [`--return-type`](commands/scaffold.md#just-makeit-object) | `--return-type` |
| `mutable`     | `"true"` or `"false"`    | `"false"`                                                     | `--mutable`     |
| `no_state`    | `"true"` or `"false"`    | `"false"`                                                     | `--no-state`    |
| `no_step`     | `"true"` or `"false"`    | `"false"`                                                     | `--no-step`     |
| `no_reset`    | `"true"` (only when set) | _(absent)_                                                    | `--no-reset`    |

These are the keys every object carries. The full list, with the CLI flag for
each, is [`[<component>]` keys](#component-keys) above.

### `[[<object>.state]]`

One entry per `--state` declaration.

| Key        | Type   | Notes                                                                         |
| ---------- | ------ | ----------------------------------------------------------------------------- |
| `name`     | string | ASCII letters/digits/underscores, no leading digit                            |
| `type`     | string | C type; append `[N]` for fixed arrays                                         |
| `default`  | string | C initialiser expression                                                      |
| `doc`      | string | The field's docstring, rendered verbatim (gh-1493)                            |
| `str_hint` | string | `T[N]` field only: `set_<name>` refuses a `str`, with this appended (gh-1761) |

### `[[<object>.array_args]]`

Fixed-size array constructor arguments added with `--array-arg`.

| Key    | Type   | Notes                                                                                                                                                         |
| ------ | ------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name` | string | Argument name                                                                                                                                                 |
| `type` | string | Stored as NumPy dtype name (`float32`, `float64`, `complex64`, …); C types (`float`, `double`, `float _Complex`, …) are also accepted on input and normalised |

A hand-written row may spell `type` as `dtype`. Those are the row's only keys:
any other is reported as an unknown key naming the row, and does nothing
(gh-2008). A constructor array that needs `rank` or `elements_per_sample` is
declared as an [`[[<object>.init_params]]`](#objectinit_params) row instead,
typed as a C array such as `"float[]"` (gh-2004).

### `[[group]]` and `[[<object>.init_groups]]`

A **field group** is a repeat declared once and instantiated under a prefix
(gh-999). jm's type vocabulary has no struct in either direction, so a C
descriptor built from N copies of the same small field set had to be flattened
into one long name-prefixed constructor list — written out once per repeat,
with every `default`, `doc` and `enum` binding duplicated N times and free to
drift, since jm saw N unrelated params.

```toml
[[enum]]
name   = "wfm_seq_kind"
values = ["literal", "lfsr"]

[[group]]
name = "wfm_seq"

[[group.fields]]
name    = "kind"
type    = "enum:wfm_seq_kind"
default = "literal"
doc     = "Which sequence family this leg uses."

[[group.fields]]
name = "len"
type = "size_t"
```

```toml
[[frame.init_groups]]
group  = "wfm_seq"
prefix = "preamble"      # -> preamble_kind, preamble_len

[[frame.init_groups]]
group  = "wfm_seq"
prefix = "sync"          # -> sync_kind, sync_len
```

| Key      | Table                   | Notes                                                                                                                                                                                                                                                                                                                                                               |
| -------- | ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`   | `[[group]]`             | The group's name, referenced by `init_groups.group`.                                                                                                                                                                                                                                                                                                                |
| `fields` | `[[group]]`             | `[[group.fields]]` entries. Every key an `init_params` entry accepts is accepted here — `type`, `default`, `doc`, `required`, `c_type`, `derived`, the array and capsule forms. (`enum` is **not** one of them: it is a method-param, property and function-param key. A constructor parameter spells its enum in `type`, as `enum:<name>` or `string_enum:a,b,c`.) |
| `group`  | `[[<obj>.init_groups]]` | Which group to instantiate.                                                                                                                                                                                                                                                                                                                                         |
| `prefix` | `[[<obj>.init_groups]]` | Prepended as `<prefix>_<field>`. Omit it to use the bare field names.                                                                                                                                                                                                                                                                                               |

A row whose `group` names no `[[group]]`, or has no `group`, is refused when
the manifest is read, listing the declared groups (gh-1914). Every command
refuses it; it was once skipped in silence.

**This is not jm learning structs**, and the expansion is *exactly* the
hand-written list. The C prototype, the kwlist, the `.pyi` and the docstrings
are byte-identical to writing the params out yourself — which is the point: it
declares the repeat, it does not add a type.

**`[[group]]` is a top-level SSOT table**, like `[[enum]]`. A group is
referenced by name from component tables in any fragment, so it lives in
`just-makeit.toml` rather than in one of them.

**The declaration is what round-trips.** The expansion happens when the
manifest is read and is folded back when it is written, so `jm apply`,
`jm property` and every other mutating command leave the two `init_groups` rows
in place and never write the expanded params out beside them.

Groups instantiate **after** the object's explicit `init_params`, which is the
order the manifest reads in — so a hand-written param and a grouped one coexist
predictably:

```toml
[[frame.init_params]]
name = "crc"
type = "int"
# -> crc, preamble_kind, preamble_len, sync_kind, sync_len
```

A row naming a group that does not exist is left alone rather than raised on:
`jm` reports the unrecognised declaration the way it reports any other typo,
instead of turning it into a traceback out of every command at once.

______________________________________________________________________

### `[[<object>.init_params]]`

Constructor-only parameters added with `--init-param` (no getter/setter, no
reset). Same `name` / `type` / `default` keys as `state`. Besides the scalar /
array types, two opaque pseudo-types are accepted (both required-positional, no
default): `type = "path"` (an `os.fspath` coerced to a borrowed `const char *`,
gh-515) and `type = "bytes"` (a read-only bytes-like coerced to a borrowed
`(const void *, size_t)` pair via `y#`, gh-565). Both are manifest-only: they
have no `--init-param` spelling, so declare them in the table. The C
constructor must copy either borrow before returning.

An array init-param is a **required positional** by default. To make one
omittable, give it `default = "[]"` (gh-611):

```toml
[[frame.init_params]]
name    = "preamble"
type    = "uint8_t[]"
default = "[]"
```

Omitted, passed `None`, or passed anything empty (`[]`, or a size-0 array of
any rank or shape), it reaches `create()` as `NULL` with length `0`, which is
the convention C already uses for "no array". The stub says so:
`preamble: npt.NDArray[np.uint8] | bytes | bytearray | memoryview | None = None`. Any number of arrays compose: they share **one** `create()` call with a
`NULL`/`0` pair each, so a constructor describing a composite of
independently-absent parts is spelled directly:

```python
Frame(sync=sync, crc="crc16")        # preamble and payload absent
```

`"[]"` is the only accepted default (an array has no other zero jm could
invent). A 2-D array takes it too (gh-2945): omitted, it reaches `create()` as
`NULL, 0, 0`, a `NULL` pointer and both extents zero, under whatever names
[`derived`](#naming-what-the-constructor-declares) gives them. A 1-D array's
`derived` applies the same way, as `0, NULL`.

```toml
[[resampler.init_params]]
name    = "bank"
type    = "float[][]"
default = "[]"
derived = ["num_phases", "num_taps"]
```

```c
my_project_resampler_state_t *my_project_resampler_create(const float *bank,
                                  size_t num_phases, size_t num_taps);
```

An array with elements must be 2-D, as a required one must (`rank = [1, 2]`
reads a 1-D one as a single row); an empty one is absent whatever its rank. An array has at most two dimensions; `T[][][]` is
refused.

**This is not `optional`.** That key is array *dispatch*: passing the array
selects a different `create_fn` instead of `<pkg>_<comp>_create`. Omitted,
passed `None`, or passed anything empty, as above, the array is absent and
`create()` is called without it (gh-2951): `create_fn` is only ever handed an
array with elements. Dispatch picks one constructor, so it does not compose — jm refuses `optional` on more
than one array, and refuses it with no `create_fn`, pointing here in both
cases (gh-1004 / gh-1005). An init-param may also not be named
`<array>_len`, which is the length parameter jm derives for the array beside
it (gh-1002).

**dtype dispatch** is the other per-call choice. A 1-D array declaring
`real_type` and `real_create_fn` calls `real_create_fn` when the caller
passes an ndarray of exactly that dtype, and `<pkg>_<comp>_create` with the
declared type otherwise:

```toml
[[fir.init_params]]
name           = "taps"
type           = "float _Complex[]"
real_type      = "float[]"
real_create_fn = "fir_create_real"
```

Only a 1-D ndarray of the `real_type` dtype (here `float32`) reaches
`real_create_fn`. Everything else takes the default constructor and is
converted exactly as a plain array param of the declared type would be: a
list of floats, `None`, an array of another rank. numpy decides what
converts, as it does for any array param (gh-1826). Defaulted arrays compose
with it and reach either constructor as `NULL`/`0` when omitted (gh-1825).
It does not compose with a second dispatch or with an `optional` array, and
jm refuses both.

Every constructor the binding can call is declared in `<component>_core.h`
beside `create()`, with the same parameters except the swapped array, and the
scaffold stubs it in `_core.c` (gh-1827). That covers `real_create_fn` and an
`optional` array's `create_fn`, whose parameters are the array (its length or
two extents first, then the pointer) followed by `create()`'s. A view that declares its
own `init_params` gets the same for its constructors (gh-2951).

### `[[<object>.methods]]`

One entry per `just-makeit method` call.

| Key               | Type                    | Notes                                                                                                                             |
| ----------------- | ----------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `name`            | string                  | Method name                                                                                                                       |
| `arg_type`        | string                  | Array-style input type                                                                                                            |
| `return_type`     | string                  | C return type                                                                                                                     |
| `params`          | array of `{name, type}` | Named scalar / array parameters                                                                                                   |
| `variable_output` | bool                    | `--variable-output`                                                                                                               |
| `pass_capacity`   | bool                    | `--pass-capacity` (5-arg `(…, out, max_out)` C form)                                                                              |
| `exact_max_out`   | bool                    | `--exact-max-out`: `max_out` bounds any call, so allocate exactly                                                                 |
| `short_out`       | bool                    | `--short-out`: `out=` has no minimum, for backpressure (gh-2230)                                                                  |
| `count_default`   | string                  | C expression seeding `count` for a void-input method (gh-657)                                                                     |
| `no_count`        | bool                    | drop the void-input `count`; `max_out(state)` sizes it (gh-2233)                                                                  |
| `out_cols`        | string or int           | width of a matrix result: `(count / out_cols, out_cols)` (gh-2115)                                                                |
| `count_type`      | string                  | C type of a variable_output count (default `size_t`; gh-2012)                                                                     |
| `error_sentinel`  | string                  | C constant a `size_t` count refuses with (gh-2012); also an `out=` method's count (gh-2559)                                       |
| `short_count`     | bool                    | `--short-count`: a `size_t` count below the array input's length raises (gh-3207)                                                 |
| `error_errno`     | bool                    | `--error-errno`: the `OSError` a refusal raises carries the call's `errno` (gh-3208)                                              |
| `error_filename`  | string                  | `--error-filename`: the constructor's `path` param it gives as its filename (gh-3208)                                             |
| `why_fn`          | string                  | `--why-fn`: `const char *fn(const state *)`, asked for the sentence after a failure (gh-3208)                                     |
| `nogil`           | bool                    | `--nogil` (release the GIL across the kernel; see below)                                                                          |
| `status_return`   | bool                    | integer return is a status: ValueError on non-0 (gh-432, gh-2250); a `status_errors` row names another class per status (gh-2470) |
| `why`             | bool                    | `--why`: the kernel takes a trailing `const char **why`; a declared refusal raises that sentence (gh-2574)                        |
| `status_out`      | bool                    | `--status-out`: the kernel takes `int *status`; a refused count's code picks a `status_errors` row (gh-2584)                      |
| `batch`           | bool                    | `--batch`                                                                                                                         |
| `multi_output`    | array of strings        | `--multi-output` types                                                                                                            |
| `out_type`        | string                  | `--out-type`                                                                                                                      |
| `out_divisor`     | int                     | `--out-divisor` (default `1`; omitted from TOML when `1`)                                                                         |

`nogil` wraps the pure-C kernel call of every method whose binding jm writes
— `variable_output`, `batch`, `--single`, a list of records, `--borrow`, a
codec-pack method, and a fixed-size result (a scalar, `void`,
`status_return`, `error_negative`, `multi_output`, `out_type`) — in
`Py_BEGIN_ALLOW_THREADS` / `Py_END_ALLOW_THREADS` (numpy accessors hoisted
out first), so a thread-per-shard worker — one object + output buffer per
thread — scales across cores instead of serialising on the GIL. Opt-in: two
released calls on ONE object run at once only if its kernel allows that (one
object per stream is the contract jm assumes). Closing an object from another
thread is safe: its `destroy()` / `close()` / `__exit__` refuses new calls
(`RuntimeError`), waits with the GIL released for a call still running, then
frees (gh-2272), so a released kernel must return in bounded time. On a
`varargs` or `manual_stub` method, whose CPython function is yours, it is
refused: release the GIL in that function (gh-2259). The object's
`exclusive = true` turns that contract into a check: a released call that
arrives while another runs on the same object raises `RuntimeError` instead
of entering the kernel (gh-3073).

#### A defaulted param (gh-240, gh-2657)

A param with a `default` is optional, and every param after it must have one
too. A scalar's default is its C literal, and an enum param's is its choice
string. An array param takes only `default = "[]"`. Omitted, passed `None`,
or passed anything empty, the array reaches the kernel as `NULL` with length
`0`, the same contract as an init-param's. Empty means absent before anything
else is asked of it: neither its `rank` nor its dtype is checked, on a `strict`
or writable `out` array too:

```toml
[[thing.methods]]
name        = "put"
arg_type    = "void"
return_type = "int"
params = [
    { name = "n",  type = "uint32_t" },
    { name = "xs", type = "float _Complex[]", default = "[]" },
]
```

```python
thing.put(1)          # xs == NULL, xs_len == 0
thing.put(1, [])      # the same: empty is absent
thing.put(1, xs)      # the array, as passed
```

jm refuses any other array default at load, and any default on a `path` or
`bytes` param, which no face can render. It likewise refuses a `default`
nothing would read: on a handle method's array arg, a composer's `bytes` or
`complex` field, an `optional` array, an `array_args` row, and a `path` or
`bytes` init-param.

A scalar's `default` may also name a **C constant** the header defines, as a
state field's may. The binding seeds the argument with it, so it stays
optional; the stub signature, which cannot spell C, says `...`, and the
`Parameters` entry of both docstrings names the constant (gh-2679). A
literal default is named there too, in its Python spelling:

```toml
[[thing.methods.params]]
name    = "limit"
type    = "uint32_t"
default = "LIMIT_NONE"   # #define LIMIT_NONE 0xFFFFFFFFu in the header
```

```python
def put(self, n: int, limit: int = ...) -> int:
    """...
    limit : int, default LIMIT_NONE
    """
```

`default_raw` is the constructor's key for this and is not read on a method
or function param (nor on a handle's or capsule's param tables): jm refuses
the manifest, naming the row and `default = "<C constant>"` (gh-2709).

#### Capsule-typed params (gh-432)

A param may carry `capsule = "<name>"` (and optionally
`header = "path/hdr.h"`): its C type is a **foreign pointer** that crosses
the Python boundary as a named PyCapsule. Manifest-authored (no CLI flag
yet):

```toml
[[agc.methods]]
name          = "set_telemetry"
arg_type      = "void"
return_type   = "int"
status_return = true

[[agc.methods.params]]
name    = "tlm"
type    = "dp_tlm_t *"
capsule = "doppler.telemetry.dp_tlm"
header  = "telemetry/telemetry.h"
retain  = true      # set_telemetry keeps the pointer

[[agc.methods.params]]
name = "prefix"
type = "const char *"

[[agc.methods.params]]
name    = "decim"
type    = "uint32_t"
default = "1"
```

Generated binding semantics: `None` maps to `NULL` (the C-side detach
idiom); a PyCapsule is name-checked with `PyCapsule_GetPointer`; any other
object is unwrapped through its `_capsule` attribute first, so callers pass
the friendly wrapper (`obj.set_telemetry(tlm, "agc")`), not the capsule.
An object that is neither (an `int`, say) is a `TypeError` naming the param and
the capsule it wants, as it is for a constructor param (gh-2355); the raw
`AttributeError` from the internal `._capsule` lookup is never what a caller
sees. A closed handle's own `RuntimeError` still propagates untouched.
The `.pyi` annotates the param `object | None` (`object` under
`required = true`, below). The `header` key injects
`#include "path/hdr.h"` into the object's `_core.h` alongside the gh-170
`depends_on` includes. When the file doesn't exist under `native/inc` the
line is left out, and `apply` and `status` say so in a note (`OMITTED HEADER`,
gh-3003), as `jm object`, `jm view` and `jm method` do. It is never an error: jm
cannot know what your build supplies. Write the file and run `jm apply`, or, when
the type comes from elsewhere, declare or include it in that `_core.h`; the note
stops once that file includes the header, spelled as `header` is, or names the
type, which a comment can do. A type that needs no
header (`void *`, `uint8_t *`) gets none. A view's params are included the same way (gh-3001): its
own `init_params` in the `_core.h` that declares its `create_fn` (the
parent's, or the `create_core` object's), and its methods' params in the
parent's. jm tags the line it writes
`/* jm:header path/hdr.h */`; `jm remove`, `jm apply` and `jm status` never
remove it (gh-2962), because they cannot prove nothing in your C still uses
the header (`jm regenerate` without `--discard` can: gh-3019). Once no
param, view or dependency names the header, `jm status` lists the line as an
advisory `UNLINKED INCLUDE` and `jm remove method` / `jm remove view` name it;
delete it by hand when nothing uses the header. `jm remove object` refuses
while a key or an `#include` that stays still names a file it would delete
([`jm remove`](commands/extend.md)). A `header` that includes the `_core.h` it would be written into
(directly or through other headers) is not written (gh-3001): when `_core.h`
already has the type the param names, `apply` leaves it alone; when it
provably lacks it, `apply` refuses before writing anything, naming the include
cycle and the fix (forward-declare the type in `_core.h`, or cut the include);
when jm cannot tell, it writes nothing and prints the same text as a warning.
`status_return = true` binds the C `int` status as
`-> None`, raising `ValueError` on non-zero — the same contract as the
`serializable` `set_state` glue. Either can name the exception per status:
`status_errors` rows on the method, `set_state_status_errors` rows on the
object, each `{status = "DP_ERR_MEMORY", error = "MemoryError"}`; a status
with no row keeps the `ValueError` (gh-2470). A module function's binding unwraps a
`capsule` param through the same parse builder, but `header` is read on a
method param only. A function spells a status return as
`check_return = true` (`jm function --check-return`).

**`retain = true`: the kernel keeps the pointer** (gh-2327). Without it the
pointer is borrowed for the call only, which is right for a kernel that uses
it while it runs. A kernel that stores it, as `set_telemetry` does, would
otherwise hold a pointer into an object Python is free to collect:

```python
agc.set_telemetry(Telemetry(1 << 20), "agc")   # the Telemetry is collected
agc.step(x)                                    # writes into freed memory
```

With `retain = true` the object keeps a reference to what it was passed:

| the call                  | what the object holds afterwards        |
| ------------------------- | --------------------------------------- |
| succeeds                  | the object just passed                  |
| passes `None`             | nothing (the detach)                    |
| is refused by the kernel  | what it held before                     |
| the object is deallocated | nothing, after the C state is destroyed |

A call counts as refused when the kernel says so: a non-zero
`status_return`, a negative `error_negative`, a count's `error_sentinel`,
an empty count under `error_on_empty`, or a NULL `borrow`. Passing the
owner's bare capsule (`tlm._capsule`) works too, since a capsule jm lends
holds the object that lent it (gh-2328). `retain` is refused on a param
with no `capsule`, on a `varargs` or `manual_stub` method (whose binding is
yours), and on a method a composer source delegates.

**`required = true`: the param is mandatory** (gh-2360). By default a
capsule param takes `None` as `NULL`, the detach idiom above. A kernel that
refuses `NULL` declares the param `required = true`, and then both faces
say so from that one key: the binding raises `TypeError` for `None` before
the kernel runs, and the `.pyi` types the param `object` rather than
`object | None`, so a type checker refuses the call too.

```toml
[[writer.methods.params]]
name     = "scene"
type     = "wfm_compose_t *"
capsule  = "proj.wfm.compose"
retain   = true
required = true     # annotate(None) is a TypeError, not a failed status
```

`required` is refused on a method param with no `capsule` (where it would
read as "has no default"), and must be `true` or `false`. It reads exactly
as it does on a constructor capsule param: nullable unless
`required = true`.

A capsule param's `default` makes the argument optional (gh-3117). Whatever
its text, leaving the argument out passes `None`, and the stub says
`= None`. `required = true` refuses `None`, so jm refuses the two together.

### `[[<object>.properties]]`

One entry per `just-makeit property` call.

| Key                                     | Type   | Notes                                                                                                                                                                                                                                                                                                                                  |
| --------------------------------------- | ------ | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                                  | string | Property name                                                                                                                                                                                                                                                                                                                          |
| `type`                                  | string | C type of the value                                                                                                                                                                                                                                                                                                                    |
| `writable`                              | bool   | `--writable`                                                                                                                                                                                                                                                                                                                           |
| `field`                                 | bool   | `--field` (adds struct member, auto-implements getter)                                                                                                                                                                                                                                                                                 |
| `error`, `error_message`                | string | `--error` / `--error-message`: the C setter returns `int`, and a non-zero return refuses the value: the assignment raises `error` with `error_message`. Not with `field`                                                                                                                                                               |
| `getter_status`                         | bool   | `--getter-status`: the read can fail. A computed property's C getter returns `int` and writes the value to `*out` (gh-2538); a `buf_field` view first calls `int <stem>_<prop>_status(state)` (gh-2543). A non-zero return raises `error` (default `ValueError`) with `error_message` on read -- `getter_error` on a writable property |
| `getter_error`, `getter_error_message`  | string | `--getter-error` / `--getter-error-message`: with `getter_status` on a writable property, whose `error` is the setter's, what a failing read raises. Required there; refused on a read-only property (gh-2543)                                                                                                                         |
| `doc`                                   | string | `--doc`: the property's docstring, rendered verbatim                                                                                                                                                                                                                                                                                   |
| `enum`                                  | string | `--enum`: decode the C int through a top-level `[[enum]]`                                                                                                                                                                                                                                                                              |
| `buf_field`, `len_field`, `valid_field` | string | `--buf-field` / `--len-field` / `--valid-field`: an ndarray view of a buffer field                                                                                                                                                                                                                                                     |
| `expr`                                  | string | `--expr`: an inline C expression backs the getter                                                                                                                                                                                                                                                                                      |
| `value_type`                            | string | `--value-type`: element type of a `dict` / `list` / `tuple` property                                                                                                                                                                                                                                                                   |
| `py_type`                               | string | `--py-type`: the stub annotation of a `type = "json"` property (default `Any`); builtin generics and `Any` only                                                                                                                                                                                                                        |
| `count_fn`, `key_fn`, `value_fn`        | string | `--count-fn` / `--key-fn` / `--value-fn`: a container's C accessors (default `<pkg>_<comp>_num_<prop>`, `<pkg>_<comp>_<prop>_key`, `<pkg>_<comp>_<prop>_value`)                                                                                                                                                                        |
| `capsule`, `capsule_type`               | string | `--capsule` / `--capsule-type`: publish a named PyCapsule, and what its pointer is. The capsule holds this object and never frees the pointer (gh-2328)                                                                                                                                                                                |
| `codec`, `entry_fn`, `entry_type`, …    | string | A codec container property — see [Variant codecs](#variant-codecs-codecname)                                                                                                                                                                                                                                                           |

### `[[<object>.views]]`

One entry per `just-makeit view` call — a **second Python class over the same
generated C core** (gh-504). The view shares `<pkg>_<comp>_state_t` and the
object's `_core.c`; only its constructor and its Python surface differ. Views
are a module-object feature, so the object must belong to a `[module.<name>]`.
A view's class may live in another object module (`module`, gh-2516): that
module registers, stubs and re-exports it, and links the object's core.

A view's constructor is yours to write, so jm does not know what a field holds
after it. The view's class Examples show how to build it and read no state
back (gh-2959); write an `@code` block on `create_fn` to show more.

| Key                                    | Type             | Notes                                                                                                                                                                                                            |
| -------------------------------------- | ---------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `class_name`                           | string           | Python class name for the view. Required; unique across every class the view's module exposes, and among the object's views.                                                                                     |
| `module`                               | string           | The object module the view's class lives in (gh-2516). Absent, the object's own. Written only when it differs.                                                                                                   |
| `create_fn`                            | string           | C constructor the view's `__init__` calls. Required; must differ from `<pkg>_<comp>_create`. Scaffolded as a stub in the shared `_core.c`.                                                                       |
| `doc`                                  | string           | Docstring for the view class.                                                                                                                                                                                    |
| `init_params`                          | array            | The view's own constructor params, same shape as `[[<object>.init_params]]`. Omit to inherit the parent's constructor shape.                                                                                     |
| `exclude_properties`                   | array of strings | Parent property names the view omits from its Python surface.                                                                                                                                                    |
| `exclude_methods`                      | array of strings | Parent method names the view omits. Only the view's Python wrapper and `PyMethodDef` entry are dropped; the shared C function stays.                                                                             |
| `properties`                           | array            | The view's **own** properties, same shape as `[[<object>.properties]]`: a new name ADDS a property the parent lacks, a parent's name OVERRIDES it. Merged over the parent's.                                     |
| `methods`                              | array            | The view's own methods, same shape as `[[<object>.methods]]`: ADD a new method (scaffolds a shared C stub) or OVERRIDE a parent method's doc.                                                                    |
| `warnings`                             | array            | The view's own post-construction warnings, same shape as `[[<object>.warnings]]` (gh-509). A view carries no parent warnings, so this is its only source.                                                        |
| `create_error`, `create_error_message` | string           | The view's own `create()`-failure translation (gh-580). Absent, the view inherits the parent's.                                                                                                                  |
| `create_why`                           | bool             | The view's `create_fn` takes a trailing `const char **why`, raised as its `create_error` (gh-2552). Never inherited: the parent's `create()` is a different function.                                            |
| `create_nogil`                         | bool             | The view's `create_fn` runs with the GIL released (gh-3204). Never inherited: it is a promise about that function.                                                                                               |
| `create_errno`, `create_filename`      | bool, string     | The raised `OSError` carries `errno`, and the named `path` parameter as its filename (gh-3208). Each is inherited from the parent unless declared.                                                               |
| `init_post_parse`                      | string           | The view's own `tp_init` snippet, run after its arguments parse (gh-2401). Absent, a view that inherits the parent's `init_params` runs the parent's snippet; one that declares its own `init_params` runs none. |

```toml
[[acc.views]]
class_name = "SeededAcc"
create_fn = "acc_create_seeded"
exclude_methods = ["total"]

[[acc.views.init_params]]
name = "seed"
type = "double"
default = "0.0"

[[acc.views.properties]]
name = "runs"        # a property the parent does not have
type = "size_t"
doc = "reseed count"
field = true
```

The nested tables (and the view's `create_error`) are written by
`just-makeit property|method|warning|error <obj> --view <ClassName>`; see
[Extend commands → `just-makeit view`](commands/extend.md#just-makeit-view).

Any other key on a view row is reported as an unknown `view` key naming the
row (`acc.views(SeededAcc): unknown view key ...`), as one on the object row
is, and does nothing; so is a key the object's own rows would not take on the
view's `init_params` and `properties` (gh-2713).

### `[module.<name>]`

| Key                                                      | Type                    | Notes                                                                                                                     |
| -------------------------------------------------------- | ----------------------- | ------------------------------------------------------------------------------------------------------------------------- |
| `objects`                                                | array of strings        | Objects in declaration order                                                                                              |
| `functions`                                              | array                   | Module-level functions (see below)                                                                                        |
| `reexports`                                              | table `{sub = [names]}` | Re-export sibling symbols into `__init__.py` (0.15.1)                                                                     |
| `platforms`                                              | array of strings        | Build the extension on these platforms only (gh-1463)                                                                     |
| `package`                                                | string                  | Package directory the module's Python lands in; its classes import from `<pkg>.<package>` (gh-523)                        |
| `extra_link_libs` / `extra_include_dirs` / `extra_types` | array                   | Extra CMake wiring                                                                                                        |
| `module_init_fn`                                         | string                  | A C function, `int f(PyObject *m)`, that `PyInit_` calls last, on any kind of module; non-zero fails the import (gh-3174) |
| `no_generate`                                            | string `"true"`         | Hand-written module: `jm apply` only wires the CMake `add_subdirectory`                                                   |
| `no_generate_reason`                                     | string                  | Why the module opts out; required with `no_generate` (gh-1313)                                                            |
| `functions_in_core`                                      | string `"true"`         | Every function body in `<m>_core.c`, one TU (gh-247)                                                                      |
| `doc`                                                    | string                  | The module's docstring                                                                                                    |

### `[[module.<name>.functions]]`

One entry per `just-makeit function` call.

| Key                                                    | Type                          | Notes                                                                                                                                                                                                                                                     |
| ------------------------------------------------------ | ----------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                                                 | string                        | Function name                                                                                                                                                                                                                                             |
| `return_type`                                          | string                        | C return type                                                                                                                                                                                                                                             |
| `doc`                                                  | string                        | Python docstring                                                                                                                                                                                                                                          |
| `params`                                               | array of `{name, type, out?}` | Parameters; an array param with `out = true` (or its synonym `mutable = true`) is writable — generated `T *name`, not `const T *name`; a scalar one is an output the binding returns ([scalar outputs](#a-function-that-returns-scalar-outputs), gh-2683) |
| `inline`                                               | bool                          | `--inline`                                                                                                                                                                                                                                                |
| `out_type`, `out_size`                                 | string                        | `--out-type` / `--out-size`: the element type and length of a fresh output (`out_type = "str"` returns a `str`)                                                                                                                                           |
| `variable_output`                                      | bool                          | `--variable-output`: the function sizes its own output                                                                                                                                                                                                    |
| `result_fields`, `max_results`, `max_results_param`    | array / int / string          | A list-of-records result. `max_results_param` is its capacity: a param's name, or a C constant expression such as `64` or a macro, passed to C as written                                                                                                 |
| `single`, `record_name`, `record_module`, `record_doc` | bool / string                 | `--single`: ONE record, the struct returned by value ([one record](#a-function-that-returns-one-record), gh-2755)                                                                                                                                         |
| `check_return`                                         | bool                          | `--check-return`: a non-zero `int` return raises                                                                                                                                                                                                          |
| `why`                                                  | bool                          | `--why`: the C function takes a trailing `const char **why` (gh-1706)                                                                                                                                                                                     |
| `status_errors`                                        | array                         | `--status-error`: status → exception table (gh-1614)                                                                                                                                                                                                      |
| `impl`, `impl_file`, `replace`                         | string / table                | A body `jm apply` re-stamps — as for an [object](#component-lifecycle-impl-bodies)                                                                                                                                                                        |

A param's `default` reads as it does on a method. An array param takes only
`default = "[]"`, and when omitted it reaches the function as `NULL` with
length `0`. See [A defaulted param](#a-defaulted-param-gh-240-gh-2657).

______________________________________________________________________

## Variant codecs (`[codec.<name>]`)

A **variant codec** (gh-554) maps a runtime *discriminant* value — a small tag,
e.g. a BLUE/SigMF keyword's `char` type code — to a C **element width**, so one
value can be encoded and decoded as any of a fixed set of C types chosen at call
time. The *same* declared table drives both the input pack (Python → bytes) and
the output decode (bytes → Python), so the two directions **cannot drift** —
zero hand-written binding on either side.

Declared once at the top level, keyed by name (like `[module.<name>]`):

```toml
[codec.blue_keyword]
discriminant = "char"        # C type of the tag that selects a branch
scalar_collapse = true       # decode: count == 1 -> a scalar, else a list
entries = [
  { code = "A", ctype = "char",    bytes = true },  # raw bytes -> str
  { code = "B", ctype = "int8_t"  },                # -> int
  { code = "I", ctype = "int16_t" },
  { code = "L", ctype = "int32_t" },
  { code = "X", ctype = "int64_t" },
  { code = "F", ctype = "float"   },                # -> float
  { code = "D", ctype = "double"  },
]
```

| Codec key         | Type   | Notes                                                             |
| ----------------- | ------ | ----------------------------------------------------------------- |
| `discriminant`    | string | C type of the tag (`char`, or an int-family `_CTYPE_META` scalar) |
| `scalar_collapse` | bool   | Decode a lone element as a scalar rather than a 1-element list    |
| `entries`         | array  | `{ code, ctype, bytes? }` — one branch per discriminant value     |

Each entry's numeric `ctype` must be a scalar in `_CTYPE_META`; the Python type
it crosses as is **derived** from the ctype (`int` / `float`), so an entry never
declares a redundant `py`. A `bytes = true` entry is packed raw and decoded as
`str`.

### Write — a codec method (`[[<obj>.methods]]`)

A method with `codec` + `sink_fn` packs a variant argument into a host-order
buffer and calls the sink. Among its `params`, one carries `role = "discriminant"` (the tag), one `role = "variant"` (the value jm packs); the rest
are fixed passthroughs.

```toml
[[wfm_writer.methods]]
name = "add_keyword"
codec = "blue_keyword"
sink_fn = "wfm_writer_add_keyword"   # int (state, <fixed...>, <disc>, const void *, size_t)
params = [
  { name = "tag",   type = "const char *" },        # fixed passthrough
  { name = "type",  role = "discriminant" },        # the char code
  { name = "value", role = "variant" },             # jm packs per codec
]
```

jm generates the whole binding: parse, the per-code pack (a Python scalar **or**
any sequence → the coded C width), the `sink_fn` call, and a *precise* `.pyi`
union (`str | int | float | Sequence[int] | Sequence[float]`). jm does **not**
declare `sink_fn` — that stays your pure-C contract.

### Read — a codec container property (`[[<obj>.properties]]`)

A container property with `codec` decodes each entry back to Python. It reuses
the container cursor (`count_fn` / `key_fn` for a `dict`) and adds an `entry_fn`
that returns a pointer to one entry struct, whose fields the codec decodes.

```toml
[[wfm_reader.properties]]
name = "keywords"
codec = "blue_keyword"
count_fn = "wfm_reader_num_keywords"
key_fn = "wfm_reader_keyword_tag"
entry_fn = "wfm_reader_keyword"
entry_type = "wfm_keyword_t"   # see the default-derivation note below
type_field = "type"            # struct fields the decode reads
count_field = "count"
value_field = "value"
```

| Property key                                 | Default                     | Notes                                           |
| -------------------------------------------- | --------------------------- | ----------------------------------------------- |
| `codec`                                      | —                           | The `[codec.<name>]` to decode with             |
| `entry_fn`                                   | `<pkg>_<comp>_<prop>_entry` | Returns `const <entry_type> *(state, i)`        |
| `entry_type`                                 | `<pkg>_<comp>_<prop>_t`     | The entry struct type — **often needs setting** |
| `type_field` / `count_field` / `value_field` | `type` / `count` / `value`  | The discriminant / length / payload members     |

jm generates the decode helper (bytes → `str`; a numeric branch decodes `count`
elements to `int`/`float`, collapsing to a scalar when `count == 1` if the
codec declares `scalar_collapse`) and the
`dict[str, str | int | float | list[int] | list[float]]` `.pyi`. As on the
write side, jm declares **neither** `entry_fn` **nor** the entry struct — both
are your pure-C contract: declare them in the object's `_core.h`.

> **`entry_type` usually needs setting.** It defaults to
> `<pkg>_<comp>_<prop>_t` (property `keywords` on `wfm_reader` in project
> `my_project` → `my_project_wfm_reader_keywords_t`), but a shared,
> element-named struct (`wfm_keyword_t`) will not match that guess and the decode
> helper won't compile. Set `entry_type` explicitly whenever the struct isn't
> named after the property.

### Error surfaces

Codec errors are intentionally generic. On the write side a non-zero `sink_fn`
return raises `ValueError: <method> failed`; an unknown discriminant raises
`ValueError: unsupported code '<c>'`; a non-`str` value for a `bytes` code
raises `TypeError: value must be a str`; an empty sequence raises
`ValueError: value sequence is empty`; and a multi-character discriminant
string is a `PyArg`-level `TypeError`. On the read side an entry whose
discriminant no codec entry names raises `ValueError: unknown code '<c>'`. If
you need a domain-specific message, wrap the call
in Python.

______________________________________________________________________

## Type templates (`[template.<name>]`)

One declaration that stamps out the same object once per element type
(gh-1310) — for a family like a set of converters, where the siblings differ
only in a type, a class name and a constant:

```toml
[template.f32_to_int]
params = ["elem", "Elem", "scale"]   # the ONLY keys an instance may set
module = "cvt"                       # instances join this module
arg_type = "float"
return_type = "{elem}"
class_name = "F32To{Elem}"

[[template.f32_to_int.init_params]]
name = "scale"
type = "float"
default = "{scale}"

[[template.f32_to_int.instances]]
id = "f32_to_i16"
elem = "int16_t"
Elem = "I16"
scale = "32768.0f"

[[template.f32_to_int.instances]]
id = "f32_to_i8"
elem = "int8_t"
Elem = "I8"
scale = "128.0f"
```

Everything outside `params`, `module` and `instances` is an ordinary object
table, repeated for each instance with `{param}` filled in.

- **`params` is closed.** An instance row sets `id` and exactly those keys —
    nothing else. That rule is what stops siblings drifting apart: an instance
    has no way to disagree about `mutable` or grow a property the others lack. A
    genuine one-off difference means declaring that component outside the
    template.
- **`{param}` fills VALUES only**, never keys or table names, so the manifest
    parses and reads without expanding it. A slot naming no param is refused
    (`{id}`, the instance id, is always available).
- **Nothing is written per instance.** `load` expands the template and `save`
    folds it back, so no command writes the instances out as separate tables.
- **Instances are edited through the template.** `jm method`/`jm property`/
    `jm error`/`jm warning` on an instance are refused before anything is
    written. Declare the member on the template, where every instance gets it.
- **There is no CLI verb for a template.** `jm script` names it in a NOTE
    rather than replaying each instance as a `jm object`.

That makes the instances' **manifests** unable to diverge. To make their
**C** unable to diverge too, write it once, as a macro, and make the instances
`header_only` members of that family.

### One C family: `core_macro`

```toml
[template.f32_to_int]
params = ["elem", "sat"]
module = "cvt"
header_only = "true"
arg_type = "float"
return_type = "{elem}"
core_macro = "DECLARE_F32_TO_INT"            # defined in core_header
core_args = ["{id}", "{elem}", "{sat}"]      # its arguments, per instance
core_header = "my_project/cvt/f32_to_int.h"  # an #include spelling; yours
```

`native/inc/my_project/cvt/f32_to_int.h` is a header **you** write. It defines
`DECLARE_F32_TO_INT(id, elem, SAT)`, which expands to every function one
instance has (`create`, `destroy`, `reset`, `step`, `steps`, each accessor
and method), all `static inline`. It's the same pattern as a
`DECLARE_..._BUFFER(name, type)` macro. The declarations carry the C stem
(`<c_prefix>_<id>`) while `{id}` is the bare id, so under a `c_prefix` the
macro pastes the prefix on (`my_project_##id##_step`), or `core_args` passes
it already joined (`"my_project_{id}"`).

Each instance header then holds **declarations only**. Each one is
`static inline` and keeps its doc comment. After them comes one line that
supplies the definitions:

```c
/** @brief Process one input sample. ... */
static inline int16_t my_project_f32_to_i16_step(const my_project_f32_to_i16_state_t *state, float x);
...
DECLARE_F32_TO_INT (f32_to_i16, int16_t, 32767.0f)
```

- **All three keys or none**, and only with `header_only = "true"`. The macro
    defines the functions `static inline`, so there is no `_core.c`. Anything
    else is refused when the manifest is read.
- **jm writes no body for an instance**, at scaffold time or when `apply`
    adds a member the template gained. A member belongs in the family header.
    If you declare one and forget to define it, the build fails and names it
    (the generated link-check test, gh-1361).
- **`apply` keeps the invocation line in sync** with the instance row, the
    same way it keeps the prototypes in sync. Change `sat` and the next
    `apply` rewrites the line. Until then, `jm status --check` reports it. A
    line that's missing gets added. If the macro is invoked twice, `apply`
    leaves the header alone and warns, because it can't tell which one you
    meant. An invocation inside a comment (a `@code` example) is never taken
    for the real line.
- **The family header must exist before `apply`.** jm never writes it, so
    `apply` refuses, naming the file and the macro to define, rather than
    writing instances that include nothing.

Instances can still differ in prose, since each header's doc comments are its
own. That's deliberate: each instance keeps its own C API page and Python
docstrings. They can't differ in behaviour, because no instance header
contains a definition.

## Inspecting config

```sh
just-makeit config
```

Prints a summary of the project and every object's state variables:

```
project:  my_project
version:  0.1.0

engine:
  gain:  double = 1.0
  center_freq:  double = 1000.0
```

To update the version:

```sh
just-makeit config version 0.2.0
```

______________________________________________________________________

## Who owns a module's binding fragment

A standalone object's `<comp>_ext.c` is **glue**: jm renders it whole on
every `apply`, and `jm status --check` fails if it drifts. A module
object's `<mod>_ext_<obj>.c` is the same generated wrapper code, and is
**sacred** by default: created once, thereafter only ever gaining missing
members. So where a wrapper lives decides whether it receives fixes. The
exceptions are the units with nothing in them to author, which jm keeps
current in place: a `*_max_out` binding's arity, the `[[enum]]` tables, the
teardown wrappers of an object that declares `[<obj>.destroy]`, and a
record's dtype builders (gh-2055). A property's getter or setter wrapper is
not one of them: when a manifest change leaves one ignoring a status the
row now declares, `apply` refuses rather than rewrite it -- see
[Changing how an existing property is read](commands/extend.md#changing-how-an-existing-property-is-read).

Every verb updates a sacred fragment **in place**, through the same
reconcile `apply` runs (gh-2918): the file on disk is the base, and jm's
units -- the wrappers and rows of the members the manifest gained, the
units above, the struct's jm fields -- are spliced into it, each where a
fresh render puts it. Anything else you wrote there stays byte for byte: a
static helper, a comment, a `#define`, a hand-added binding and its row.
Two things a verb does that `apply` does not, because the verb is what
changed the manifest: a member it removes loses its rows and the wrappers
only they reach, and when it moves the constructor's keyword arguments
(`jm add`, `jm remove state`) it re-renders the constructor whole, and the
class docstring's Parameters and Examples, and names each. `jm regenerate --discard` is the one verb that gives a fragment up: it deletes and
rebuilds it, and names it among the files it deletes.

`fragment` on the object changes that:

```toml
[blk]
fragment = "generated"   # absent (the default) = "sacred", today's behaviour
```

With `fragment = "generated"`, that fragment becomes jm's content like any
other glue file. Anything hand-written belongs in the
`<mod>_ext_<obj>_extra.c` beside it, which jm already includes, and a
hand-written method is registered by an
[`[[<obj>.extra_methods]]`](#componentextra_methods-entries) row rather than a
row typed into the fragment's table.

### Checking before you flip

`adopt --check` answers "would this be safe", for every object at once, and
writes nothing:

```sh
just-makeit adopt --check                 # the whole project
just-makeit adopt --check --module dsp    # one module
```

Each object gets one of:

| verdict                 | meaning                                                                                                                                                                                                       |
| ----------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `generated`             | already flipped: the object declares `fragment = "generated"`                                                                                                                                                 |
| `would flip`            | every unit matches a fresh render                                                                                                                                                                             |
| `needs acknowledgement` | a unit's code differs, and jm cannot tell a hand-written body from a render predating a codegen change                                                                                                        |
| `REFUSES`               | a unit exists only on disk — the render does not produce it, so flipping would delete it — or a member's binding is ahead of the manifest (accepts more than it declares), so flipping would remove a feature |
| `TOKEN WITHOUT KEY`     | the file says jm regenerates it, but its object no longer declares `fragment = "generated"`, so `apply` leaves it alone: restore the key, or delete the file and re-run `jm apply`                            |

It exits non-zero when anything cannot flip unattended, so it works as a
ratchet in CI.

A **view** has no manifest table of its own, so its fragment is governed by
the key on its parent object and is reported under it. A refusal anywhere
in that set refuses the parent.

Under `needs acknowledgement`, each differing unit is listed one of two
ways:

| line        | meaning                                                                                                       |
| ----------- | ------------------------------------------------------------------------------------------------------------- |
| `adds only` | the render keeps every token of the unit and adds code (a guard, keyword arguments) — nothing on disk is lost |
| `differs:`  | the render would remove code from the unit — possibly code you wrote                                          |

### Flipping

`adopt` without `--check` makes the flip, for the objects you name — never
by default:

```sh
just-makeit adopt fir                          # one object
just-makeit adopt --module dsp                 # every object in a module
just-makeit adopt --all                        # every module object
just-makeit adopt fir --accept-additions       # take every `adds only` unit
just-makeit adopt fir --accept fn:Fir_init     # take one `differs:` unit, by name
```

An object flips, together with its views, only when nothing refuses it and
every differing unit is accepted: an `adds only` unit by `--accept-additions`
or by name, a `differs:` unit **only** by name. For each object that
flips, `adopt` writes `fragment = "generated"`, deletes its fragments and
runs `apply`, which renders them whole. For an object that does not flip,
nothing is written, and the units still waiting are listed. It exits
non-zero if any target did not flip.

Accepting is an act on the command line, not a manifest key. An `--accept`
that names no differing unit of the targets is refused as a typo before
anything is judged.

## Symlinks

jm makes no symlinks, so one in a project is yours. The guarantee: **jm
never writes through a link to change content it does not own, and a refused
command's changes inside the project are undone.**

- Disposable output directories: `build/`, `dist/`, `.pytest_cache/`,
    `.benchmarks/` -- jm and its tools regenerate everything in them. A link
    you put in place of one (`<project>/build -> /mnt/fast/build`) is
    followed, and so is a top-level link naming a place inside it, such as
    `compile_commands.json -> build/compile_commands.json`. Only the
    top-level entry is followed this way: a link elsewhere in the project
    that leads into it is refused. What is nested inside one is the
    toolchain's (a venv under `build/`, a fetched dependency) and a build is
    not stopped by it; jm itself writes through no nested link that leaves
    both the project and that directory, and deleting removes a link, never
    what it names.

- A link that ends inside the project is used as the project's own file or
    directory: jm reads and writes through it, and `status_allow` names it by
    where it is in the project, not by where it points.

- A link that ends outside the project is read. A command that would write or
    delete through it -- `apply`, `upgrade`, a member verb, a rebuild, a move
    -- stops there with one `error:` line naming the file and its target, and
    puts back every change it had made inside the project. A file put back has
    its old bytes and a new modification time. Chains of links and targets
    that do not exist yet count by where they end.

- A hard link is not a symlink, and jm cannot tell which name is the
    original: a file it rewrites in place changes under every name.

- A formatter (`c_format_command`, `py_format_command`) is not started when a
    generated file it would be handed, changed or not, is outside the project.

- `jm build`, `jm test` and `jm bench` may read through any link: a vendored
    library, a header, a source, a package, test data. They are refused,
    before anything is built, only for a link out of the project at or above
    a place they write:

    - the directory the build puts an extension module in -- `src/<pkg>/` for
        a standalone object, the module's package directory for a module. For
        a module whose CMakeLists is yours (`no_generate`), jm does not ask;
    - an extension file there (`<name>.*.so`, `.pyd`) that is a link to a
        missing or empty file, which GNU ld writes through. A link to one with
        content is fine: the linker replaces the link. The name is refused for
        any Python version, even one this run would not write: jm does not
        reconfigure an existing `build/`, which may be configured for another
        Python;
    - with the `make` backend, for `jm test`, a `test_<name>_core` in the
        project's root that is such a link;
    - `benchmarks/history/`, for a `jm bench` that saves a snapshot;
    - the output directory you name: `jm build DIR`.

    Python caches bytecode beside a package it imports, so when a directory
    under `src/` or `tests/` is outside, a data directory included, the run
    writes no bytecode at all.

- A linked `.venv` is the project's environment. `jm install-deps` refuses
    one linked out of the project, because `python -m venv --clear` would
    erase it: remove the link, or name the directory itself
    (`jm install-deps /path/to/venv`). With the `make` backend `jm build` and
    `jm test` run the generated Makefile, which may `pip install` into it.
    Otherwise they only run its interpreter, and tell it to write no bytecode
    there.

- A link whose target is missing, such as
    `compile_commands.json -> build/compile_commands.json` before the first
    configure, reads as no file. Where jm needs the file -- a manifest
    fragment, a `_core.c` it edits, a directory it writes in -- the command
    prints one `error:` line naming the link and its target.

- A linked directory is part of the project only under the directories jm
    writes (`native/`, `src/`, `objects/`, `modules/`, `docs/`, `benchmarks/`,
    `cmake/`, `.github/`, `.devcontainer/`): `jm upgrade` does not rewrite a
    linked vendor tree elsewhere. A link back to a parent directory is never
    followed.

- A removal deletes nothing that is, or is reached through, a link, wherever
    it ends -- stricter than writing, which follows a link that stays inside.
    `jm remove` names each file it keeps, and `jm status` then reports what
    those files still declare. A manifest fragment behind a link that stays
    inside the project is emptied instead.

- `jm regenerate` and `jm add` write the rebuilt file through a link that
    stays inside the project, as does the format pass, even with a formatter
    that renames its output into place.

- The project is the working directory, for a command that changes one
    (`jm bind` included) and for any command run where `just-makeit.toml` is.
    For `jm new` it is the directory it creates, resolved: a link on the way
    there (`jm new app ~/code/app` with `~/code` linked) is your choice of
    place.

- A command that fails puts every link back as it was.

- A link whose target is held somewhere else in the project -- `held/`,
    `data/held/`, `native/held/` -- is one file with two names: the link is
    the project's, and its target is not a second file declaring what the
    first declares, so `c_prefix` does not see a collision in it.

A directory that exists and cannot be read -- listed or entered (no read or
search permission, a directory another user owns), or one a filesystem error
such as EIO or ESTALE reaches -- is not an empty one, and not always a reason
to stop. jm stops only if what is inside could change something it is about
to do or promise:

| What the directory is                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            | What jm does                                                                                                                                 |
| ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------------- |
| One the command writes, creates, moves or deletes in, or inside or above it; one it must show something is **not** in before it changes files (a new component's directory, a layout move); any directory, for a command that rewrites or searches the whole project (`jm upgrade`, the references `jm remove` looks for); one the command reads that jm generates from (under `native/`, `src/`, `objects/`, `modules/`) or the manifest names (`include`, `extra_include_dirs`, a source, an `*_impl_file`); any jm writes in, for `jm status` | **Refuses**: one `error:` line naming it, and the project is as it was                                                                       |
| A top-level `build/`, `dist/`, `.pytest_cache/` or `.benchmarks/`, and anything in it                                                                                                                                                                                                                                                                                                                                                                                                                                                            | **Skips it, silently**: what is there is regenerated, never yours. A build, test run or benchmark that needs it stops with one `error:` line |
| Any other (`data/`, `.cache/`, `notebooks/private/`, a vendored tree, or a `docs/` or `.github/` the command does not use)                                                                                                                                                                                                                                                                                                                                                                                                                       | **Warns once**, naming it and what was not checked there, and goes on: the command gives the result it gives without that directory          |

A directory that is not there is empty, as before. `jm status` leaves a
directory it cannot read out of the copy it compares, never reports it as
checked, lists it under `unchecked` in `--json`, and the warning does not
change the exit code of `--check`. The undo record of a command leaves such a
directory out too, so jm refuses -- before it happens -- any write, delete,
rename or move in it or above it. Under `native/`, `src/`, `objects/` and
`modules/`, and where the manifest names it, that is so only for a directory
that can be entered but not listed: in one that cannot be entered, a file that
is there looks like one that is not, so a command that changes the project
stops at it.

## Reconstructing a project

`just-makeit script` reads `just-makeit.toml` and prints the exact sequence of
CLI commands that would recreate the project from scratch:

```sh
just-makeit script          # print to stdout
just-makeit script | sh     # pipe directly into a shell to rebuild
```

Example output for a two-object project:

```sh
#!/usr/bin/env sh
# Reconstructed from just-makeit.toml

just-makeit new my_project \
    --c-prefix my_project
cd my_project

just-makeit object detector \
    --state threshold:float:0.5f
just-makeit object engine \
    --state gain:double:1.0 \
    --state center_freq:double:1000.0
```

### When is this useful?

**Moving a project.** Copy `just-makeit.toml` to a new machine, run
`just-makeit script | sh`, and the full scaffold is regenerated. Your own
code (business logic in `*_core.c`, tests, customisations) travels with the
project directory as normal; the script just recreates the generated
boilerplate if it was ever lost or corrupted.

**Starting fresh after a breaking change.** If a just-makeit update changes
generated file layouts, `just-makeit script | sh` in an empty directory
produces a clean scaffold at the current version.

**Documentation / reproducibility.** Commit `just-makeit.toml` to record
exactly how the project was built. Anyone can reproduce the generated
structure without needing to remember the original command sequence.

!!! note

    `script | sh` does not reproduce a body lifted by `--impl` /
    `--replace`. `jm object`'s `create::` and `reset::` slots record theirs
    in the manifest (`create_impl`, `reset_impl`), which `jm apply` honours;
    the other forms record nothing, and a body you want replayed belongs in
    the manifest's `impl` / `impl_file` / `replace` keys. `jm script` emits
    none of these (gh-2998), so keep `just-makeit.toml` and your `_core.c`
    in version control.

______________________________________________________________________

## Editing TOML by hand

The file is plain TOML — you can edit it directly. `just-makeit` will read
your changes on the next command. The rules:

- **Order matters here**:

    | What you order                                                          | What the order controls                                                                                                                                                                                             |
    | ----------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
    | Scalar keys before `[[…]]` entries                                      | Which table a key belongs to; see the next rule.                                                                                                                                                                    |
    | `[[enum]]` `values`                                                     | The C integer of each choice, so append only, never reorder ([named enums](types.md#named-enums-enum-single-source-of-truth)).                                                                                      |
    | `[[<object>.state]]`                                                    | The C struct's field order. Also the constructor's parameter order, in C and Python, **only when the object has no `init_params`**: with them, the constructor takes the `init_params` alone.                       |
    | `[[<object>.init_params]]`                                              | The constructor's parameter order, in C and Python.                                                                                                                                                                 |
    | A method's or function's `params`, `result_fields`, a record's `fields` | Call order, result order and column order ([named parameters](commands/extend.md#named-parameters-param), [record shapes](commands/extend.md#record-shapes), [`jm record`](commands/extend.md#just-makeit-record)). |
    | `[module.X] objects`                                                    | The module's load order, which the root `CMakeLists.txt` blocks and the umbrella header's includes follow ([`--before`](commands/scaffold.md#just-makeit-object)).                                                  |
    | Component and module tables                                             | The same two files' order. In a split layout, fragments load in file-name order ([`migrate-to-fragments`](commands/build.md#just-makeit-migrate-to-fragments)).                                                     |

    What does **not** matter: the order of keys inside a table, and the order
    of one kind of `[[…]]` array against another (`[[<object>.methods]]` before
    or after `[[<object>.state]]`).

    Reordering parameters is an API change for every positional caller, C and
    Python. The definition in your `_core.c` is yours, so jm does not reorder
    it. When the manifest's order and the definition's disagree with the same
    types (the case C compiles without a word), `jm apply` refuses and
    `jm status` reports [`ORDER`](commands/build.md#why-order-gates-and-reads-your-definitions):
    reorder the definition's parameters and every call site, or restore the
    manifest's order.

- **Keys must come before sub-table arrays**: all scalar keys on an object
    section (`impl`, `create_impl`, `reset_impl`, `destroy_impl`, `arg_type`, `mutable`, …)
    must appear **before** the first `[[<object>.state]]` or
    `[[<object>.methods]]` entry. TOML parses bare keys after an
    array-of-tables header as part of that entry, not the parent section,
    so keys placed after a `[[…]]` line become keys of that entry. jm warns
    that the entry carries an unknown key (`unknown state key …`), and the
    key has no effect.

- **Editing a signature** in TOML (removing a state variable, changing a
    method's return type) propagates to the glue files (`_ext.c`, `.pyi`,
    `CMakeLists.txt`) and the public declarations in `_core.h` on the next
    command, but the sacred `_core.c` body is left as you wrote it. Run
    `jm regenerate <obj>` to rebuild that component from the manifest.
    Hand-written bodies are lifted and spliced back by best-effort text
    matching; `--discard` resets to the bare scaffold. Either way,
    `git stash` first.

- **Don't rename the file** — `just-makeit` always looks for `just-makeit.toml`
    at the project root.
