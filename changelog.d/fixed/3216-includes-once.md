- **A generated binding file includes a header once** (gh-3216). Since 0.151.0
    `<string.h>` or `<errno.h>` could stand twice in one file, which a
    project's own lint may refuse. Both are now in the include list at the top.
    `jm apply` updates existing bindings.
