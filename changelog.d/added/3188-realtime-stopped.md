- **A paced `stream()` can end when the program is told to stop**
    (gh-3188). `stopped = "fn"` in a composer's `realtime` table names a C
    `int fn(void)`; the iterator asks it after each paced wait and ends when
    it is true. Without it a stop that ends the waits left the loop running
    unpaced, for ever on a continuous composition. `stopped_header` names its
    header when the clock's does not declare it.
