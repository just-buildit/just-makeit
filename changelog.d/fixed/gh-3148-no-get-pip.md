- **`install.sh` and `just-makeit install-deps` no longer run `get-pip.py`**
    (gh-3148), where Python has no pip of its own. They install one version of
    pip, checked against its SHA-256.
