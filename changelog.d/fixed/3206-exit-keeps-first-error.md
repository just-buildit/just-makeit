- **A failed close no longer hides the exception that came first** (#3206).
    When the body of a `with` raised and the close then failed, the caller got
    the close's error. The first exception now goes on, with the failed close
    added to it as a note (Python 3.11 and later). `jm apply` updates existing
    bindings.
