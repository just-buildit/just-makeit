- **The umbrella header includes the header of every module that declares
    functions** (gh-3133). It listed objects only, so a C caller who included
    `<pkg>.h` could not call a module's own functions. An existing project with
    module functions reads as STALE until the next `jm apply` adds the lines.
