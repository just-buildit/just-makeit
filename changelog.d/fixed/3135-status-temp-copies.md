- **`jm status` copies less, and leaves nothing in the temporary directory**
    (gh-3135). A file over 16 KiB of a kind jm never reads (benchmark records,
    images, a built site, a tool's cache) is empty in the copy. A `status` or
    `apply` that is stopped by `SIGTERM` or `SIGHUP` cleans up first, and any
    command so stopped puts the project back. What `SIGKILL` leaves is removed
    by the next run, except on Windows. Folders an older jm left are not
    touched: delete `jm-status-*` and `jm-apply-*` once no `jm` is running.
