- **The generated `CMakePresets.json` builds for Windows on ARM64** (gh-3200).
    `windows-arm64-release`, `windows-arm64-debug` and
    `windows-arm64-relwithdebinfo` are configure, build and test presets
    beside the x64 ones, which an ARM64 Python could not import. Both
    architectures now name their `intelliSenseMode`. `jm status` reports an
    existing project's `CMakePresets.json` as `OUTDATED`.
