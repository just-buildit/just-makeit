- **`stream()` can be fitted to a project** (gh-3172).
    `stream_block_default` names a C constant as well as a number, and a
    composer has it too. With `{constant = "MY_BLOCK", value = 65536}` Python
    shows the number, and the build fails when the two differ. `realtime = {..., block_seconds = 0.1}` picks the
    block when a paced composer is given none. An object can choose its
    reader by a flag (`stream_flag`) and leave out `count` and `on_block`
    (`stream_hooks = false`). `stream_doc` is the docstring `stream()`
    shows, on both.
