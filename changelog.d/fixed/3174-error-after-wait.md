- **Ctrl-C can end a kernel that waits without the GIL** (gh-3174). The
    binding looks for a Python error once a `nogil` call returns, so a
    `KeyboardInterrupt` the kernel noticed arrives as itself. It surfaced as
    `SystemError`, or a status table's exception replaced it.
