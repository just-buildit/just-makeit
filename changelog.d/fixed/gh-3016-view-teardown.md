- **A view that alone lends memory no longer frees it too early** (gh-3016).
    `destroy()` and `__exit__` on a view followed the parent's members and
    ignored the view's own. If only the view declared a capsule, a `borrow`
    method or a `buf_field` property, the state was freed while what it had
    lent was still in use. A view's own `nogil` method did not compile. Both
    now follow the members the view itself has. A view that excludes the
    parent's lending members frees its state at once. After upgrading, `jm status --check` fails on an affected view and names the function, and `jm apply` adds the guard unless you edited that teardown.
