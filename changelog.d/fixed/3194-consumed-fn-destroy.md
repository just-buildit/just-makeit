- **`destroy()` on another thread no longer crashes a `nogil` method that
    declares `consumed_fn`** (gh-3194). After the GIL-free call the binding
    asked the function about `self->handle`, which `destroy()` had set to
    NULL. It now asks about the handle the call saved, straight after the
    call. A list of records whose object is destroyed with input left raises
    `RuntimeError: <Type> is destroyed`. `jm status` names a kept module fragment that
    still has the crash; delete it and run `jm apply`.
