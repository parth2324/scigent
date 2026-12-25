"""Absolute imports from outside the package (a re-export and a submodule)."""

import sys

import minipkg.models
from minipkg import Engine, slugify


def main(argv: list[str]) -> int:
    print(Engine(slugify(argv[0])).run(minipkg.models.Base("x").describe()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
