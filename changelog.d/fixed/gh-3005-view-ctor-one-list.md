- **A view of an object with an `--array-arg` or a `no_ctor` field builds**
    (gh-3005). The view's binding passed the object's arrays to `create_fn`,
    and left out its `no_ctor` fields, while the prototype jm declared and
    stubbed dropped the arrays and took the fields, so the extension did not
    compile. Both are now rendered from one list. A header jm already wrote
    keeps the old prototype: `jm status` reports it as `CTOR`, naming the
    declaration and the `_core.c` definition to change and printing the
    prototype to paste. `apply` rewrites neither.
