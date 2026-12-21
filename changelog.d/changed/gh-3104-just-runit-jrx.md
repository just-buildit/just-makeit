- **New projects and jm's docs use `just-runit` and `jrx`, the new names of
    `just-bashit` and `jbx`** (gh-3104). `jm new` writes
    `source = "just-runit:install-deps"` into `bootstrap.toml`, and the
    documented install line on Linux, macOS and WSL is
    `jrx just-makeit:install`. Both need
    [just-runit](https://just-buildit.github.io/just-runit/just-runit/#getting-just-runit)
    0.19.0 or newer; its install line upgrades an older `jbx`. An existing
    project's `bootstrap.toml` keeps working as it is, and so does an
    installed `jbx`.
