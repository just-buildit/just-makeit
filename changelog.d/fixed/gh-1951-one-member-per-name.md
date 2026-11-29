- **A class declares each member once (gh-1951).** On a module object, a method
    named after a built-in ended `jm method` in a "declares one member twice"
    traceback or left two `.pyi` members; it now behaves as on a standalone
    object. A method with its own `fn` named after a built-in the class keeps
    (any but `reset`), a view method on a reserved name, and a property named
    after a member are refused, by the verbs and by `apply`. A view overriding
    `reset` calls its function, and a module object's replaced `steps` wrapper
    is re-rendered.
    A declared `doc` on a method naming a built-in is on both faces: where
    the built-in keeps the member (`step`, `destroy`, `get_`/`set_`) it
    carries the text, and `reset` keeps its own wrapper and `doc`.
    A verb updating a kept fragment in place takes a replaced built-in's
    wrapper and table row from the render, and removing that method gives
    the built-in its binding back.
