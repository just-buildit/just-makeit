- **`destroy()` on another thread no longer crashes a `nogil` call that then
    raises from its status table** (gh-3124). After the GIL-free call, a
    borrow's `status_fn` and a message's `{property}` read `self->handle`,
    which `destroy()` had set to NULL. They now read the handle the call
    saved. It also covers `status_return` and `status_out` methods whose
    message names a property.
