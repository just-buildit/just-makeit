# The edit lifecycle: author → apply/regenerate → implement → test → iterate

`just-makeit.toml` is the manifest. Every CLI verb (`object`, `method`,
`add`, …) writes to it, then materializes files. You can also edit the TOML by
hand. Either way, `jm apply` renders the whole project from the manifest into
a scratch tree and reconciles it into yours — and what it does to each file
depends on who owns it. That is the **sacred/glue contract**.

Every verb that changes the project does all of it or none of it. One that
fails partway — a refusal, a crash, Ctrl-C — puts back every file it had
written or deleted, and says so: the tree is as it was before it ran, your
edits in `_core.c` included (gh-1867).

## Who owns each file

| Kind               | What `apply` does                                                                                                                                                            | Examples                                                                                                                                                                                                                                       |
| ------------------ | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Yours** (sacred) | Creates it once. After that it only **adds** what the manifest declares and the file lacks — a declaration in `_core.h`, a stub in `_core.c`. Never rewrites what you wrote. | `<comp>_core.h` (the state struct and inline `step()`), `<comp>_core.c`, your C tests and benchmarks, a scaffolded Python test or benchmark once you delete its `# jm:generated` line, `objects/<comp>.toml`, `pyproject.toml`, `README.md`    |
| **jm's** (glue)    | Rewrites it from the manifest on every run; `status --check` fails when it drifts. Never hand-edit it.                                                                       | `<comp>_ext.c`, `src/<pkg>/<comp>.pyi`, `native/inc/<pkg>/<pkg>.h`, a component's `CMakeLists.txt`, `cmake/<pkg>.pc.in` and `cmake/<pkg>-config.cmake.in` (while they start `# jm:generated`; older ones: `jm adopt --packaging`)              |
| **Shared**         | Splices jm's marked blocks in and keeps everything else.                                                                                                                     | the root `CMakeLists.txt`, `src/<pkg>/__init__.py`, a module object's `<mod>_ext_<obj>.c`                                                                                                                                                      |
| **Versioned**      | jm's content, but written once. A newer jm ships a newer one, which `jm status` reports as OUTDATED; you adopt it deliberately ([Upgrading](../upgrading.md)).               | `Makefile`, `CMakePresets.json`, `clib_common.h`, `jm_test.h`, `jm_bench.h`, `bootstrap.toml`, `.gitignore`, `.gitattributes`                                                                                                                  |
| **Derived**        | Rewritten, but from *your* files rather than the manifest.                                                                                                                   | `native/tests/test_<comp>_symbols.c` — links every function the binding calls, so a declared-but-undefined one fails `make test` by name; `src/<pkg>/tests/test_<comp>_invariants.py` — the element contract of a declared `[[<obj>.records]]` |

