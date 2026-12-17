- **A constructor's body paragraphs and `@note` / `@warning` / `@see`
    reach the class docstring (gh-3080).** A method's did, on the `.pyi`
    and at runtime (gh-652); the class docstring, built from `create()`'s
    block, kept only the `@brief` and `Parameters` and dropped the rest on
    both faces -- an object's, a module object's, a view's and a handle's,
    and a composer type's from its struct. They now render through the
    sections a method's use, so `help(Cls)` shows a class-wide contract such
    as "one instance per thread"; an author's `@note` under jm's own
    `create()` brief counts as authored too. `@return` stays out: a class
    has no `Returns`. jm no longer scaffolds its "Caller must call
    `<stem>_destroy()` when done" note into `create()`'s block, and in a
    header an older jm wrote that exact sentence is recognised and left
    out of the Python docs, since the Python object frees itself; text an
    author wrote after it in the same note still renders.
