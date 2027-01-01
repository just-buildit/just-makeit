- **A method can raise when its C function took only part of its input**
    (gh-3207): `short_count = true` (`jm method --short-count`) compares the
    returned count with the length of the array input, as `fwrite`'s callers
    do. Fewer raises `error`, and the message gives both numbers.