The full tree, with every file tagged: [Project layout](layout-and-api.md#project-layout-full).

Six of these have more to them:

- **The root `CMakeLists.txt`** keeps your targets, so a later jm's fix to
    the part of the template outside its marked blocks never reaches it.
    `jm status` names each one it lacks under `ROOT CMAKE`, with what breaks
    without it, and `jm status --diff` shows the file against today's render
    to merge from. Its install section is one of those marked blocks (from
    `# ── Install` to `# ── End install`, gh-1589), so packaging fixes do
    arrive; an older file without the end line is adopted with
    `jm adopt --packaging`.
- **A component's `CMakeLists.txt`** is regenerated, but a rule the manifest
    cannot express survives: an extra source in `<comp>_core`'s
    `add_library` or a per-source property leaves the file untouched, and an
    `if(VAR) … endif()` block is carried across. Anything else goes in
    `<dir>_extra.cmake` beside it, which the file includes and jm never
    writes -- an OBJECT library of your own included: `apply` refuses to
    rewrite a file that declares one, rather than erase it (gh-1840), and so
    does every verb that rewrites a module's own file
    (`jm object --module`, the module's own collocated object included,
    `jm function`, `jm method`, `jm remove`), naming any other statement of
    yours it drops (gh-2114).
- **`<comp>_core.c`** is never rewritten by `apply`. A *structural* change
    rebuilds it with `jm regenerate`, which splices your hand-written
    function bodies back in where the signature is unchanged and keeps
    nothing else you wrote there (`--discard` keeps nothing).
- **A module object's `<mod>_ext_<obj>.c`** is shared so it can hold
    hand-written bindings — which also means a later jm's fix to a wrapper
    never reaches it. `fragment = "generated"` makes it jm's, and
    `jm adopt <obj>` makes that switch only when nothing of yours would be
    lost ([Who owns a module's binding fragment](../configuration.md#who-owns-a-modules-binding-fragment)).
- **The scaffolded Python test and benchmark**,
    `src/<pkg>/tests/test_<comp>.py` and
    `src/<pkg>/benchmarks/bench_<comp>.py`, are born **jm's**: each file's
    first line is `# jm:generated <its name>`, and while that line is there
    `apply` rewrites the file, so a constructor that gains a parameter
    reaches both instead of leaving them calling the old signature. Delete the line and the file is yours: jm never writes it
    again — so delete it *before* adding a test or benchmark of your own, or
    `apply` replaces the file (`status --check` shows the difference
    first). A project scaffolded before this has no such line, and those
    files stay yours.
- **The project's own test**, `src/<pkg>/tests/test_project.py`, is
    written by `jm new` and owned the same way, so `make test` runs a real
    test before any component exists. It checks that the package imports
    and states its version. Where `__init__.py` sets `__version__` to a
    string literal -- what `jm new` writes -- the test holds it to the
    manifest's `[project] version`, and `jm config version` rewrites both.
    Where the package computes it (`importlib.metadata`, a `_version.py`,
    a `try` fallback), the test asks only for a non-empty string: a dev
    build's version is the package's answer. `jm apply` writes the test
    into a project that lacks it, and adds a `__version__` line to an
    `__init__.py` that binds none.

## The loop

The additive verbs never touch an existing body in place — they only inject
what's missing:

- `jm method`, computed `jm property`, and `jm function` are **additive** —
    they inject one declaration into `_core.h` and append a fresh stub to
    `_core.c` (`jm function` declares it in the module's `<mod>_core.h` and
    writes its stub to its own `<fn>.c`, or `<mod>_core.c` under
    `--functions-in-core`). Existing bodies are never touched. A field-backed
    `jm property --field` injects one struct member directly.
- `jm add` (adding state) is **structural** — it writes `[[obj.state]]` to the
    manifest, then rebuilds the object via the regenerate path, and the change is **merged** into `<obj>_core.c` and `<obj>_core.h`: what you wrote there (bodies, `#include`, `#define`, helpers, comments) stays where it is, what jm rendered and you left follows the change (an untouched `reset()` resets the new field too), and an edit the change rewrites as well (an edited `create()` that gains the new parameter) is refused, naming it, with nothing changed (gh-3026).
    Same for `jm remove state <name> --object <obj>`.
- `jm apply` injects any TOML-declared declaration missing from `_core.h` and
    keeps the struct + `step()` sacred. A state-field change or a signature
    change is structural → `jm regenerate`.

So the flow is:

1. **Author** — run a CLI verb, or hand-edit `just-makeit.toml`.
1. **Apply / regenerate** — `jm apply` refreshes the glue and injects missing
    declarations; a structural change (new state field, changed signature)
    needs `jm regenerate` to rebuild the object.
1. **Implement** — fill in `step()` in `_core.h`, and a new method's body
    in `_core.c`.
1. **Test** — `make test`.
1. **Iterate** — back to step 1.

What you own is the manifest, your kernels (`step()` in the header,
everything else in `_core.c`) and your tests; the C↔Python seam is jm's.

When you change a *signature* in TOML (an arg type, a method's return type),
or add a state field, the structure of the object changed — rebuild it from
the manifest with `jm regenerate`:

```sh
git stash                    # safety net — see below
just-makeit regenerate gain  # deletes every file 'gain' owns, re-runs apply
```

`regenerate` deletes every file the component owns and rebuilds it from the
manifest, then asks for a single confirmation (`--force` skips it). Unlike
`jm remove`, it leaves the manifest untouched — it is the deliberate-rebuild
half of the contract. By default it lifts your hand-written `_core.c`/
`_core.h` bodies (create/destroy/reset/`step()`/getters/setters/methods) out
before deleting the files, and splices each back into the freshly generated
ones by function name where the signature is unchanged (a changed
signature, e.g. a new parameter, means the fresh body wins). Nothing else
you wrote in `_core.c`/`_core.h` (an `#include`, `#define`, helper or
comment) is kept, and `--discard` keeps nothing you wrote there, so
`git stash` first. Works for standalone and module objects.

## Lifting an existing C body with `--impl`

When the algorithm already exists in another `.c` file, `--impl` lifts it into
the generated stub instead of having you paste it:

```sh
just-makeit object gain --arg-type float --return-type float \
    --state gain:float:1.0 \
    --impl legacy/dsp.c::apply_gain
```

`--impl file::funcname` injects the body of `funcname`. `--impl file::N:M`
lifts source lines `N..M` (inclusive, 1-based) instead — useful when there is
no clean function to name; out-of-bounds or inverted ranges error cleanly.
`--replace old::new` applies string substitutions before injection (e.g.
renaming a struct field). The same keys exist in TOML: `impl`, `impl_file`
(`"path::funcname"` or `"path::N:M"`), `create_impl`, `reset_impl`,
`destroy_impl`. Because `_core.c` is sacred, lifting is safe — apply never
clobbers what you injected.
