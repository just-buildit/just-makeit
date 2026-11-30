- **A brace in a string or a comment no longer cuts an author's C body
    short** (gh-3004). `--impl file::func` counted every `{` and `}` in the
    file, so `"}"`, `'}'` or `/* } */` lifted a truncated body in silence and
    `"{"` failed with "unmatched braces"; a name in a comment, or a call such
    as `if (func(x)) {`, was taken for the definition. The same counting sat
    under `apply`'s step patch and `[destroy] returns` repair, the body lift
    of `regenerate`, the header's declaration sync and `bind`. All of them now
    read code alone: comments (a `//` one continued by a backslash too),
    literals, `#if 0` and preprocessor lines do not count, and a conditional
    whose branches all open the same braces counts once. A body the
    preprocessor splits so that no one brace ends it, such as one closing
    brace per `#ifdef` branch or a `#define` that opens a brace, is refused:
    lift it with `--impl file::N:M`, or give every branch the same braces.
- **`--impl` no longer picks one of two definitions** (gh-3004). A function
    defined more than once, as under `#ifdef` / `#else`, lifted the first
    in silence, and `apply` patched only the first of two `step()`s. Both are
    now refused, naming each definition's line and preprocessor branch.
- **Reindenting a lifted body no longer changes its strings** (gh-3004). A
    line continuing the one above with a backslash was indented like any
    other, which put spaces inside a continued string literal. Such a line is
    now written as it is.
