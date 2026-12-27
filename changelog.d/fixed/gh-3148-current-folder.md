- **`install.sh` and `install.ps1` import nothing from the folder they are run
    in.** A cloned project with a `json.py` of its own could break an install, or
    make the installer accept the wrong file.
