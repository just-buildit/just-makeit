- **No name jm derives from an `[[enum]]` can equal another (gh-2948).** An
    enum named `index` made its table `_enum_index`, jm's own lookup: `apply`
    exited 0 and the extension did not compile, as it did for a constant-bound
    `k` beside `k_c`, a function enum `Gate_level` beside class `Gate`'s
    `level`, and constant-bound params `k` and `k_i`. A module-wide table is
    still `_enum_<name>`; a class's is `_enum_<len>_<Class>_<name>`, constants
    `_enumval_…`, reverse lookups `_enumstr_…`, the lookup `_enumfind`.
    `apply` (and a member verb) renames them in kept fragments; a hand-written
    `*_extra.c` / `*_prologue.c` spelling an old name is refused, naming the
    new one.
