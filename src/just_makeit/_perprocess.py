"""State that lives for one jm process, and the one way to start it over.

A real ``jm`` command is a process: whatever jm remembers across one
command -- which advisories it has already printed, which manifest and
header it has already read -- starts empty and dies with it. Within that
one process the memory is the point: ``jm apply`` loads the manifest for the
real tree and again for its temp scaffold, and a reader should hear each
warning once.

The in-process runner (`_example.run_cli`, gh-1374) runs many commands in
one Python process, so it must give each the empty state a child had. It
did that for one cache by name (gh-2095) and missed three warning memos
(gh-2244): once a warning printed in a pytest worker, every later call in
that worker skipped it, and a test asserting the warning was ABSENT passed
whether or not jm would have printed it -- gh-2115's ``out_cols`` check was
proven blind that way.

So such state is declared here, where it is made, and :func:`fresh` empties
all of it: nobody keeps a list of what to clear. A module writes::

    _SEEN: "set[str]" = per_process(set())

``tests/test_gh2244_per_process_state.py`` finds every module-level value a
function in the package mutates or rebinds, and every ``functools`` cache,
and fails on one that is neither declared here nor classified there as state
that is the same in every process (a cache of jm's own install) or scoped to
one command.
"""

from __future__ import annotations

from typing import Any, Callable, TypeVar

_T = TypeVar("_T")

#: Every container :func:`per_process` has declared, in import order. A
#: module not yet imported has declared nothing, and needs nothing cleared:
#: importing it makes its state empty.
_REGISTRY: "list[Any]" = []


def per_process(state: _T) -> _T:
    """Declare *state* as living for one jm process, and return it.

    Parameters
    ----------
    state
        An empty container with a ``clear()`` method -- a ``set``, a
        ``dict``, a ``list`` -- or a ``functools`` cache, with
        ``cache_clear()``. :func:`fresh` calls that method, so the object
        keeps its identity and every module holding it sees it emptied. A
        cache is declared as a decorator, above ``@functools.cache``.

    Returns
    -------
    The same object, so the declaration is the assignment.

    Examples
    --------
    >>> said = per_process(set())
    >>> said.add("x")
    >>> fresh()
    >>> said
    set()
    """
    _REGISTRY.append(state)
    return state


class Bounded(dict):  # type: ignore[type-arg]
    """A memo that holds at most *maxsize* answers, dropping the oldest.

    For a cache of a pure function, declared ``per_process(Bounded(n))``:
    `fresh` empties it between commands, and the bound holds it in a
    process that never calls `fresh` -- a pytest worker calling jm's
    functions directly runs many commands' worth of texts through one
    process. An evicted answer is recomputed, never wrong, so the bound
    trades only time, and the oldest goes first because a command asks
    about a text right after it makes it.

    With *weigh*, the bound is on the total ``weigh(key)`` of the keys held
    rather than their number -- a cache keyed on texts bounded in bytes
    (gh-3014) -- and a key heavier than the whole bound is not held.

    Every way ``dict`` has to change the mapping keeps ``total`` and the
    bound: removing (``del``, `pop`, `popitem`, `clear`) takes the key's
    weight off, and adding (`update`, `setdefault`, ``|=``) goes through
    the one insertion that evicts. `copy`, ``copy.copy`` and ``|`` give a
    `Bounded` with the same bound; ``fromkeys`` has no bound to give, so
    it is refused.

    Examples
    --------
    >>> m = Bounded(2)
    >>> m["a"], m["b"], m["c"] = 1, 2, 3
    >>> sorted(m)
    ['b', 'c']
    >>> w = Bounded(5, weigh=len)
    >>> w["abc"], w["de"], w["f"], w["toolong"] = 1, 2, 3, 4
    >>> sorted(w), w.total
    (['de', 'f'], 3)
    >>> w.pop("de"), w.total
    (2, 1)
    >>> w.update(abc=1, xy=2)
    >>> sorted(w), w.total
    (['abc', 'xy'], 5)
    """

    def __init__(
        self, maxsize: int, weigh: "Callable[[Any], int] | None" = None
    ) -> None:
        super().__init__()
        self.maxsize = maxsize
        self.weigh = weigh if weigh is not None else (lambda key: 1)
        self.total = 0

    def __setitem__(self, key: Any, value: Any) -> None:
        if key in self:
            super().__setitem__(key, value)
            return
        w = self.weigh(key)
        if w > self.maxsize:
            return
        while self and self.total + w > self.maxsize:
            old = next(iter(self))
            self.total -= self.weigh(old)
            super().__delitem__(old)
        self.total += w
        super().__setitem__(key, value)

    def __delitem__(self, key: Any) -> None:
        super().__delitem__(key)
        self.total -= self.weigh(key)

    _MISSING = object()

    def pop(self, key: Any, default: Any = _MISSING) -> Any:
        """``dict.pop``, taking the key's weight off ``total``."""
        if key in self:
            self.total -= self.weigh(key)
            return super().pop(key)
        if default is Bounded._MISSING:
            raise KeyError(key)
        return default

    def popitem(self) -> "tuple[Any, Any]":
        """``dict.popitem``, taking the key's weight off ``total``."""
        key, value = super().popitem()
        self.total -= self.weigh(key)
        return key, value

    def clear(self) -> None:
        super().clear()
        self.total = 0

    def update(self, *args: Any, **kwargs: Any) -> None:
        """``dict.update``, each pair through the bounded insertion."""
        for key, value in dict(*args, **kwargs).items():
            self[key] = value

    def setdefault(self, key: Any, default: Any = None) -> Any:
        """``dict.setdefault`` through the bounded insertion; a key too
        heavy to hold answers *default* without being held."""
        if key not in self:
            self[key] = default
        return self.get(key, default)

    def __ior__(self, other: Any) -> "Bounded":
        self.update(other)
        return self

    def __or__(self, other: Any) -> "Bounded":
        new = Bounded(self.maxsize, self.weigh)
        new.update(self)
        new.update(other)
        return new

    def copy(self) -> "Bounded":
        """A `Bounded` with the same bound, weights and entries, in order."""
        new = Bounded(self.maxsize, self.weigh)
        for key, value in self.items():
            new[key] = value
        return new

    __copy__ = copy

    @classmethod
    def fromkeys(cls, iterable: Any, value: Any = None) -> "Bounded":
        raise TypeError(
            "Bounded.fromkeys has no bound to give; make a Bounded(maxsize) "
            "and update it"
        )


def fresh() -> None:
    """Empty every container :func:`per_process` declared.

    What a new ``jm`` process starts with. Called by the in-process runner
    before each command; jm itself never calls it, because within one
    command the memory is wanted.
    """
    for state in _REGISTRY:
        (getattr(state, "cache_clear", None) or state.clear)()
