- **An `OSError` from C can carry `errno`, the filename and the library's own
    sentence** (gh-3208): `error_errno = true` saves `errno` straight after the
    call, so a missing file is a `FileNotFoundError` and a full disk has
    `e.errno == errno.ENOSPC`; `error_filename` names the constructor's path for
    `e.filename`; `why_fn` names the C function asked for the reason. Methods
    and `[<obj>.destroy]` take the first two, and a constructor has them as
    `create_errno` and `create_filename`. Without the keys, nothing changes.
