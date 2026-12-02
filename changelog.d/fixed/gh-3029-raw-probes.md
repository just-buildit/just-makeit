- **A path jm probes no longer reads as absent when it is unreadable, on
    Python 3.14 and later (gh-3029).** From 3.14 `Path.is_file`, `is_dir`,
    `exists` and `is_symlink` answer `False` for every `OSError`, where 3.12
    and 3.13 raised `PermissionError`: a file under a directory jm could not
    enter was skipped as if it were not there, and the command went on. Every
    such probe in jm (426 of them) now goes through `_links`, which builds it
    on `os.stat` and answers an unreadable path by the one rule: refused with
    one `error:` line for a directory jm writes in, one the manifest names or
    one it must show something absent from; left out silently for a disposable
    directory; named once, and gone on without, for any other. The same on
    every Python. A gate refuses a raw probe anywhere else.
