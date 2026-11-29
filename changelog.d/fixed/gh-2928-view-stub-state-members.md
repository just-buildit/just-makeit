- **A view with its own `init_params` is stubbed with everything its binding
    defines (gh-2928).** The `.pyi` was rendered with the parent's `state`
    removed while the binding kept reading it, so the stub lacked the
    `get_<field>` / `set_<field>` accessors and a controllable field's override
    on `step()` / `steps()`, and a documented view's `help()` showed `get_`
    examples its stub did not. Both faces now list the same members and
    parameters, and neither class docstring claims a field's value for a view
    with its own `init_params`. `jm apply` updates the stub and that view's
    `tp_doc`.
