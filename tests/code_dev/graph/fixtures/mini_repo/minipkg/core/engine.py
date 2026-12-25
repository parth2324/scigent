"""The engine: the end of the re-export chain, with a parent-relative import."""

import json
import os.path as osp

from ..helpers import Timer, slugify, traced

DEFAULT_NAME = "engine"


class Engine:
    """Runs steps."""

    kind = "engine"

    def __init__(self, name: str = DEFAULT_NAME) -> None:
        self.name = slugify(name)
        self.steps: list[str] = []

    @traced
    def run(self, prompt: str) -> str:
        with Timer():
            out = self._step(prompt)
        return json.dumps({"name": self.name, "out": out})

    def _step(self, prompt: str) -> str:
        def inner(text: str) -> str:
            return text.strip()

        self.steps.append(prompt)
        return inner(prompt)


def run_engine(prompt: str, root: str = ".") -> str:
    return Engine(osp.basename(root) or DEFAULT_NAME).run(prompt)
