- **An ARM64 Windows machine lists its own CMake presets first** (gh-3202).
    The `windows-arm64-*` presets stand ahead of the x64 ones there, so that
    an IDE starts with a build an ARM64 Python can import. No other machine
    lists them.
