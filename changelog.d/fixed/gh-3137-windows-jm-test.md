- **`jm test` and `jm bench` work on Windows from any window** (gh-3137), x64
    and ARM64. They left the compiler to CMake, which picked `cl.exe`, and that
    cannot build a jm project. They now use clang-cl and Ninja, and load Visual
    Studio's environment themselves, for the architecture of the project's
    Python. A `build` folder that an older jm configured for `cl.exe` is refused,
    with the fix. Without a compiler, the error has the line that installs it. `CC` still wins, and so does `CMAKE_GENERATOR`, except
    Visual Studio's, whose projects jm cannot test.
- **On Windows, `jm new` ends with commands that run there** (gh-3136):
    `just-makeit test`, one command a line. It printed `make && make test`, but
    Windows has no `make` and Windows PowerShell has no `&&`.
- **"Try it" is the same three lines on every platform**, with `uvx`, and needs
    nothing on `PATH` but uv.
