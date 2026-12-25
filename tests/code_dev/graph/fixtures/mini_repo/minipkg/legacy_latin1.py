# -*- coding: latin-1 -*-
"""Latin-1 with a PEP 263 cookie: decodable, not UTF-8."""

GREETING = "café"


def greet(name: str) -> str:
    return f"{GREETING}, {name} §"
