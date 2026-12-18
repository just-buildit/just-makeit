- **jm's wheel ships its MIT license.** jm's own `pyproject.toml` declared
    a license only as a classifier, and the backend it builds with,
    just-buildit, put no license file in any wheel (just-buildit#135). It
    now declares `license = "MIT"` and `license-files = ["LICENSE"]` and
    builds with just-buildit 0.8.0 or newer, so `LICENSE` is in the wheel's
    `.dist-info/licenses/` and named in its metadata.
