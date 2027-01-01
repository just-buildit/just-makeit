- **A constructor that waits can let other Python threads run** (gh-3204):
    `create_nogil = true` on an object or a view releases the GIL around its
    `create()`, as `nogil` does for a method. Without it, a `create()` that
    waits for another thread of the same program never returns.
