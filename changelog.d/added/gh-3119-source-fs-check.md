- **A composer can refuse a source whose own `fs` contradicts its
    segment's** (gh-3119). `[module.X.source] fs_check_fn = "<fn>"` names the
    project's `const char *fn(const <source.struct> *, double fs, double segment_fs)`, called for each source of each segment as a composer is built.
    `fs` is the stored rate, not what `fs_get_fn` reads it as. A sentence is
    raised as `ValueError`. Before this the source's rate was dropped in
    silence. Without the key, generated code is unchanged.
