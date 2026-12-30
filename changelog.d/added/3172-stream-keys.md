- **`stream()` can be fitted to a project** (gh-3172).
    `stream_block_default` names a C constant as well as a number, and a
    composer has it too. `realtime = {..., block_seconds = 0.1}` picks the
    block when a paced composer is given none. An object can choose its
    reader by a flag (`stream_flag`) and leave out `count` and `on_block`
    (`stream_hooks = false`).
