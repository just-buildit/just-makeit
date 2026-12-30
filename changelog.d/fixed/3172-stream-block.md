- **An object's `stream(0)` is refused** (gh-3172): `block must be > 0`. It
    ended at once, so a full source looked empty. A `stream_block_default`
    that is neither a positive number nor a constant's name is refused too;
    it was read as 1024.
