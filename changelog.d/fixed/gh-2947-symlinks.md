- **A symlink in a project no longer crashes a command or gets destroyed,
    and jm never writes through one to change content it does not own
    (gh-2947).** With `compile_commands.json -> build/compile_commands.json`
    not yet built, `jm apply` ended in a `FileNotFoundError` traceback, as
    did every mutating command and `status` for any dangling link. `remove`,
    `regenerate` and `add` could go through a linked directory and delete
    the files behind it, a linked file could become a regular one
    (`clang-format -i` did it), a linked component raised `ValueError`, a
    link to a file held elsewhere in the project (`held/`, `data/`) made
    `apply` and `add` refuse it as a `c_prefix` collision with itself, an
    `include` entry matching a link to a directory ended in a traceback, and
    a dangling link among the benchmark snapshots hid the baseline `jm bench`
    compares against. A dangling link now reads as no file. A link in place
    of `build/`, `dist/`, `.pytest_cache/` or `.benchmarks/` is followed. A
    write or delete through any other link out of the project is refused with
    one `error:` line naming the file and its target, and the command's
    changes inside are undone; `build`, `test`, `bench`, `install-deps` and
    the format pass ask before they start a program that would write there.
    `remove` deletes nothing through a link and names each file it keeps,
    and a failed command puts every link back. A directory that exists and
    cannot be read is no longer read as empty, and no longer ends in a
    traceback: jm stops only if what is inside could change something it is
    about to do or promise (a directory it writes in, one the manifest names,
    one it must show something absent from, a whole-project rewrite such as
    `upgrade`) with one `error:` line naming it, before it writes; skips a
    closed `build/`, `dist/`, `.pytest_cache/` or `.benchmarks/` silently;
    and for any other (`data/`, `.cache/`) warns once what it did not look at
    and does what it does without that directory, `status` leaving it out of
    its copy and listing it under `unchecked` in `--json`. `jm object` into
    an unlistable directory overwrote the author's files and exited 0.
