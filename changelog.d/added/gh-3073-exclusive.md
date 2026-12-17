- **`exclusive = true` refuses a second concurrent `nogil` call on one
    object (gh-3073).** `nogil` releases the GIL, and nothing kept two
    threads on one object out of a stateful kernel at once: corrupt state,
    no error. With the key (`jm object --exclusive`), a call arriving while
    another is running on the same object raises `RuntimeError` ("`<Class>`
    is in use by another thread; use one instance per thread") without
    entering the kernel. It reads the in-flight count gh-2272 keeps, with the
    GIL held, so it costs one compare and takes no lock. A kept module
    fragment without the refusal is a `GUARD` finding that fails
    `jm status --check`. Off by default: a kernel that allows overlapping
    calls keeps them.
