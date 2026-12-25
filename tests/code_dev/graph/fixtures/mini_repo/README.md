---
title: mini_repo
---

GR4 fixture repository for the code-dev graph tests. Not a real project.

# Layout

The package lives in `minipkg/`.

## Re-exports

`minipkg.Engine` is re-exported through `minipkg.api` and `minipkg.core`.

```python
# Not a heading: inside a fence.
from minipkg import Engine
```

## Encodings

`crlf_mod.py` uses CRLF line endings; `legacy_latin1.py` is latin-1 with a coding cookie;
`undecodable.py` is not valid UTF-8 and has no cookie.
