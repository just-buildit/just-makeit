- **The Windows docs show an install line that works** (gh-3104). They gave
    `jbx just-makeit:install`, which just-runit's native Windows runner
    refuses with `unknown namespace 'just-makeit'` (just-runit#26). The
    line is now
    `irm https://just-buildit.github.io/just-makeit/install.ps1 | iex`,
    in the README, the docs and both Visual Studio examples.
