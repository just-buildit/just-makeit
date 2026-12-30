- **A handle's and a composer's `__enter__` and `__exit__` have help**
    (gh-3176), the text an object's have.
- **An object used after its teardown names its class** (gh-3176):
    `Wave is destroyed`, or `Wave is closed` where the class has `close()`,
    as a handle's does. It said `destroyed`. The generated test of a class
    whose teardown is renamed calls it by that name.
