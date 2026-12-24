- **A method's capsule param with a `default` is optional in the `.pyi`, as it
    is in the binding** (gh-3117). The stub now ends `t: object | None = None`,
    and the docstrings name the default. It had no default, so a type checker
    refused a call that works. `required = true` together with a `default` is
    now refused at load: every call that left the argument out raised
    `TypeError`.
