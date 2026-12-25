"""Helpers with an explicit ``__all__``: the target of the star imports."""

import functools
import re
import time

__all__ = ["Timer", "slugify", "traced"]

_SLUG = re.compile(r"[^a-z0-9]+")

try:
    from functools import cache as _memo
except ImportError:  # conditional def: stays in @global, never a region

    def _memo(fn):
        return fn


def traced(fn):
    """Decorator used by Engine.run."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        return fn(*args, **kwargs)

    return wrapper


@_memo
def slugify(text: str) -> str:
    return _SLUG.sub("-", text.lower()).strip("-")


def _private() -> str:
    return "not exported by the star import"


class Timer:
    def __enter__(self) -> "Timer":
        self.start = time.perf_counter()
        return self

    def __exit__(self, *exc: object) -> None:
        self.elapsed = time.perf_counter() - self.start
