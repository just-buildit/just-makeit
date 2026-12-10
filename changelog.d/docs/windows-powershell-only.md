- **The Windows page no longer sends you to Git Bash.** `docs/windows.md`
    said to run `make install-deps` from Git Bash; it now says
    `jbx install-deps` from PowerShell, which reads the same `[dev.winget]`
    table. just-buildit serves native Windows from PowerShell only
    (just-bashit#269, #270). `make lint` now refuses Git Bash, MSYS2 or UCRT
    guidance in `docs/`, `README.md` and `mkdocs.yml`
    (`windows-shell-check`).
