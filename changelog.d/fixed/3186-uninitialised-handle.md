- **A handle whose `__init__` never succeeded raises instead of crashing**
    (gh-3186). An instance made with `__new__` alone passed a NULL to C on
    its first method call. It now starts closed, so every method and getter
    raises `RuntimeError: <Type> is closed`.
