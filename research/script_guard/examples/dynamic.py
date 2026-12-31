"""Paths that can't be determined before the run: every one is refused."""

import json
import os
import sys
from pathlib import Path

cfg = json.load(open("config.json"))                   # fine: a literal path
open(cfg["output"], "w")                                # from data read at run time
Path(input("where? ")).unlink()                         # from the user at run time
target = os.environ.get("TARGET", "x.txt")
open(target, "w")                                       # from the environment
open(sys.argv[1]).read()                                # from the command line (unknown here)


def process(p):
    open(p, "w")


process(cfg["x"])                                       # a parameter from data read at run time
