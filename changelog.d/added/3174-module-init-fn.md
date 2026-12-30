- **`module_init_fn` names a C function a module's import ends by calling**
    (gh-3174): `int f(PyObject *m)`, on every kind of module. A library
    installs there what its kernels need from Python.
