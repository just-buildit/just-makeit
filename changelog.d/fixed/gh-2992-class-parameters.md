- **A class's `Parameters` list what its constructor takes (gh-2992).** The
    section listed array state and `no_ctor` fields, which raise
    `TypeError`, left out every `--array-arg`, and kept declaration order
    where the constructor puts required arguments first. The `.pyi`
    `__init__` and the class Examples of a module object disagreed with the
    binding the same way, and a standalone object's `__init__` left out its
    `--array-arg`s. All now follow the binding's keyword list. `jm apply`
    rewrites the affected docstrings and signatures.
