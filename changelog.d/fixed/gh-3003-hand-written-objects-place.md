- **An object of a `no_generate` module may hold only the header its author
    wrote (gh-3003).** `apply` refused the project with "which already hold
    `<obj>_core.h` -- files jm does not render there": the exemption for
    hand-written modules covered the module's own name and not the objects in
    it, although `apply` writes neither's source or header. Both are exempt now.
    The rule that jm writes and moves only what it can show is its own still
    holds: a pending move is asked where it would land, and `apply` no longer
    records such an object as one it placed, so dropping `no_generate` asks
    whose the files are before jm generates there.
