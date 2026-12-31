- **`stream(realtime=1.0)` warns again when `block` is left out**
    (gh-3189). With `block_seconds` the block is cut to that time first, so
    the check for a sample rate mistaken for a speed saw one sample and said
    nothing. It now warns when even one sample outlasts `block_seconds`. A
    block the caller gives is judged as before.
