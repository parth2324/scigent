"""Star import, module import and dotted aliased import of in-repo modules."""

import minipkg.core.engine as eng

from . import models
from .helpers import *  # noqa: F403


def build(name: str) -> str:
    leaf = models.Leaf(slugify(name))  # noqa: F405
    with Timer():  # noqa: F405
        return eng.run_engine(leaf.describe())
