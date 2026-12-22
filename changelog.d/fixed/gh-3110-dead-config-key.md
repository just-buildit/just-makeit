- **`jm new` no longer writes `config = "just-makeit.toml"` under
    `[tools.just-makeit]` in `bootstrap.toml`** (gh-3110). Nothing read it. An
    existing project can delete the line or leave it; until it is deleted,
    `jm status` lists the file as OUTDATED, and `--check` still passes.
