- **The installers can be checked, and told what to install** (gh-3148). Each
    GitHub release has `install.sh` and `install.ps1`, with their SHA-256.
    `JM_VERSION` names the just-makeit to install and `JM_SHA256` the wheel it
    must be; anything else is refused and the venv is left as it was.
