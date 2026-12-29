- **Two modules that return the same record can share one Python class**
    (gh-3157). `record_module` naming another module of the project that
    defines a record of that `record_name` now means that module's class:
    the binding and its stub import it, so `isinstance` holds across the
    modules. It set only the name the type reports, so a manifest that
    already says this gets the shared class on its next `jm apply`, and is
    refused if the fields differ. Any other `record_module` works as before.
