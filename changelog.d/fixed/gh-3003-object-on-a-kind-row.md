- **An argument row of a `handle` or `capsule` module with no `type` or no
    `name` is refused by name (gh-3003).** `object = "src"` in a handle's
    `create_args` ended `apply` in a `KeyError: 'type'` traceback, and a row with
    no `name` in a `KeyError: 'name'`. So did a handle method's or factory's
    argument and a capsule's `init_params`. The refusal names the module, the
    table and the row, and says where an `object` reference is read.
