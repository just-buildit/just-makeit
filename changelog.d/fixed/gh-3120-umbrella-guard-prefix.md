- **The umbrella header's include guard may carry the project's `c_prefix`**
    (gh-3120). With `c_prefix = "dp"`, a `<pkg>.h` guarded by `DP_<PKG>_H`
    failed `jm status --check`, and `jm apply` wrote `<PKG>_H` back. `apply`
    now keeps the prefixed guard when the file already has it. Nothing
    changes on its own: an existing project keeps its guard, and `jm new`
    still writes `<PKG>_H`.
